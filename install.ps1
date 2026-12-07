# peerlink install (Windows): the `peerlink` command and the Claude Code skill. No administrator rights needed.
# Connecting machines to each other is a separate step: after installing, run `peerlink setup`.
#
#   .\install.ps1             # install (safe to re-run: repairs the command, the skill and PATH)
#   .\install.ps1 -NoStart    # don't restart the relay even if the config is complete
[CmdletBinding()]
param([switch]$NoStart)
$ErrorActionPreference = "Stop"
$Here     = Split-Path -Parent $MyInvocation.MyCommand.Path
$Bin      = Join-Path $HOME ".local\bin"
$Cfg      = Join-Path $HOME ".config\peerlink\config.json"
$SkillDst = Join-Path $HOME ".claude\skills\peerlink"

# 0) Find a real Python 3.9+ (the Microsoft Store redirector "python.exe" under WindowsApps is not a real Python)
$Py = $null
foreach ($cand in @("python", "py")) {
    $c = Get-Command $cand -ErrorAction SilentlyContinue
    if (-not $c) { continue }
    $exe = & $c.Source -c "import sys; print(sys.executable if sys.version_info >= (3, 9) else '')" 2>$null
    if ($LASTEXITCODE -eq 0 -and $exe) { $Py = $exe.Trim(); break }
}
if (-not $Py) { Write-Error "Python 3.9+ not found (install it from python.org; tick 'Add python.exe to PATH' during setup)"; exit 1 }

# 1) Komut
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
if (Get-Command pipx -ErrorAction SilentlyContinue) {
    pipx install --force $Here *> $null
    Write-Host "command: installed with pipx"
} else {
    $shim = "@echo off`r`n`"$Py`" `"$Here\peerlink\relay.py`" %*`r`n"
    [IO.File]::WriteAllText((Join-Path $Bin "peerlink.cmd"), $shim, [Text.Encoding]::ASCII)
    Write-Host "command: $Bin\peerlink.cmd"
}
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (($userPath -split ";") -notcontains $Bin) {
    [Environment]::SetEnvironmentVariable("Path", ($userPath.TrimEnd(";") + ";" + $Bin), "User")
    Write-Host "path:    $Bin added to the user PATH; open a new terminal"
}
if (($env:Path -split ";") -notcontains $Bin) { $env:Path = "$Bin;$env:Path" }
$PL = Join-Path $Bin "peerlink.cmd"
if (-not (Test-Path $PL)) { $PL = (Get-Command peerlink).Source }

# 2) Skill: junction (a symlink needs admin/developer mode, a junction doesn't)
New-Item -ItemType Directory -Force -Path (Split-Path $SkillDst) | Out-Null
$item = Get-Item $SkillDst -Force -ErrorAction SilentlyContinue
$isOurs = $item -and (Test-Path (Join-Path $SkillDst "SKILL.md")) -and (Select-String -Path (Join-Path $SkillDst "SKILL.md") -Pattern "^name: peerlink" -Quiet)
if ($item -and ($item.LinkType -or $isOurs)) {
    if ($item.LinkType) { $item.Delete() } else { Remove-Item $SkillDst -Recurse -Force }  # old copy / old link -> link to the live version
    $item = $null
}
if (-not $item) {
    New-Item -ItemType Junction -Path $SkillDst -Target (Join-Path $Here "skills\peerlink") | Out-Null
    Write-Host "skill:   $SkillDst"
} else {
    Write-Warning "skill:   $SkillDst already exists and is not peerlink; merge it by hand"
}

# 3) If the machine is already paired (an update) restart the relay, otherwise print the next step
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
    Write-Host "install complete. Next step, connect this machine to the other one (in a new terminal):"
    Write-Host ""
    Write-Host "    peerlink setup"
}
