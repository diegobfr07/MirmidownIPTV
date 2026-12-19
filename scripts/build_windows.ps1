$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== Build Windows Single-File — Mirmidown IPTV 2.0 ===" -ForegroundColor Magenta

# Encerra instancia anterior se houver
Get-Process -Name "MirmidownIPTV-2.0" -ErrorAction SilentlyContinue | Stop-Process -Force

$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $Python)) {
    throw "Ambiente virtual .venv nao encontrado em $Python"
}

# Garante geracao do splash nativo roxo/preto
& $Python (Join-Path $ProjectRoot "scripts\generate_splash.py")
if ($LASTEXITCODE -ne 0) { throw "Falha ao gerar assets\splash_mirmidown.png" }

$MpvDll = Join-Path $ProjectRoot "libs\mpv\libmpv-2.dll"
if (-not (Test-Path $MpvDll)) {
    throw "libs\mpv\libmpv-2.dll nao encontrado!"
}

$OldDir = Join-Path $ProjectRoot "dist\MirmidownIPTV-2.0"
if (Test-Path $OldDir) {
    Remove-Item -Recurse -Force $OldDir
}
$OldExe = Join-Path $ProjectRoot "dist\MirmidownIPTV-2.0.exe"
if (Test-Path $OldExe) {
    Remove-Item -Force $OldExe
}

Write-Host "Executando PyInstaller (onefile)..." -ForegroundColor Cyan
& $Python -m PyInstaller --noconfirm --clean (Join-Path $ProjectRoot "mirmidown_iptv_2.spec")
if ($LASTEXITCODE -ne 0) {
    throw "Falha na compilacao com PyInstaller (exit code $LASTEXITCODE)"
}

if (-not (Test-Path $OldExe)) {
    throw "Executavel unico nao encontrado em $OldExe"
}

$SizeMB = [Math]::Round((Get-Item $OldExe).Length / 1MB, 2)
Write-Host "SUCESSO: $OldExe gerado ($SizeMB MB)" -ForegroundColor Green
