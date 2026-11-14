$ErrorActionPreference = "Stop"
try { Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force } catch {}
$Repo = if ($env:PEERLINK_REPO) { $env:PEERLINK_REPO } else { "https://github.com/mehmetraufoguz/peerlink.git" }
$Dir  = if ($env:PEERLINK_DIR)  { $env:PEERLINK_DIR }  else { Join-Path $HOME ".peerlink" }

if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Write-Error "git gerekli: https://git-scm.com/download/win"; exit 1 }
if (Test-Path (Join-Path $Dir ".git")) {
    Write-Host "guncelleniyor: $Dir"; git -C $Dir pull -q --ff-only
} else {
    Write-Host "indiriliyor: $Repo -> $Dir"; git clone -q $Repo $Dir
}
& (Join-Path $Dir "install.ps1") @args
