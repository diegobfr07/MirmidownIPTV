"""Armazenamento seguro de credenciais via Windows Credential Manager (keyring) e resolucao de URLs."""

from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

if TYPE_CHECKING:
    from app.models.entities import MediaItem, SourceProfile

logger = logging.getLogger("mirmidown.credentials")

KEYRING_SERVICE_NAME = "MirmidownIPTV"
LEGACY_KEYRING_SERVICE_NAMES: tuple[str, ...] = ("MirmidonwIPTV", "LuminaPlay.Sources")
_HTTP_URL_EXTRACT_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)


def clean_http_url(raw: str | None) -> str | None:
    """Extrai e higieniza uma URL HTTP/HTTPS removendo emojis, simbolos e lixo antes do protocolo."""
    if not raw:
        return None
    match = _HTTP_URL_EXTRACT_RE.search(str(raw))
    if not match:
        return None
    candidate = match.group(0).strip().rstrip(".,;)]}'\"`>")
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def format_clean_server_url(url_or_path: str) -> str:
    """Retorna apenas esquema + host + porta (ex: http://bmcmedia.live:80), sem credenciais ou query."""
    cleaned = clean_http_url(url_or_path)
    if not cleaned:
        return url_or_path.strip()
    parsed = urlparse(cleaned)
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None:
        return f"{parsed.scheme.lower()}://{host}:{parsed.port}"
    return f"{parsed.scheme.lower()}://{host}"


def build_friendly_source_name(
    url_or_path: str,
    username: str | None = None,
    *,
    fallback: str = "Fonte IPTV",
) -> str:
    """Gera nome curto e legivel no formato 'dominio · usuario' sem expor URL bruta ou senha."""
    cleaned = clean_http_url(url_or_path)
    host = ""
    if cleaned:
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
    if not host:
        host = fallback

    clean_user = (username or "").strip()
    if clean_user:
        return f"{host} · {clean_user}"
    return host


def get_technical_profile_label(url_or_path: str, username: str | None = None) -> str:
    """Retorna a identificacao tecnica padronizada da fonte (host · usuario)."""
    return build_friendly_source_name(url_or_path, username)


def get_custom_source_nickname(
    name: str | None,
    url_or_path: str,
    username: str | None = None,
) -> str | None:
    """Retorna o apelido personalizado da fonte quando distinto da identificacao tecnica."""
    clean = (name or "").strip()
    if not clean:
        return None
    low = clean.lower()
    if any(tok in low for tok in ("http://", "https://", "password=", "get.php")):
        return None
    technical = get_technical_profile_label(url_or_path, username)
    # Normaliza separadores ponto medio / bullet para comparacao
    norm_clean = clean.replace("•", "·").strip().lower()
    norm_tech = technical.replace("•", "·").strip().lower()
    if norm_clean == norm_tech:
        return None
    return clean


def get_preferred_source_label(
    name: str | None,
    url_or_path: str,
    username: str | None = None,
) -> str:
    """Prioriza o apelido personalizado; se nao houver, retorna a identificacao tecnica (host · usuario)."""
    custom = get_custom_source_nickname(name, url_or_path, username)
    if custom:
        return custom
    return get_technical_profile_label(url_or_path, username)


class CredentialStoreError(RuntimeError):
    """Erro ao acessar o cofre de credenciais."""


class CredentialStore(ABC):
    """Interface de cofre de credenciais."""

    @abstractmethod
    def set_secret(self, ref: str, secret: str) -> None:
        """Armazena um segredo associado a referencia informada."""

    @abstractmethod
    def get_secret(self, ref: str) -> str | None:
        """Recupera um segredo previamente armazenado."""

    @abstractmethod
    def delete_secret(self, ref: str) -> None:
        """Remove o segredo associado a referencia, se existir."""


class WindowsCredentialStore(CredentialStore):
    """Armazena segredos no Windows Credential Manager usando keyring."""

    def __init__(
        self,
        service_name: str = KEYRING_SERVICE_NAME,
        legacy_service_names: tuple[str, ...] | None = None,
    ) -> None:
        self._service_name = service_name
        if legacy_service_names is not None:
            self._legacy_service_names = legacy_service_names
        elif service_name == KEYRING_SERVICE_NAME:
            self._legacy_service_names = LEGACY_KEYRING_SERVICE_NAMES
        else:
            self._legacy_service_names = ()

    def set_secret(self, ref: str, secret: str) -> None:
        if not ref:
            raise ValueError("Referencia de credencial vazia.")
        try:
            import keyring

            keyring.set_password(self._service_name, ref, secret)
        except Exception as exc:
            logger.error("Falha ao salvar credencial no Windows Credential Manager: %s", exc)
            raise CredentialStoreError(
                "Não foi possível salvar a credencial no gerenciador seguro do Windows."
            ) from exc

    def get_secret(self, ref: str) -> str | None:
        if not ref:
            return None
        try:
            import keyring

            secret = keyring.get_password(self._service_name, ref)
            if secret is None and self._legacy_service_names:
                # Migracao transparente de credenciais salvas sob servicos legados
                for legacy_service in self._legacy_service_names:
                    legacy = keyring.get_password(legacy_service, ref)
                    if legacy is not None:
                        try:
                            keyring.set_password(self._service_name, ref, legacy)
                        except Exception:
                            pass
                        return legacy
            return secret
        except Exception as exc:
            logger.error("Falha ao ler credencial no Windows Credential Manager: %s", exc)
            return None

    def migrate_legacy_credentials(self, refs: Iterable[str]) -> int:
        """Migra proativamente credenciais legadas (MirmidonwIPTV / LuminaPlay.Sources -> MirmidownIPTV)."""
        if not self._legacy_service_names:
            return 0
        migrated = 0
        try:
            import keyring
        except Exception as exc:
            logger.warning("Keyring indisponivel para migracao de credenciais: %s", exc)
            return 0

        for ref in refs:
            if not ref:
                continue
            try:
                if keyring.get_password(self._service_name, ref) is not None:
                    continue
                for legacy_service in self._legacy_service_names:
                    legacy = keyring.get_password(legacy_service, ref)
                    if legacy is not None:
                        keyring.set_password(self._service_name, ref, legacy)
                        migrated += 1
                        break
            except Exception as exc:
                logger.warning("Aviso ao migrar credencial %s: %s", ref, exc)
        return migrated

    def delete_secret(self, ref: str) -> None:
        if not ref:
            return
        try:
            import keyring
            from keyring.errors import PasswordDeleteError

            try:
                keyring.delete_password(self._service_name, ref)
            except PasswordDeleteError:
                pass
            for legacy_service in self._legacy_service_names:
                try:
                    keyring.delete_password(legacy_service, ref)
                except PasswordDeleteError:
                    pass
        except Exception as exc:
            logger.warning("Falha ao remover credencial %s: %s", ref, exc)


class MemoryCredentialStore(CredentialStore):
    """Implementacao em memoria para testes automatizados isolados."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    def set_secret(self, ref: str, secret: str) -> None:
        if not ref:
            raise ValueError("Referencia de credencial vazia.")
        self._secrets[ref] = secret

    def get_secret(self, ref: str) -> str | None:
        return self._secrets.get(ref)

    def delete_secret(self, ref: str) -> None:
        self._secrets.pop(ref, None)


def extract_credentials_from_url(url: str) -> tuple[str, str | None, str | None]:
    """Higieniza a URL e separa usuario/senha para evitar gravar senhas no banco SQLite.

    Retorna (url_sanitizada, username, password).
    Remove emojis/simbolos antes do protocolo e suporta user:pass@host e query username/password.
    """
    cleaned = clean_http_url(url)
    if not cleaned:
        return url.strip(), None, None

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        return cleaned, None, None

    username: str | None = parsed.username
    password: str | None = parsed.password

    netloc = parsed.netloc
    if parsed.username is not None or parsed.password is not None:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    cleaned_pairs: list[tuple[str, str]] = []
    for key, value in query_pairs:
        low = key.lower()
        if low in {"password", "pass", "pwd"}:
            if not password and value:
                password = value
            continue
        if low in {"username", "user"}:
            if not username and value:
                username = value
            cleaned_pairs.append((key, value))
            continue
        cleaned_pairs.append((key, value))

    sanitized = urlunparse(
        (
            parsed.scheme,
            netloc,
            parsed.path,
            parsed.params,
            urlencode(cleaned_pairs),
            parsed.fragment,
        )
    )
    return sanitized, username, password


def build_authenticated_url(url: str, username: str | None, password: str | None) -> str:
    """Recompoe URL autenticada apenas em memoria no momento de uma requisicao autorizada."""
    if not password:
        return url
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        return url

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    has_user_param = any(k.lower() in {"username", "user"} for k, _ in query_pairs)
    has_pass_param = any(k.lower() in {"password", "pass", "pwd"} for k, _ in query_pairs)

    if has_user_param or parsed.path.lower().endswith(("get.php", "player_api.php")):
        if username and not has_user_param:
            query_pairs.append(("username", username))
        if not has_pass_param:
            query_pairs.append(("password", password))
        return urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.params,
                urlencode(query_pairs),
                parsed.fragment,
            )
        )

    if username and not parsed.username:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        host_port = f"{host}:{parsed.port}" if parsed.port else host
        netloc = f"{username}:{password}@{host_port}"
        return urlunparse(
            (
                parsed.scheme,
                netloc,
                parsed.path,
                parsed.params,
                parsed.query,
                parsed.fragment,
            )
        )

    return url


def mask_password_in_stream_url(url: str, username: str | None, password: str | None) -> str:
    """Substitui a senha real por placeholder '{password}' antes de gravar stream_url no SQLite."""
    if not password or not url:
        return url
    cleaned = clean_http_url(url)
    if not cleaned:
        return url

    parsed = urlparse(cleaned)
    path = parsed.path
    segments = path.split("/")
    if len(segments) >= 5 and segments[1].lower() in {"live", "movie", "series"}:
        if segments[3] == password:
            segments[3] = "{password}"
            if username and segments[2] == username:
                segments[2] = "{username}"
            path = "/".join(segments)
    elif len(segments) >= 4 and username and segments[1] == username and segments[2] == password:
        segments[1] = "{username}"
        segments[2] = "{password}"
        path = "/".join(segments)

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    new_query_pairs: list[tuple[str, str]] = []
    query_changed = False
    for k, v in query_pairs:
        if k.lower() in {"password", "pass", "pwd"} and v == password:
            new_query_pairs.append((k, "{password}"))
            query_changed = True
        else:
            new_query_pairs.append((k, v))

    netloc = parsed.netloc
    if parsed.password is not None and unquote(parsed.password) == password:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        host_port = f"{host}:{parsed.port}" if parsed.port else host
        if parsed.username is not None:
            if username and unquote(parsed.username) == username:
                masked_u = "{username}"
            else:
                masked_u = parsed.username
            netloc = f"{masked_u}:{{password}}@{host_port}"
        else:
            netloc = f":{{password}}@{host_port}"

    new_query = urlencode(new_query_pairs, safe="{}") if query_changed else parsed.query
    return urlunparse((parsed.scheme, netloc, path, parsed.params, new_query, parsed.fragment))


def resolve_playable_url(
    media_item: MediaItem,
    source_profile: SourceProfile | None,
    password: str | None = None,
) -> str:
    """Resolvedor central de URL reproduzivel/baixavel em memoria (nunca persiste senha no SQLite).

    Restaura placeholders ({username}/{password}), mascaras '***' e credenciais ausentes
    em rotas Xtream (/live/, /movie/, /series/), rotas curtas, parametros de query e userinfo HTTP,
    independentemente de o dominio da midia ser um CDN diferente do host principal da fonte.
    """
    raw = (media_item.stream_url or "").strip()
    if not raw:
        return ""

    # Caminhos locais (arquivos offline) permanecem inalterados
    if not raw.lower().startswith(("http://", "https://")) and "://" not in raw:
        return raw

    cleaned = clean_http_url(raw) or raw
    username = (source_profile.username if source_profile else None) or ""
    pwd = password or ""

    def _matches_user(token: str) -> bool:
        return bool(username) and unquote(token).strip().lower() == username.strip().lower()

    def _is_user_mask(token: str) -> bool:
        return unquote(token) in {"***", "{username}"}

    def _is_pass_mask(token: str) -> bool:
        return unquote(token) in {"***", "{password}", ""}

    # 1. Restaura placeholders explicitos {username} / {password} (crus ou percent-encoded)
    url = cleaned
    enc_user = quote(username, safe="")
    enc_pwd = quote(pwd, safe="")
    for placeholder, replacement in (
        ("{username}", enc_user),
        ("%7Busername%7D", enc_user),
        ("%7busername%7d", enc_user),
        ("{password}", enc_pwd),
        ("%7Bpassword%7D", enc_pwd),
        ("%7bpassword%7d", enc_pwd),
    ):
        if placeholder in url:
            url = url.replace(placeholder, replacement)

    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return url

    # 2. Restaura credenciais mascaradas ('***') ou ausentes em rotas Xtream / CDNs externos
    path_segments = parsed.path.split("/")
    if pwd and len(path_segments) >= 2:
        route_idx: int | None = None
        for idx in range(1, len(path_segments)):
            if path_segments[idx].lower() in {"live", "movie", "series"}:
                route_idx = idx
                break

        if route_idx is not None:
            tail_len = len(path_segments) - route_idx
            # Caso A: .../<type>/<user>/<pass_or_mask>/<stream_id>...
            if tail_len >= 4:
                if _is_user_mask(path_segments[route_idx + 1]) and username:
                    path_segments[route_idx + 1] = enc_user
                if _is_pass_mask(path_segments[route_idx + 2]):
                    path_segments[route_idx + 2] = enc_pwd
            # Caso B: .../<type>/<user>/<stream_id> (faltando senha, inclusive em CDNs diferentes)
            elif tail_len == 3:
                if _is_user_mask(path_segments[route_idx + 1]) and username:
                    path_segments[route_idx + 1] = enc_user
                    path_segments.insert(route_idx + 2, enc_pwd)
                elif _matches_user(path_segments[route_idx + 1]):
                    path_segments.insert(route_idx + 2, enc_pwd)
            # Caso C: .../<type>/<stream_id> (faltando usuario e senha, desde que nao estejam no userinfo)
            elif tail_len == 2 and username and not parsed.password:
                path_segments.insert(route_idx + 1, enc_user)
                path_segments.insert(route_idx + 2, enc_pwd)
        else:
            # Rota curta Xtream ou CDN: /<user>/***/<stream_id> ou /<user>/<stream_id>
            if len(path_segments) >= 4 and _is_pass_mask(path_segments[2]):
                if _is_user_mask(path_segments[1]) and username:
                    path_segments[1] = enc_user
                path_segments[2] = enc_pwd
            elif len(path_segments) == 3 and _matches_user(path_segments[1]):
                path_segments.insert(2, enc_pwd)

        # Varredura de seguranca: restaura qualquer mascara '***' remanescente no caminho (ex.: CDNs com prefixo)
        masked_indices = [i for i, seg in enumerate(path_segments) if unquote(seg) == "***"]
        if len(masked_indices) >= 2 and masked_indices[1] == masked_indices[0] + 1 and username:
            path_segments[masked_indices[0]] = enc_user
            path_segments[masked_indices[1]] = enc_pwd
            masked_indices = masked_indices[2:]
        for idx in masked_indices:
            path_segments[idx] = enc_pwd

    rebuilt_path = "/".join(path_segments)

    # 3. Restaura userinfo mascarado (user:***@host) ou com senha ausente quando usuario coincide com o perfil
    netloc = parsed.netloc
    if pwd and (
        (parsed.password is not None and unquote(parsed.password) in {"***", "{password}"})
        or (parsed.username is not None and not parsed.password and _matches_user(parsed.username))
    ):
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        host_port = f"{host}:{parsed.port}" if parsed.port else host
        effective_user = username if (parsed.username is None or _is_user_mask(parsed.username)) else unquote(parsed.username)
        if effective_user:
            netloc = f"{quote(effective_user, safe='')}:{enc_pwd}@{host_port}"

    # 4. Restaura query params mascarados (password=***) ou ausentes quando username coincide ou ha parametro user
    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    rebuilt_query_pairs: list[tuple[str, str]] = []
    has_user_q = False
    has_pass_q = False
    for k, v in query_pairs:
        low = k.lower()
        if low in {"username", "user"}:
            has_user_q = True
            if unquote(v) in {"***", "{username}", ""} and username:
                rebuilt_query_pairs.append((k, username))
            else:
                rebuilt_query_pairs.append((k, v))
        elif low in {"password", "pass", "pwd"}:
            has_pass_q = True
            if unquote(v) in {"***", "{password}", ""} and pwd:
                rebuilt_query_pairs.append((k, pwd))
            else:
                rebuilt_query_pairs.append((k, v))
        else:
            rebuilt_query_pairs.append((k, v))

    if pwd and not has_pass_q and (has_user_q or rebuilt_path.lower().endswith(("get.php", "player_api.php"))):
        if username and not has_user_q:
            rebuilt_query_pairs.append(("username", username))
        rebuilt_query_pairs.append(("password", pwd))

    rebuilt_query = urlencode(rebuilt_query_pairs) if rebuilt_query_pairs else parsed.query
    return urlunparse((parsed.scheme, netloc, rebuilt_path, parsed.params, rebuilt_query, parsed.fragment))


def build_export_m3u_url(source_profile: SourceProfile, password: str | None = None) -> str | None:
    """Reconstroi URL M3U completa (http://host:porta/get.php?username=...&password=...&type=m3u_plus) para exportacao TXT."""
    from app.models.entities import SourceType

    if source_profile.source_type == SourceType.M3U_FILE:
        return None

    cleaned = clean_http_url(source_profile.url_or_path)
    if not cleaned:
        return None

    parsed = urlparse(cleaned)
    username = (source_profile.username or "").strip()
    pwd = (password or "").strip()

    if source_profile.source_type == SourceType.XTREAM:
        base = format_clean_server_url(cleaned)
        params: list[tuple[str, str]] = []
        if username:
            params.append(("username", username))
        if pwd:
            params.append(("password", pwd))
        params.append(("type", "m3u_plus"))
        return f"{base}/get.php?{urlencode(params)}"

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    is_get_php = "get.php" in parsed.path.lower()
    if is_get_php or any(k.lower() in {"username", "user"} for k, _ in query_pairs):
        u_val = username
        p_val = pwd
        t_val = ""
        extras: list[tuple[str, str]] = []
        for k, v in query_pairs:
            low = k.lower()
            if low in {"username", "user"}:
                u_val = u_val or v
            elif low in {"password", "pass", "pwd"}:
                p_val = p_val or v
            elif low == "type":
                t_val = v or "m3u_plus"
            else:
                extras.append((k, v))

        out_pairs: list[tuple[str, str]] = []
        if u_val:
            out_pairs.append(("username", u_val))
        if p_val:
            out_pairs.append(("password", p_val))
        if is_get_php or t_val:
            out_pairs.append(("type", t_val or "m3u_plus"))
        out_pairs.extend(extras)
        return urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(out_pairs), parsed.fragment)
        )

    return build_authenticated_url(cleaned, username or None, pwd or None)
