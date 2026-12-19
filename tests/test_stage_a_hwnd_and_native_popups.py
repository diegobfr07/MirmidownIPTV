"""Testes dedicados da Etapa A (Mirmidown IPTV 2.0):
- Zero evaluate_js nos callbacks Win32 (MouseMove / DoubleClick via estado atomico)
- Despacho exclusivo na thread proprietaria (BeginInvoke) com deduplicacao de bounds e zero SetWindowPos/SetWindowRgn
- Imobilidade do HWND do video ao abrir menus Audio/Legenda/Proporcao via popup nativo independente
- Ordem enterPlayerUI + syncViewport ANTES de play_item / play_local_file no player.js
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import NativeMpvHost
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _SpyWindow:
    """Falha imediatamente se evaluate_js for chamado a partir de callbacks Win32."""

    def evaluate_js(self, code: str) -> None:
        raise AssertionError(f"evaluate_js bloqueante proibido em callback Win32: {code}")


class _FakeWinFormsPanel:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.Visible = False
        self.bounds_history: list[tuple[int, int, int, int]] = []
        self.bring_to_front_calls = 0

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.bounds_history.append((x, y, w, h))

    def BringToFront(self) -> None:
        self.bring_to_front_calls += 1


class _FakeWinFormsForm:
    def __init__(self, *, invoke_required: bool = False) -> None:
        self.IsDisposed = False
        self.InvokeRequired = invoke_required
        self.dispatched_actions: list[Any] = []

    def BeginInvoke(self, action: Any) -> None:
        self.dispatched_actions.append(action)
        action()


def _make_bridge(tmp_path: Path, mpv_host: NativeMpvHost | None = None) -> tuple[ApiBridge, Database]:
    data_dir = tmp_path / "data"
    dl_dir = tmp_path / "downloads"
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=data_dir,
        db_path=data_dir / "mirmidown_iptv.db",
        log_dir=data_dir / "logs",
        image_cache_dir=data_dir / "cache" / "images",
        timeshift_cache_dir=data_dir / "timeshift_cache",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
        assets_dir=PROJECT_ROOT / "assets",
        default_downloads_dir=dl_dir,
    )
    for d in (paths.data_dir, paths.log_dir, paths.image_cache_dir, paths.timeshift_cache_dir, dl_dir):
        d.mkdir(parents=True, exist_ok=True)

    db = Database(paths.db_path)
    db.initialize()
    sr = SourceRepository(db)
    mr = MediaRepository(db)
    lr = LibraryRepository(db)
    sm = SourceManager(sr, mr, MemoryCredentialStore())
    ms = MediaService(mr, lr)
    dl = DownloadService(db, lr)
    ic = ImageCache(paths.image_cache_dir)

    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=dl,
        image_cache=ic,
        headless_player=True,
        mpv_host=mpv_host,
    )
    return bridge, db


def test_stage_a_no_evaluate_js_and_no_cross_thread_setwindowpos(tmp_path: Path) -> None:
    # 1. Verificacao estatica de codigo: zero chamadas a SetWindowPos, SetWindowRgn ou evaluate_js
    win32_src = (PROJECT_ROOT / "app" / "desktop" / "win32_host.py").read_text(encoding="utf-8")
    assert "SetWindowPos(" not in win32_src
    assert "SetWindowRgn(" not in win32_src
    assert "evaluate_js(" not in win32_src

    notify_ptr_src = inspect.getsource(ApiBridge.notify_pointer_move_from_video)
    notify_dbl_src = inspect.getsource(ApiBridge.notify_double_click_from_video)
    assert "evaluate_js(" not in notify_ptr_src
    assert "evaluate_js(" not in notify_dbl_src

    # 2. Callbacks WinForms atualizam apenas estado atomico sem chamar evaluate_js
    host = NativeMpvHost()
    bridge, db = _make_bridge(tmp_path, mpv_host=host)
    try:
        bridge._window = _SpyWindow()
        host._on_pointer_move = bridge.notify_pointer_move_from_video
        host._on_double_click = bridge.notify_double_click_from_video

        st0 = bridge.get_player_state()
        assert st0["last_pointer_activity_ms"] == 0
        assert st0["double_click_seq"] == 0

        # Movimento real registra timestamp; movimento duplicado na mesma coordenada e ignorado
        host.record_pointer_move(100, 200)
        ts1 = host.last_pointer_activity_ms
        assert ts1 > 0
        host.record_pointer_move(100, 200)
        assert host.last_pointer_activity_ms == ts1

        host.record_double_click()
        st1 = bridge.get_player_state()
        assert st1["last_pointer_activity_ms"] >= ts1
        assert st1["double_click_seq"] == 1
    finally:
        bridge.shutdown()
        db.close()


def test_stage_a_owner_thread_dispatch_deduplication_and_immobile_hwnd_on_menus(tmp_path: Path) -> None:
    host = NativeMpvHost()
    fake_form = _FakeWinFormsForm(invoke_required=False)
    fake_panel = _FakeWinFormsPanel()
    host._native_form = fake_form
    host._panel = fake_panel

    bridge, db = _make_bridge(tmp_path, mpv_host=host)
    try:
        # 1. Posiciona viewport e verifica deduplicacao de bounds identicos
        bridge.set_video_viewport(0, 60, 1280, 660, True, 1.0)
        assert host.effective_bounds == (0, 60, 1280, 660)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1

        # Chamada repetida com bounds identicos NAO re-dispara SetBounds
        bridge.set_video_viewport(0, 60, 1280, 660, True, 1.0)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1

        # 2. Popula faixas no cache do engine e abre menus nativos Audio, Legenda e Proporcao
        assert bridge.engine is not None
        bridge.engine._on_track_list(
            "track-list",
            [
                {"id": 1, "type": "audio", "lang": "por", "title": "Português", "codec": "aac", "selected": True},
                {"id": 2, "type": "audio", "lang": "eng", "title": "English", "codec": "ac3", "selected": False},
                {"id": 1, "type": "sub", "lang": "por", "title": "PT-BR", "selected": False},
            ],
        )

        # Espiona show_native_popup_menu capturando items e executando on_select
        captured: list[dict[str, Any]] = []

        def _fake_show_popup(
            items: list[dict[str, Any]],
            *,
            client_x: float | None = None,
            client_y: float | None = None,
            screen_x: float | None = None,
            screen_y: float | None = None,
            on_select: Any = None,
            on_closed: Any = None,
        ) -> bool:
            captured.append(
                {
                    "items": items,
                    "client_x": client_x,
                    "client_y": client_y,
                    "on_select": on_select,
                }
            )
            return True

        host.show_native_popup_menu = _fake_show_popup  # type: ignore[method-assign]

        res_audio = bridge.open_native_player_menu("audio", 500, 600, 480, 580, 1.25)
        res_sub = bridge.open_native_player_menu("sub", 650, 600, 630, 580, 1.25)
        res_aspect = bridge.open_native_player_menu("aspect", 800, 600, 780, 580, 1.25)

        assert res_audio["ok"] is True and res_audio["native"] is True
        assert res_sub["ok"] is True and res_sub["native"] is True
        assert res_aspect["ok"] is True and res_aspect["native"] is True
        assert len(captured) == 3

        # HWND do video permaneceu 100% IMOVEL ao abrir todos os 3 menus
        assert host.effective_bounds == (0, 60, 1280, 660)
        assert len(fake_panel.bounds_history) == 1
        assert host.ui_dispatch_count == 1

        # Verifica selecao real via callback on_select dos popups
        captured[0]["on_select"](2)
        assert bridge.get_player_menu_options()["aid"] == 2
        captured[1]["on_select"](1)
        assert bridge.get_player_menu_options()["sid"] == 1
        captured[2]["on_select"]("16:9")
        assert bridge.get_player_menu_options()["aspect"] == "16:9"
    finally:
        bridge.shutdown()
        db.close()


def test_stage_a_player_js_order_and_immobility_invariants() -> None:
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")

    # 1. Zero uso de set_video_cutout ou window.__onNativeVideoPointerMove
    assert "set_video_cutout" not in player_js
    assert "__onNativeVideoPointerMove" not in player_js
    assert "__onNativeVideoDoubleClick" not in player_js

    # 2. Usa open_native_player_menu nos botoes de Audio, Legenda e Proporcao
    assert "open_native_player_menu" in player_js

    # 3. Em openItem e openLocalFile, enterPlayerUI aparece ANTES de play_item / play_local_file
    open_item_idx = player_js.index("async function openItem(")
    open_local_idx = player_js.index("async function openLocalFile(")
    close_idx = player_js.index("async function closePlayer(")

    open_item_body = player_js[open_item_idx:open_local_idx]
    assert open_item_body.index("await enterPlayerUI(") < open_item_body.index("play_item(")

    open_local_body = player_js[open_local_idx:close_idx]
    assert open_local_body.index("await enterPlayerUI(") < open_local_body.index("play_local_file(")

    # 4. Auto-hide oculta visualmente sem disparar syncViewport
    sched_idx = player_js.index("function scheduleAutoHide()")
    update_fav_idx = player_js.index("function updateFavButton()")
    sched_body = player_js[sched_idx:update_fav_idx]
    assert "syncViewport" not in sched_body
