$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$activateScript = Join-Path $projectRoot "venv39\Scripts\Activate.ps1"

if (-not (Test-Path -LiteralPath $activateScript)) {
    throw "Environnement virtuel introuvable : $activateScript"
}

Set-Location -LiteralPath $projectRoot
& $activateScript

Write-Host "Lancement d'Antrack depuis $projectRoot" -ForegroundColor Cyan
Write-Host "Fermez cette fenetre pour arreter la console." -ForegroundColor DarkGray
antrack
