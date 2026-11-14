# Tek komutla kurulum (Windows): klonla (veya güncelle) + install.ps1.
#
#   irm https://raw.githubusercontent.com/mehmetraufoguz/peerlink/main/bootstrap.ps1 -OutFile $env:TEMP\pl.ps1; & $env:TEMP\pl.ps1
#   & $env:TEMP\pl.ps1 -Secret S -Peer 192.168.1.20 -Label winA
#
# Hedef klasör: $env:PEERLINK_DIR (varsayılan ~\.peerlink). Tüm argümanlar install.ps1'e aktarılır.
$ErrorActionPreference = "Stop"
$Repo = if ($env:PEERLINK_REPO) { $env:PEERLINK_REPO } else { "https://github.com/mehmetraufoguz/peerlink.git" }
$Dir  = if ($env:PEERLINK_DIR)  { $env:PEERLINK_DIR }  else { Join-Path $HOME ".peerlink" }

if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Write-Error "git gerekli"; exit 1 }
if (Test-Path (Join-Path $Dir ".git")) {
    Write-Host "güncelleniyor: $Dir"; git -C $Dir pull -q --ff-only
} else {
    Write-Host "klonlanıyor: $Repo -> $Dir"; git clone -q $Repo $Dir
}
& (Join-Path $Dir "install.ps1") @args
