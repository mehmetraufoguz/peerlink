# Tek komutla kurulum (Windows): repoyu ~\.peerlink altına indirir (varsa günceller) ve install.ps1'i çalıştırır.
#
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.ps1)))
#
# Sonrası: `peerlink setup` (makineleri birbirine bağlar). Hedef klasör: $env:PEERLINK_DIR (varsayılan ~\.peerlink).
$ErrorActionPreference = "Stop"
# Windows varsayılanı .ps1 çalıştırmayı engeller; yalnızca bu PowerShell sürecinde izin ver (sistem ayarı değişmez).
try { Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force } catch {}
$Repo = if ($env:PEERLINK_REPO) { $env:PEERLINK_REPO } else { "https://github.com/mehmetraufoguz/peerlink.git" }
$Dir  = if ($env:PEERLINK_DIR)  { $env:PEERLINK_DIR }  else { Join-Path $HOME ".peerlink" }

if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Write-Error "git gerekli (https://git-scm.com/download/win)"; exit 1 }
if (Test-Path (Join-Path $Dir ".git")) {
    Write-Host "güncelleniyor: $Dir"; git -C $Dir pull -q --ff-only
} else {
    Write-Host "indiriliyor: $Repo -> $Dir"; git clone -q $Repo $Dir
}
& (Join-Path $Dir "install.ps1") @args
