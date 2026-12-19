"""Testes de acabamento:
1. Contadores de categoria (.cat-count) limpos, alinhados à direita, sem fundo chapado/borda e com tabular-nums.
2. Auto-ajuste proporcional da janela ao restaurar (Maximized -> Normal) durante reprodução ativa,
   respeitando sidebar, topbar, moldura Win32, WorkingArea e limites mínimos, sem sobrescrever resize manual.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from app.core.config import AppPaths
from app.core.credentials import MemoryCredentialStore
from app.core.database import Database
from app.desktop.api_bridge import ApiBridge
from app.desktop.win32_host import (
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    SIDEBAR_WIDTH_PX,
    TOPBAR_HEIGHT_PX,
    NativeMpvHost,
    compute_proportional_video_window_bounds,
)
from app.repositories.library_repo import LibraryRepository
from app.repositories.media_repo import MediaRepository
from app.repositories.source_repo import SourceRepository
from app.services.download_service import DownloadService
from app.services.media_service import MediaService
from app.services.source_manager import SourceManager
from app.utils.image_cache import ImageCache

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FakeRect:
    def __init__(self, left: int, top: int, width: int, height: int) -> None:
        self.Left = left
        self.Top = top
        self.Width = width
        self.Height = height


class _FakeSize:
    def __init__(self, width: int, height: int) -> None:
        self.Width = width
        self.Height = height


class _FakePanel:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.Visible = False
        self.Region: Any = None
        self.bounds: tuple[int, int, int, int] | None = None

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.bounds = (x, y, w, h)

    def SendToBack(self) -> None:
        pass

    def BringToFront(self) -> None:
        pass


class _FakeForm:
    def __init__(
        self,
        *,
        work_area: tuple[int, int, int, int] = (0, 0, 1920, 1040),
        window_state: str = "Maximized",
        width: int = 1920,
        height: int = 1040,
        frame_w: int = 16,
        frame_h: int = 39,
    ) -> None:
        self.InvokeRequired = False
        self.IsDisposed = False
        self.is_fullscreen = False
        self.WindowState = window_state
        self.WorkingArea = _FakeRect(*work_area)
        self._frame_w = frame_w
        self._frame_h = frame_h
        self._bounds: Any = (0, 0, width, height)
        self.Width = width
        self.Height = height
        self.ClientSize = _FakeSize(max(1, width - frame_w), max(1, height - frame_h))
        self.bounds_assignments: list[Any] = []

    @property
    def Bounds(self) -> Any:
        return self._bounds

    @Bounds.setter
    def Bounds(self, value: Any) -> None:
        self._bounds = value
        self.bounds_assignments.append(value)
        if isinstance(value, tuple):
            _x, _y, w, h = value
        else:
            w = int(value.Width)
            h = int(value.Height)
        self.Width = w
        self.Height = h
        self.ClientSize = _FakeSize(max(1, w - self._frame_w), max(1, h - self._frame_h))


def _bounds_tuple(val: Any) -> tuple[int, int, int, int]:
    if isinstance(val, tuple):
        return (int(val[0]), int(val[1]), int(val[2]), int(val[3]))
    return (int(val.X), int(val.Y), int(val.Width), int(val.Height))


def _make_bridge(tmp_path: Path, host: NativeMpvHost) -> tuple[Database, ApiBridge]:
    db = Database(tmp_path / "cat_restore.db")
    db.initialize()
    srepo = SourceRepository(db)
    mrepo = MediaRepository(db)
    lrepo = LibraryRepository(db)
    sm = SourceManager(srepo, mrepo, MemoryCredentialStore())
    ms = MediaService(mrepo, lrepo)
    ds = DownloadService(db, lrepo)
    ic = ImageCache(tmp_path / "img_cache")
    paths = AppPaths(
        project_root=PROJECT_ROOT,
        data_dir=tmp_path,
        db_path=tmp_path / "cat_restore.db",
        log_dir=tmp_path / "logs",
        image_cache_dir=tmp_path / "img_cache",
        timeshift_cache_dir=tmp_path / "ts_cache",
        default_downloads_dir=tmp_path / "downloads",
        assets_dir=PROJECT_ROOT / "assets",
        mpv_dll_dir=PROJECT_ROOT / "libs" / "mpv",
    )
    bridge = ApiBridge(
        paths=paths,
        source_manager=sm,
        media_service=ms,
        download_service=ds,
        image_cache=ic,
        headless_player=True,
        mpv_host=host,
    )
    return db, bridge


def test_category_counters_clean_css_and_edge_headless_rendering() -> None:
    """Valida que .cat-count não tem fundo roxo chapado/borda/pílula e usa tabular-nums alinhado à direita."""
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")

    # Contratos estáticos no CSS
    m_block = re.search(r"\.cat-count\s*\{([^}]*)\}", comp_css)
    assert m_block, "Regra .cat-count não encontrada em components.css"
    cat_block = m_block.group(1)
    assert "background: transparent;" in cat_block
    assert "border: none;" in cat_block
    assert "border-radius: 0;" in cat_block
    assert "font-variant-numeric: tabular-nums;" in cat_block
    assert "justify-content: flex-end;" in cat_block
    assert "var(--purple-bright)" not in cat_block
    assert ".cat-item.active .cat-count" in comp_css

    # Zero emojis Unicode no CSS
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(comp_css) is None

    # Renderização real em Microsoft Edge headless
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge não encontrado para verificação visual headless."

    probe_html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8" />
  <style>{theme_css}\n{comp_css}</style>
</head>
<body>
  <div class="cat-sidebar">
    <button type="button" class="cat-item active" id="cat-active">
      <span class="cat-name">Todas</span>
      <span class="cat-count" id="cnt-active">1.240</span>
    </button>
    <button type="button" class="cat-item" id="cat-normal">
      <span class="cat-name">Ação</span>
      <span class="cat-count" id="cnt-normal">84</span>
    </button>
    <button type="button" class="cat-item" id="cat-small">
      <span class="cat-name">Documentários</span>
      <span class="cat-count" id="cnt-small">12</span>
    </button>
  </div>
  <script>
    window.addEventListener("load", () => {{
      const read = (id) => {{
        const el = document.getElementById(id);
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        return {{
          bg: cs.backgroundColor,
          borderTopWidth: cs.borderTopWidth,
          borderRadius: cs.borderRadius,
          color: cs.color,
          fontVariantNumeric: cs.fontVariantNumeric,
          justifyContent: cs.justifyContent,
          textAlign: cs.textAlign,
          right: Math.round(r.right),
        }};
      }};
      const out = document.createElement("pre");
      out.id = "CAT_COUNT_RESULT";
      out.textContent = JSON.stringify({{
        active: read("cnt-active"),
        normal: read("cnt-normal"),
        small: read("cnt-small"),
      }});
      document.body.appendChild(out);
    }});
  </script>
</body>
</html>"""

    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_cat_count_"))
    try:
        p = tmp_dir / "cat_probe.html"
        p.write_text(probe_html, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1024,640",
                "--virtual-time-budget=3000",
                "--dump-dom",
                p.as_uri(),
            ],
            capture_output=True,
            timeout=25,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        m = re.search(r'<pre id="CAT_COUNT_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "CAT_COUNT_RESULT não encontrado no DOM do Edge headless."
        data = json.loads(m.group(1))

        for key in ("active", "normal", "small"):
            info = data[key]
            assert info["bg"] == "rgba(0, 0, 0, 0)", f"[{key}] fundo deveria ser transparente: {info}"
            assert info["borderTopWidth"] == "0px", f"[{key}] borda deveria ser 0px: {info}"
            assert info["borderRadius"] == "0px", f"[{key}] border-radius deveria ser 0px: {info}"
            assert info["fontVariantNumeric"] == "tabular-nums", f"[{key}] tabular-nums ausente: {info}"
            assert info["justifyContent"] in ("flex-end", "flow-end", "end"), f"[{key}] deveria alinhar à direita: {info}"

        # Destaque sutil no item ativo em relação ao item normal
        assert data["active"]["color"] != data["normal"]["color"]
        # Todos alinhados na mesma margem direita
        assert abs(data["active"]["right"] - data["normal"]["right"]) <= 1
        assert abs(data["normal"]["right"] - data["small"]["right"]) <= 1
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.mark.parametrize(
    ("aspect", "work_area"),
    [
        (16.0 / 9.0, (0, 0, 1920, 1040)),
        (2560.0 / 1080.0, (0, 0, 1920, 1040)),
        (21.0 / 9.0, (0, 0, 1920, 1040)),
        (4.0 / 3.0, (0, 0, 1920, 1040)),
        (16.0 / 9.0, (0, 0, 1366, 728)),
        (21.0 / 9.0, (0, 0, 1366, 728)),
        (4.0 / 3.0, (0, 0, 1366, 728)),
    ],
)
def test_compute_proportional_video_window_bounds_respects_chrome_and_limits(
    aspect: float,
    work_area: tuple[int, int, int, int],
) -> None:
    wl, wt, ww, wh = work_area
    frame_w, frame_h = 16, 39
    x, y, w, h = compute_proportional_video_window_bounds(
        wl,
        wt,
        ww,
        wh,
        aspect,
        sidebar_width=SIDEBAR_WIDTH_PX,
        topbar_height=TOPBAR_HEIGHT_PX,
        frame_width=frame_w,
        frame_height=frame_h,
    )

    assert w >= MIN_WINDOW_WIDTH
    assert h >= MIN_WINDOW_HEIGHT
    assert w <= ww
    assert h <= wh
    assert x >= wl and y >= wt
    assert x + w <= wl + ww
    assert y + h <= wt + wh

    vw = w - SIDEBAR_WIDTH_PX - frame_w
    vh = h - TOPBAR_HEIGHT_PX - frame_h
    assert vw > 0 and vh > 0

    # Quando não está travado nos limites mínimos da janela, o viewport acompanha o aspect ratio real (~1%)
    if w > MIN_WINDOW_WIDTH and h > MIN_WINDOW_HEIGHT:
        actual_ratio = vw / vh
        assert actual_ratio == pytest.approx(aspect, rel=0.02), (
            f"aspect={aspect:.3f}, work_area={work_area}, vw={vw}, vh={vh}, actual={actual_ratio:.3f}"
        )


def test_proportional_restore_invalid_aspect_falls_back_cleanly() -> None:
    x, y, w, h = compute_proportional_video_window_bounds(0, 0, 1920, 1040, 0.0)
    assert w >= MIN_WINDOW_WIDTH and h >= MIN_WINDOW_HEIGHT
    assert x >= 0 and y >= 0 and w <= 1920 and h <= 1040


def test_host_and_bridge_auto_fit_only_on_maximized_to_normal_with_active_video(tmp_path: Path) -> None:
    host = NativeMpvHost()
    form = _FakeForm(work_area=(0, 0, 1920, 1040), window_state="Maximized", width=1920, height=1040)
    panel = _FakePanel()
    host._native_form = form
    host._panel = panel
    host._last_window_state = "Maximized"

    db, bridge = _make_bridge(tmp_path, host=host)
    try:
        assert bridge.engine is not None

        # 1) Vídeo 16:9 ativo em modo janela/maximizado: transição Maximized -> Normal aplica auto-ajuste
        bridge.set_video_viewport(SIDEBAR_WIDTH_PX, TOPBAR_HEIGHT_PX, 1684, 974, True, 1.0)
        bridge.engine._on_video_params("video-params", {"w": 1920, "h": 1080})

        form.WindowState = "Normal"
        host.notify_window_resized()
        assert len(form.bounds_assignments) == 1
        _x, _y, w16, h16 = _bounds_tuple(form.Bounds)
        vw16 = w16 - SIDEBAR_WIDTH_PX - form._frame_w
        vh16 = h16 - TOPBAR_HEIGHT_PX - form._frame_h
        assert (vw16 / vh16) == pytest.approx(16.0 / 9.0, rel=0.02)

        # 2) Usuário redimensiona manualmente (Normal -> Normal): NUNCA sobrescreve
        form.Bounds = (100, 80, 1200, 760)
        form.bounds_assignments.clear()
        host.notify_window_resized()
        assert form.bounds_assignments == []
        assert _bounds_tuple(form.Bounds) == (100, 80, 1200, 760)

        # 3) Vídeo 21:9 cinema: volta para Maximized e restaura -> janela fica mais larga proporcionalmente
        form.WindowState = "Maximized"
        host.notify_window_resized()
        assert form.bounds_assignments == []
        bridge.engine._on_video_params("video-params", {"w": 2560, "h": 1080})
        form.WindowState = "Normal"
        host.notify_window_resized()
        assert len(form.bounds_assignments) == 1
        _x, _y, w21, h21 = _bounds_tuple(form.Bounds)
        vw21 = w21 - SIDEBAR_WIDTH_PX - form._frame_w
        vh21 = h21 - TOPBAR_HEIGHT_PX - form._frame_h
        assert w21 >= MIN_WINDOW_WIDTH and h21 >= MIN_WINDOW_HEIGHT
        assert (vw21 / vh21) == pytest.approx(2560.0 / 1080.0, rel=0.02)

        # 4) Em modo 4:3 explícito (override no player): Maximized -> Normal respeita 4:3
        form.bounds_assignments.clear()
        form.WindowState = "Maximized"
        host.notify_window_resized()
        bridge.set_aspect_ratio("4:3")
        form.WindowState = "Normal"
        host.notify_window_resized()
        assert len(form.bounds_assignments) == 1
        _x, _y, w43, h43 = _bounds_tuple(form.Bounds)
        vw43 = w43 - SIDEBAR_WIDTH_PX - form._frame_w
        vh43 = h43 - TOPBAR_HEIGHT_PX - form._frame_h
        assert (vw43 / vh43) == pytest.approx(4.0 / 3.0, rel=0.02)

        # 5) Em tela cheia (is_fullscreen=True): NÃO aplica auto-ajuste
        form.bounds_assignments.clear()
        form.is_fullscreen = True
        form.WindowState = "Maximized"
        host.notify_window_resized()
        form.WindowState = "Normal"
        host.notify_window_resized()
        assert form.bounds_assignments == []
        form.is_fullscreen = False

        # 6) Com player inativo (visible=False): NÃO aplica auto-ajuste
        bridge.set_video_viewport(0, 0, 0, 0, False, 1.0)
        form.bounds_assignments.clear()
        form.WindowState = "Maximized"
        host.notify_window_resized()
        form.WindowState = "Normal"
        host.notify_window_resized()
        assert form.bounds_assignments == []
    finally:
        bridge.shutdown()
        db.close()
