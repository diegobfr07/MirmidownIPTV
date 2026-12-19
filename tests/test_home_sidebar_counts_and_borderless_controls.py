"""Testes de refinamento visual da Home e rodape da sidebar:
1. Contadores (Canais, Filmes, Series) movidos do Hero para o rodape da sidebar acima de Online/Offline/Sincronizando.
2. Botao 'Ver detalhes' no Hero sem borda/caixa (mantendo 'Reproduzir agora' intacto).
3. Setas de carrossel (< e >) sem borda/circulo, maiores e mais nitidas, com estado disabled no inicio/fim.
4. Selo 'AO VIVO' nos cards (Home e TV ao vivo) sem borda vermelha, com ponto pulsante suave.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def test_home_sidebar_counts_and_borderless_controls_in_edge() -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge_bin = next((p for p in edge_candidates if p.exists()), None)
    assert edge_bin is not None, "Microsoft Edge nao encontrado para validacao headless."

    root = Path(__file__).resolve().parents[1]
    html = (root / "web" / "index.html").read_text(encoding="utf-8")
    theme_css = (root / "web" / "styles" / "theme.css").read_text(encoding="utf-8")
    components_css = (root / "web" / "styles" / "components.css").read_text(encoding="utf-8")
    icons_js = (root / "web" / "js" / "icons.js").read_text(encoding="utf-8")
    app_js = (root / "web" / "js" / "app.js").read_text(encoding="utf-8")

    # Zero emojis Unicode
    emoji_re = re.compile(r"[\U0001F1E0-\U0001FAFF\u2600-\u27BF]")
    assert emoji_re.search(html) is None
    assert emoji_re.search(components_css) is None
    assert emoji_re.search(app_js) is None
    assert emoji_re.search(icons_js) is None

    inlined = re.sub(r'<link\s+rel="stylesheet"[^>]*>', "", html)
    inlined = inlined.replace("</head>", f"<style>{theme_css}\n{components_css}</style></head>")
    inlined = re.sub(r'<script\s+src="[^"]+"></script>', "", inlined)

    mock_script = r"""
    <script>
      window.__mockSources = [
        {
          id: 1,
          name: "Lista BR",
          is_active: true,
          last_status: "ok",
          item_count: 337638,
          live_count: 2282,
          movie_count: 45850,
          series_count: 289506,
        },
        {
          id: 2,
          name: "Lista Sec",
          is_active: false,
          last_status: "ok",
          item_count: 150,
          live_count: 50,
          movie_count: 60,
          series_count: 40,
        },
      ];
      window.MirmidownPlayer = {
        init: () => {},
        isActive: () => false,
        closePlayer: async () => {},
        openItem: async () => {},
      };
      const makeLiveItems = (n) =>
        Array.from({ length: n }, (_, i) => ({
          id: 100 + i,
          source_id: 1,
          title: `Canal Teste ${i + 1} HD`,
          media_type: "live",
          category: "Abertos",
          thumb_url: "",
          is_favorite: false,
        }));
      window.MirmidownApi = {
        consume_boot_bundle: async () => null,
        get_preloaded_catalog_bundle: async () => null,
        demote_thumbnails: async () => ({ ok: true }),
        get_bootstrap: async () => ({
          revision: 1,
          sources: window.__mockSources.map((s) => ({ ...s })),
          active_source: window.__mockSources.find((s) => s.is_active) || null,
          sync_state: { running: false },
          batch_state: { running: false },
        }),
        list_sources: async () => window.__mockSources.map((s) => ({ ...s })),
        get_sync_status: async () => ({ running: false }),
        get_batch_import_status: async () => ({ running: false }),
        get_playlist_analysis_status: async () => ({ running: false }),
        get_download_status_map: async () => ({ active_count: 0, has_active: false, by_item_id: {}, by_url: {}, by_title: {} }),
        get_home_data: async () => ({
          active_source: window.__mockSources.find((s) => s.is_active) || null,
          counts: { live: 2282, movie: 45850, series: 289506 },
          featured: {
            id: 500,
            source_id: 1,
            title: "Filme Destaque (2025)",
            media_type: "movie",
            category: "Ação",
            thumb_url: "",
            is_favorite: false,
          },
          continue_watching: [
            {
              media_item_id: 500,
              title: "Filme Destaque (2025)",
              media_type: "movie",
              category: "Ação",
              thumb_url: "",
              position_seconds: 120,
              progress_pct: 25,
            },
          ],
          favorites: [],
          live_preview: makeLiveItems(10),
          movies_preview: [],
          series_preview: [],
        }),
        get_categories: async () => [{ name: "Todas", count: 10 }],
        get_live_channels: async () => makeLiveItems(4),
      };
    </script>
    """

    driver = r"""
    <script>
      window.addEventListener("load", async () => {
        try {
          await new Promise((r) => setTimeout(r, 200));
          await window.MirmidownApp.navigate("home");
          await new Promise((r) => setTimeout(r, 120));

          // 1. Hero sem pilulas de contagem (Canais, Filmes, Series) + selo ULTIMO VISUALIZADO sem borda
          const hero = document.querySelector("#view-home .hero-banner");
          const heroText = hero ? hero.textContent : "";
          const heroStatPillCount = hero ? hero.querySelectorAll(".stat-pill:not(.stat-pill-history)").length : -1;
          const histTag = hero ? hero.querySelector(".stat-pill-history") : null;
          const histTagStyle = histTag ? getComputedStyle(histTag) : null;
          const resumeBtn = document.querySelector("#view-home .btn-resume-pill");
          const resumeBtnStyle = resumeBtn ? getComputedStyle(resumeBtn) : null;

          // 2. Rodape da sidebar com os 3 contadores centralizados acima de Online
          const card = document.getElementById("active-source-card");
          const countsWrap = document.getElementById("sidebar-catalog-counts");
          const statusPill = document.getElementById("asc-status-pill");
          const cardRect = card.getBoundingClientRect();
          const countsRect = countsWrap.getBoundingClientRect();
          const pillRect = statusPill.getBoundingClientRect();
          const sccItems = Array.from(countsWrap.querySelectorAll(".scc-item")).map((el) => {
            const st = getComputedStyle(el);
            return {
              id: el.id,
              title: el.getAttribute("title") || "",
              text: el.textContent.trim(),
              hasSvg: Boolean(el.querySelector("svg")),
              borderTop: st.borderTopWidth,
              bg: st.backgroundColor,
              fontVariantNumeric: st.fontVariantNumeric,
            };
          });
          const countsWrapStyle = getComputedStyle(countsWrap);
          const sidebarMetrics = {
            countsHidden: countsWrap.classList.contains("hidden"),
            countsAboveStatus: Math.round(countsRect.bottom) <= Math.round(pillRect.top) + 1,
            countsCenterDelta: Math.abs(Math.round((countsRect.left + countsRect.width / 2) - (cardRect.left + cardRect.width / 2))),
            pillCenterDelta: Math.abs(Math.round((pillRect.left + pillRect.width / 2) - (cardRect.left + cardRect.width / 2))),
            countsBg: countsWrapStyle.backgroundColor,
            countsBorder: countsWrapStyle.borderTopWidth,
            statusText: document.getElementById("asc-status-text").textContent.trim(),
            sccItems,
          };

          // 3. Botao Ver detalhes sem borda/caixa; Reproduzir agora intacto
          const playBtn = document.getElementById("hero-play-btn");
          const detailBtn = document.getElementById("hero-detail-btn");
          const playStyle = getComputedStyle(playBtn);
          const detailStyle = getComputedStyle(detailBtn);
          const heroBtns = {
            playBgImage: playStyle.backgroundImage,
            detailBorderTop: detailStyle.borderTopWidth,
            detailBg: detailStyle.backgroundColor,
            detailBoxShadow: detailStyle.boxShadow,
          };

          // 4. Setas de carrossel sem borda/circulo, maiores, com disabled no inicio
          const leftArrow = document.querySelector('#view-home [data-scroll-left="shelf-live"]');
          const rightArrow = document.querySelector('#view-home [data-scroll-right="shelf-live"]');
          const leftStyle = getComputedStyle(leftArrow);
          const leftSvgRect = leftArrow.querySelector("svg").getBoundingClientRect();
          const arrows = {
            borderTop: leftStyle.borderTopWidth,
            bg: leftStyle.backgroundColor,
            svgWidth: Math.round(leftSvgRect.width),
            svgHeight: Math.round(leftSvgRect.height),
            leftDisabledAtStart: leftArrow.disabled,
            rightDisabledAtStart: rightArrow.disabled,
          };

          // 5. Selo AO VIVO na Home sem borda vermelha
          const homeLiveBadge = document.querySelector("#view-home .live-pill-badge");
          const homeDot = homeLiveBadge.querySelector(".live-pulse-dot");
          const homeBadgeStyle = getComputedStyle(homeLiveBadge);
          const homeDotStyle = getComputedStyle(homeDot);

          // 6. Selo AO VIVO na aba TV ao vivo sem borda vermelha
          await window.MirmidownApp.navigate("live");
          await new Promise((r) => setTimeout(r, 120));
          const tabLiveBadge = document.querySelector("#view-live .live-pill-badge");
          const tabBadgeStyle = getComputedStyle(tabLiveBadge);

          // 7. Sem fonte ativa: oculta contadores e mostra Offline
          window.__mockSources = [];
          await window.MirmidownApp.navigate("lists");
          await new Promise((r) => setTimeout(r, 120));
          const noSourceCountsHidden = countsWrap.classList.contains("hidden");
          const noSourceStatusText = document.getElementById("asc-status-text").textContent.trim();

          const out = document.createElement("pre");
          out.id = "HOME_SIDEBAR_RESULT";
          out.textContent = JSON.stringify({
            heroHasCountsText: /Canais|Filmes|Séries/.test(heroText),
            heroStatPillCount,
            histTagBorderTop: histTagStyle ? histTagStyle.borderTopWidth : null,
            histTagBg: histTagStyle ? histTagStyle.backgroundColor : null,
            resumeBtnBorderTop: resumeBtnStyle ? resumeBtnStyle.borderTopWidth : null,
            resumeBtnBg: resumeBtnStyle ? resumeBtnStyle.backgroundColor : null,
            sidebarMetrics,
            heroBtns,
            arrows,
            homeBadgeBorder: homeBadgeStyle.borderTopWidth,
            homeBadgeBg: homeBadgeStyle.backgroundColor,
            homeDotAnim: homeDotStyle.animationName,
            tabBadgeBorder: tabBadgeStyle.borderTopWidth,
            tabBadgeBg: tabBadgeStyle.backgroundColor,
            noSourceCountsHidden,
            noSourceStatusText,
          });
          document.body.appendChild(out);
        } catch (err) {
          const out = document.createElement("pre");
          out.id = "HOME_SIDEBAR_ERROR";
          out.textContent = String(err && err.stack ? err.stack : err);
          document.body.appendChild(out);
        }
      });
    </script>
    """

    inlined = inlined.replace("</body>", f"{mock_script}<script>{icons_js}</script><script>{app_js}</script>{driver}</body>")
    tmp_dir = Path(tempfile.mkdtemp(prefix="mirmidown_home_sidebar_"))
    try:
        probe = tmp_dir / "probe.html"
        probe.write_text(inlined, encoding="utf-8")
        proc = subprocess.run(
            [
                str(edge_bin),
                "--headless=new",
                "--disable-gpu",
                "--no-sandbox",
                f"--user-data-dir={tmp_dir / 'edge_p'}",
                "--window-size=1360,820",
                "--virtual-time-budget=5000",
                "--dump-dom",
                probe.as_uri(),
            ],
            capture_output=True,
            timeout=30,
        )
        dom = proc.stdout.decode("utf-8", errors="replace")
        err_m = re.search(r'<pre id="HOME_SIDEBAR_ERROR">(.*?)</pre>', dom, re.S)
        assert not err_m, f"JS error: {err_m.group(1)}"
        m = re.search(r'<pre id="HOME_SIDEBAR_RESULT">(.*?)</pre>', dom, re.S)
        assert m, "HOME_SIDEBAR_RESULT not found"
        data = json.loads(m.group(1))

        # 1. Hero sem pilulas de contagem; selo ULTIMO VISUALIZADO e botao Assistir/Retomar sem borda
        assert data["heroHasCountsText"] is False
        assert data["heroStatPillCount"] == 0
        assert data["histTagBorderTop"] == "0px"
        assert data["histTagBg"] == "rgba(0, 0, 0, 0)"
        assert data["resumeBtnBorderTop"] == "0px"
        assert data["resumeBtnBg"] == "rgba(0, 0, 0, 0)"

        # 2. Contadores na sidebar acima de Online e centralizados
        sm = data["sidebarMetrics"]
        assert sm["countsHidden"] is False
        assert sm["countsAboveStatus"] is True
        assert sm["countsCenterDelta"] <= 2, f"Contadores nao centralizados: {sm}"
        assert sm["pillCenterDelta"] <= 2, f"Status Online nao centralizado: {sm}"
        assert sm["countsBg"] == "rgba(0, 0, 0, 0)"
        assert sm["countsBorder"] == "0px"
        assert sm["statusText"] == "Online"
        assert [i["text"] for i in sm["sccItems"]] == ["2.282", "45.850", "289.506"]
        for item in sm["sccItems"]:
            assert item["hasSvg"] is True
            assert item["borderTop"] == "0px"
            assert item["bg"] == "rgba(0, 0, 0, 0)"
            assert "tabular-nums" in item["fontVariantNumeric"]
            assert len(item["title"]) > 0

        # 3. Botao Ver detalhes sem borda/caixa; Reproduzir agora intacto
        hb = data["heroBtns"]
        assert "gradient" in hb["playBgImage"]
        assert hb["detailBorderTop"] == "0px"
        assert hb["detailBg"] == "rgba(0, 0, 0, 0)"
        assert hb["detailBoxShadow"] == "none"

        # 4. Setas de carrossel sem borda/circulo e maiores
        ar = data["arrows"]
        assert ar["borderTop"] == "0px"
        assert ar["bg"] == "rgba(0, 0, 0, 0)"
        assert ar["svgWidth"] >= 20 and ar["svgHeight"] >= 20
        assert ar["leftDisabledAtStart"] is True
        assert ar["rightDisabledAtStart"] is False

        # 5. Selo AO VIVO sem borda vermelha na Home e na aba TV ao vivo
        assert data["homeBadgeBorder"] == "0px"
        assert data["homeBadgeBg"] != "rgba(0, 0, 0, 0)"
        assert data["homeDotAnim"] == "livePulse"
        assert data["tabBadgeBorder"] == "0px"
        assert data["tabBadgeBg"] != "rgba(0, 0, 0, 0)"

        # 6. Sem fonte ativa: contadores ocultos + Offline
        assert data["noSourceCountsHidden"] is True
        assert data["noSourceStatusText"] == "Offline"
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
