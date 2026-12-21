# Changelog

Todas as mudanças relevantes do **Mirmidown IPTV** são documentadas neste arquivo.

O formato segue o padrão [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/) e o versionamento segue [Semantic Versioning](https://semver.org/lang/pt-BR/).

## [2.0.0] - 2026-12-20

### Adicionado
- **Player híbrido nativo (`libmpv` + WebView2):** renderização com aceleração GPU (`auto-safe`), HUD transparente, menus de áudio/legenda/proporção e spinner circular minimalista de buffer com debounce de `1000ms`.
- **PiP e atalhos unificados de teclado:** botão **`—` (Ocultar para segundo plano)** na janela PiP mantendo stream e áudio em reprodução, além de atalhos `W/S`/setas (volume), `A/D`/setas (seek), `Espaço` (Play/Pause) e `M` (mudo).
- **Instalador Windows (`Setup.exe`) e pacote portátil (`.zip`):** instalador Inno Setup 6 por usuário (atalho no Menu Iniciar, opcional na Área de Trabalho e desinstalador limpo no Painel de Controle), pacote portátil com pasta `Dados/` 100% vazia e `SHA256SUMS.txt`.
- **Política TLS/SSL configurável por fonte:** flag `allow_insecure_tls` no banco (`SCHEMA_VERSION = 6`) e checkbox *"Permitir SSL autoassinado/expirado"* no modal de adicionar/editar fonte.
- **Documentação e comunidade:** `README.md`, licença `MIT`, `SECURITY.md`, `CHANGELOG.md`, templates de Issues e landing page no GitHub Pages.

### Segurança e Privacidade
- Validação estrita do header `Host` em `LocalAssetServer` (proteção contra DNS rebinding).
- Bloqueio de SVG remoto em `/thumb` (aceitando apenas PNG/JPEG/WebP/GIF), cache negativo em memória anti-loop, headers `X-Content-Type-Options: nosniff` e `Content-Security-Policy: sandbox`.
- Limite de `25 MP` (`25_000_000` pixels) no Pillow contra decompression bombs.
- Guarda SSRF contextual (`app/core/net_guard.py`) bloqueando loopback/link-local em URLs iniciais e redirects de `/thumb`, caches de imagem e Wikipedia pública (`verify=True`), preservando proxies LAN e streams IPTV.
- Correção de `isSafeImgSrc` em `web/js/app.js` bloqueando URLs protocol-relative (`//...`).
- Mascaramento de credenciais em **userinfo** (`user:pass@host`) no SQLite (`media_items` e `playback_history`) com restauração segura em memória no playback sem afetar tokens efêmeros (`token=`, `auth=`).
- Sanitização de credenciais em rotas Xtream curtas, mensagens interpoladas e tracebacks em `_SanitizingFilter`.
- Limpeza/truncamento seguro de `mirmidown_iptv.log` e arquivos rotacionados no `factory_reset()` (sem `PermissionError` no Windows).
- Migração de `sha1` para `sha256` em `ThumbCacheService.url_hash()`.
- Isolamento `config=False` no `libmpv` para ignorar `mpv.conf` externo.
- Dependências fixadas em `requirements.txt` / `requirements-dev.txt`, `pip 26.3.1` (`0` CVEs no `pip-audit`) e verificação automática do SHA-256 de `libs\mpv\libmpv-2.dll` no `scripts/build_windows.ps1`.
- Correção de closure de loop (`B023`) em `win32_host.py`, remoção de `assert` em produção (`S101`), caminhos absolutos de `System32` (`S607`) e limpeza geral `ruff`/`bandit`.

### Performance
- Coluna pré-normalizada `search_norm` com índice composto `idx_media_source_type_search` e busca via `instr()`, acelerando a busca global em **~20×–32×** em catálogos de 150.000+ itens (sem perder busca sem acentos, substring ou agrupamento de séries).
- Remoção do índice SQLite duplicado `idx_media_source_cat` (migração automática `SCHEMA_VERSION = 5`).

### Corrigido
- Encerramento limpo da thread `mirmidown2-playlist-analyzer` no shutdown e correção de handle 64-bit (`GetCurrentProcess`) em `booster_service.py`.
- Restauração fiel de URLs com userinfo e path `/live/<id>` em `resolve_playable_url()` sem duplicar credenciais no caminho.
- Verificação de `tests/` atualizada com `175/175` testes aprovados.

[2.0.0]: https://github.com/diegobfr07/MirmidownIPTV/releases/tag/v2.0.0
