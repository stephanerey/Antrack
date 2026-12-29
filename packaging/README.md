# Antrack Windows x64 installer

Run `Setup.exe` for a per-user installation. Setup creates Start menu and desktop
shortcuts by default. To skip the desktop shortcut, clear the option in Setup.
The default program directory is `%LOCALAPPDATA%\Programs\Antrack`.

Antrack uses `%LOCALAPPDATA%\Antrack` for `config\settings.json`, `data` and
`logs\sessions`. Setup updates the binaries. Uninstall removes the installed
files and the matching startup entry, and preserves the data directory.
An update preserves existing profile files byte for byte. On the first run
after upgrading, Antrack migrates a legacy `settings.txt` to
`config\settings.json` when the JSON file is absent. This retains the observer,
horizon, antenna limits and custom entries and keeps the original INI file.
For a new profile, Antrack uses the bundled JSON defaults. Find the active path
and **Open settings folder** in **Tools → Settings → General → Startup & behavior**.

For version 2.3.0 and later, back up `config\custom_objects.json` alongside
`config\settings.json`. Local CSV sources remain at the paths selected by the
user. Copy those files separately if moving to a new station. See the
[profile guide](../docs/SETTINGS_PROFILE.md#personal-targets) for named profiles
and HTTPS caches.

## Import an earlier installation

Close Antrack and run the importer against a copy of the previous Antrack
directory, ideally before starting the installed app for the first time.
The importer copies settings, relevant cache files, logs and sessions. It
preserves existing destination files and the original directory. If it imports
legacy settings to a new profile, the next Antrack launch migrates the copied
`settings.txt` into that profile's `config\settings.json`.

```powershell
$antrackExe = Join-Path $env:LOCALAPPDATA 'Programs\Antrack\Antrack.exe'
$legacyCopy = 'C:\Backups\Antrack 2.1.1'
$report = Join-Path $env:TEMP 'antrack-migration.json'
$importArgs = @('--import-legacy', ('"{0}"' -f $legacyCopy), '--report', ('"{0}"' -f $report))
$result = Start-Process -FilePath $antrackExe -ArgumentList $importArgs -Wait -PassThru
Get-Content -LiteralPath $report
$result.ExitCode
```

## SDR

**Simulation** and **SDRBridge UDP** use the bundled application directly.
**Soapy direct** ships with a private SoapySDR 0.8.1 core, ABI 0.8 and the
SoapySDRPlay3 plugin. Direct SDRplay reception also uses the official hardware
API as a separate installation. [SDRplay Hardware API](https://www.sdrplay.com/hardware-api/)

## Build

Use CPython 3.12.10 x64, Git, Inno Setup 6 and the validated private SDRBridge
runtime. The repository must contain the approved local `de440s.bsp` and
`hip_main.dat` at the paths listed in the build script. The build checks their
fingerprints and takes the seed catalogues from the pinned Git revision.

```powershell
python -m venv .venv-build
.\.venv-build\Scripts\python.exe -m pip install --only-binary=:all: --no-deps -r packaging\requirements-windows.txt
.\.venv-build\Scripts\python.exe packaging\build_windows.py --output dist\Antrack-win-x64 --sdrbridge-root ..\SDRBridge
```

The output directory must be new. It contains `Setup.exe`, its SHA-256 file
and a manifest with dependency versions and packaged file hashes. For a build
that uses only UDP and Simulation, choose `--without-soapy`. For an onedir
payload, choose `--portable-only`. An explicit `--iscc` path can override
compiler discovery. Third-party notices are in `_internal\licenses`.

For a local maintenance check, run `Antrack.exe --verify-install --report check.json`
and wait for the exit code. This loads the Qt form, astronomical seed files,
scientific runtime and private Soapy core. It runs separately from antenna
control and SDR acquisition. To build and test an isolated installer, use
`build_installer.ps1 -Validation` and `validate_installer.ps1 -CheckAntrack`.
Those tests use a dedicated registration and temporary profiles. They verify
the legacy import and conversion, an untouched JSON profile during an upgrade,
and first-launch defaults.
