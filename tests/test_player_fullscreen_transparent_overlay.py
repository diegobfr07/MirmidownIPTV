"""Testes de regressão do modo tela cheia sobre WebView2 transparente + libmpv.

Garante que:
1. Em modo janela E em modo tela cheia, #view-player e #video-viewport permanecem 100% transparentes
   (rgba(0, 0, 0, 0)) para não tampar o Panel do libmpv que fica atrás do WebView2.
2. #player-header e #player-controls flutuam transparentes sobre o vídeo em tela cheia (mesmo gradiente
   suave até transparent e sem linha divisória sólida), preservando o menu translúcido da engrenagem.
3. No Win32 host (NativeMpvHost) e ApiBridge.toggle_fullscreen:
   - Resize em tela cheia em modo WebView2 transparente NUNCA recorta panel.Region com hud_insets.
   - toggle_fullscreen mantém panel.Visible, panel.SendToBack(), webview.BringToFront() e
     DefaultBackgroundColor transparente, além de expandir o painel ao ClientSize em tela cheia.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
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
        self.bounds_history: list[tuple[int, int, int, int]] = []
        self.calls: list[str] = []

    def SetBounds(self, x: int, y: int, w: int, h: int) -> None:
        self.bounds = (x, y, w, h)
        self.bounds_history.append((x, y, w, h))
        self.calls.append("SetBounds")

    def SendToBack(self) -> None:
        self.calls.append("SendToBack")

    def BringToFront(self) -> None:
        self.calls.append("BringToFront")


class _FakeWebView:
    def __init__(self) -> None:
        self.IsDisposed = False
        self.DefaultBackgroundColor: Any = "InitialOpaque"
        self.calls: list[str] = []

    def BringToFront(self) -> None:
        self.calls.append("BringToFront")


class _FakeForm:
    def __init__(self, width: int = 1360, height: int = 820) -> None:
        self.InvokeRequired = False
        self.IsDisposed = False
        self.is_fullscreen = False
        self.ClientSize = _FakeSize(width, height)


class _FakeWindow:
    def __init__(self, form: _FakeForm, host: NativeMpvHost) -> None:
        self.native = form
        self._host = host
        self.toggle_calls = 0

    def toggle_fullscreen(self) -> None:
        self.toggle_calls += 1
        self.native.is_fullscreen = not self.native.is_fullscreen
        if self.native.is_fullscreen:
            self.native.ClientSize = _FakeSize(1920, 1080)
        else:
            self.native.ClientSize = _FakeSize(1360, 820)
        # Simula evento nativo Form.Resize disparado durante toggle_fullscreen do pywebview
        self._host.notify_window_resized()


def _make_bridge(tmp_path: Path, host: NativeMpvHost) -> tuple[Database, ApiBridge]:
    db = Database(tmp_path / "fs_overlay.db")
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
        db_path=tmp_path / "fs_overlay.db",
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


def test_fullscreen_css_and_real_edge_headless_transparent_video_and_floating_hud() -> None:
    """Reproduz e valida no Edge headless real que tela cheia mantém vídeo 100% transparente e HUD flutuante."""
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")

    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge não encontrado para verificação headless real."

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("/assets/logo_mirmidown.png", (PROJECT_ROOT / "assets" / "logo_mirmidown.png").as_uri())
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    probe = (
        "<script>"
        + """
      // Em Edge --headless --disable-gpu não há compositor vsync real; garante rAF determinístico no probe
      window.requestAnimationFrame = (cb) => setTimeout(() => cb(performance.now()), 16);
    """
        + icons_js
        + "</script><script>"
        + """
      let fsState = false;
      const viewportCalls = [];
      window.MirmidownApp = {
        activatePlayerView() {
          document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
          document.getElementById("view-player")?.classList.add("active");
        },
        showToast() {},
        navigate() {},
      };
      window.MirmidownApi = {
        set_video_viewport: async (x, y, w, h, vis, dpr) => {
          viewportCalls.push({ x: Math.round(x), y: Math.round(y), w: Math.round(w), h: Math.round(h), vis, dpr });
          return { ok: true };
        },
        set_fullscreen_hud_insets: async () => ({ ok: true }),
        toggle_fullscreen: async (force) => {
          fsState = force === undefined || force === null ? !fsState : Boolean(force);
          return { ok: true, fullscreen: fsState };
        },
        play_item: async (id) => ({ ok: true, is_live: false, item: { id, title: "Filme Teste 4K", media_type: "movie" } }),
        stop_playback: async () => ({ ok: true }),
        open_native_player_menu: async () => ({ ok: true, native: false, opened: false, toggled_closed: false, use_html_overlay: true }),
        close_native_player_menu: async () => ({ ok: true, closed: true }),
        get_player_menu_options: async () => ({
          tracks: [
            { track_id: 1, track_type: "audio", label: "Português", selected: true },
            { track_id: 1, track_type: "sub", label: "PT-BR", selected: false },
          ],
          aspect: "auto",
        }),
        get_player_state: async () => ({
          state: "playing",
          core_idle: false,
          is_live: false,
          seekable: true,
          position: 12,
          duration: 600,
          paused: false,
          muted: false,
          volume: 80,
          fullscreen: fsState,
          transparent_overlay: true,
          tracks: [
            { track_id: 1, track_type: "audio", label: "Português", selected: true },
            { track_id: 1, track_type: "sub", label: "PT-BR", selected: false },
          ],
          aspect: "auto",
          native_popup_open: false,
          active_menu_kind: null,
        }),
      };
    """
        + "</script><script>"
        + player_js
        + "</script><script>"
        + """
      function snapshotMode() {
        const htmlCs = getComputedStyle(document.documentElement);
        const bodyCs = getComputedStyle(document.body);
        const shellCs = getComputedStyle(document.getElementById("app-shell"));
        const mainColCs = getComputedStyle(document.querySelector(".main-column"));
        const viewsHostCs = getComputedStyle(document.getElementById("views"));
        const viewEl = document.getElementById("view-player");
        const viewCs = getComputedStyle(viewEl);
        const vpEl = document.getElementById("video-viewport");
        const vpCs = getComputedStyle(vpEl);
        const hdrEl = document.getElementById("player-header");
        const hdrCs = getComputedStyle(hdrEl);
        const ctrlsEl = document.getElementById("player-controls");
        const ctrlsCs = getComputedStyle(ctrlsEl);
        const popEl = document.getElementById("player-settings-popover");
        const popCs = getComputedStyle(popEl);
        const viewRect = viewEl.getBoundingClientRect();
        const vpRect = vpEl.getBoundingClientRect();
        const popRect = popEl.getBoundingClientRect();
        return {
          htmlBg: htmlCs.backgroundColor,
          bodyBg: bodyCs.backgroundColor,
          shellBg: shellCs.backgroundColor,
          mainColBg: mainColCs.backgroundColor,
          viewsHostBg: viewsHostCs.backgroundColor,
          viewBg: viewCs.backgroundColor,
          vpBg: vpCs.backgroundColor,
          viewRect: { left: Math.round(viewRect.left), top: Math.round(viewRect.top), width: Math.round(viewRect.width), height: Math.round(viewRect.height) },
          vpRect: { left: Math.round(vpRect.left), top: Math.round(vpRect.top), width: Math.round(vpRect.width), height: Math.round(vpRect.height) },
          headerPos: hdrCs.position,
          headerBgImage: hdrCs.backgroundImage,
          headerBorderBottomWidth: hdrCs.borderBottomWidth,
          headerBackdropFilter: hdrCs.backdropFilter,
          controlsPos: ctrlsCs.position,
          controlsBgImage: ctrlsCs.backgroundImage,
          controlsBorderTopWidth: ctrlsCs.borderTopWidth,
          controlsBackdropFilter: ctrlsCs.backdropFilter,
          popoverHidden: popEl.classList.contains("hidden"),
          popoverBackdropFilter: popCs.backdropFilter,
          popoverBg: popCs.backgroundColor,
          popoverRect: { left: Math.round(popRect.left), top: Math.round(popRect.top), right: Math.round(popRect.right), bottom: Math.round(popRect.bottom) },
        };
      }

      window.addEventListener("load", async () => {
        try {
          window.MirmidownIcons.hydrate(document);
          const splash = document.getElementById("boot-splash");
          if (splash) splash.style.display = "none";
          window.MirmidownPlayer.init();

          await window.MirmidownPlayer.openItem(1, "movies");
          await new Promise((r) => setTimeout(r, 120));

          // Abre menu da engrenagem no modo janela
          document.getElementById("player-settings-btn").dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 40));
          const windowed = snapshotMode();
          // Fecha popover antes de entrar em tela cheia
          document.getElementById("player-settings-btn").dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 40));

          // Entra em tela cheia pelo botão real do player
          document.getElementById("player-fs-btn").click();
          await new Promise((r) => setTimeout(r, 80));
          // Abre menu da engrenagem em tela cheia
          document.getElementById("player-settings-btn").dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
          await new Promise((r) => setTimeout(r, 40));
          const fullscreen = snapshotMode();

          // Sai de tela cheia e confirma restauração do modo janela
          document.getElementById("player-fs-btn").click();
          await new Promise((r) => setTimeout(r, 80));
          const restored = snapshotMode();

          // Encerra player (para setInterval antes do dump-dom)
          await window.MirmidownPlayer.closePlayer(false);

          const out = document.createElement("pre");
          out.id = "FS_OVERLAY_RESULT";
          out.textContent = JSON.stringify({
            innerWidth: window.innerWidth,
            innerHeight: window.innerHeight,
            windowed,
            fullscreen,
            restored,
            lastViewportCall: viewportCalls[viewportCalls.length - 1] || null,
            viewportCalls,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "FS_OVERLAY_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    """
        + "</script>"
    )
    inlined = inlined.replace("</body>", probe + "</body>")

    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_fs_overlay_"))
    try:
        p = tmp_dir / "fs_probe.html"
        p.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                p.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        stderr_txt = proc.stderr.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="FS_OVERLAY_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error in fullscreen probe: {err_m.group(1)}"
        m = re.search(r'<pre id="FS_OVERLAY_RESULT">(.*?)</pre>', dom, re.S)
        assert m, f"FS_OVERLAY_RESULT not found.\nDOM tail:\n{dom[-800:]}\nSTDERR:\n{stderr_txt[-500:]}"
        data = json.loads(m.group(1))

        win_snap = data["windowed"]
        fs_snap = data["fullscreen"]
        res_snap = data["restored"]

        # 1) Em MODO JANELA e MODO TELA CHEIA, TODA a cadeia de containers do vídeo deve ser 100% transparente
        for mode_name, snap in (("windowed", win_snap), ("fullscreen", fs_snap), ("restored", res_snap)):
            for key in ("htmlBg", "bodyBg", "shellBg", "mainColBg", "viewsHostBg", "viewBg", "vpBg"):
                assert snap[key] == "rgba(0, 0, 0, 0)", (
                    f"[{mode_name}] {key} pintou fundo opaco {snap[key]!r}, tampando o libmpv atrás do WebView2!"
                )

        # 2) Em TELA CHEIA, #view-player e #video-viewport ocupam 100% da janela (0, 0, innerWidth, innerHeight)
        iw = data["innerWidth"]
        ih = data["innerHeight"]
        assert iw > 600 and ih > 400
        assert fs_snap["viewRect"] == {"left": 0, "top": 0, "width": iw, "height": ih}
        assert fs_snap["vpRect"] == {"left": 0, "top": 0, "width": iw, "height": ih}
        assert any(
            c["x"] == 0 and c["y"] == 0 and c["w"] == iw and c["h"] == ih and c["vis"] is True
            for c in data["viewportCalls"]
        ), f"set_video_viewport em tela cheia não foi enviado em (0, 0, {iw}, {ih}): {data['viewportCalls']}"

        # 3) Em TELA CHEIA, #player-header e #player-controls flutuam transparentes igual ao modo janela:
        #    gradiente suave terminando em transparent (rgba(0, 0, 0, 0)), sem linha divisória sólida nem backdrop-filter na barra
        assert fs_snap["headerPos"] == "fixed"
        assert fs_snap["controlsPos"] == "fixed"
        assert fs_snap["headerBgImage"] == win_snap["headerBgImage"], (
            f"Header em tela cheia diverge do modo janela: fs={fs_snap['headerBgImage']!r} vs win={win_snap['headerBgImage']!r}"
        )
        assert fs_snap["controlsBgImage"] == win_snap["controlsBgImage"], (
            f"Controls em tela cheia diverge do modo janela: fs={fs_snap['controlsBgImage']!r} vs win={win_snap['controlsBgImage']!r}"
        )
        assert "rgba(0, 0, 0, 0)" in fs_snap["headerBgImage"]
        assert "rgba(0, 0, 0, 0)" in fs_snap["controlsBgImage"]
        assert fs_snap["headerBorderBottomWidth"] == "0px", f"Linha divisória no header em tela cheia: {fs_snap}"
        assert fs_snap["controlsBorderTopWidth"] == "0px", f"Linha divisória nos controles em tela cheia: {fs_snap}"
        assert fs_snap["headerBackdropFilter"] == "none", f"Header em tela cheia não deve ter backdrop-filter sólido: {fs_snap}"
        assert fs_snap["controlsBackdropFilter"] == "none", f"Controls em tela cheia não deve ter backdrop-filter sólido: {fs_snap}"

        # 4) Menu translúcido da engrenagem continua funcionando tanto no modo janela quanto em tela cheia
        assert win_snap["popoverHidden"] is False
        assert "blur(" in win_snap["popoverBackdropFilter"]
        assert fs_snap["popoverHidden"] is False
        assert "blur(" in fs_snap["popoverBackdropFilter"]
        assert fs_snap["popoverRect"]["top"] >= 0 and fs_snap["popoverRect"]["right"] <= iw

        # 5) Sair de tela cheia restaura geometria de modo janela (com sidebar 236px visível)
        assert res_snap["vpRect"]["left"] == 236
        assert res_snap["headerPos"] == "absolute"
        assert res_snap["controlsPos"] == "absolute"

        # 6) Contrato CSS: ::backdrop nativo também deve ser transparente caso :fullscreen seja acionado
        assert ":fullscreen::backdrop" in comp_css
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_minimalist_jellyfin_youtube_player_hud_layout_and_static_controls_in_edge_headless() -> None:
    """Valida em Edge headless real o redesign minimalista e estático das barras superior e inferior do player."""
    html = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (PROJECT_ROOT / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    comp_css = (PROJECT_ROOT / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (PROJECT_ROOT / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    player_js = (PROJECT_ROOT / "web" / "js" / "player.js").read_text(encoding="utf-8")

    # 1) Contratos estruturais HTML: sem botão Parar, sem textos -10s/+10s/Voltar/Favoritar/Tela cheia nos ícones puros
    assert 'id="player-stop-btn"' not in html
    header_html = html[html.index('id="player-header"') : html.index('id="player-status-bar"')]
    controls_html = html[html.index('id="player-controls"') : html.index("</section>", html.index('id="player-controls"'))]
    assert 'id="player-fs-btn"' not in header_html
    assert 'id="player-fs-btn"' in controls_html
    assert 'id="player-fav-btn"' in header_html
    assert ">Voltar<" not in header_html
    assert ">Favoritar<" not in header_html
    assert ">-10s<" not in controls_html
    assert ">+10s<" not in controls_html
    assert ">Parar<" not in controls_html

    # Zero emojis Unicode nos arquivos alterados
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(comp_css) is None
    assert emoji_re.search(player_js) is None

    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge não encontrado para verificação headless real."

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("/assets/logo_mirmidown.png", (PROJECT_ROOT / "assets" / "logo_mirmidown.png").as_uri())
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{comp_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    probe = (
        "<script>"
        + """
      window.requestAnimationFrame = (cb) => setTimeout(() => cb(performance.now()), 16);
    """
        + icons_js
        + "</script><script>"
        + """
      let liveMode = false;
      let pausedState = false;
      let favState = false;
      window.MirmidownApp = {
        activatePlayerView() {
          document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
          document.getElementById("view-player")?.classList.add("active");
        },
        showToast() {},
        syncFavoriteAcrossDOM() {},
        navigate() {},
      };
      window.MirmidownApi = {
        set_video_viewport: async () => ({ ok: true }),
        set_fullscreen_hud_insets: async () => ({ ok: true }),
        toggle_fullscreen: async () => ({ ok: true, fullscreen: false }),
        toggle_pause: async () => { pausedState = !pausedState; return { ok: true, paused: pausedState }; },
        toggle_favorite: async () => { favState = !favState; return { ok: true, is_favorite: favState }; },
        set_volume: async () => ({ ok: true }),
        toggle_mute: async () => ({ ok: true, muted: false }),
        play_item: async (id) => ({
          ok: true,
          is_live: liveMode,
          item: { id, title: liveMode ? "CNN Brasil HD" : "Interstellar", media_type: liveMode ? "live" : "movie", is_favorite: favState },
        }),
        stop_playback: async () => ({ ok: true }),
        open_native_player_menu: async () => ({ ok: true, native: false, opened: false, toggled_closed: false, use_html_overlay: true }),
        close_native_player_menu: async () => ({ ok: true, closed: true }),
        get_player_menu_options: async () => ({ tracks: [], aspect: "auto" }),
        get_player_state: async () => ({
          state: "playing",
          core_idle: false,
          is_live: liveMode,
          media_kind: liveMode ? "live" : "vod",
          seekable: true,
          timeshift_enabled: true,
          timeshift_start: 0,
          timeshift_end: 120,
          position: liveMode ? 120 : 45,
          duration: liveMode ? 0 : 7200,
          paused: pausedState,
          muted: false,
          volume: 80,
          fullscreen: false,
          transparent_overlay: true,
          video_width: 1920,
          video_height: 1080,
          video_resolution: "1080p",
          tracks: [],
          aspect: "auto",
          native_popup_open: false,
          active_menu_kind: null,
        }),
      };
    """
        + "</script><script>"
        + player_js
        + "</script><script>"
        + """
      function rectOf(id) {
        const el = document.getElementById(id);
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return { left: Math.round(r.left), right: Math.round(r.right), top: Math.round(r.top), bottom: Math.round(r.bottom), width: Math.round(r.width), height: Math.round(r.height) };
      }
      function iconStyle(id) {
        const el = document.getElementById(id);
        const cs = getComputedStyle(el);
        return {
          text: (el.textContent || "").trim(),
          bg: cs.backgroundColor,
          bgImage: cs.backgroundImage,
          borderWidth: cs.borderTopWidth,
          hasSvg: Boolean(el.querySelector("svg")),
          width: Math.round(el.getBoundingClientRect().width),
          height: Math.round(el.getBoundingClientRect().height),
        };
      }

      window.addEventListener("load", async () => {
        try {
          window.MirmidownIcons.hydrate(document);
          const splash = document.getElementById("boot-splash");
          if (splash) splash.style.display = "none";
          window.MirmidownPlayer.init();

          // 1) VOD mode
          liveMode = false;
          await window.MirmidownPlayer.openItem(1, "movies");
          await new Promise((r) => setTimeout(r, 320));

          const vodLivePillHidden = document.getElementById("btn-back-to-live").classList.contains("hidden");
          const playPlaying = iconStyle("player-play-pause-btn");
          // Toggle pause -> ícone muda de pause para play, sem texto
          document.getElementById("player-play-pause-btn").click();
          await new Promise((r) => setTimeout(r, 60));
          const playPaused = iconStyle("player-play-pause-btn");
          const playPausedHasClass = document.getElementById("player-play-pause-btn").classList.contains("is-paused");
          // Favoritar -> ícone estrela preenchida, sem texto
          document.getElementById("player-fav-btn").click();
          await new Promise((r) => setTimeout(r, 60));
          const favActive = iconStyle("player-fav-btn");
          const favHasClass = document.getElementById("player-fav-btn").classList.contains("is-favorited");

          const secondaryIcons = {
            back: iconStyle("player-back-btn"),
            fav: favActive,
            seekBack: iconStyle("player-seek-back-btn"),
            seekFwd: iconStyle("player-seek-fwd-btn"),
            mute: iconStyle("player-mute-btn"),
            gear: iconStyle("player-settings-btn"),
            fs: iconStyle("player-fs-btn"),
          };

          // 2) Live mode -> indicador Ao vivo limpo sem borda e à direita de >>
          liveMode = true;
          pausedState = false;
          await window.MirmidownPlayer.openItem(2, "live");
          await new Promise((r) => setTimeout(r, 320));
          const livePillEl = document.getElementById("btn-back-to-live");
          const liveDotEl = livePillEl.querySelector(".live-edge-dot");
          const livePillHidden = livePillEl.classList.contains("hidden");
          const livePillIsNow = livePillEl.classList.contains("is-live-now");
          const liveNowStyle = {
            borderTop: getComputedStyle(livePillEl).borderTopWidth,
            bg: getComputedStyle(livePillEl).backgroundColor,
            dotAnim: getComputedStyle(liveDotEl).animationName,
          };
          // Alterna temporariamente para estado atrasado no timeshift (.is-behind-live)
          livePillEl.classList.remove("is-live-now");
          livePillEl.classList.add("is-behind-live");
          const liveBehindStyle = {
            borderTop: getComputedStyle(livePillEl).borderTopWidth,
            bg: getComputedStyle(livePillEl).backgroundColor,
            dotAnim: getComputedStyle(liveDotEl).animationName,
          };
          livePillEl.classList.remove("is-behind-live");
          livePillEl.classList.add("is-live-now");

          const rects = {
            back: rectOf("player-back-btn"),
            title: rectOf("player-title"),
            resBadge: rectOf("player-resolution-badge"),
            fav: rectOf("player-fav-btn"),
            seekBack: rectOf("player-seek-back-btn"),
            playPause: rectOf("player-play-pause-btn"),
            seekFwd: rectOf("player-seek-fwd-btn"),
            livePill: rectOf("btn-back-to-live"),
            mute: rectOf("player-mute-btn"),
            volSlider: rectOf("player-volume-slider"),
            gear: rectOf("player-settings-btn"),
            fs: rectOf("player-fs-btn"),
          };

          await window.MirmidownPlayer.closePlayer(false);

          const out = document.createElement("pre");
          out.id = "HUD_REDESIGN_RESULT";
          out.textContent = JSON.stringify({
            hasStopBtn: Boolean(document.getElementById("player-stop-btn")),
            vodLivePillHidden,
            livePillHidden,
            livePillIsNow,
            liveNowStyle,
            liveBehindStyle,
            playPlaying,
            playPaused,
            playPausedHasClass,
            favHasClass,
            secondaryIcons,
            rects,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "HUD_REDESIGN_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    """
        + "</script>"
    )
    inlined = inlined.replace("</body>", probe + "</body>")

    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_hud_redesign_"))
    try:
        p = tmp_dir / "hud_probe.html"
        p.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                p.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        stderr_txt = proc.stderr.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="HUD_REDESIGN_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error in HUD redesign probe: {err_m.group(1)}"
        m = re.search(r'<pre id="HUD_REDESIGN_RESULT">(.*?)</pre>', dom, re.S)
        assert m, f"HUD_REDESIGN_RESULT not found.\nDOM tail:\n{dom[-800:]}\nSTDERR:\n{stderr_txt[-500:]}"
        data = json.loads(m.group(1))

        # Sem botão Parar
        assert data["hasStopBtn"] is False

        # Ao vivo oculto em VOD e visível (limpo, sem borda) em Live
        assert data["vodLivePillHidden"] is True
        assert data["livePillHidden"] is False
        assert data["livePillIsNow"] is True
        assert data["liveNowStyle"] == {
            "borderTop": "0px",
            "bg": "rgba(0, 0, 0, 0)",
            "dotAnim": "livePulse",
        }
        assert data["liveBehindStyle"] == {
            "borderTop": "0px",
            "bg": "rgba(0, 0, 0, 0)",
            "dotAnim": "none",
        }

        # Todos os ícones secundários: SVG puro, zero texto, fundo transparente e sem borda
        for name, info in data["secondaryIcons"].items():
            assert info["hasSvg"] is True, f"Ícone {name} sem SVG"
            assert info["text"] == "", f"Ícone {name} não deveria ter texto: {info['text']!r}"
            assert info["bg"] == "rgba(0, 0, 0, 0)", f"Ícone {name} com fundo sólido: {info['bg']!r}"
            assert info["borderWidth"] == "0px", f"Ícone {name} com borda visível: {info['borderWidth']!r}"
        assert data["favHasClass"] is True

        # Play/Pause central: destaque roxo preenchido, ícone puro dinâmico (pause -> play)
        assert data["playPlaying"]["text"] == ""
        assert data["playPlaying"]["hasSvg"] is True
        assert "linear-gradient" in data["playPlaying"]["bgImage"]
        assert data["playPaused"]["text"] == ""
        assert data["playPausedHasClass"] is True

        # Ordem horizontal exata na barra superior: ← < Título < Badge resolução < Estrela Favoritar
        r = data["rects"]
        assert r["back"]["right"] <= r["title"]["left"] + 2
        assert r["title"]["right"] <= r["resBadge"]["left"] + 2
        assert r["resBadge"]["right"] < r["fav"]["left"]

        # Ordem horizontal exata no grupo esquerdo inferior: << < Play/Pause < >> < Ao vivo
        assert r["seekBack"]["right"] <= r["playPause"]["left"] + 2
        assert r["playPause"]["right"] <= r["seekFwd"]["left"] + 2
        assert r["seekFwd"]["right"] <= r["livePill"]["left"] + 2

        # Ordem horizontal exata no grupo direito inferior (estático): Alto-falante < Volume fixo visível < Engrenagem < Tela cheia
        assert r["livePill"]["right"] < r["mute"]["left"]
        assert r["volSlider"]["width"] >= 70, f"Slider de volume deve ficar sempre visível e estático: {r['volSlider']}"
        assert r["mute"]["right"] <= r["volSlider"]["left"] + 2
        assert r["volSlider"]["right"] <= r["gear"]["left"] + 2
        assert r["gear"]["right"] <= r["fs"]["left"] + 2
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_win32_host_and_bridge_toggle_fullscreen_preserve_transparent_overlay_and_no_region_clip(tmp_path: Path) -> None:
    """Garante que toggle_fullscreen e Resize em modo WebView2 transparente preservam Z-order, transparência, bounds e Region=None."""
    host = NativeMpvHost()
    form = _FakeForm(1360, 820)
    panel = _FakePanel()
    webview = _FakeWebView()
    host._native_form = form
    host._panel = panel
    host._webview = webview
    host._transparent_webview_mode = True

    db, bridge = _make_bridge(tmp_path, host=host)
    try:
        fake_win = _FakeWindow(form, host)
        bridge._window = fake_win

        # 1) Modo janela: viewport ao lado da sidebar (236, 0, 1124, 820)
        bridge.set_video_viewport(236, 0, 1124, 820, True, 1.0)
        assert panel.Visible is True
        assert panel.bounds == (236, 0, 1124, 820)
        assert panel.Region is None
        assert "SendToBack" in panel.calls
        assert "BringToFront" not in panel.calls
        assert "BringToFront" in webview.calls

        # 2) Simula insets registrados (como player.js faz) + entrada em tela cheia via ApiBridge.toggle_fullscreen
        panel.calls.clear()
        webview.calls.clear()
        bridge.set_fullscreen_hud_insets(56, 108, 1.0)
        assert panel.Region is None

        res_enter = bridge.toggle_fullscreen(True)
        assert res_enter == {"ok": True, "fullscreen": True}
        assert fake_win.toggle_calls == 1
        assert panel.Visible is True
        assert panel.bounds == (0, 0, 1920, 1080), f"Painel libmpv não expandiu para ClientSize em tela cheia: {panel.bounds}"
        assert panel.Region is None, "panel.Region NÃO pode ser recortado em modo WebView2 transparente durante tela cheia!"
        assert "SendToBack" in panel.calls
        assert "BringToFront" not in panel.calls
        assert "BringToFront" in webview.calls

        # 3) Novo evento de Resize já em tela cheia (com hud_insets > 0) continua SEM recortar panel.Region
        #    e até limpa uma Region residual caso exista
        class _DummyRegion:
            def __init__(self) -> None:
                self.disposed = False

            def Dispose(self) -> None:
                self.disposed = True

        stale_rgn = _DummyRegion()
        panel.Region = stale_rgn
        panel.calls.clear()
        webview.calls.clear()
        host.notify_window_resized()
        assert panel.bounds == (0, 0, 1920, 1080)
        assert panel.Region is None, "notify_window_resized recortou ou não limpou panel.Region em modo WebView2 transparente!"
        assert stale_rgn.disposed is True
        assert "SendToBack" in panel.calls
        assert "BringToFront" not in panel.calls
        assert "BringToFront" in webview.calls

        # 4) Sai de tela cheia -> mantém visibilidade, Z-order transparente e Region=None
        panel.calls.clear()
        webview.calls.clear()
        res_exit = bridge.toggle_fullscreen(False)
        assert res_exit == {"ok": True, "fullscreen": False}
        assert fake_win.toggle_calls == 2
        assert panel.Visible is True
        assert panel.Region is None
        assert "SendToBack" in panel.calls
        assert "BringToFront" not in panel.calls
        assert "BringToFront" in webview.calls
    finally:
        bridge.shutdown()
        db.close()
