# Antrack

![Antrack Pass Preview showing the Moon's path, a measured site horizon, and the pointing gauges](src/antrack/manual_images/pass-preview.png)

**[Download Antrack for Windows x64 (Setup.exe)](https://github.com/stephanerey/Antrack/releases/latest/download/Setup.exe)** · [SHA-256](https://github.com/stephanerey/Antrack/releases/latest/download/Setup.exe.sha256)

Antrack is a Python desktop application for antenna tracking, pointing, and radio-noise scan workflows.

[User manual](src/antrack/USER_MANUAL.md) · [Changelog](CHANGELOG.md) · [GitHub releases](https://github.com/stephanerey/Antrack/releases)

**New in [Antrack 2.3.0](https://github.com/stephanerey/Antrack/releases/tag/2.3.0)** · Save your own targets in all five catalogues. Enter Az/El or RA/Dec, connect to an ephemeris source or import a [dated CSV](src/antrack/USER_MANUAL.md#supply-a-csv-ephemeris).

The application is built around:
- `PyQt5` for the user interface
- `qasync` for Qt/async integration
- `Skyfield` / SPICE-based ephemeris calculations
- Axis motion control and SDR-based measurements

## Main Features

- Track solar-system objects, spacecraft, stars, radio sources and satellites
- Control antenna azimuth and elevation
- Run fixed positioning and relative scan sequences
- Measure radio band power or SNR through the SDR backend
- Visualize scan grids, offsets, and tracking error evolution

## Repository Layout

```text
Antrack/
├── pyproject.toml         # Project metadata and dependencies
├── config/settings.json  # Local application configuration (created on first launch)
├── src/
│   ├── antrack/           # Main application package
│   │   ├── core/          # Hardware I/O, SDR, Axis, DSP
│   │   ├── gui/           # Qt user interface
│   │   ├── tracking/      # Tracking and scan logic
│   │   ├── threading_utils/
│   │   └── utils/
│   └── data/              # Ephemeris files, TLEs, catalogs
├── tests/                 # Pytest test suite
├── logs/                  # Runtime logs
└── docs/                  # Additional documentation
```

## Requirements

- Windows
- Python `3.12.x`
- Git

Recommended before first use:
- install the drivers needed by your SDR
- ensure the antenna controller is reachable from the PC

## Windows installer

Run `Setup.exe` and open **Antrack** from the Start menu or the desktop shortcut. The installer includes
Python, Qt, the initial astronomy data and the private Soapy runtime. Simulation
and SDRBridge UDP are available after installation. For a connected SDRplay
receiver in **Soapy direct**, install the official **SDRplay Hardware API 3.15**
separately. [SDRplay Hardware API](https://www.sdrplay.com/hardware-api/)

The default program directory is `%LOCALAPPDATA%\Programs\Antrack`. Settings,
caches, logs and sessions are kept under `%LOCALAPPDATA%\Antrack` and survive
updates and uninstall. The installation can import files from an explicit
Antrack 2.1.1 directory. [Windows build, migration and verification](packaging/README.md)

## Development installation

Open PowerShell and run:

```powershell
git clone https://github.com/stephanerey/Antrack.git
cd Antrack
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip setuptools wheel
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

If the `py` launcher is unavailable and `python --version` reports Python `3.12.x`, use `python -m venv .venv` to create the virtual environment. Otherwise, install Python 3.12 and make it accessible from PowerShell.

## Run the Application

From the repository root:

```powershell
.\.venv\Scripts\python.exe -m antrack.main
```

or, once the editable install is complete:

```powershell
antrack
```

## Run the Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

To verify the installed SR Method pack, use the same development environment:

```powershell
.\.venv\Scripts\python.exe scripts/codex/sr_post_install_check.py --root . --json
```

Manual validation is still recommended after GUI or threading changes:
- connect to the Axis controller
- start target tracking
- run an SDR session
- confirm the UI remains responsive while tracking and spectrum updates continue

## Target and compact views

Use **Target** to filter the catalogue by type and group. Click a row or press
Enter on it to select the target and update the gauges. Use **Start Tracking**
to start antenna movement and **Stop Tracking** to stop it. Sort by **Object**,
**Visibility** or **Next AOS**. The star
checkbox saves a bottom-row favorite without changing the active target. The
**User References** tab has a **Choose favorites** menu for configured positions.
Spacecraft browsing uses dated Horizons data or local SPICE kernels. Visible
spacecraft and favorites can queue a missing trajectory in the background.
Horizons requests run one at a time, and the table shows when a trajectory is
being fetched or remains unavailable. **Selected Target** identifies the
trajectory source. Its distance tooltip indicates whether the range is measured
from the observer site or from the center of Earth.

In **Target**, choose a catalogue and click **+ Add object…**. Fixed Az/El
holds a direction relative to the station. Fixed RA/Dec follows the sky as
Earth rotates. For a moving object, choose JPL Horizons, a NORAD ID from a
configured TLE group or a dated CSV file from disk or a public HTTPS URL.
**User defined** filters the list to your own entries. Right-click a custom
row to edit, duplicate or delete it. The [user manual](src/antrack/USER_MANUAL.md#add-a-custom-object)
explains coordinate formats, automatic updates and coverage limits.

To look for **Tianwen-2**, choose **Spacecrafts (DSN) → Active** and select
**Tianwen-2 (via Kamoʻoalewa)**. Antrack uses asteroid 469219 to estimate
pointing and Doppler while the probe is nearby. The approximation expires on
1 April 2027 at 00:00 UTC. The asteroid itself remains in **Solar System**.

For supported orbiters, **Selected Target**, the spacecraft cards and **Before Tracking**
show occultation by the primary body when data are available. JPL Horizons samples
the geometry at the active site every minute. A predicted ingress or egress is
reported with its time bracket. AOS and LOS continue to describe the site horizon.

Use **Pass Preview** to see the time and polar plots together and forecast
passes over 1, 2, 5, 7, 30 or 365 days. Select a pass in the table to plot it.
Spacecraft forecasts request the selected period separately from the live
trajectory and show the available dates when coverage is partial. The table
uses UTC and the geometric 0° horizon.

Select **View → Compact View** for side-by-side AZ and EL gauges, the target
name, the AZ and EL status readouts and emergency stop. **Full View** returns to
the previous layout.

## Session Telemetry

Antrack writes one versioned JSON Lines file per session under `src/logs/sessions/`.
It records antenna and connection state, selected target ephemerides, tracking
setpoints and errors, tracker commands, and scan states and measurements.
Existing CSV exports remain available.

Events have a session ID, an increasing sequence number, a source, a validity
flag and a UTC receipt time. Measurement times are included where the producer
provides them. Monotonic times are local to the producing process and suitable
for ordering and durations in a session. The tracking snapshot references the
antenna and target events used for the displayed error.

Azimuth and elevation are expressed in degrees. Antenna rates `az_rate` and
`el_rate` are in degrees per second. Raw counts and drive rates retain their
backend units. A scan point time marks the end of measurement processing. The
scan retains the requested metric and any unit reported by its measurement path.
Raw IQ is outside this journal.

Disk I/O runs in a background thread. A full queue can discard older pending
events, which are identifiable by sequence gaps and counted in the application
log. A disk failure leaves the live snapshot available. Session files are
retained locally for later analysis and replay.

## Pointing Server

An optional read-only TCP / JSON Lines stream shares live pointing, visibility,
occultation and Doppler with SDR software. Enable `POINTING_SERVER` in
**Tools → Settings → Pointing Server** and apply. The default listener is
`127.0.0.1:8877`. The protocol guide includes the reference client command.
[Pointing protocol](docs/POINTING_PROTOCOL.md)

## Time Sync

Open **Tools → Time Sync…**. Time Sync starts disabled. Check **Enable time
synchronization** and apply to enable measurements. The **Servers** tab lets you
enable each server, test it and choose a fixed server or automatic selection.
Unchecking the main switch cancels any pending measurement or correction
immediately. **Apply** saves the disabled state for the next launch. Cancelling
the edit restores the last saved configuration.

**Measure only** reports the signed offset (server minus PC), round-trip time
and uncertainty. **Manual correction** and **Automatic correction** use fresh
NTP/SNTP measurements within the maximum correction setting. The active scan,
tracking and positioning processes defer corrections. Windows must grant
system time privileges and let Antrack act as the single clock authority.
On a managed PC, leave Windows Time in charge and use Measure only for
independent readings.
[Windows clock API](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/nf-sysinfoapi-setsystemtime) · [Windows Time configuration](https://learn.microsoft.com/en-us/windows-server/networking/windows-time-service/Windows-Time-Service-Tools-and-Settings)

**Schedule** supports on-demand, one-shot and periodic measurements. **History**
displays measurement, correction and error records with a UTC offset plot and
CSV export. The history database is local to Antrack's logs. The optional
Time TCP/UDP and HTTP Date protocols provide indicative offsets only.
[SNTP](https://www.rfc-editor.org/rfc/rfc4330.html) · [Time Protocol](https://www.rfc-editor.org/rfc/rfc868.html) · [HTTP Date](https://www.rfc-editor.org/rfc/rfc9110.html#name-date)

**Settings → General → Startup & behavior** controls sign-in startup, minimized launch and the
notification-area icon. **Time Sync → Windows Time and LAN** contains the
Windows clock shortcut and the optional LAN listener. The listener uses a private or
loopback address and reports unsynchronized until the local clock has been
corrected from a valid, recent NTP/SNTP reference. For systems requiring clock
discipline with no signed-in user, Windows Time can act as the system service.

## SDR input

Use **SDR → IQ input** to select **Soapy direct**, **SDRBridge UDP** or
**Simulation**. A change stops acquisition. Use **Start** to run the new source.

In SDRBridge, add a UDP destination using **SDBU v2** and point it at Antrack's
listening address and port. On the same PC the defaults are `127.0.0.1:7355`.
For another destination or a second local consumer, configure a separate UDP
port using **UDP settings…**. The Antrack input reports receipt, interruptions,
packet loss and replay status. It accepts normalized CS16 and CF32. SDRBridge
sets the center frequency and sample rate. Spectrum, waterfall, receiver
selection and Noise Monitor run locally in Antrack.

Set **Noise avg.** to **0.0 s** to use the latest FFT for the displayed noise
level. **Trace avg.** controls spectrum smoothing independently.

The UDP and simulated inputs show normalized power in dBFS. Antrack clears
incomplete FFT windows across packet losses and stream or RF changes.
Live **SDRBridge UDP** and **Soapy direct** both support scans. SDRBridge
replay is available for the spectrum and Noise Monitor only.

## Scan measurement

Set **SDR → Noise avg.** to the desired averaging time and use **Scan → Settle (s)**
for the stable-position dwell. At each point, Antrack starts with an empty IQ
buffer after settling and averages fresh samples for at least the selected time.
The Scan tab shows the duration fixed at the start of the scan and the last
measured value. Power and SNR require at least three complete FFT windows,
including with the **0.0 s** setting.

The antenna must report distinct positions within the configured AZ and EL
tolerances, with three readings and 0.05° per axis by default. The settling
deadline is the dwell plus **Settle timeout margin** in the SCAN settings
(20 s by default). Position readings expire
after three position-poll intervals, bounded to 0.15–1 s. The position must
stay within tolerance through the first reading at or after the last IQ
sample. The IQ budget is twice the duration rounded to whole FFT windows plus
0.5 s, with a minimum of 1 s.

**Estimated timing** means the live scan uses the PC's reception clock.
After settling, Antrack waits at least 100 ms and discards at least 100 ms
of samples before integrating. Temporary SDR read failures allow up to three
attempts per point. After three failures, the scan marks the point lost and
continues. A change to the SDR source or RF settings interrupts the scan.
Radio and network buffering can delay IQ, so these results are excluded
from precision pointing diagnostics. **Simulation** uses its own generation
clock. The sample CSV records the timing source in `iq_time_source`.

### Scan peak and map

![Simulated GRID scan showing the measured points, interpolated heatmap, and fitted peak](src/antrack/manual_images/scan.png)

**GRID** measures the 2D raster and then acquires an elevation cut at the peak
azimuth. On a moving target, the cut follows the target at that azimuth offset.
**Auto fit** uses a local quadratic fit on a complete neighborhood of measured
grid points and refines the elevation along the cut. **Cross** uses separate
1D fits on its two cuts. **Post Process** displays the fit quality, the cut
azimuth, and the reason when the estimate falls back to the best measured
sample. **Best measured sample** selects that result directly.

**Interpolate map** fills supported cells between raster points for display.
White rings show acquired points. A cyan marker shows the fitted peak when
available. The acquired samples and CSV data retain their original values.

During a scan, the gauges show the target or scan center as **Set**, the
measured position as **Actual**, and the commanded scan **Offset**. **Error**
is the measured displacement from **Set**. **Residual** is the difference
between the measured and commanded positions. Sessions recorded with this
version can show these values during replay.

## Session Replay

Open **Tools → Session Replay...** and choose a saved JSONL file to review a
session. Use Play, Pause and the time slider to inspect the archived values in
the main window’s gauges and Selected Target panel. A gauge shows **Set** for a
recorded setpoint and **Target** for an ephemeris angle when a setpoint is absent.
Closing the replay restores the live display. Stop controls remain available
during replay. The journal currently being recorded becomes available for replay
after it is closed.

## Motion diagnostics

Open **Motion Diagnostics** for live data or load an archived session. Select
an axis and a time window to compare measured position, setpoint, rate, errors
and recorded orders on a common monotonic time scale. Commands, step responses
and repeatability appear below the plots. The step response measures observed
motion after a recorded host command. It uses a 0.05° settling band held for at
least 0.5 s. Repeated moves compare endpoints at the same target and approach
direction. Data gaps and unsupported metrics stay visible.

The speed controls on some backends use driver units. Select **Drive setting**
for those values. Rates in °/s use verified position timing or explicit
physical rate fields. Older records with receipt-only timing can show position
but cannot establish a physical response delay.

The RF analysis can combine multiple archived sessions. It reports the
coverage needed to check repeatability, backlash, coordinate zeros, AZ axis
tilt, orthogonality, flexure and periodic residuals. Physical estimates require
qualified target-relative RF peaks from a comparable pointing frame and
tuning. Simulation can verify the display and the export workflow. Physical
model estimates require measured RF sessions.

After a completed tracking-relative scan of **Sun**, use **Save Solar Result…**
to export its peak, fit quality, scan parameters and acquisition records as
JSON. The existing CSV option remains available. The solar export is a
measurement record for later calibration work.

## Configuration

A development run uses `config/settings.json` from the repository root. An installed
copy uses `%LOCALAPPDATA%\Antrack\config\settings.json`. At first launch Antrack
copies the values of the existing profile into JSON and keeps the legacy files.
The [default profile](packaging/settings.default.json) shows the supported JSON format.
See [Profiles, migration and recovery](docs/SETTINGS_PROFILE.md) for explicit paths, manual edits and backups.

Back up `custom_objects.json` alongside `settings.json`. A named profile such as
`station.json` uses `station.custom_objects.json`. Keep copies of any local
CSV ephemerides too, since the catalogue stores their absolute paths.

Open **Tools → Settings** to edit the profile, including favorites and Noise Monitor preferences.
**Apply** validates and saves all edited pages together. The editor shows the saved and active
values for settings that need a safe tracking cycle, idle hardware or a fresh connection.
Use **General → Startup & behavior** to open the settings folder or review edits made on disk.

In **Tools → Settings → Artificial Horizon**, enter or paste azimuth/elevation points, or import
a profile. Apply to update visibility and AOS/LOS once motion and scanning are idle. **Pass Preview** shows
the profile on both plots. Its **Before Tracking** tab estimates where the selected pass fits the
local antenna limits. **Other Site** computes a separate forecast using the geometric horizon.

**Tools → Settings → Antenna Controller → Axis readback** displays AxisDriver register values, firmware and age by
axis. **Read from Axis** requests a read-only refresh while the drives are stopped. The CW and CCW
limit values come from registers 108 and 109. Antrack prefers a complete, valid Axis readback and
uses the forbidden zones in the configuration file when the readback is unavailable. Select
**Local** in **AXIS_REPOSITIONING → Travel limit source** to always use the file.

**Before Tracking** shows a read-only repositioning estimate from a fresh, referenced antenna
position. Under **Antenna Controller → Travel & repositioning**, enter conservative AZ and EL speeds,
the settling allowance and the measured mechanical AZ bounds for use with local limits. The estimate shows the waiting
point and reacquisition time when the full route fits the travel and forbidden sectors.

For a planned flyby, open **Ephemeris → Flyby Precision**. Enter a target and a UTC start and end time,
up to 24 hours apart, and apply at rest.
Selecting the target within two hours of the window queues the topocentric Horizons
trajectory. Antrack interpolates the precomputed 10-second samples locally and
identifies the trajectory as **Horizons · 10 s** while covered. An incomplete window
can leave gaps in the pass forecast.
Use the same page to inspect the loaded table, including
its source, UTC coverage, number of samples and gaps. The tab also shows a table
loaded in advance, before the active window starts.

You can override the configuration path with:

```powershell
$env:ANTRACK_CONFIG_PATH = "C:\path\to\settings.json"
antrack
```

Typical configuration areas include:
- observer coordinates
- antenna limits and motion speeds
- network settings for the Axis controller
- scan offsets and tracking thresholds
- optional CPU-saving limits for tracking and SDR refresh

### CPU-Optimized Mode

The optional `[PERFORMANCE]` section can reduce runtime load on low-power PCs.

Key settings:
- `CPU_OPTIMIZED = true` enables the low-CPU profile
- `MIN_MOVE_DURATION` increases the minimum tracking cadence
- `FFT_FPS` caps SDR FFT refresh work
- `PLOT_REFRESH_FPS` caps spectrum display updates
- `MAX_FFT_SIZE` limits the effective FFT size (default cap: `2048`)

See the [CPU tuning guide](docs/cpu_optimized.md) for configuration and manual validation steps.

## Data Files

The repository contains runtime data under `src/data/`, including:
- planetary ephemeris files
- TLE files
- source and catalog CSV files

These files should not be overwritten casually on a production setup.

## Typical First Start Checklist

1. Run the [Windows installer](#windows-installer) or follow the [development installation](#development-installation) steps.
2. Start Antrack and review the observing site and hardware in **Tools → Settings**.
3. Select an object in **Target** and check the predicted angles before connecting.
4. Connect to the Axis controller.
5. Verify live antenna telemetry.
6. Start the SDR if needed.
7. Select a target and begin tracking or scanning.

## Development Notes

- Internal imports are absolute under `antrack`
- Tests use `pytest`
- The main entry point is `antrack.main:main`

## License

Copyright © 2026 Stéphane Rey. Antrack is distributed under the GNU General Public License v3 or later. [License](LICENSE) · [Third-party notices](packaging/THIRD_PARTY_NOTICES.md)
