$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "=== Build Windows Single-File — Mirmidown IPTV ===" -ForegroundColor Magenta

# Encerra instancia anterior se houver
Get-Process -Name "MirmidownIPTV" -ErrorAction SilentlyContinue | Stop-Process -Force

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
$ExpectedMpvSha256 = "0CDEA144D82472C0FA7B74E6184D30CBEA123D2BCAD9F4F8DEC9BDED4FCCB62A"
$ActualMpvSha256 = (Get-FileHash -Algorithm SHA256 -Path $MpvDll).Hash
if ($ActualMpvSha256 -ne $ExpectedMpvSha256) {
    throw "SHA-256 invalido para libs\mpv\libmpv-2.dll! Esperado: $ExpectedMpvSha256 | Obtido: $ActualMpvSha256"
}
Write-Host "libmpv-2.dll SHA-256 verificado ($ActualMpvSha256)." -ForegroundColor DarkGray

$OldDir = Join-Path $ProjectRoot "dist\MirmidownIPTV"
if (Test-Path $OldDir) {
    Remove-Item -Recurse -Force $OldDir
}
$OldExe = Join-Path $ProjectRoot "dist\MirmidownIPTV.exe"
if (Test-Path $OldExe) {
    Remove-Item -Force $OldExe
}

Write-Host "Executando PyInstaller (onefile)..." -ForegroundColor Cyan
& $Python -m PyInstaller --noconfirm --clean (Join-Path $ProjectRoot "mirmidown_iptv.spec")
if ($LASTEXITCODE -ne 0) {
    throw "Falha na compilacao com PyInstaller (exit code $LASTEXITCODE)"
}

if (-not (Test-Path $OldExe)) {
    throw "Executavel unico nao encontrado em $OldExe"
}

$PortableDir = Join-Path $ProjectRoot "dist\MirmidownIPTV_Portatil"
if (Test-Path $PortableDir) {
    Remove-Item -Recurse -Force $PortableDir
}
$PortableDataDir = Join-Path $PortableDir "Dados"
New-Item -ItemType Directory -Path $PortableDataDir -Force | Out-Null

$PortableExe = Join-Path $PortableDir "MirmidownIPTV.exe"
Copy-Item -Path $OldExe -Destination $PortableExe -Force

$DataEntries = @(Get-ChildItem -Path $PortableDataDir -Force)
if ($DataEntries.Count -ne 0) {
    throw "Pasta Dados do build portatil nao esta vazia! Abortando para evitar vazamento de dados pessoais."
}

$SizeMB = [Math]::Round((Get-Item $OldExe).Length / 1MB, 2)
$PortableSizeMB = [Math]::Round((Get-ChildItem -Path $PortableDir -Recurse -File | Measure-Object -Property Length -Sum).Sum / 1MB, 2)
Write-Host "SUCESSO: $OldExe gerado ($SizeMB MB)" -ForegroundColor Green
Write-Host "PASTA PORTATIL LIMPA: $PortableDir ($PortableSizeMB MB, Dados/ vazio)" -ForegroundColor Green
