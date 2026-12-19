"""Testes de priorizacao explicita de resolucao maxima (hls-bitrate=max) e selo de resolucao real no player."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from app.services.playback_service import (
    PlaybackEngine,
    format_video_resolution_label,
    select_highest_quality_video_track,
)


class _FakeMpvPlayer(dict):
    """Mock leve de mpv.MPV para inspecionar hls-bitrate='max' e selecao automatica de faixa vid."""

    def __init__(self) -> None:
        super().__init__()
        self.vid: Any = "auto"
        self.pause: bool = False
        self.user_agent: str = ""
        self.referrer: str = ""
        self.played_urls: list[str] = []

    def play(self, url: str) -> None:
        self.played_urls.append(url)


def test_format_video_resolution_label_all_tiers() -> None:
    assert format_video_resolution_label(0, 0) == ""
    assert format_video_resolution_label(3840, 2160) == "4K"
    assert format_video_resolution_label(4096, 2160) == "4K"
    assert format_video_resolution_label(1920, 1080) == "1080p"
    assert format_video_resolution_label(1280, 720) == "720p"
    assert format_video_resolution_label(854, 480) == "480p"
    assert format_video_resolution_label(640, 360) == "SD"
    assert format_video_resolution_label(426, 240) == "SD"


def test_select_highest_quality_video_track_by_area_and_bitrate() -> None:
    # 1) Multiplas faixas -> escolhe maior area (1920x1080) e maior bitrate
    tracks = [
        {"id": 1, "type": "video", "demux-w": 1280, "demux-h": 720, "demux-bitrate": 2500000, "selected": True},
        {"id": 2, "type": "video", "demux-w": 1920, "demux-h": 1080, "demux-bitrate": 4000000, "selected": False},
        {"id": 3, "type": "video", "demux-w": 1920, "demux-h": 1080, "demux-bitrate": 8500000, "selected": False},
        {"id": 4, "type": "video", "demux-w": 3840, "demux-h": 2160, "albumart": True, "selected": False},
        {"id": 5, "type": "audio", "lang": "por", "selected": True},
    ]
    assert select_highest_quality_video_track(tracks) == 3

    # 2) Se a faixa maxima ja estiver selecionada -> retorna None (sem troca redundante)
    tracks[0]["selected"] = False
    tracks[2]["selected"] = True
    assert select_highest_quality_video_track(tracks) is None

    # 3) Apenas 1 faixa de video -> retorna None
    single = [{"id": 1, "type": "video", "demux-w": 1280, "demux-h": 720, "selected": True}]
    assert select_highest_quality_video_track(single) is None


def test_playback_engine_enforces_hls_bitrate_max_auto_switches_vid_and_exposes_resolution() -> None:
    engine = PlaybackEngine(headless=True, use_async_queue=False)
    try:
        fake_mpv = _FakeMpvPlayer()
        engine._mpv = fake_mpv
        engine._available = True

        # Ao chamar play(), deve aplicar hls-bitrate="max" explicitamente antes de abrir o stream
        engine.play("http://iptv.example.com/live/channel.m3u8", is_live=True)
        assert fake_mpv.get("hls-bitrate") == "max"
        assert fake_mpv.played_urls == ["http://iptv.example.com/live/channel.m3u8"]

        # Ao receber track-list com 720p selecionada e 4K disponivel -> seleciona automaticamente vid=2 (4K)
        engine._on_track_list(
            "track-list",
            [
                {"id": 1, "type": "video", "demux-w": 1280, "demux-h": 720, "demux-bitrate": 2000000, "selected": True},
                {"id": 2, "type": "video", "demux-w": 3840, "demux-h": 2160, "demux-bitrate": 16000000, "selected": False},
                {"id": 3, "type": "audio", "lang": "por", "selected": True},
            ],
        )
        assert fake_mpv.vid == 2
        snap1 = engine.get_cached_state()
        assert snap1["video_width"] == 1280
        assert snap1["video_height"] == 720
        assert snap1["video_resolution"] == "720p"

        # Apos troca para 4K, video-params atualiza estado para 3840x2160 -> "4K"
        engine._on_video_params("video-params", {"w": 3840, "h": 2160})
        snap2 = engine.get_cached_state()
        assert snap2["video_width"] == 3840
        assert snap2["video_height"] == 2160
        assert snap2["video_resolution"] == "4K"

        # Se usuario marcou escolha manual (_manual_vid_selected=True), nao sobrescreve
        engine._manual_vid_selected = True
        fake_mpv.vid = 1
        engine._auto_selected_vid = None
        engine._on_track_list(
            "track-list",
            [
                {"id": 1, "type": "video", "demux-w": 1280, "demux-h": 720, "demux-bitrate": 2000000, "selected": True},
                {"id": 2, "type": "video", "demux-w": 1920, "demux-h": 1080, "demux-bitrate": 6000000, "selected": False},
            ],
        )
        assert fake_mpv.vid == 1
    finally:
        engine.shutdown()


def test_resolution_badge_frontend_contracts_and_shielding() -> None:
    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    player_js = (root / "web" / "js" / "player.js").read_text(encoding="utf-8")
    playback_src = (root / "app" / "services" / "playback_service.py").read_text(encoding="utf-8")

    # 1. hls-bitrate=max explicito na inicializacao e no play
    assert '"hls_bitrate": "max"' in playback_src
    assert 'player["hls-bitrate"] = "max"' in playback_src
    assert 'observe_property("video-params"' in playback_src

    # 2. Badge discreto no header sem alterar altura (22px, white-space: nowrap)
    assert 'id="player-resolution-badge"' in html
    assert "badge-resolution" in html
    assert ".badge-resolution" in css
    assert "height: 22px;" in css
    assert "updateResolutionBadge(" in player_js
    assert "st.video_resolution" in player_js

    # 3. Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(css) is None
    assert emoji_re.search(player_js) is None

    # 4. Blindagem absoluta de app/main.py e app/desktop/win32_host.py
    expected_shielded = {
        "app/main.py": "56B0A50C398EC3FBD5EB95577CBEAE2A18826EEF4B56D892E35F3862B93C3749",
        "app/desktop/win32_host.py": "915E6ADECFA4EDAC6F66F1F8F8A63A941D86D112174790635DB04E8A2FFB5741",
    }
    for rel, sha in expected_shielded.items():
        actual = hashlib.sha256((root / rel).read_bytes()).hexdigest().upper()
        assert actual == sha, f"Arquivo blindado modificado: {rel}"
