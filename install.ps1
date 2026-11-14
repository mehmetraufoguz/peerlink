# peerlink kurulumu (Windows): `peerlink` komutu ve Claude Code skill'i. Yönetici izni gerekmez.
# Makineleri birbirine bağlamak ayrı bir adım: kurulumdan sonra `peerlink setup`.
#
#   .\install.ps1             # kur (tekrar çalıştırmak güvenli: komutu, skill'i ve PATH'i onarır)
#   .\install.ps1 -NoStart    # config tamamsa bile relay'i yeniden başlatma
[CmdletBinding()]
param([switch]$NoStart)
$ErrorActionPreference = "Stop"
$Here     = Split-Path -Parent $MyInvocation.MyCommand.Path
$Bin      = Join-Path $HOME ".local\bin"
$Cfg      = Join-Path $HOME ".config\peerlink\config.json"
$SkillDst = Join-Path $HOME ".claude\skills\peerlink"

# 0) Gerçek bir Python 3.9+ bul (WindowsApps altındaki mağaza yönlendiricisi "python.exe" gerçek Python değildir)
$Py = $null
foreach ($cand in @("python", "py")) {
    $c = Get-Command $cand -ErrorAction SilentlyContinue
    if (-not $c) { continue }
    $exe = & $c.Source -c "import sys; print(sys.executable if sys.version_info >= (3, 9) else '')" 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $Py = $exe.Trim(); break }
}
if (-not $Py) { Write-Error "Python 3.9+ bulunamadı (python.org'dan kur; kurarken 'Add python.exe to PATH' işaretli olsun)"; exit 1 }

# 1) Komut
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
if (Get-Command pipx -ErrorAction SilentlyContinue) {
    pipx install --force $Here *> $null
    Write-Host "komut:  pipx ile kuruldu"
} else {
    $shim = "@echo off`r`n`"$Py`" `"$Here\peerlink\relay.py`" %*`r`n"
    [IO.File]::WriteAllText((Join-Path $Bin "peerlink.cmd"), $shim, [Text.Encoding]::ASCII)
    Write-Host "komut:  $Bin\peerlink.cmd"
}
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ";") -notcontains $Bin) {
    [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $Bin), "User")
    Write-Host "path:   $Bin kullanıcı PATH'ine eklendi; yeni bir terminal aç"
}
if (($env:Path -split ";") -notcontains $Bin) { $env:Path = "$Bin;$env:Path" }
$PL = Join-Path $Bin "peerlink.cmd"
if (-not (Test-Path $PL)) { $PL = (Get-Command peerlink).Source }

# 2) Skill: junction (symlink yönetici/geliştirici modu ister, junction istemez)
New-Item -ItemType Directory -Force -Path (Split-Path $SkillDst) | Out-Null
$item = Get-Item $SkillDst -Force -ErrorAction SilentlyContinue
$isOurs = $item -and (Test-Path (Join-Path $SkillDst "SKILL.md")) -and (Select-String -Path (Join-Path $SkillDst "SKILL.md") -Pattern "^name: peerlink" -Quiet)
if ($item -and ($item.LinkType -or $isOurs)) {
    if ($item.LinkType) { $item.Delete() } else { Remove-Item $SkillDst -Recurse -Force }  # eski kopya / eski bağ -> canlı sürüme bağla
    $item = $null
}
if (-not $item) {
    New-Item -ItemType Junction -Path $SkillDst -Target (Join-Path $Here "skills\peerlink") | Out-Null
    Write-Host "skill:  $SkillDst"
} else {
    Write-Warning "skill:  $SkillDst zaten var ve peerlink değil; elle birleştir"
}

# 3) Eşleştirme yapılmışsa (güncelleme) relay'i yeniden başlat, yapılmamışsa sonraki adımı söyle
Write-Host ""
$paired = $false
if (Test-Path $Cfg) {
    & $Py -c "import json,sys; c=json.load(open(sys.argv[1],encoding='utf-8-sig')); sys.exit(0 if c.get('secret') and c.get('peers') else 1)" $Cfg
    $paired = ($LASTEXITCODE -eq 0)
}
if (-not $NoStart -and $paired) {
    & $PL restart
    Write-Host ""
    & $PL doctor
} else {
    Write-Host "kurulum tamam. Sonraki adım, bu makineyi diğerine bağla (yeni bir terminalde):"
    Write-Host ""
    Write-Host "    peerlink setup"
}
