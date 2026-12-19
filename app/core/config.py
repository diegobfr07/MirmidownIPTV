"""Configuracoes centrais, resolucao de caminhos e migracao automatica do Mirmidown IPTV."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("mirmidown.config")

APP_NAME = "Mirmidown IPTV"
APP_SLUG = "MirmidownIPTV"
PORTABLE_DATA_DIR_NAMES: tuple[str, ...] = ("Dados", "MirmidownData")
LEGACY_DB_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("MirmidonwIPTV", "mirmidonw_iptv.db"),
    ("LuminaPlay", "lumina_play.db"),
)
APP_VERSION = "1.0.0"
USER_AGENT = "IPTVSmartersPlayer"

ALLOWED_BUFFER_PRESETS: tuple[int, ...] = (0, 10, 30, 60)
DEFAULT_BUFFER_SECS: int = 30

ALLOWED_TIMESHIFT_MINUTES: tuple[int, ...] = (30, 60, 90, 120)
DEFAULT_TIMESHIFT_MINUTES: int = 120
TIMESHIFT_MINUTES_TO_DISK_MB: dict[int, int] = {
    30: 2048,
    60: 4096,
    90: 6144,
    120: 8192,
}
DEFAULT_TIMESHIFT_MAX_DISK_MB: int = TIMESHIFT_MINUTES_TO_DISK_MB[DEFAULT_TIMESHIFT_MINUTES]

ALLOWED_DOWNLOAD_CONCURRENT: tuple[int, ...] = (0, 1, 2, 3, 4, 5)
DEFAULT_DOWNLOAD_MAX_CONCURRENT: int = 0
ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS: tuple[int, ...] = (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS: int = 0

DEFAULT_SETTINGS: dict[str, str] = {
    "hwdec": "auto-safe",
    "default_aspect_ratio": "auto",
    "volume": "80",
    "reconnect_max_attempts": "3",
    "cache_secs": str(DEFAULT_BUFFER_SECS),
    "timeshift_enabled": "1",
    "timeshift_max_disk_mb": str(DEFAULT_TIMESHIFT_MAX_DISK_MB),
    "timeshift_max_minutes": str(DEFAULT_TIMESHIFT_MINUTES),
    "downloads_dir": "",
    "download_max_concurrent": str(DEFAULT_DOWNLOAD_MAX_CONCURRENT),
    "download_speed_limit_mbs": str(DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS),
    "active_source_id": "",
}


def normalize_timeshift_minutes(
    value: object,
    *,
    default: int = DEFAULT_TIMESHIFT_MINUTES,
) -> int:
    """Normaliza a duracao do Timeshift para um dos degraus oficiais (30, 60, 90, 120 min)."""
    try:
        raw = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if raw in ALLOWED_TIMESHIFT_MINUTES:
        return raw
    clamped = max(ALLOWED_TIMESHIFT_MINUTES[0], min(ALLOWED_TIMESHIFT_MINUTES[-1], raw))
    return min(ALLOWED_TIMESHIFT_MINUTES, key=lambda step: (abs(step - clamped), -step))


def timeshift_minutes_to_disk_mb(minutes: object) -> int:
    """Converte duracao do Timeshift (30..120 min) no teto proporcional de disco em MB (2048..8192)."""
    norm = normalize_timeshift_minutes(minutes)
    return TIMESHIFT_MINUTES_TO_DISK_MB[norm]


def timeshift_disk_mb_to_minutes(
    disk_mb: object,
    *,
    default: int = DEFAULT_TIMESHIFT_MINUTES,
) -> int:
    """Mapeia um limite de disco legado em MB para o degrau de duracao mais proximo (30, 60, 90, 120 min)."""
    try:
        raw = int(float(str(disk_mb).strip()))
    except (TypeError, ValueError):
        return default
    return min(
        ALLOWED_TIMESHIFT_MINUTES,
        key=lambda step: (abs(TIMESHIFT_MINUTES_TO_DISK_MB[step] - raw), -step),
    )


def normalize_download_max_concurrent(
    value: object,
    *,
    default: int = DEFAULT_DOWNLOAD_MAX_CONCURRENT,
) -> int:
    """Normaliza downloads simultaneos para os valores permitidos (0=Ilimitado, 1..5)."""
    try:
        raw = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if raw in ALLOWED_DOWNLOAD_CONCURRENT:
        return raw
    if raw <= 0:
        return 0
    return min(5, max(1, raw))


def normalize_download_speed_limit_mbs(
    value: object,
    *,
    default: int = DEFAULT_DOWNLOAD_SPEED_LIMIT_MBS,
) -> int:
    """Normaliza o limite global de velocidade em MB/s (0=Ilimitado ou multiplos de 10 em 10..100)."""
    try:
        raw = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if raw in ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS:
        return raw
    if raw <= 0:
        return 0
    clamped = max(10, min(100, raw))
    rounded = int(round(clamped / 10.0) * 10)
    return rounded if rounded in ALLOWED_DOWNLOAD_SPEED_LIMITS_MBS else default


def normalize_buffer_secs(value: object, *, default: int = DEFAULT_BUFFER_SECS) -> int:
    """Normaliza o tempo de buffer em memoria para um dos presets oficiais (0, 10, 30, 60) preservando 0s."""
    try:
        raw = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    if raw in ALLOWED_BUFFER_PRESETS:
        return raw
    if raw <= 0:
        return 0
    return min(ALLOWED_BUFFER_PRESETS, key=lambda preset: (abs(preset - raw), -preset))


def get_project_root() -> Path:
    """Retorna a raiz do projeto (ou diretorio de bundle do PyInstaller)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent.parent


def _resolve_local_app_data_dir(slug: str) -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / slug
    return Path.home() / f".{slug.lower()}"


def get_legacy_db_candidates() -> list[Path]:
    """Retorna caminhos candidatos de bancos legados por ordem de prioridade."""
    return [
        _resolve_local_app_data_dir(slug) / db_name
        for slug, db_name in LEGACY_DB_CANDIDATES
    ]


def get_portable_data_dir(executable_dir: Path | None = None) -> Path | None:
    """Detecta pasta portatil ('Dados' ou 'MirmidownData') no diretorio do executavel (modo pendrive)."""
    base_dir = executable_dir if executable_dir is not None else Path(sys.executable).resolve().parent
    for folder_name in PORTABLE_DATA_DIR_NAMES:
        candidate = base_dir / folder_name
        if candidate.exists() and candidate.is_dir():
            return candidate
    return None


def get_data_dir(executable_dir: Path | None = None) -> Path:
    """Retorna diretorio de dados persistentes com prioridade:
    1. Variavel de ambiente MIRMIDOWN_DATA_DIR / MIRMIDONW_DATA_DIR
    2. Pasta portatil 'Dados' ou 'MirmidownData' ao lado do executavel
    3. Padrao do sistema em %LOCALAPPDATA%\\MirmidownIPTV
    """
    override = os.environ.get("MIRMIDOWN_DATA_DIR") or os.environ.get("MIRMIDONW_DATA_DIR")
    if override:
        base = Path(override)
    else:
        portable_dir = get_portable_data_dir(executable_dir=executable_dir)
        if portable_dir is not None:
            base = portable_dir
        else:
            base = _resolve_local_app_data_dir(APP_SLUG)
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_default_downloads_dir() -> Path:
    return Path.home() / "Videos" / APP_SLUG


def migrate_legacy_data_if_needed(
    target_data_dir: Path,
    legacy_data_dir: Path | None = None,
) -> bool:
    """Copia automaticamente o banco de dados legado para o MirmidownIPTV na primeira execucao.

    Prioridade:
    1. %LOCALAPPDATA%\\MirmidonwIPTV\\mirmidonw_iptv.db
    2. %LOCALAPPDATA%\\LuminaPlay\\lumina_play.db

    Preserva fontes aprovadas, favoritos, historico e configuracoes sem alterar os dados antigos.
    """
    target_db = target_data_dir / "mirmidown_iptv.db"
    if target_db.exists():
        return False

    if legacy_data_dir is not None:
        candidate_dbs = [legacy_data_dir / db_name for _, db_name in LEGACY_DB_CANDIDATES]
    else:
        candidate_dbs = get_legacy_db_candidates()

    target_resolved = target_data_dir.resolve()
    legacy_db: Path | None = None
    for candidate in candidate_dbs:
        if candidate.parent.resolve() == target_resolved:
            continue
        if candidate.exists() and candidate.is_file():
            legacy_db = candidate
            break

    if legacy_db is None:
        return False

    target_data_dir.mkdir(parents=True, exist_ok=True)
    try:
        src_conn = sqlite3.connect(str(legacy_db), timeout=10.0)
        dst_conn = sqlite3.connect(str(target_db), timeout=10.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        logger.info("Dados legados migrados de %s para %s", legacy_db, target_db)
        return True
    except Exception as exc:
        logger.warning("Aviso ao migrar banco legado %s: %s", legacy_db, exc)
        if target_db.exists():
            try:
                target_db.unlink()
            except OSError:
                pass
        return False


@dataclass(frozen=True)
class AppPaths:
    project_root: Path
    data_dir: Path
    db_path: Path
    log_dir: Path
    image_cache_dir: Path
    timeshift_cache_dir: Path
    mpv_dll_dir: Path
    assets_dir: Path
    default_downloads_dir: Path


def build_app_paths(
    data_dir: Path | None = None,
    *,
    auto_migrate_legacy: bool | None = None,
    legacy_data_dir: Path | None = None,
    executable_dir: Path | None = None,
) -> AppPaths:
    root = get_project_root()
    has_env_override = bool(
        os.environ.get("MIRMIDOWN_DATA_DIR") or os.environ.get("MIRMIDONW_DATA_DIR")
    )
    portable_dir = None if (data_dir is not None or has_env_override) else get_portable_data_dir(
        executable_dir=executable_dir
    )
    is_custom_dir = data_dir is not None or has_env_override or (portable_dir is not None)
    data = data_dir if data_dir is not None else get_data_dir(executable_dir=executable_dir)
    data.mkdir(parents=True, exist_ok=True)

    should_migrate = auto_migrate_legacy if auto_migrate_legacy is not None else (not is_custom_dir)
    if should_migrate:
        migrate_legacy_data_if_needed(data, legacy_data_dir=legacy_data_dir)

    log_dir = data / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    image_cache_dir = data / "cache" / "images"
    image_cache_dir.mkdir(parents=True, exist_ok=True)
    timeshift_cache_dir = data / "timeshift_cache"
    timeshift_cache_dir.mkdir(parents=True, exist_ok=True)
    return AppPaths(
        project_root=root,
        data_dir=data,
        db_path=data / "mirmidown_iptv.db",
        log_dir=log_dir,
        image_cache_dir=image_cache_dir,
        timeshift_cache_dir=timeshift_cache_dir,
        mpv_dll_dir=root / "libs" / "mpv",
        assets_dir=root / "assets",
        default_downloads_dir=get_default_downloads_dir(),
    )


_dll_dir_handles: list[object] = []


def configure_mpv_dll_search_path(mpv_dll_dir: Path | None = None) -> Path | None:
    """Registra libs/mpv no caminho de busca de DLLs antes de importar python-mpv."""
    candidates: list[Path] = []
    if mpv_dll_dir is not None:
        candidates.append(mpv_dll_dir)
    root = get_project_root()
    candidates.append(root / "libs" / "mpv")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / "libs" / "mpv")
        candidates.append(Path(sys.executable).resolve().parent)

    for directory in candidates:
        dll = directory / "libmpv-2.dll"
        if not dll.exists():
            dll = directory / "mpv-2.dll"
        if dll.exists():
            dir_str = str(directory)
            if hasattr(os, "add_dll_directory"):
                handle = os.add_dll_directory(dir_str)
                _dll_dir_handles.append(handle)
            current_path = os.environ.get("PATH", "")
            if dir_str.lower() not in current_path.lower():
                os.environ["PATH"] = f"{dir_str}{os.pathsep}{current_path}"
            return dll
    return None
