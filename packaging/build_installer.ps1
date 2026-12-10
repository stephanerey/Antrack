[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PayloadDir,
    [Parameter(Mandatory)]
    [string]$OutputDir,
    [Parameter(Mandatory)]
    [ValidatePattern('^\d+\.\d+\.\d+(\.\d+)?$')]
    [string]$Version,
    [string]$Iscc,
    [switch]$Validation
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$installerPayload = (Resolve-Path -LiteralPath $PayloadDir).Path
if (-not (Test-Path -LiteralPath (Join-Path $installerPayload 'Antrack.exe') -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $installerPayload '_internal') -PathType Container)) {
    throw 'The installer payload must contain Antrack.exe and its _internal directory.'
}

$vendorFiles = Get-ChildItem -LiteralPath $installerPayload -Recurse -File | Where-Object {
    $_.Name -like 'sdrplay_api.*' -or $_.Name -like 'mir_sdr_api.*' -or $_.Name -like 'SDRplay*API*.exe'
}
if ($vendorFiles) {
    throw 'Remove the SDRplay API redistributable from the Antrack payload. Install it separately from SDRplay.'
}

if (-not $Iscc) {
    $installerCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
        'C:\Program Files\Inno Setup 6\ISCC.exe'
    )
    $Iscc = $installerCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if (-not $Iscc) {
        $installerCommand = Get-Command ISCC.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($installerCommand) {
            $Iscc = $installerCommand.Path
        }
    }
}
if (-not $Iscc -or -not (Test-Path -LiteralPath $Iscc -PathType Leaf)) {
    throw 'Inno Setup 6 was not found. Supply the path to its ISCC.exe with -Iscc.'
}
$installerCompiler = (Resolve-Path -LiteralPath $Iscc).Path
$null = New-Item -Path $OutputDir -ItemType Directory -Force
$installerOutput = (Resolve-Path -LiteralPath $OutputDir).Path
$installerDefinitions = @(
    "/DAppVersion=$Version",
    "/DPayloadDir=$installerPayload",
    "/DOutputDirectory=$installerOutput"
)
$installerFilename = 'Setup.exe'
if ($Validation) {
    $installerDefinitions += '/DValidation'
    $installerFilename = 'Setup-validation.exe'
}

$installerScript = Join-Path $PSScriptRoot 'antrack.iss'
& $installerCompiler '/Qp' @installerDefinitions $installerScript | Out-Host
if ($LASTEXITCODE -ne 0) {
    throw "Inno Setup failed with exit code $LASTEXITCODE."
}
$installerPath = Join-Path $installerOutput $installerFilename
if (-not (Test-Path -LiteralPath $installerPath -PathType Leaf)) {
    throw 'Inno Setup did not create the expected installer.'
}
Write-Output $installerPath
