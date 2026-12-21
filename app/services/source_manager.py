"""Gerenciamento completo de fontes: importacao, credenciais seguras, validacao e sincronizacao."""

from __future__ import annotations

import contextlib
import logging
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import httpx

from app.core.config import USER_AGENT
from app.core.security import is_safe_http_url, sanitize_safe_filename, validate_http_url
from app.core.credentials import (
    CredentialStore,
    build_authenticated_url,
    build_export_m3u_url,
    build_friendly_source_name,
    clean_http_url,
    extract_credentials_from_url,
    mask_password_in_stream_url,
    resolve_playable_url as _resolve_playable_url_with_secret,
)
from app.models.entities import (
    ImportPreviewResult,
    MediaItem,
    MediaType,
    ParsedSourceCandidate,
    SourceProfile,
    SourceType,
    ValidationResult,
)
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.playlist_parser import decode_text_bytes, parse_m3u
from app.services.source_validator import (
    BATCH_MAX_CONCURRENCY,
    BATCH_TIMEOUT_SECS,
    DEFAULT_MAX_APPROVED,
    SourceValidator,
)
from app.services.txt_importer import (
    apply_manual_mapping,
    deduplicate_candidates,
    inspect_import_file,
    inspect_pasted_text,
)

logger = logging.getLogger("mirmidown.sources")

SYNC_CONNECT_TIMEOUT = 10.0
SYNC_READ_TIMEOUT = 45.0


@dataclass
class SyncResult:
    ok: bool
    message: str
    item_count: int = 0
    epg_url: str | None = None


@dataclass
class BatchAutoImportResult:
    total_tested: int = 0
    saved_sources: list[SourceProfile] = field(default_factory=list)
    activated_source: SourceProfile | None = None
    results: list[tuple[ParsedSourceCandidate, ValidationResult]] = field(default_factory=list)


@dataclass
class ActivateSyncResult:
    ok: bool
    message: str
    source: SourceProfile | None = None
    validation: ValidationResult | None = None
    sync: SyncResult | None = None
    item_count: int = 0


class SourceManager:
    def __init__(
        self,
        source_repo: SourceRepository,
        media_repo: MediaRepository,
        credential_store: CredentialStore,
        validator: SourceValidator | None = None,
        http_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._source_repo = source_repo
        self._media_repo = media_repo
        self._credentials = credential_store
        self._validator = validator or SourceValidator(transport=http_transport)
        self._http_transport = http_transport

    # --- Listagem e CRUD ---

    def list_sources(self) -> list[SourceProfile]:
        return self._source_repo.list_all()

    def get_source(self, source_id: int) -> SourceProfile | None:
        return self._source_repo.get_by_id(source_id)

    def get_active_source(self) -> SourceProfile | None:
        return self._source_repo.get_active()

    def set_active_source(self, source_id: int) -> SourceProfile | None:
        return self._source_repo.set_active(source_id)

    def create_source(
        self,
        *,
        name: str,
        source_type: SourceType,
        url_or_path: str,
        username: str | None = None,
        password: str | None = None,
        epg_url: str | None = None,
        activate: bool = False,
        initial_status: str | None = None,
        initial_status_message: str | None = None,
        allow_insecure_tls: bool = True,
    ) -> SourceProfile:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Informe um nome para a fonte.")
        raw_target = url_or_path.strip()
        if not raw_target:
            raise ValueError("Informe a URL ou caminho do arquivo da fonte.")

        if source_type != SourceType.M3U_FILE:
            cleaned_target = clean_http_url(raw_target)
            if not cleaned_target or not is_safe_http_url(cleaned_target):
                raise ValueError("URL inválida. Informe um endereço iniciado por http:// ou https://.")
            cleaned_target = validate_http_url(cleaned_target, context="URL da fonte")
            sanitized_url, url_user, url_pass = extract_credentials_from_url(cleaned_target)
            final_target = sanitized_url
            final_user = (username or "").strip() or url_user
            final_pass = password if password is not None and password != "" else url_pass
            if "http://" in clean_name.lower() or "https://" in clean_name.lower() or "password=" in clean_name.lower():
                clean_name = build_friendly_source_name(final_target, final_user)
        else:
            final_target = raw_target
            final_user = (username or "").strip() or None
            final_pass = password or None

        existing = self._source_repo.list_all()
        should_activate = activate or len(existing) == 0

        created = self._source_repo.create(
            SourceProfile(
                id=None,
                name=clean_name,
                source_type=source_type,
                url_or_path=final_target,
                username=final_user,
                credential_ref=None,
                epg_url=(epg_url or "").strip() or None,
                is_active=should_activate,
                last_status=initial_status or "pending",
                last_status_message=initial_status_message,
                allow_insecure_tls=bool(allow_insecure_tls),
            )
        )

        if final_pass and created.id is not None:
            cred_ref = f"source:{created.id}:password"
            self._credentials.set_secret(cred_ref, final_pass)
            created.credential_ref = cred_ref
            created = self._source_repo.update(created)

        return created

    def update_source(
        self,
        source_id: int,
        *,
        name: str,
        source_type: SourceType,
        url_or_path: str,
        username: str | None = None,
        password: str | None = None,
        clear_password: bool = False,
        epg_url: str | None = None,
        allow_insecure_tls: bool | None = None,
    ) -> SourceProfile:
        existing = self._source_repo.get_by_id(source_id)
        if existing is None:
            raise ValueError(f"Fonte {source_id} nao encontrada.")

        if source_type != SourceType.M3U_FILE:
            cleaned_target = clean_http_url(url_or_path)
            if not cleaned_target or not is_safe_http_url(cleaned_target):
                raise ValueError("URL inválida. Informe um endereço iniciado por http:// ou https://.")
            cleaned_target = validate_http_url(cleaned_target, context="URL da fonte")
            sanitized_url, url_user, url_pass = extract_credentials_from_url(cleaned_target)
            final_target = sanitized_url
            final_user = (username or "").strip() or url_user
            new_pass = password if password else url_pass
        else:
            final_target = url_or_path.strip()
            final_user = (username or "").strip() or None
            new_pass = password or None

        cred_ref = existing.credential_ref
        if clear_password and cred_ref:
            self._credentials.delete_secret(cred_ref)
            cred_ref = None
        elif new_pass:
            cred_ref = cred_ref or f"source:{source_id}:password"
            self._credentials.set_secret(cred_ref, new_pass)

        existing.name = name.strip() or existing.name
        existing.source_type = source_type
        existing.url_or_path = final_target
        existing.username = final_user
        existing.credential_ref = cred_ref
        existing.epg_url = (epg_url or "").strip() or None
        if allow_insecure_tls is not None:
            existing.allow_insecure_tls = bool(allow_insecure_tls)
        return self._source_repo.update(existing)

    def rename_source(self, source_id: int, new_name: str) -> SourceProfile:
        existing = self._source_repo.get_by_id(source_id)
        if existing is None:
            raise ValueError(f"Fonte {source_id} nao encontrada.")
        clean = new_name.strip()
        if not clean:
            raise ValueError("O nome da fonte nao pode ficar vazio.")
        existing.name = clean
        return self._source_repo.update(existing)

    def delete_source(self, source_id: int) -> None:
        existing = self._source_repo.get_by_id(source_id)
        if existing is None:
            return
        if existing.credential_ref:
            self._credentials.delete_secret(existing.credential_ref)
        was_active = existing.is_active
        self._source_repo.delete(source_id)
        if was_active:
            remaining = self._source_repo.list_all()
            if remaining and remaining[0].id is not None:
                self._source_repo.set_active(remaining[0].id)

    def delete_sources(self, source_ids: list[int]) -> int:
        removed = 0
        for sid in source_ids:
            if self._source_repo.get_by_id(sid) is not None:
                self.delete_source(sid)
                removed += 1
        return removed

    def delete_error_or_inactive_sources(self) -> int:
        """Remove todas as fontes com erro ou inativas (nao aprovadas como 'ok')."""
        sources = self._source_repo.list_all()
        to_remove = [
            s.id
            for s in sources
            if s.id is not None and not s.is_active and (s.last_status or "").lower() != "ok"
        ]
        return self.delete_sources(to_remove)

    def get_source_password(self, source: SourceProfile) -> str | None:
        if not source.credential_ref:
            return None
        return self._credentials.get_secret(source.credential_ref)

    # --- Importacao de arquivos TXT / M3U / M3U8 e Texto Colado ---

    def preview_file(self, file_path: str | Path) -> ImportPreviewResult:
        return inspect_import_file(file_path)

    def preview_pasted_text(self, text: str) -> ImportPreviewResult:
        return inspect_pasted_text(text)

    def test_and_activate_first_working(
        self,
        candidates: list[ParsedSourceCandidate],
        *,
        max_workers: int = BATCH_MAX_CONCURRENCY,
        timeout_secs: float = BATCH_TIMEOUT_SECS,
        max_approved: int | None = DEFAULT_MAX_APPROVED,
        progress_cb: Callable[[int, int, int, ParsedSourceCandidate, ValidationResult], None] | None = None,
    ) -> BatchAutoImportResult:
        """Testa fontes em lote controlado, salva apenas aprovadas (ate max_approved) e ativa a melhor."""
        selected = deduplicate_candidates([c for c in candidates if c.selected])
        if not selected:
            return BatchAutoImportResult()

        tested = self._validator.validate_candidates_batch(
            selected,
            max_workers=max_workers,
            timeout_secs=timeout_secs,
            max_approved=max_approved,
            progress_cb=progress_cb,
        )

        approved_pairs = [(cand, res) for cand, res in tested if res.ok]
        if max_approved is not None and max_approved > 0:
            approved_pairs = approved_pairs[:max_approved]

        # Ordena para ativar a melhor conta (prioridade Brasil + mais vagas livres + menor latencia)
        def _rank(pair: tuple[ParsedSourceCandidate, ValidationResult]) -> tuple[int, int, int]:
            _cand, vres = pair
            br_rank = 0 if getattr(vres, "is_brazilian", False) else 1
            free_slots = 0
            if vres.max_connections is not None and vres.active_connections is not None:
                free_slots = max(0, vres.max_connections - vres.active_connections)
            latency = vres.latency_ms if vres.latency_ms is not None else 9999
            return (br_rank, -free_slots, latency)

        best_pair = min(approved_pairs, key=_rank) if approved_pairs else None

        saved: list[SourceProfile] = []
        activated: SourceProfile | None = None

        for cand, val_res in approved_pairs:
            should_activate = best_pair is not None and cand is best_pair[0]
            profile = self.create_source(
                name=cand.name,
                source_type=cand.source_type,
                url_or_path=cand.url_or_path,
                username=cand.username,
                password=cand.password,
                epg_url=cand.epg_url,
                activate=should_activate,
            )
            if profile.id is not None:
                self._source_repo.update_status(
                    profile.id,
                    status=val_res.status.value,
                    message=val_res.message,
                    active_connections=val_res.active_connections,
                    max_connections=val_res.max_connections,
                    expires_at=val_res.expires_at,
                    country_code="BR" if getattr(val_res, "is_brazilian", False) else None,
                    is_brazilian=True if getattr(val_res, "is_brazilian", False) else None,
                )
                refreshed = self._source_repo.get_by_id(profile.id) or profile
                saved.append(refreshed)
                if should_activate:
                    activated = refreshed

        if activated is None and saved and saved[0].id is not None:
            activated = self.set_active_source(saved[0].id)

        return BatchAutoImportResult(
            total_tested=len(tested),
            saved_sources=saved,
            activated_source=activated,
            results=tested,
        )

    @staticmethod
    def _candidate_host_label(cand: ParsedSourceCandidate) -> str:
        raw = (cand.url_or_path or "").strip()
        if raw.lower().startswith(("http://", "https://")):
            parsed = urlparse(raw)
            if parsed.netloc:
                return parsed.netloc
        return (cand.name or raw or "servidor").strip()[:60]

    @staticmethod
    def _normalized_source_key(
        source_type: SourceType,
        url_or_path: str,
        username: str | None,
    ) -> tuple[str, str, str]:
        target = (url_or_path or "").strip()
        user = (username or "").strip().lower()
        if source_type != SourceType.M3U_FILE:
            cleaned = clean_http_url(target)
            if cleaned:
                sanitized, url_user, _ = extract_credentials_from_url(cleaned)
                target = sanitized
                if not user and url_user:
                    user = url_user.strip().lower()
        return (source_type.value, target.lower().rstrip("/"), user)

    def triage_and_stream_import(
        self,
        candidates: list[ParsedSourceCandidate],
        *,
        max_workers: int = 12,
        timeout_secs: float = 5.0,
        max_approved: int | None = None,
        probe_stream: bool = True,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, object]], None] | None = None,
        on_approved: Callable[[SourceProfile, ValidationResult, bool], None] | None = None,
        can_promote_brazilian: Callable[[], bool] | None = None,
    ) -> BatchAutoImportResult:
        """Triagem paralela em memoria sem gravar registros 'pending'.

        - Valida candidatos em paralelo (padrao 12 workers, timeout 5s) com sonda real de stream (anti-401).
        - Descarta automaticamente contas lotadas, expiradas, invalidas ou com falha 401/403/404/458.
        - Persiste SOMENTE candidatos aprovados (ja com status='ok', conexoes e validade).
        - Ativa imediatamente a 1a lista valida caso nao exista fonte ativa operacional;
          se uma lista estrangeira for ativada primeiro e surgir uma lista brasileira aprovada,
          promove automaticamente a lista brasileira (respeitando can_promote_brazilian).
        - Permite cancelamento gracioso via cancel_event.
        """
        selected = deduplicate_candidates([c for c in candidates if c.selected])
        total = len(selected)
        if total == 0:
            return BatchAutoImportResult()

        existing_sources = self._source_repo.list_all()
        existing_by_key: dict[tuple[str, str, str], SourceProfile] = {
            self._normalized_source_key(s.source_type, s.url_or_path, s.username): s
            for s in existing_sources
        }
        active_existing = self.get_active_source()
        has_operational_active = bool(
            active_existing is not None
            and (active_existing.item_count or 0) > 0
            and (active_existing.last_status or "").lower() == "ok"
        )
        needs_auto_activate = not has_operational_active

        workers = max(1, min(int(max_workers or 12), total))
        tested_count = 0
        approved_count = 0
        failed_count = 0
        saved: list[SourceProfile] = []
        results: list[tuple[ParsedSourceCandidate, ValidationResult]] = []
        activated: SourceProfile | None = None
        activated_label = ""
        activated_is_brazilian = False
        db_lock = threading.Lock()

        def _emit_progress(host: str) -> None:
            if on_progress is None:
                return
            try:
                on_progress(
                    {
                        "tested": tested_count,
                        "total": total,
                        "approved": approved_count,
                        "failed": failed_count,
                        "current_host": host,
                        "first_activated_id": activated.id if activated is not None else None,
                        "first_activated_label": activated_label,
                        "activated_is_brazilian": activated_is_brazilian,
                    }
                )
            except Exception:
                logger.debug("Callback on_progress da triagem falhou", exc_info=True)

        def _validate_one(cand: ParsedSourceCandidate) -> ValidationResult:
            return self._validator.validate_candidate(
                cand,
                timeout_secs=timeout_secs,
                probe_stream=probe_stream,
            )

        idx = 0
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mirmidown-triage")
        in_flight: dict[object, ParsedSourceCandidate] = {}
        try:
            def _fill_slots() -> None:
                nonlocal idx
                while idx < total and len(in_flight) < workers:
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    if max_approved is not None and max_approved > 0 and approved_count >= max_approved:
                        break
                    cand = selected[idx]
                    idx += 1
                    fut = executor.submit(_validate_one, cand)
                    in_flight[fut] = cand

            _fill_slots()
            if in_flight:
                first_cand = next(iter(in_flight.values()))
                _emit_progress(self._candidate_host_label(first_cand))

            while in_flight:
                if cancel_event is not None and cancel_event.is_set():
                    for pending_fut in list(in_flight.keys()):
                        pending_fut.cancel()
                    break

                done_set, _ = wait_futures(
                    list(in_flight.keys()),
                    timeout=0.15,
                    return_when=FIRST_COMPLETED,
                )
                if not done_set:
                    continue

                for fut in done_set:
                    cand = in_flight.pop(fut)
                    host_label = self._candidate_host_label(cand)
                    try:
                        val_res = fut.result()
                    except Exception as exc:
                        logger.debug("Erro na validacao do candidato %s: %s", host_label, exc)
                        from app.models.entities import ValidationStatus

                        val_res = ValidationResult(
                            ok=False,
                            status=ValidationStatus.UNKNOWN,
                            message=str(exc),
                        )

                    tested_count += 1
                    results.append((cand, val_res))

                    if val_res.ok and (
                        max_approved is None or max_approved <= 0 or approved_count < max_approved
                    ):
                        did_activate = False
                        saved_profile: SourceProfile | None = None
                        is_br = bool(getattr(val_res, "is_brazilian", False))
                        with db_lock:
                            should_activate = False
                            if needs_auto_activate:
                                if activated is None:
                                    should_activate = True
                                elif (not activated_is_brazilian) and is_br:
                                    allow_promote = True
                                    if can_promote_brazilian is not None:
                                        try:
                                            allow_promote = bool(can_promote_brazilian())
                                        except Exception:
                                            allow_promote = False
                                    should_activate = allow_promote
                            key = self._normalized_source_key(
                                cand.source_type,
                                cand.url_or_path,
                                cand.username,
                            )
                            existing_match = existing_by_key.get(key)
                            if existing_match is not None and existing_match.id is not None:
                                if cand.password:
                                    cred_ref = existing_match.credential_ref or f"source:{existing_match.id}:password"
                                    self._credentials.set_secret(cred_ref, cand.password)
                                    if existing_match.credential_ref != cred_ref:
                                        existing_match.credential_ref = cred_ref
                                        self._source_repo.update(existing_match)
                                if should_activate:
                                    self._source_repo.set_active(existing_match.id)
                                self._source_repo.update_status(
                                    existing_match.id,
                                    status=val_res.status.value,
                                    message=val_res.message,
                                    active_connections=val_res.active_connections,
                                    max_connections=val_res.max_connections,
                                    expires_at=val_res.expires_at,
                                    country_code="BR" if is_br else None,
                                    is_brazilian=True if is_br else None,
                                )
                                saved_profile = self._source_repo.get_by_id(existing_match.id) or existing_match
                                existing_by_key[key] = saved_profile
                            else:
                                created = self.create_source(
                                    name=cand.name,
                                    source_type=cand.source_type,
                                    url_or_path=cand.url_or_path,
                                    username=cand.username,
                                    password=cand.password,
                                    epg_url=cand.epg_url,
                                    activate=should_activate,
                                    initial_status=val_res.status.value,
                                    initial_status_message=val_res.message,
                                )
                                if created.id is not None:
                                    self._source_repo.update_status(
                                        created.id,
                                        status=val_res.status.value,
                                        message=val_res.message,
                                        active_connections=val_res.active_connections,
                                        max_connections=val_res.max_connections,
                                        expires_at=val_res.expires_at,
                                        country_code="BR" if is_br else None,
                                        is_brazilian=True if is_br else None,
                                    )
                                    saved_profile = self._source_repo.get_by_id(created.id) or created
                                else:
                                    saved_profile = created
                                existing_by_key[key] = saved_profile

                            if saved_profile is not None:
                                approved_count += 1
                                saved.append(saved_profile)
                                if should_activate:
                                    activated = saved_profile
                                    activated_label = saved_profile.name or host_label
                                    activated_is_brazilian = is_br
                                    did_activate = True

                        if saved_profile is not None and on_approved is not None:
                            try:
                                on_approved(saved_profile, val_res, did_activate)
                            except Exception:
                                logger.debug("Callback on_approved da triagem falhou", exc_info=True)
                    else:
                        failed_count += 1

                    _emit_progress(host_label)

                    if max_approved is not None and max_approved > 0 and approved_count >= max_approved:
                        for pending_fut in list(in_flight.keys()):
                            pending_fut.cancel()
                        in_flight.clear()
                        break

                if cancel_event is not None and cancel_event.is_set():
                    for pending_fut in list(in_flight.keys()):
                        pending_fut.cancel()
                    break

                _fill_slots()
        finally:
            cancelled_or_capped = (
                (cancel_event is not None and cancel_event.is_set())
                or (max_approved is not None and max_approved > 0 and approved_count >= max_approved)
            )
            executor.shutdown(wait=not cancelled_or_capped, cancel_futures=True)

        return BatchAutoImportResult(
            total_tested=tested_count,
            saved_sources=saved,
            activated_source=activated,
            results=results,
        )

    def switch_to_next_valid_source(self) -> SourceProfile | None:
        """Alterna em 1 clique para a proxima fonte valida cadastrada (circularmente)."""
        all_sources = sorted(self._source_repo.list_all(), key=lambda s: s.id or 0)
        if not all_sources:
            return None

        active = self.get_active_source()
        active_id = active.id if active else None

        valid_sources = [s for s in all_sources if (s.last_status or "").lower() == "ok"]
        pool = valid_sources if len(valid_sources) >= 2 else (
            valid_sources if (len(valid_sources) == 1 and valid_sources[0].id != active_id) else all_sources
        )
        if not pool:
            return None
        if len(pool) == 1:
            target = pool[0]
            return self.set_active_source(target.id) if target.id is not None else None

        ids = [s.id for s in pool]
        if active_id in ids:
            next_idx = (ids.index(active_id) + 1) % len(pool)
        else:
            next_idx = 0
        target = pool[next_idx]
        return self.set_active_source(target.id) if target.id is not None else None

    def build_manual_candidates(
        self,
        raw_lines: list[str],
        *,
        delimiter: str,
        column_map: dict[str, int],
        default_source_type: SourceType = SourceType.M3U_URL,
        skip_header: bool = False,
    ) -> list[ParsedSourceCandidate]:
        return apply_manual_mapping(
            raw_lines,
            delimiter=delimiter,
            column_map=column_map,
            default_source_type=default_source_type,
            skip_header=skip_header,
        )

    def import_candidates(
        self,
        candidates: list[ParsedSourceCandidate],
        *,
        activate_first: bool = True,
    ) -> list[SourceProfile]:
        created: list[SourceProfile] = []
        selected = [c for c in candidates if c.selected]
        for idx, cand in enumerate(selected):
            profile = self.create_source(
                name=cand.name,
                source_type=cand.source_type,
                url_or_path=cand.url_or_path,
                username=cand.username,
                password=cand.password,
                epg_url=cand.epg_url,
                activate=activate_first and idx == 0,
            )
            created.append(profile)
        return created

    # --- Validacao, Sincronizacao, Exportacao e Resolucao de URL ---

    def validate_source(self, source_id: int, *, bypass_rate_limit: bool = False) -> ValidationResult:
        source = self._source_repo.get_by_id(source_id)
        if source is None:
            raise ValueError(f"Fonte {source_id} nao encontrada.")
        password = self.get_source_password(source)
        result = self._validator.validate(
            source,
            password=password,
            bypass_rate_limit=bypass_rate_limit,
        )
        self._source_repo.update_status(
            source_id,
            status=result.status.value,
            message=result.message,
            active_connections=result.active_connections,
            max_connections=result.max_connections,
            expires_at=result.expires_at,
        )
        return result

    def activate_validate_and_sync(self, source_id: int) -> ActivateSyncResult:
        """Fluxo unificado de 1 clique (Play): ativa a fonte, valida conexao e sincroniza o catalogo."""
        source = self._source_repo.get_by_id(source_id)
        if source is None:
            return ActivateSyncResult(ok=False, message="Fonte não encontrada.")

        self._source_repo.set_active(source_id)
        val_res = self.validate_source(source_id, bypass_rate_limit=True)
        if not val_res.ok:
            refreshed = self._source_repo.get_by_id(source_id)
            return ActivateSyncResult(
                ok=False,
                message=f"Validação falhou: {val_res.message}",
                source=refreshed,
                validation=val_res,
            )

        sync_res = self.sync_source(source_id)
        refreshed = self._source_repo.get_by_id(source_id)
        if not sync_res.ok:
            return ActivateSyncResult(
                ok=False,
                message=f"Falha ao sincronizar catálogo: {sync_res.message}",
                source=refreshed,
                validation=val_res,
                sync=sync_res,
            )

        return ActivateSyncResult(
            ok=True,
            message=f"Catálogo pronto ({sync_res.item_count} itens).",
            source=refreshed,
            validation=val_res,
            sync=sync_res,
            item_count=sync_res.item_count,
        )

    def export_valid_sources_to_txt(
        self,
        file_path: str | Path,
        source_ids: list[int] | None = None,
    ) -> int:
        """Exporta fontes validas/aprovadas para arquivo .txt UTF-8 com URLs M3U completas."""
        if source_ids is not None:
            wanted = set(source_ids)
            sources = [s for s in self._source_repo.list_all() if s.id in wanted]
        else:
            sources = [
                s
                for s in self._source_repo.list_all()
                if (s.last_status or "").lower() == "ok"
            ]

        lines: list[str] = []
        seen: set[str] = set()
        for src in sources:
            pwd = self.get_source_password(src)
            full_url = build_export_m3u_url(src, pwd)
            if not full_url or full_url in seen:
                continue
            seen.add(full_url)
            lines.append(full_url)

        raw_out = Path(file_path)
        if ".." in raw_out.parts:
            raise ValueError("Caminho de exportação inválido (path traversal não permitido).")
        safe_name = sanitize_safe_filename(raw_out.name or "fontes_aprovadas.txt", fallback="fontes_aprovadas.txt")
        if not safe_name.lower().endswith(".txt"):
            safe_name = f"{safe_name}.txt"
        out_path = (raw_out.parent.resolve() / safe_name).resolve()
        if not out_path.is_relative_to(raw_out.parent.resolve()):
            raise ValueError("Caminho de exportação fora do diretório permitido.")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return len(lines)

    def sync_source(self, source_id: int) -> SyncResult:
        source = self._source_repo.get_by_id(source_id)
        if source is None:
            return SyncResult(ok=False, message="Fonte nao encontrada.")

        password = self.get_source_password(source)
        try:
            if source.source_type == SourceType.M3U_FILE:
                result = self._sync_m3u_file(source)
            elif source.source_type == SourceType.M3U_URL:
                result = self._sync_m3u_url(source, password)
            elif source.source_type == SourceType.XTREAM:
                result = self._sync_xtream(source, password)
            elif source.source_type == SourceType.DIRECT_STREAM:
                result = self._sync_direct_stream(source)
            else:
                result = SyncResult(ok=False, message=f"Tipo de fonte nao suportado: {source.source_type}")
        except Exception as exc:
            logger.exception("Erro inesperado ao sincronizar fonte %s", source_id)
            msg = f"Falha ao sincronizar fonte: {exc}"
            self._source_repo.update_status(source_id, status="error", message=msg)
            return SyncResult(ok=False, message=msg)

        if result.ok:
            if result.epg_url and not source.epg_url:
                source.epg_url = result.epg_url
                self._source_repo.update(source)
            self._source_repo.update_status(
                source_id,
                status="ok",
                message=result.message,
                item_count=result.item_count,
                mark_synced=True,
            )
            self._update_analysis_after_sync(source_id)
        else:
            self._source_repo.update_status(
                source_id,
                status="error",
                message=result.message,
            )
        return result

    def _update_analysis_after_sync(self, source_id: int) -> None:
        """Atualiza contadores discriminados (live/filmes/series) e pais a partir dos itens recem-sincronizados."""
        try:
            from app.services.playlist_analyzer import detect_playlist_country, detect_playlist_format

            src = self._source_repo.get_by_id(source_id)
            if src is None:
                return
            count_rows = self._media_repo._db.query_all(
                "SELECT media_type, COUNT(*) AS cnt FROM media_items WHERE source_id = ? GROUP BY media_type",
                (source_id,),
            )
            counts_map = {str(r["media_type"]).lower(): int(r["cnt"] or 0) for r in count_rows}
            live_c = counts_map.get(MediaType.LIVE.value, 0)
            movie_c = counts_map.get(MediaType.MOVIE.value, 0)
            series_c = counts_map.get(MediaType.SERIES.value, 0)
            total_c = live_c + movie_c + series_c
            rows = self._media_repo._db.query_all(
                "SELECT category, title FROM media_items WHERE source_id = ? LIMIT 220",
                (source_id,),
            )
            samples = [f"{r['category']} {r['title']}" for r in rows]
            country_code, is_br = detect_playlist_country(
                url_or_path=src.url_or_path,
                name=src.name,
                sample_texts=samples,
            )
            self._source_repo.update_analysis(
                source_id,
                detected_format=detect_playlist_format(src),
                country_code=country_code,
                is_brazilian=is_br,
                live_count=live_c,
                movie_count=movie_c,
                series_count=series_c,
                item_count=total_c,
                analysis_status="ok" if total_c > 0 else "empty",
                analysis_message=f"Sincronizado: {live_c} TV · {movie_c} filmes · {series_c} séries.",
            )
        except Exception as exc:
            logger.debug("Aviso ao atualizar analise pos-sync (%s): %s", source_id, exc)

    def _build_sync_client(self, *, verify: bool = False) -> httpx.Client:
        timeout = httpx.Timeout(
            connect=SYNC_CONNECT_TIMEOUT,
            read=SYNC_READ_TIMEOUT,
            write=10.0,
            pool=10.0,
        )
        return httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            max_redirects=5,
            verify=verify,
            headers={"User-Agent": USER_AGENT},
            transport=self._http_transport,
        )

    def _sync_m3u_file(self, source: SourceProfile) -> SyncResult:
        path = Path(source.url_or_path)
        if not path.exists():
            return SyncResult(ok=False, message=f"Arquivo não encontrado: {path}")
        text = decode_text_bytes(path.read_bytes())
        parsed = parse_m3u(text, source_id=source.id or 0)
        count = self._media_repo.replace_source_items(source.id or 0, parsed.items)
        return SyncResult(
            ok=True,
            message=f"Sincronizado com sucesso ({count} itens).",
            item_count=count,
            epg_url=parsed.epg_url,
        )

    def _sync_m3u_url(self, source: SourceProfile, password: str | None) -> SyncResult:
        url = build_authenticated_url(source.url_or_path, source.username, password)
        try:
            with self._build_sync_client(verify=(not source.allow_insecure_tls)) as client:
                resp = client.get(url)
                if resp.status_code in {401, 403}:
                    return SyncResult(ok=False, message=f"Acesso recusado (HTTP {resp.status_code}).")
                if resp.status_code >= 400:
                    return SyncResult(ok=False, message=f"Servidor retornou HTTP {resp.status_code}.")
                text = decode_text_bytes(resp.content)
        except httpx.TimeoutException:
            return SyncResult(ok=False, message="Tempo limite esgotado ao baixar a lista.")
        except httpx.HTTPError as exc:
            return SyncResult(ok=False, message=f"Erro de conexao ao baixar lista: {exc}")

        if "<html" in text[:512].lower() or "<!doctype html" in text[:512].lower():
            return SyncResult(ok=False, message="Servidor retornou pagina HTML em vez de lista M3U.")

        # Se for um manifesto HLS direto (#EXT-X-STREAM-INF / #EXT-X-TARGETDURATION), registra como fluxo unico
        if "#EXT-X-STREAM-INF" in text[:1024] or "#EXT-X-TARGETDURATION" in text[:1024]:
            item = MediaItem(
                id=None,
                source_id=source.id or 0,
                title=source.name,
                media_type=MediaType.LIVE,
                category="Transmissao HLS",
                stream_url=source.url_or_path,
            )
            count = self._media_repo.replace_source_items(source.id or 0, [item])
            return SyncResult(ok=True, message="Fluxo HLS registrado (1 canal).", item_count=count)

        parsed = parse_m3u(text, source_id=source.id or 0)
        if password:
            for item in parsed.items:
                item.stream_url = mask_password_in_stream_url(
                    item.stream_url,
                    source.username,
                    password,
                )
        count = self._media_repo.replace_source_items(source.id or 0, parsed.items)
        return SyncResult(
            ok=True,
            message=f"Sincronizado com sucesso ({count} itens).",
            item_count=count,
            epg_url=parsed.epg_url,
        )

    def _sync_direct_stream(self, source: SourceProfile) -> SyncResult:
        item = MediaItem(
            id=None,
            source_id=source.id or 0,
            title=source.name,
            media_type=MediaType.LIVE,
            category="Fluxo Direto",
            stream_url=source.url_or_path,
        )
        count = self._media_repo.replace_source_items(source.id or 0, [item])
        return SyncResult(ok=True, message="Fluxo direto disponivel para reproducao.", item_count=count)

    def _sync_xtream(self, source: SourceProfile, password: str | None) -> SyncResult:
        base = source.url_or_path.rstrip("/")
        if base.lower().endswith("/player_api.php"):
            base = base[: -len("/player_api.php")]
        api_url = f"{base}/player_api.php"
        auth_params = {
            "username": source.username or "",
            "password": password or "",
        }
        # Primeiro valida e tenta baixar M3U estruturado via get.php (metodo mais leve e completo),
        # com fallback para player_api.php caso necessario.
        try:
            with self._build_sync_client(verify=(not source.allow_insecure_tls)) as client:
                info_resp = client.get(api_url, params=auth_params)
                if info_resp.status_code in {401, 403}:
                    return SyncResult(ok=False, message=f"Autenticacao recusada (HTTP {info_resp.status_code}).")
                if info_resp.status_code >= 400:
                    return SyncResult(ok=False, message=f"Erro HTTP {info_resp.status_code} na API.")
                info_data = info_resp.json()
                user_info = info_data.get("user_info", {}) if isinstance(info_data, dict) else {}
                if str(user_info.get("auth")) != "1" and user_info.get("auth") is not True:
                    return SyncResult(ok=False, message="Credenciais nao autorizadas pela fonte.")

                # Carrega categorias e streams via API JSON oficial
                items: list[MediaItem] = []
                live_cats = self._fetch_xtream_categories(client, api_url, auth_params, "get_live_categories")
                vod_cats = self._fetch_xtream_categories(client, api_url, auth_params, "get_vod_categories")

                live_resp = client.get(api_url, params={**auth_params, "action": "get_live_streams"})
                if live_resp.status_code == 200 and isinstance(live_resp.json(), list):
                    for entry in live_resp.json():
                        stream_id = entry.get("stream_id")
                        if not stream_id:
                            continue
                        cat_name = live_cats.get(str(entry.get("category_id", "")), "TV ao Vivo")
                        items.append(
                            MediaItem(
                                id=None,
                                source_id=source.id or 0,
                                external_id=str(stream_id),
                                title=str(entry.get("name") or f"Canal {stream_id}"),
                                media_type=MediaType.LIVE,
                                category=cat_name,
                                stream_url=f"{base}/live/{{username}}/{{password}}/{stream_id}.m3u8",
                                logo_url=entry.get("stream_icon") or None,
                                tvg_id=entry.get("epg_channel_id") or None,
                            )
                        )

                vod_resp = client.get(api_url, params={**auth_params, "action": "get_vod_streams"})
                if vod_resp.status_code == 200 and isinstance(vod_resp.json(), list):
                    for entry in vod_resp.json():
                        stream_id = entry.get("stream_id")
                        if not stream_id:
                            continue
                        ext = entry.get("container_extension") or "mp4"
                        cat_name = vod_cats.get(str(entry.get("category_id", "")), "Filmes")
                        items.append(
                            MediaItem(
                                id=None,
                                source_id=source.id or 0,
                                external_id=str(stream_id),
                                title=str(entry.get("name") or f"Filme {stream_id}"),
                                media_type=MediaType.MOVIE,
                                category=cat_name,
                                stream_url=f"{base}/movie/{{username}}/{{password}}/{stream_id}.{ext}",
                                logo_url=entry.get("stream_icon") or None,
                            )
                        )

                count = self._media_repo.replace_source_items(source.id or 0, items)
                return SyncResult(
                    ok=True,
                    message=f"Catalogo API sincronizado ({count} itens).",
                    item_count=count,
                )
        except httpx.TimeoutException:
            return SyncResult(ok=False, message="Tempo limite esgotado ao sincronizar API.")
        except (httpx.HTTPError, ValueError) as exc:
            return SyncResult(ok=False, message=f"Falha ao sincronizar API: {exc}")

    @staticmethod
    def _fetch_xtream_categories(
        client: httpx.Client,
        api_url: str,
        auth_params: dict[str, str],
        action: str,
    ) -> dict[str, str]:
        with contextlib.suppress(Exception):
            resp = client.get(api_url, params={**auth_params, "action": action})
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, list):
                    return {
                        str(c.get("category_id", "")): str(c.get("category_name", "Geral"))
                        for c in payload
                        if isinstance(c, dict)
                    }
        return {}

    def resolve_playable_url(
        self,
        media_item: MediaItem,
        source_profile: SourceProfile | None = None,
    ) -> str:
        """Resolvedor central chamado antes de qualquer reproducao (libmpv) ou download (httpx).

        Recupera a senha real do Windows Credential Manager apenas em memoria quando a URL
        estiver mascarada (***), com placeholders ({password}) ou sem credenciais na rota Xtream.
        """
        source = source_profile
        if source is None and media_item.source_id > 0:
            source = self._source_repo.get_by_id(media_item.source_id)
        if source is None:
            source = self._source_repo.get_active()
        password = self.get_source_password(source) if source is not None else None
        return _resolve_playable_url_with_secret(media_item, source, password=password)

    def resolve_playback_url(self, item: MediaItem) -> str:
        """Alias compativel que delega ao resolvedor central resolve_playable_url."""
        return self.resolve_playable_url(item)
