<p align="center">
  <img src="assets/logo_mirmidown.png" alt="Mirmidown IPTV — Player IPTV para Windows" width="220" />
</p>

<h1 align="center">Mirmidown IPTV</h1>

<p align="center">
  <strong>Player IPTV gratuito e open source para Windows (portátil e instalador)</strong><br />
  Motor nativo <strong>libmpv</strong> com aceleração GPU, interface moderna em <strong>WebView2</strong>, suporte a <strong>M3U / M3U8</strong> e <strong>Xtream Codes</strong>, Timeshift, PiP e busca ultrarrápida.
</p>

<p align="center">
  <a href="https://github.com/diegobfr07/MirmidownIPTV/releases/latest">
    <img src="https://img.shields.io/github/v/release/diegobfr07/MirmidownIPTV?style=for-the-badge&color=7C3AED&label=Release" alt="Última Release" />
  </a>
  <a href="https://github.com/diegobfr07/MirmidownIPTV/releases">
    <img src="https://img.shields.io/github/downloads/diegobfr07/MirmidownIPTV/total?style=for-the-badge&color=10B981&label=Downloads" alt="Total de Downloads" />
  </a>
  <a href="LICENSE">
    <img src="https://img.shields.io/github/license/diegobfr07/MirmidownIPTV?style=for-the-badge&color=22C55E&label=Licen%C3%A7a" alt="Licença MIT" />
  </a>
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011%20(x64)-0078D6?style=for-the-badge&logo=windows&logoColor=white" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/Engine-libmpv-6D28D9?style=for-the-badge" alt="libmpv" />
</p>

<p align="center">
  <a href="https://diegobfr07.github.io/MirmidownIPTV/"><strong>Landing Page</strong></a> ·
  <a href="https://github.com/diegobfr07/MirmidownIPTV/releases/latest"><strong>Baixar v2.0.0</strong></a> ·
  <a href="SECURITY.md"><strong>Segurança</strong></a> ·
  <a href="CHANGELOG.md"><strong>Changelog</strong></a>
</p>

---

Desenvolvido por **Diego Mendes (`diegobfr07`)**, o **Mirmidown IPTV** é um player IPTV desktop leve, rápido e focado em privacidade para quem busca estabilidade no Windows sem depender de players pesados ou fechados.

## Principais Recursos

- **Reprodução nativa com `libmpv` + aceleração GPU (`auto-safe`):** suporte fluido a canais ao vivo (HLS/MPEG-TS), filmes e séries em alta resolução, com configuração isolada (`config=False`) para evitar interferência de `mpv.conf` externo.
- **Interface híbrida transparente (WebView2):** HUD moderno sobre o vídeo nativo, menus de áudio/legenda/proporção, spinner discreto de buffer com debounce de 1s e atalhos completos de teclado (`W/S`/setas para volume, `A/D`/setas para seek, `Espaço` para Play/Pause, `M` para mudo).
- **Suporte completo a M3U / M3U8 e Xtream Codes:** importação por URL, arquivo local ou colagem em lote com triagem automática, validação de disponibilidade e detecção de formato/país.
- **Timeshift, PiP e Mini Player:** pause e volte em canais ao vivo com cache em disco configurável, janela flutuante PiP (com botão `—` para ocultar em segundo plano mantendo o áudio e botão `X` para encerrar) e modo Mini Player.
- **Busca ultrarrápida em catálogos grandes:** coluna pré-normalizada (`search_norm`) com índice SQLite composto e `instr()`, oferecendo busca sem acentos, por substring e agrupamento completo de séries em milissegundos mesmo acima de 150.000 itens.
- **Cache progressivo de capas e sinopses:** miniaturas WebP em SSD (SHA-256, até 320px) e sinopses automáticas via Xtream API e Wikipedia PT-BR em cache local permanente.
- **Downloads, Booster e Telemetria de Rede:** controle de downloads simultâneos e limite de velocidade, otimização leve de processos/DNS e monitoramento de ping, jitter e perda de pacotes.

---

## Download e Instalação

Escolha o formato ideal na **[Release v2.0.0](https://github.com/diegobfr07/MirmidownIPTV/releases/tag/v2.0.0)**:

| Característica | Instalador Windows (`Setup.exe`) | Versão Portátil (`.zip`) |
|---|---|---|
| **Download direto** | [MirmidownIPTV_Setup_v2.0.0.exe](https://github.com/diegobfr07/MirmidownIPTV/releases/download/v2.0.0/MirmidownIPTV_Setup_v2.0.0.exe) | [MirmidownIPTV_Portatil_v2.0.0.zip](https://github.com/diegobfr07/MirmidownIPTV/releases/download/v2.0.0/MirmidownIPTV_Portatil_v2.0.0.zip) |
| **Tamanho aproximado** | `73,57 MB` | `71,56 MB` |
| **Instalação** | Guiada (Inno Setup 6), sem exigir admin por padrão | Basta extrair e executar `MirmidownIPTV.exe` |
| **Atalhos e desinstalação** | Menu Iniciar, Área de Trabalho opcional e Painel de Controle | Sem alterações no sistema |
| **Onde ficam os dados** | `%LOCALAPPDATA%\MirmidownIPTV\` | Pasta `Dados\` (enviada 100% vazia) |
| **Ideal para** | Uso diário no PC principal | Pendrive, pasta personalizada ou múltiplos perfis |

Checksum oficial: [SHA256SUMS.txt](https://github.com/diegobfr07/MirmidownIPTV/releases/download/v2.0.0/SHA256SUMS.txt)

---

## Segurança e Privacidade

O Mirmidown IPTV foi auditado com foco em segurança e privacidade:

- **Zero telemetria externa** e nenhuma coleta de dados do usuário.
- Senhas protegidas no **Windows Credential Manager** (`keyring`) e mascaradas no SQLite (`media_items`, `playback_history`) e nos logs.
- Proteções contra DNS rebinding (validação de `Host` em `127.0.0.1`), XSS via SVG remoto em `/thumb`, decompression bombs (25 MP) e SSRF contextual (preservando proxies LAN).
- Política **TLS/SSL configurável por fonte** (*"Permitir SSL autoassinado/expirado"*) para compatibilidade com painéis IPTV reais.
- Verificação automática de SHA-256 de `libs\mpv\libmpv-2.dll` no build e `0` vulnerabilidades conhecidas no `pip-audit`.

Confira os detalhes completos e instruções para reportar vulnerabilidades em **[`SECURITY.md`](SECURITY.md)**.

### Conferindo a integridade via PowerShell

```powershell
Get-Content .\SHA256SUMS.txt
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Setup_v2.0.0.exe
Get-FileHash -Algorithm SHA256 .\MirmidownIPTV_Portatil_v2.0.0.zip
```

> **Aviso legal:** o Mirmidown IPTV é apenas um reprodutor de mídia e **não fornece, hospeda nem comercializa** nenhum canal, filme, série ou lista IPTV. Utilize apenas fontes próprias ou legalmente autorizadas.

---

## Como rodar em desenvolvimento

### Pré-requisitos
- Windows 10 ou 11 (x64)
- Python 3.12+
- Microsoft Edge WebView2 Runtime
- `libmpv-2.dll` (x64) em `libs\mpv\libmpv-2.dll`

```powershell
git clone https://github.com/diegobfr07/MirmidownIPTV.git
cd MirmidownIPTV

python -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
pip install -r requirements-dev.txt

python -m app.main
pytest -p no:faulthandler -q --tb=short
```

### Gerar build Windows e instalador

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_windows.ps1
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" .\scripts\installer.iss
```

---

## Histórico e Licença

- Veja as notas completas da versão em **[`CHANGELOG.md`](CHANGELOG.md)**.
- Distribuído sob a licença **[MIT](LICENSE)** — Copyright (c) 2026 Diego Mendes (`diegobfr07`).
