"""Validador controlado de conectividade, autenticacao e compatibilidade de fontes autorizadas."""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlparse

import httpx

from app.core.config import USER_AGENT
from app.core.credentials import build_authenticated_url, clean_http_url
from app.models.entities import (
    MediaType,
    ParsedSourceCandidate,
    SourceProfile,
    SourceType,
    ValidationResult,
    ValidationStatus,
)
from app.services.playlist_parser import decode_text_bytes, parse_m3u

logger = logging.getLogger("mirmidown.validator")

IPTV_DEFAULT_USER_AGENT = USER_AGENT
CONNECT_TIMEOUT_SECS = 5.0
READ_TIMEOUT_SECS = 10.0
BATCH_TIMEOUT_SECS = 3.5
STREAM_PROBE_TIMEOUT_SECS = 4.0
STREAM_PROBE_RANGE = "bytes=0-2048"
STREAM_PROBE_MAX_READ_BYTES = 2048
XTREAM_SAMPLE_BYTES = 64 * 1024
BATCH_MAX_CONCURRENCY = 10
DEFAULT_MAX_APPROVED = 10
MAX_PREVIEW_BYTES = 128 * 1024
MIN_CHECK_INTERVAL_SECS = 2.0

_INACTIVE_ACCOUNT_STATES = {"expired", "banned", "disabled", "suspended", "inactive"}
_STREAM_REJECT_AUTH_CODES = {401, 403, 458}

_BRAZILIAN_PATTERN = re.compile(
    r"(?:"
    r"\bglobo\b|\bglobonews\b|\bsbt\b|\brecord(?:\s*tv|\s*news)?\b|\bband(?:\s*tv|\s*news|\s*sports)?\b|"
    r"\bsportv\b|\bpremiere\b|\btelecine\b|\bcombate\b|\bmultishow\b|"
    r"\bdublado(?:s)?\b|\blegendado(?:s)?\b|\bbrasil\b|\bbrazil\b|"
    r"canais\s*\||filmes\s*\||s[eé]ries\s*\||"
    r"\bbr\s*\||\[br\]|\(br\)|\bpt-br\b|\bpt\s*\|"
    r")",
    re.IGNORECASE,
)

_XTREAM_STREAM_ID_RE = re.compile(r'"stream_id"\s*:\s*"?(\d+)"?')
_XTREAM_NAME_RE = re.compile(r'"(?:name|category_name)"\s*:\s*"([^"\\]{1,120})"')


def detect_brazilian_content(texts: Iterable[str]) -> bool:
    """Detecta se uma amostra de categorias/canais pertence a uma lista brasileira / PT-BR."""
    for raw in texts:
        if not raw:
            continue
        if _BRAZILIAN_PATTERN.search(raw):
            return True
    return False


class SourceValidator:
    """Valida conectividade e formato de fontes autorizadas sob demanda do usuario.

    Nunca realiza tentativas massivas, forca bruta ou retries automaticos de autenticacao.
    """

    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        min_interval_secs: float = MIN_CHECK_INTERVAL_SECS,
    ) -> None:
        self._transport = transport
        self._min_interval_secs = min_interval_secs
        self._last_check_by_key: dict[str, float] = {}
        self._rate_lock = threading.Lock()

    def _build_client(self, *, timeout_secs: float | None = None, verify: bool = False) -> httpx.Client:
        if timeout_secs is not None:
            connect_t = min(2.5, max(0.5, float(timeout_secs)))
            read_t = max(0.5, float(timeout_secs))
        else:
            connect_t = CONNECT_TIMEOUT_SECS
            read_t = READ_TIMEOUT_SECS

        timeout = httpx.Timeout(
            connect=connect_t,
            read=read_t,
            write=min(5.0, read_t),
            pool=min(5.0, read_t),
        )
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            max_redirects=5,
            verify=verify,
            headers={"User-Agent": IPTV_DEFAULT_USER_AGENT},
            transport=self._transport,
        )

    def _check_rate_limit(self, key: str) -> bool:
        with self._rate_lock:
            now = time.monotonic()
            last = self._last_check_by_key.get(key)
            if last is not None and (now - last) < self._min_interval_secs:
                return False
            self._last_check_by_key[key] = now
            return True

    def validate(
        self,
        source: SourceProfile,
        *,
        password: str | None = None,
        timeout_secs: float | None = None,
        bypass_rate_limit: bool = False,
        probe_stream: bool = False,
    ) -> ValidationResult:
        if source.source_type == SourceType.M3U_FILE:
            return self._validate_local_file(source.url_or_path)

        url = clean_http_url(source.url_or_path)
        if not url:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.INVALID_INPUT,
                message="URL inválida. Informe um endereço HTTP ou HTTPS completo.",
            )
        parsed = urlparse(url)
        clean_source = SourceProfile(
            id=source.id,
            name=source.name,
            source_type=source.source_type,
            url_or_path=url,
            username=source.username,
            credential_ref=source.credential_ref,
            epg_url=source.epg_url,
            allow_insecure_tls=bool(getattr(source, "allow_insecure_tls", True)),
        )

        if not bypass_rate_limit:
            rate_key = f"{clean_source.id or 'new'}:{parsed.netloc}:{parsed.path}"
            if not self._check_rate_limit(rate_key):
                return ValidationResult(
                    ok=False,
                    status=ValidationStatus.RATE_LIMITED,
                    message="Aguarde alguns segundos antes de validar esta fonte novamente.",
                )

        if clean_source.source_type == SourceType.XTREAM:
            return self._validate_xtream(
                clean_source,
                password=password,
                timeout_secs=timeout_secs,
                probe_stream=probe_stream,
            )
        if clean_source.source_type == SourceType.DIRECT_STREAM:
            return self._validate_direct_stream(clean_source, password=password, timeout_secs=timeout_secs)
        return self._validate_m3u_url(
            clean_source,
            password=password,
            timeout_secs=timeout_secs,
            probe_stream=probe_stream,
        )

    def validate_candidate(
        self,
        candidate: ParsedSourceCandidate,
        *,
        timeout_secs: float = BATCH_TIMEOUT_SECS,
        probe_stream: bool = True,
    ) -> ValidationResult:
        """Valida um candidato extraido antes de persistir no banco (com sonda real de stream por padrao)."""
        probe = SourceProfile(
            id=None,
            name=candidate.name,
            source_type=candidate.source_type,
            url_or_path=candidate.url_or_path,
            username=candidate.username,
            epg_url=candidate.epg_url,
        )
        return self.validate(
            probe,
            password=candidate.password,
            timeout_secs=timeout_secs,
            bypass_rate_limit=True,
            probe_stream=probe_stream,
        )

    def probe_stream_playback(
        self,
        stream_url: str,
        *,
        client: httpx.Client | None = None,
        timeout_secs: float = STREAM_PROBE_TIMEOUT_SECS,
        verify: bool = False,
    ) -> ValidationResult:
        """Sonda leve anti-401: faz GET curto (Range: bytes=0-2048, 4s) em 1 stream real e fecha o socket."""
        clean_url = clean_http_url(stream_url)
        if not clean_url:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.INVALID_INPUT,
                message="URL de stream invalida para sonda de reproducao.",
            )

        probe_timeout = max(0.5, min(float(timeout_secs or STREAM_PROBE_TIMEOUT_SECS), STREAM_PROBE_TIMEOUT_SECS))
        req_timeout = httpx.Timeout(
            connect=min(2.5, probe_timeout),
            read=probe_timeout,
            write=min(4.0, probe_timeout),
            pool=min(4.0, probe_timeout),
        )
        headers = {
            "User-Agent": IPTV_DEFAULT_USER_AGENT,
            "Range": STREAM_PROBE_RANGE,
            "Connection": "close",
        }

        own_client = client is None
        active_client = (
            client
            if client is not None
            else self._build_client(timeout_secs=probe_timeout, verify=verify)
        )
        started = time.perf_counter()
        try:
            with active_client.stream("GET", clean_url, headers=headers, timeout=req_timeout) as resp:
                latency = int((time.perf_counter() - started) * 1000)
                status_code = resp.status_code
                if status_code in _STREAM_REJECT_AUTH_CODES:
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.AUTH_FAILED,
                        message=f"Sonda de stream recusada pelo servidor (HTTP {status_code}).",
                        http_status=status_code,
                        latency_ms=latency,
                        probed_stream_url=clean_url,
                    )
                if status_code == 404:
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.NOT_FOUND,
                        message="Sonda de stream retornou HTTP 404 (midia nao encontrada).",
                        http_status=status_code,
                        latency_ms=latency,
                        probed_stream_url=clean_url,
                    )
                if not (200 <= status_code < 300):
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.UNREACHABLE,
                        message=f"Sonda de stream falhou com HTTP {status_code}.",
                        http_status=status_code,
                        latency_ms=latency,
                        probed_stream_url=clean_url,
                    )

                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/html" in ctype:
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.INCOMPATIBLE,
                        message="Sonda de stream retornou pagina HTML em vez de midia.",
                        http_status=status_code,
                        latency_ms=latency,
                        probed_stream_url=clean_url,
                    )

                # Le apenas o primeiro trecho curto (ate 2048 bytes) e fecha o socket imediatamente
                try:
                    for chunk in resp.iter_bytes(chunk_size=STREAM_PROBE_MAX_READ_BYTES):
                        if chunk:
                            break
                except httpx.TimeoutException:
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.TIMEOUT,
                        message="Tempo limite esgotado ao ler os primeiros bytes do stream.",
                        http_status=status_code,
                        latency_ms=latency,
                        probed_stream_url=clean_url,
                    )

                return ValidationResult(
                    ok=True,
                    status=ValidationStatus.OK,
                    message=f"Stream validado (HTTP {status_code}, {latency} ms).",
                    http_status=status_code,
                    latency_ms=latency,
                    probed_stream_url=clean_url,
                )
        except httpx.TimeoutException:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.TIMEOUT,
                message="Tempo limite esgotado na sonda real de stream.",
                probed_stream_url=clean_url,
            )
        except httpx.HTTPError as exc:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message=f"Erro de conexao na sonda real de stream: {exc}",
                probed_stream_url=clean_url,
            )
        finally:
            if own_client:
                active_client.close()

    def validate_candidates_batch(
        self,
        candidates: list[ParsedSourceCandidate],
        *,
        max_workers: int = BATCH_MAX_CONCURRENCY,
        timeout_secs: float = BATCH_TIMEOUT_SECS,
        max_approved: int | None = DEFAULT_MAX_APPROVED,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int, int, ParsedSourceCandidate, ValidationResult], None] | None = None,
    ) -> list[tuple[ParsedSourceCandidate, ValidationResult]]:
        """Testa candidatos em ondas paralelas controladas (max 10, timeout 3.5s) com parada antecipada."""
        if not candidates:
            return []

        worker_count = max(1, min(BATCH_MAX_CONCURRENCY, int(max_workers), len(candidates)))
        target_approved = int(max_approved) if (max_approved is not None and max_approved > 0) else None
        total = len(candidates)
        completed = 0
        approved_count = 0
        collected: list[tuple[ParsedSourceCandidate, ValidationResult]] = []

        # Processa em ondas de tamanho worker_count para evitar enfileirar milhares de requisicoes desnecessarias
        cursor = 0
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="mirmidown-val") as executor:
            while cursor < total:
                if cancel_event is not None and cancel_event.is_set():
                    break
                if target_approved is not None and approved_count >= target_approved:
                    break

                wave = candidates[cursor : cursor + worker_count]
                cursor += len(wave)

                wave_results: list[tuple[ParsedSourceCandidate, ValidationResult] | None] = [None] * len(wave)
                future_map = {
                    executor.submit(self.validate_candidate, cand, timeout_secs=timeout_secs): (idx, cand)
                    for idx, cand in enumerate(wave)
                }

                for future in as_completed(future_map):
                    idx, cand = future_map[future]
                    try:
                        res = future.result()
                    except Exception as exc:
                        res = ValidationResult(
                            ok=False,
                            status=ValidationStatus.UNKNOWN,
                            message=f"Erro inesperado ao testar fonte: {exc}",
                        )
                    wave_results[idx] = (cand, res)
                    completed += 1
                    if res.ok:
                        approved_count += 1
                    if progress_cb is not None:
                        progress_cb(completed, total, approved_count, cand, res)

                for pair in wave_results:
                    if pair is not None:
                        collected.append(pair)

        return collected

    def _validate_local_file(self, file_path: str) -> ValidationResult:
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return ValidationResult(
                ok=False,
                status=ValidationStatus.NOT_FOUND,
                message=f"Arquivo local nao encontrado: {path.name}",
            )
        try:
            text = decode_text_bytes(path.read_bytes())
        except OSError as exc:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message=f"Nao foi possivel ler o arquivo local: {exc}",
            )

        parsed = parse_m3u(text)
        if not parsed.items:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.INCOMPATIBLE,
                message="O arquivo local nao contem entradas de midia validas.",
                detected_format="M3U vazio/incompativel",
            )
        sample_texts = [f"{item.category} {item.title}" for item in parsed.items[:150]]
        return ValidationResult(
            ok=True,
            status=ValidationStatus.OK,
            message=f"Arquivo local valido com {len(parsed.items)} itens.",
            detected_format="Playlist M3U/M3U8 local",
            item_preview_count=len(parsed.items),
            is_brazilian=detect_brazilian_content(sample_texts),
        )

    @staticmethod
    def _pick_probe_stream_url(items: list) -> str | None:
        """Seleciona 1 URL HTTP/HTTPS de stream (preferindo canal ao vivo) para sonda anti-401."""
        fallback: str | None = None
        for item in items:
            raw_url = getattr(item, "stream_url", "") or ""
            clean = clean_http_url(raw_url)
            if not clean:
                continue
            if getattr(item, "media_type", None) == MediaType.LIVE:
                return clean
            if fallback is None:
                fallback = clean
        return fallback

    def _validate_m3u_url(
        self,
        source: SourceProfile,
        *,
        password: str | None = None,
        timeout_secs: float | None = None,
        probe_stream: bool = False,
    ) -> ValidationResult:
        target_url = build_authenticated_url(source.url_or_path, source.username, password)
        started = time.perf_counter()
        try:
            with self._build_client(
                timeout_secs=timeout_secs,
                verify=(not source.allow_insecure_tls),
            ) as client:
                # Se for link get.php com credenciais, consulta metadados de status/vagas via player_api.php quando disponivel
                api_meta = self._probe_optional_xtream_meta(client, source, password)
                if api_meta is not None and not api_meta.ok:
                    return api_meta

                with client.stream("GET", target_url) as resp:
                    latency = int((time.perf_counter() - started) * 1000)
                    err = self._check_http_status(resp.status_code, latency)
                    if err is not None:
                        return err

                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes(chunk_size=16384):
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= MAX_PREVIEW_BYTES:
                            break
                    sample = decode_text_bytes(b"".join(chunks))
                    content_type = resp.headers.get("content-type", "").lower()

                result = self._analyze_m3u_sample(sample, content_type, resp.status_code, latency)
                if not result.ok:
                    return result

                parsed_sample = parse_m3u(sample)
                sample_texts = [f"{it.category} {it.title}" for it in parsed_sample.items[:150]]
                if not sample_texts:
                    sample_texts = [sample[:4096]]
                result.is_brazilian = detect_brazilian_content(sample_texts)

                if probe_stream:
                    probe_url = self._pick_probe_stream_url(parsed_sample.items)
                    if probe_url:
                        stream_res = self.probe_stream_playback(
                            probe_url,
                            client=client,
                            timeout_secs=min(STREAM_PROBE_TIMEOUT_SECS, float(timeout_secs or STREAM_PROBE_TIMEOUT_SECS)),
                        )
                        if not stream_res.ok:
                            return stream_res
                        result.probed_stream_url = probe_url

                if api_meta is not None:
                    result.active_connections = api_meta.active_connections
                    result.max_connections = api_meta.max_connections
                    result.account_status = api_meta.account_status
                    result.expires_at = api_meta.expires_at
                    if api_meta.max_connections is not None and api_meta.active_connections is not None:
                        result.message = (
                            f"Ativa ({api_meta.active_connections}/{api_meta.max_connections} conexões, {latency} ms)."
                        )
                return result
        except httpx.TimeoutException:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.TIMEOUT,
                message="Tempo limite esgotado ao conectar na fonte.",
            )
        except httpx.ConnectError as exc:
            msg = str(exc)
            if "certificate" in msg.lower() or "ssl" in msg.lower():
                return ValidationResult(
                    ok=False,
                    status=ValidationStatus.TLS_ERROR,
                    message="Erro de certificado TLS/SSL ao conectar na fonte.",
                )
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message="Nao foi possivel alcancar o servidor. Verifique a URL e sua conexao.",
            )
        except httpx.HTTPError as exc:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message=f"Erro HTTP ao validar fonte: {exc}",
            )

    def _probe_optional_xtream_meta(
        self,
        client: httpx.Client,
        source: SourceProfile,
        password: str | None,
    ) -> ValidationResult | None:
        """Se a URL for um endpoint get.php com credenciais, verifica status e vagas via player_api.php."""
        parsed = urlparse(source.url_or_path)
        if "get.php" not in parsed.path.lower() or not source.username or not password:
            return None
        api_url = f"{parsed.scheme}://{parsed.netloc}/player_api.php"
        try:
            resp = client.get(api_url, params={"username": source.username, "password": password})
            if resp.status_code != 200:
                return None
            data = resp.json()
            if not isinstance(data, dict) or not isinstance(data.get("user_info"), dict):
                return None
            return self._evaluate_xtream_user_info(data["user_info"], resp.status_code, 0)
        except Exception:
            return None

    def _validate_xtream(
        self,
        source: SourceProfile,
        *,
        password: str | None = None,
        timeout_secs: float | None = None,
        probe_stream: bool = False,
    ) -> ValidationResult:
        base = source.url_or_path.rstrip("/")
        if base.lower().endswith("/player_api.php"):
            base_root = base[: -len("/player_api.php")]
            api_url = base
        else:
            base_root = base
            api_url = f"{base}/player_api.php"

        params: dict[str, str] = {}
        if source.username:
            params["username"] = source.username
        if password:
            params["password"] = password

        started = time.perf_counter()
        try:
            with self._build_client(
                timeout_secs=timeout_secs,
                verify=(not source.allow_insecure_tls),
            ) as client:
                resp = client.get(api_url, params=params)
                latency = int((time.perf_counter() - started) * 1000)
                err = self._check_http_status(resp.status_code, latency)
                if err is not None:
                    return err

                try:
                    data = resp.json()
                except ValueError:
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.INCOMPATIBLE,
                        message="O servidor respondeu, mas o formato nao e compativel com API JSON.",
                        http_status=resp.status_code,
                        latency_ms=latency,
                    )

                user_info = data.get("user_info") if isinstance(data, dict) else None
                if not isinstance(user_info, dict):
                    return ValidationResult(
                        ok=False,
                        status=ValidationStatus.INCOMPATIBLE,
                        message="Resposta JSON recebida sem estrutura de perfil esperada.",
                        http_status=resp.status_code,
                        latency_ms=latency,
                    )

                eval_res = self._evaluate_xtream_user_info(user_info, resp.status_code, latency)
                if not eval_res.ok:
                    return eval_res

                sample_texts: list[str] = []
                probe_url: str | None = None

                # 1. Verifica categorias ao vivo (leve) para contagem e deteccao BR
                try:
                    cat_resp = client.get(api_url, params={**params, "action": "get_live_categories"})
                    if cat_resp.status_code == 200:
                        cats = cat_resp.json()
                        if isinstance(cats, list):
                            eval_res.item_preview_count = len(cats)
                            for c in cats[:150]:
                                if isinstance(c, dict) and c.get("category_name"):
                                    sample_texts.append(str(c["category_name"]))
                except Exception:
                    pass

                # 2. Amostra curta de canais ao vivo (ate 64 KB) para extrair 1 URL de stream real e detectar BR
                if probe_stream or not sample_texts:
                    try:
                        with client.stream(
                            "GET",
                            api_url,
                            params={**params, "action": "get_live_streams"},
                        ) as live_resp:
                            if live_resp.status_code == 200:
                                raw_chunks: list[bytes] = []
                                read_total = 0
                                for chunk in live_resp.iter_bytes(chunk_size=16384):
                                    raw_chunks.append(chunk)
                                    read_total += len(chunk)
                                    if read_total >= XTREAM_SAMPLE_BYTES:
                                        break
                                live_sample = decode_text_bytes(b"".join(raw_chunks))
                                names = _XTREAM_NAME_RE.findall(live_sample)
                                if names:
                                    sample_texts.extend(names[:120])
                                id_match = _XTREAM_STREAM_ID_RE.search(live_sample)
                                if id_match and source.username and password:
                                    stream_id = id_match.group(1)
                                    probe_url = f"{base_root}/live/{source.username}/{password}/{stream_id}.ts"
                    except Exception:
                        pass

                # 3. Fallback leve via get.php (ate 64 KB) caso get_live_streams nao tenha retornado stream_id
                if probe_url is None and (probe_stream or not sample_texts):
                    try:
                        with client.stream(
                            "GET",
                            f"{base_root}/get.php",
                            params={**params, "type": "m3u_plus"},
                        ) as m3u_resp:
                            if m3u_resp.status_code >= 400 and eval_res.item_preview_count == 0:
                                return ValidationResult(
                                    ok=False,
                                    status=ValidationStatus.INCOMPATIBLE,
                                    message=f"Autenticacao ok, mas endpoint de lista falhou (HTTP {m3u_resp.status_code}).",
                                    http_status=m3u_resp.status_code,
                                    latency_ms=latency,
                                )
                            if m3u_resp.status_code == 200:
                                raw_chunks = []
                                read_total = 0
                                for chunk in m3u_resp.iter_bytes(chunk_size=16384):
                                    raw_chunks.append(chunk)
                                    read_total += len(chunk)
                                    if read_total >= XTREAM_SAMPLE_BYTES:
                                        break
                                m3u_sample = decode_text_bytes(b"".join(raw_chunks))
                                parsed_m3u = parse_m3u(m3u_sample)
                                for it in parsed_m3u.items[:120]:
                                    sample_texts.append(f"{it.category} {it.title}")
                                if probe_url is None:
                                    probe_url = self._pick_probe_stream_url(parsed_m3u.items)
                    except Exception:
                        pass

                eval_res.is_brazilian = detect_brazilian_content(sample_texts)

                if probe_stream and probe_url:
                    stream_res = self.probe_stream_playback(
                        probe_url,
                        client=client,
                        timeout_secs=min(STREAM_PROBE_TIMEOUT_SECS, float(timeout_secs or STREAM_PROBE_TIMEOUT_SECS)),
                    )
                    if not stream_res.ok:
                        return stream_res
                    eval_res.probed_stream_url = probe_url

                return eval_res
        except httpx.TimeoutException:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.TIMEOUT,
                message="Tempo limite esgotado ao validar a API da fonte.",
            )
        except httpx.HTTPError as exc:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message=f"Erro de conexao ao validar fonte: {exc}",
            )

    @staticmethod
    def _evaluate_xtream_user_info(
        user_info: dict,
        http_status: int,
        latency: int,
    ) -> ValidationResult:
        auth_flag = user_info.get("auth")
        if str(auth_flag) != "1" and auth_flag is not True:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.AUTH_FAILED,
                message="Autenticacao recusada pela fonte. Verifique suas credenciais autorizadas.",
                http_status=http_status,
                latency_ms=latency,
            )

        status_str = str(user_info.get("status", "")).strip()
        if status_str.lower() != "active":
            shown_status = status_str or "Desconhecido"
            return ValidationResult(
                ok=False,
                status=ValidationStatus.AUTH_FAILED,
                message=f"Conta nao esta ativa na fonte (status: {shown_status}).",
                http_status=http_status,
                latency_ms=latency,
                account_status=shown_status,
            )

        active_cons = _safe_int(user_info.get("active_cons"))
        max_cons = _safe_int(user_info.get("max_connections"))
        expires_at = _format_exp_date(user_info.get("exp_date"))
        if max_cons is not None and max_cons > 0 and active_cons is not None and active_cons >= max_cons:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.RATE_LIMITED,
                message=f"Sem vagas disponíveis na fonte ({active_cons}/{max_cons} conexões ativas).",
                http_status=http_status,
                latency_ms=latency,
                active_connections=active_cons,
                max_connections=max_cons,
                account_status=status_str,
                expires_at=expires_at,
            )

        slots_info = ""
        if max_cons is not None and max_cons > 0 and active_cons is not None:
            slots_info = f", {active_cons}/{max_cons} conexões"

        return ValidationResult(
            ok=True,
            status=ValidationStatus.OK,
            message=f"Fonte API ativa (status: {status_str}{slots_info}, {latency} ms).",
            http_status=http_status,
            latency_ms=latency,
            detected_format="API Xtream compatível",
            active_connections=active_cons,
            max_connections=max_cons,
            account_status=status_str,
            expires_at=expires_at,
        )

    def _validate_direct_stream(
        self,
        source: SourceProfile,
        *,
        password: str | None = None,
        timeout_secs: float | None = None,
    ) -> ValidationResult:
        target_url = build_authenticated_url(source.url_or_path, source.username, password)
        started = time.perf_counter()
        try:
            with self._build_client(
                timeout_secs=timeout_secs,
                verify=(not source.allow_insecure_tls),
            ) as client:
                with client.stream("GET", target_url) as resp:
                    latency = int((time.perf_counter() - started) * 1000)
                    err = self._check_http_status(resp.status_code, latency)
                    if err is not None:
                        return err
                    ctype = resp.headers.get("content-type", "").lower()
                    if "text/html" in ctype:
                        return ValidationResult(
                            ok=False,
                            status=ValidationStatus.INCOMPATIBLE,
                            message="A URL retornou uma pagina HTML em vez de um fluxo multimidia.",
                            http_status=resp.status_code,
                            latency_ms=latency,
                        )
                    return ValidationResult(
                        ok=True,
                        status=ValidationStatus.OK,
                        message=f"Fluxo acessivel ({ctype or 'midia'}, {latency} ms).",
                        http_status=resp.status_code,
                        latency_ms=latency,
                        detected_format="Fluxo direto / HLS",
                        item_preview_count=1,
                    )
        except httpx.TimeoutException:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.TIMEOUT,
                message="Tempo limite esgotado ao conectar no fluxo.",
            )
        except httpx.HTTPError as exc:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.UNREACHABLE,
                message=f"Erro de conexao ao validar fluxo: {exc}",
            )

    @staticmethod
    def _check_http_status(status_code: int, latency_ms: int) -> ValidationResult | None:
        if 200 <= status_code < 300:
            return None
        if status_code in {401, 403}:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.AUTH_FAILED,
                message=f"Acesso nao autorizado (HTTP {status_code}). Verifique suas credenciais.",
                http_status=status_code,
                latency_ms=latency_ms,
            )
        if status_code == 404:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.NOT_FOUND,
                message="Recurso nao encontrado na URL informada (HTTP 404).",
                http_status=status_code,
                latency_ms=latency_ms,
            )
        if status_code == 429:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.RATE_LIMITED,
                message="Servidor limitou requisicoes temporariamente (HTTP 429).",
                http_status=status_code,
                latency_ms=latency_ms,
            )
        return ValidationResult(
            ok=False,
            status=ValidationStatus.UNREACHABLE,
            message=f"Servidor retornou erro HTTP {status_code}.",
            http_status=status_code,
            latency_ms=latency_ms,
        )

    @staticmethod
    def _analyze_m3u_sample(
        sample: str,
        content_type: str,
        http_status: int,
        latency_ms: int,
    ) -> ValidationResult:
        stripped = sample.lstrip()
        lowered = stripped[:512].lower()
        if "<html" in lowered or "<!doctype html" in lowered:
            return ValidationResult(
                ok=False,
                status=ValidationStatus.INCOMPATIBLE,
                message="O servidor retornou uma pagina HTML em vez de uma lista M3U/M3U8.",
                http_status=http_status,
                latency_ms=latency_ms,
            )

        if "#EXTM3U" in stripped[:200] or "#EXTINF:" in stripped:
            parsed = parse_m3u(sample)
            is_hls = "#EXT-X-STREAM-INF" in stripped or "#EXT-X-TARGETDURATION" in stripped
            fmt = "Manifesto HLS (M3U8)" if is_hls else "Playlist M3U/M3U8"
            return ValidationResult(
                ok=True,
                status=ValidationStatus.OK,
                message=f"Fonte acessivel ({fmt}, {latency_ms} ms).",
                http_status=http_status,
                latency_ms=latency_ms,
                detected_format=fmt,
                item_preview_count=max(1, len(parsed.items)) if is_hls else len(parsed.items),
            )

        parsed = parse_m3u(sample)
        if parsed.items:
            return ValidationResult(
                ok=True,
                status=ValidationStatus.OK,
                message=f"Lista acessivel ({len(parsed.items)}+ fluxos na amostra, {latency_ms} ms).",
                http_status=http_status,
                latency_ms=latency_ms,
                detected_format="Lista de URLs",
                item_preview_count=len(parsed.items),
            )

        return ValidationResult(
            ok=False,
            status=ValidationStatus.INCOMPATIBLE,
            message=f"Resposta incompativel com lista M3U/M3U8 (content-type: {content_type or 'desconhecido'}).",
            http_status=http_status,
            latency_ms=latency_ms,
        )


def _safe_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except (ValueError, TypeError):
        return None


def _format_exp_date(raw_exp: object) -> str | None:
    if raw_exp is None:
        return None
    text = str(raw_exp).strip()
    if not text or text.lower() in {"null", "none", "0", "unlimited"}:
        return "Ilimitada"
    if text.isdigit():
        try:
            dt = datetime.fromtimestamp(int(text), tz=timezone.utc)
            return dt.strftime("%d/%m/%Y")
        except (ValueError, OSError, OverflowError):
            return None
    return text[:16]
