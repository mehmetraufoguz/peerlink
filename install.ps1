# peerlink kurulumu (Windows): CLI (~\.local\bin\peerlink.cmd), Claude Code skill bağlantısı ve config.
#
#   .\install.ps1                                           # yalnızca CLI + skill (config varsa dokunmaz)
#   .\install.ps1 -Secret S -Peer 192.168.1.20 -Label winA  # config'i de yazar
#   -NoStart: relay'i (yeniden) başlatma     -Autostart: oturum açılışında başlat (Başlangıç klasörü)
# Her çalıştırma idempotent: CLI/skill/PATH'i onarır, config tamamsa relay'i yeniden başlatır, doktoru çalıştırır.
# install.sh'in Windows karşılığı. Yönetici izni gerekmez.
[CmdletBinding()]
param(
    [string]$Secret = "",
    [string[]]$Peer = @(),
    [string]$Label = "",
    [int]$Port = 7437,
    [switch]$NoStart,
    [switch]$Autostart
)
$ErrorActionPreference = "Stop"
$Here   = Split-Path -Parent $MyInvocation.MyCommand.Path
$Bin    = Join-Path $HOME ".local\bin"
$CfgDir = Join-Path $HOME ".config\peerlink"
$Cfg    = Join-Path $CfgDir "config.json"
$SkillDst = Join-Path $HOME ".claude\skills\peerlink"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

# 0) Gerçek bir Python 3.9+ bul (WindowsApps altındaki mağaza yönlendiricisi "python.exe" gerçek Python değildir)
$Py = $null
foreach ($cand in @("python", "py")) {
    $c = Get-Command $cand -ErrorAction SilentlyContinue
    if (-not $c) { continue }
    $exe = & $c.Source -c "import sys; print(sys.executable if sys.version_info >= (3, 9) else '')" 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $Py = $exe.Trim(); break }
}
if (-not $Py) { Write-Error "Python 3.9+ bulunamadı (python.org'dan kur; 'Add python.exe to PATH' işaretli olsun)"; exit 1 }

# 1) CLI
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
if (Get-Command pipx -ErrorAction SilentlyContinue) {
    pipx install --force $Here *> $null
    Write-Host "cli:    pipx ile kuruldu"
} else {
    $shim = "@echo off`r`n`"$Py`" `"$Here\peerlink\relay.py`" %*`r`n"
    [IO.File]::WriteAllText((Join-Path $Bin "peerlink.cmd"), $shim, [Text.Encoding]::ASCII)
    Write-Host "cli:    $Bin\peerlink.cmd -> $Here (sarmalayıcı)"
}
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ";") -notcontains $Bin) {
    [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $Bin), "User")
    Write-Host "path:   $Bin kullanıcı PATH'ine eklendi (yeni terminallerde geçerli)"
}
if (($env:Path -split ";") -notcontains $Bin) { $env:Path = "$Bin;$env:Path" }
$PL = Join-Path $Bin "peerlink.cmd"
if (-not (Test-Path $PL)) { $PL = (Get-Command peerlink).Source }

# 2) Skill: junction (symlink yönetici/geliştirici modu ister, junction istemez)
New-Item -ItemType Directory -Force -Path (Split-Path $SkillDst) | Out-Null
$item = Get-Item $SkillDst -Force -ErrorAction SilentlyContinue
$isOurs = $item -and ((Test-Path (Join-Path $SkillDst "SKILL.md")) -and (Select-String -Path (Join-Path $SkillDst "SKILL.md") -Pattern "^name: peerlink" -Quiet))
if ($item -and ($item.LinkType -or $isOurs)) {
    if ($item.LinkType) { $item.Delete() } else { Remove-Item $SkillDst -Recurse -Force }  # eski kopya / eski bağ -> canlı sürüme bağla
    $item = $null
}
if (-not $item) {
    New-Item -ItemType Junction -Path $SkillDst -Target (Join-Path $Here "skills\peerlink") | Out-Null
    Write-Host "skill:  $SkillDst -> $Here\skills\peerlink"
} else {
    Write-Warning "skill:  $SkillDst zaten var ve peerlink değil; elle birleştir"
}

# 3) Config (UTF-8, BOM'suz; yalnızca bu kullanıcı okuyabilsin)
New-Item -ItemType Directory -Force -Path $CfgDir | Out-Null
if ($Secret -or $Peer.Count -gt 0 -or $Label) {
    if (-not $Secret) { Write-Error "config: -Peer/-Label verildi ama -Secret yok"; exit 2 }
    if (-not $Label) { $Label = $env:COMPUTERNAME.ToLower() }
    $obj = [ordered]@{ secret = $Secret; peers = @($Peer); label = $Label; port = $Port; bind = "0.0.0.0"; advertise = $null; interval = 5 }
    [IO.File]::WriteAllText($Cfg, ($obj | ConvertTo-Json -Depth 3) + "`n", $Utf8NoBom)
    Write-Host "config: $Cfg yazıldı (label=$Label, peers=$($Peer -join ', '))"
} elseif (-not (Test-Path $Cfg)) {
    Copy-Item (Join-Path $Here "config.example.json") $Cfg
    Write-Host "config: $Cfg taslak olarak oluşturuldu; secret ve peers alanlarını doldur"
} else {
    Write-Host "config: $Cfg mevcut, dokunulmadı"
}
icacls $Cfg /inheritance:r /grant:r "$($env:USERNAME):(R,W)" *> $null

# 4) Relay: config tamamsa (yeniden) başlat ve doktoru çalıştır
$ready = & $Py -c "import json,sys; c=json.load(open(sys.argv[1],encoding='utf-8-sig')); s=str(c.get('secret') or ''); sys.exit(0 if s and not s.startswith('DEGISTIR') and c.get('peers') else 1)" $Cfg
if (-not $NoStart -and $LASTEXITCODE -eq 0) {
    Write-Host ""
    if ($Autostart) { & $PL autostart on } else { & $PL restart }
    Write-Host ""
    & $PL doctor
} else {
    Write-Host ""
    Write-Host "relay başlatılmadı: config eksik (secret/peers). Doldurup:  peerlink up -d"
    Write-Host "kontrol:  peerlink doctor"
}
