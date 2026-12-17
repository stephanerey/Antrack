[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$Installer,
    [Parameter(Mandatory)]
    [string]$UpgradeInstaller,
    [string]$PayloadDir,
    [string]$UpgradePayloadDir,
    [switch]$CheckAntrack
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-ValidationInstaller([string]$Path) {
    $candidate = Get-Item -LiteralPath $Path
    if ($candidate.Name -ne 'Setup-validation.exe' -or
        ([string]$candidate.VersionInfo.ProductName).Trim() -ne 'Antrack Installer Validation') {
        throw 'Use an installer built with build_installer.ps1 -Validation.'
    }
    return $candidate
}

function Invoke-InstallerProcess([string]$Path, [string[]]$Arguments, [string]$WorkingDirectory) {
    $startOptions = @{
        FilePath = $Path
        ArgumentList = $Arguments
        WorkingDirectory = $WorkingDirectory
        WindowStyle = 'Hidden'
    }
    $process = Start-Process @startOptions -Wait -PassThru
    if ($process.ExitCode -ne 0) {
        throw "'$Path' returned exit code $($process.ExitCode)."
    }
}

function Confirm-Payload([string]$SourceDir, [string]$InstalledDir) {
    if (-not $SourceDir) {
        return
    }
    $source = (Resolve-Path -LiteralPath $SourceDir).Path
    $files = @(
        Get-Item -LiteralPath (Join-Path $source 'Antrack.exe')
        Get-ChildItem -LiteralPath (Join-Path $source '_internal') -File -Recurse
    )
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($source.Length + 1)
        $installed = Join-Path $InstalledDir $relative
        if ((Get-FileHash -LiteralPath $file.FullName).Hash -ne (Get-FileHash -LiteralPath $installed).Hash) {
            throw "Installed file differs from the expected payload: $relative"
        }
        if ($relative.StartsWith('_internal\antrack_resources\data\', [StringComparison]::OrdinalIgnoreCase)) {
            $storedTime = (Get-Item -LiteralPath $installed).LastWriteTimeUtc
            if ([Math]::Abs(($file.LastWriteTimeUtc - $storedTime).TotalSeconds) -gt 2) {
                throw "Installed data timestamp differs from the expected payload: $relative"
            }
        }
    }
}

function Get-RegistryValue([string]$Path, [string]$Name) {
    if (Test-Path -LiteralPath $Path) {
        return (Get-Item -LiteralPath $Path).GetValue($Name)
    }
}

function Invoke-InstalledAntrack(
    [string]$ProgramDir, [string]$ProfileDir, [string]$WorkingDirectory,
    [string[]]$Arguments, [string]$ReportPath
) {
    $isolatedEnvironment = @{
        ANTRACK_USER_DATA_DIR = $ProfileDir
        ANTRACK_CONFIG_PATH = $null
        PATH = "$env:SystemRoot\System32;$env:SystemRoot"
        PYTHONHOME = $null
        PYTHONPATH = $null
        QT_PLUGIN_PATH = $null
        QT_QPA_PLATFORM_PLUGIN_PATH = $null
        QT_QPA_PLATFORM = $null
        SOAPY_SDR_ROOT = $null
        SOAPY_SDR_PLUGIN_PATH = $null
    }
    $callerEnvironment = @{}
    try {
        foreach ($name in $isolatedEnvironment.Keys) {
            $callerEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
            [Environment]::SetEnvironmentVariable($name, $isolatedEnvironment[$name], 'Process')
        }
        $executable = Join-Path $ProgramDir 'Antrack.exe'
        $reportedArguments = $Arguments + '--report' + ('"{0}"' -f $ReportPath)
        Invoke-InstallerProcess $executable $reportedArguments $WorkingDirectory
        $report = Get-Content -LiteralPath $ReportPath -Raw | ConvertFrom-Json
        if (-not $report.ok -or $report.profile -ne (Resolve-Path -LiteralPath $ProfileDir).Path) {
            throw "The Antrack report did not confirm the isolated profile: $ReportPath"
        }
        if ($Arguments -contains '--verify-install' -and $report.qt_platform -ne 'windows') {
            throw 'The installed runtime did not load the native Windows Qt platform.'
        }
    }
    finally {
        foreach ($name in $callerEnvironment.Keys) {
            [Environment]::SetEnvironmentVariable($name, $callerEnvironment[$name], 'Process')
        }
    }
}

$initialInstaller = Get-ValidationInstaller $Installer
$upgradeInstallerItem = Get-ValidationInstaller $UpgradeInstaller
$uninstallRegistry = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{C8A808DD-381B-4E10-AA47-71FC9C22255F}_is1'
$validationStartup = 'HKCU:\Software\Antrack Installer Validation'
$userStartup = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
if ((Test-Path -LiteralPath $uninstallRegistry) -or (Test-Path -LiteralPath $validationStartup)) {
    throw 'A previous installer validation is still registered. Uninstall it before another run.'
}

$fixtureRoot = Join-Path $env:TEMP ('antrack-setup-validation-' + [guid]::NewGuid().ToString('N').Substring(0, 12))
$fixtureInstall = Join-Path $fixtureRoot 'Program files'
$fixtureExecutable = Join-Path $fixtureInstall 'Antrack.exe'
$fixtureDesktopShortcut = Join-Path $fixtureInstall 'Desktop\Antrack.lnk'
$fixtureProfile = Join-Path $fixtureRoot 'User data'
$fixtureSettings = Join-Path $fixtureProfile 'config\settings.json'
$fixtureLegacySettings = Join-Path $fixtureProfile 'settings.txt'
$fixtureCache = Join-Path $fixtureProfile 'data\tle\example.tle'
$fixtureSession = Join-Path $fixtureProfile 'logs\sessions\sample.jsonl'
$fixtureExtra = Join-Path $fixtureInstall 'unmanaged.txt'
$migratedProfile = Join-Path $fixtureRoot 'Migrated profile'
$migratedHashes = @()
$null = New-Item -ItemType Directory -Force -Path @(
    (Split-Path -Parent $fixtureSettings), (Split-Path -Parent $fixtureCache), (Split-Path -Parent $fixtureSession)
)
[IO.File]::WriteAllText($fixtureSettings, '{"schema_version":1,"observer":{"name":"Preserved JSON profile"}}' + "`n")
[IO.File]::WriteAllText($fixtureLegacySettings, "[OBSERVER]`nNAME = Original INI profile`n")
Set-Content -LiteralPath $fixtureCache -Value 'preserved cache' -Encoding utf8
Set-Content -LiteralPath $fixtureSession -Value '{"session":"preserved"}' -Encoding utf8
$expectedProfile = Get-FileHash -LiteralPath $fixtureSettings, $fixtureLegacySettings, $fixtureCache, $fixtureSession
$previousValidationRoot = [Environment]::GetEnvironmentVariable('ANTRACK_SETUP_VALIDATION_ROOT', 'Process')
$previousDataRoot = [Environment]::GetEnvironmentVariable('ANTRACK_USER_DATA_DIR', 'Process')
$previousStartup = Get-RegistryValue $userStartup 'Antrack.TimeSync'
$validationStartupCreated = $false
$completed = $false

try {
    $env:ANTRACK_SETUP_VALIDATION_ROOT = $fixtureRoot
    $env:ANTRACK_USER_DATA_DIR = $fixtureProfile
    $installArguments = @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/DIR="{0}"' -f $fixtureInstall)
    )
    $installLog = Join-Path $fixtureRoot 'install.log'
    Invoke-InstallerProcess $initialInstaller.FullName ($installArguments + ('/LOG="{0}"' -f $installLog)) $fixtureRoot
    Confirm-Payload $PayloadDir $fixtureInstall

    if ($CheckAntrack) {
        $legacy = Join-Path $fixtureRoot 'Antrack 2.1.1 copy'
        $legacySettings = Join-Path $legacy 'settings.txt'
        $legacyCache = Join-Path $legacy 'src\data\tle\example.tle'
        $legacySession = Join-Path $legacy 'src\logs\sessions\sample.jsonl'
        $null = New-Item -ItemType Directory -Path (Split-Path -Parent $legacyCache), (Split-Path -Parent $legacySession) -Force
        [IO.File]::WriteAllText($legacySettings, @'
# This file is retained by the migrated profile.
[OBSERVER]
NAME = Imported test station
LATITUDE = 45.5
[TLE_GROUPS]
custom = preserved
[UNKNOWN]
reference = 00123
'@ + "`n")
        Copy-Item -LiteralPath $fixtureCache -Destination $legacyCache
        Copy-Item -LiteralPath $fixtureSession -Destination $legacySession
        $legacyHashes = Get-FileHash -LiteralPath $legacySettings, $legacyCache, $legacySession
        Invoke-InstalledAntrack $fixtureInstall $migratedProfile $fixtureRoot @(
            '--import-legacy', ('"{0}"' -f $legacy)
        ) (Join-Path $fixtureRoot 'migration.json')
        $migratedPaths = @(
            (Join-Path $migratedProfile 'settings.txt'),
            (Join-Path $migratedProfile 'data\tle\example.tle'),
            (Join-Path $migratedProfile 'logs\sessions\sample.jsonl')
        )
        $migratedHashes = Get-FileHash -LiteralPath $migratedPaths
        for ($index = 0; $index -lt $legacyHashes.Count; $index++) {
            if ($legacyHashes[$index].Hash -ne $migratedHashes[$index].Hash -or
                $legacyHashes[$index].Hash -ne (Get-FileHash -LiteralPath $legacyHashes[$index].Path).Hash) {
                throw 'A legacy fixture changed during migration or its copy differs.'
            }
        }
        Invoke-InstalledAntrack $fixtureInstall $migratedProfile $fixtureRoot @(
            '--verify-install'
        ) (Join-Path $fixtureRoot 'verify-initial.json')
    }

    Set-Content -LiteralPath $fixtureExtra -Value 'unmanaged file' -Encoding utf8
    $null = New-Item -Path $validationStartup
    $validationStartupCreated = $true
    $fixtureStartupCommand = '"{0}" --settings "{1}"' -f (Join-Path $fixtureInstall 'Antrack.exe'), $fixtureSettings
    $startupFixture = @{
        LiteralPath = $validationStartup
        Name = 'Antrack.SetupValidation'
        Value = $fixtureStartupCommand
        PropertyType = 'String'
    }
    $null = New-ItemProperty @startupFixture

    $upgradeLog = Join-Path $fixtureRoot 'upgrade.log'
    Invoke-InstallerProcess $upgradeInstallerItem.FullName ($installArguments + ('/LOG="{0}"' -f $upgradeLog)) $fixtureRoot
    Confirm-Payload $UpgradePayloadDir $fixtureInstall
    if (-not (Test-Path -LiteralPath $fixtureDesktopShortcut -PathType Leaf)) {
        throw 'The default desktop shortcut is missing.'
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($fixtureDesktopShortcut)
    if ($shortcut.TargetPath -ne $fixtureExecutable -or $shortcut.IconLocation -ne "$fixtureExecutable,0") {
        throw 'The desktop shortcut does not use the installed Antrack executable and icon.'
    }
    if ((Get-RegistryValue $validationStartup 'Antrack.SetupValidation') -ne $fixtureStartupCommand) {
        throw 'Upgrade changed the validation startup command.'
    }
    $installedVersion = Get-RegistryValue $uninstallRegistry 'DisplayVersion'
    if ($installedVersion -ne $upgradeInstallerItem.VersionInfo.ProductVersion.Trim()) {
        throw 'Windows did not register the expected upgrade version.'
    }
    if ($CheckAntrack) {
        Invoke-InstalledAntrack $fixtureInstall $migratedProfile $fixtureRoot @(
            '--verify-install'
        ) (Join-Path $fixtureRoot 'verify-upgrade.json')
        $migratedSettings = Join-Path $migratedProfile 'config\settings.json'
        $converted = Get-Content -LiteralPath $migratedSettings -Raw | ConvertFrom-Json
        if ($converted.schema_version -ne 1 -or $converted.observer.name -cne 'Imported test station' -or
            $converted.observer.latitude -ne 45.5 -or $converted.tle_groups.custom -cne 'preserved' -or
            $converted.unknown.reference -cne '00123') {
            throw 'Legacy settings did not survive JSON migration.'
        }
        $migratedHashes += Get-FileHash -LiteralPath $migratedSettings
        Invoke-InstalledAntrack $fixtureInstall $fixtureProfile $fixtureRoot @(
            '--verify-install'
        ) (Join-Path $fixtureRoot 'verify-preserved-profile.json')
        $freshProfile = Join-Path $fixtureRoot 'New profile'
        Invoke-InstalledAntrack $fixtureInstall $freshProfile $fixtureRoot @(
            '--verify-install'
        ) (Join-Path $fixtureRoot 'verify-new-profile.json')
        $freshSettings = Join-Path $freshProfile 'config\settings.json'
        $defaults = Get-Content -LiteralPath $freshSettings -Raw | ConvertFrom-Json
        if ($defaults.schema_version -ne 1 -or $defaults.sdr.source_mode -ne 'simulation' -or
            $defaults.pointing_server.enabled -ne $false -or $defaults.time_sync.enabled -ne $false -or
            (Test-Path -LiteralPath (Join-Path $freshProfile 'settings.txt'))) {
            throw 'The new profile did not use the bundled JSON defaults.'
        }
    }

    $uninstaller = Get-ChildItem -LiteralPath $fixtureInstall -Filter 'unins*.exe' -File | Select-Object -First 1
    if (-not $uninstaller) {
        throw 'The installer did not create an uninstaller.'
    }
    $uninstallLog = Join-Path $fixtureRoot 'uninstall.log'
    Invoke-InstallerProcess $uninstaller.FullName @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', ('/LOG="{0}"' -f $uninstallLog)
    ) $fixtureRoot
    if ((Test-Path -LiteralPath $fixtureExecutable) -or
        (Test-Path -LiteralPath $fixtureDesktopShortcut) -or
        (Test-Path -LiteralPath $uninstallRegistry)) {
        throw 'Uninstall left a managed program file or its registration.'
    }
    if (Get-RegistryValue $validationStartup 'Antrack.SetupValidation') {
        throw 'Uninstall did not remove the validation startup command owned by this installation.'
    }
    if (-not (Test-Path -LiteralPath $fixtureExtra -PathType Leaf)) {
        throw 'Uninstall removed an unmanaged file.'
    }
    $currentStartup = Get-RegistryValue $userStartup 'Antrack.TimeSync'
    if ($currentStartup -ne $previousStartup) {
        throw 'The regular Antrack startup command changed during validation.'
    }
    foreach ($item in @($expectedProfile) + @($migratedHashes)) {
        if ((Get-FileHash -LiteralPath $item.Path).Hash -ne $item.Hash) {
            throw 'A settings, cache, or session fixture changed during installation or removal.'
        }
    }
    $completed = $true
    Write-Output ([pscustomobject]@{
        Path = $fixtureRoot
        Installed = $initialInstaller.VersionInfo.ProductVersion.Trim()
        Upgraded = $installedVersion
        Uninstalled = $true
        ProfilePreserved = $true
        StartupVerified = $true
        DesktopShortcutVerified = $true
        PayloadVerified = [bool]$CheckAntrack
    })
}
finally {
    [Environment]::SetEnvironmentVariable('ANTRACK_SETUP_VALIDATION_ROOT', $previousValidationRoot, 'Process')
    [Environment]::SetEnvironmentVariable('ANTRACK_USER_DATA_DIR', $previousDataRoot, 'Process')
    if (-not $completed -and (Test-Path -LiteralPath $fixtureInstall -PathType Container)) {
        $remaining = Get-ChildItem -LiteralPath $fixtureInstall -Filter 'unins*.exe' -File | Select-Object -First 1
        if ($remaining) {
            Invoke-InstallerProcess $remaining.FullName @('/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART') $fixtureRoot
        }
    }
    if ($validationStartupCreated -and (Test-Path -LiteralPath $validationStartup)) {
        Remove-Item -LiteralPath $validationStartup
    }
}
