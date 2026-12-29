# Antrack 2.3.0 User Manual

Antrack predicts where an astronomical target is, points an antenna through a compatible controller, and records the pointing and RF measurements. You can browse targets, preview passes, inspect saved sessions, and try the SDR displays with the antenna disconnected.

Open **Help → User Manual** in Antrack to read this guide offline. [Antrack user manual on GitHub](https://github.com/stephanerey/Antrack/blob/main/src/antrack/USER_MANUAL.md)

**New in 2.3.0** · [Add a custom object](#add-a-custom-object) · [Locate Tianwen-2](#locate-tianwen-2-near-kamoʻoalewa) · [Supply a CSV ephemeris](#supply-a-csv-ephemeris)

## Contents

1. [Install and start Antrack](#1-install-and-start-antrack)
2. [Configure the observing site and connect the antenna](#2-configure-the-observing-site-and-connect-the-antenna)
3. [Select a target and read the pointing display](#3-select-a-target-and-read-the-pointing-display)
4. [Preview passes and configure the site horizon](#4-preview-passes-and-configure-the-site-horizon)
5. [Track a target and inspect mechanical limits](#5-track-a-target-and-inspect-mechanical-limits)
6. [Work with spacecraft, flyby tables and Doppler](#6-work-with-spacecraft-flyby-tables-and-doppler)
7. [Connect the SDR and use Noise Monitor](#7-connect-the-sdr-and-use-noise-monitor)
8. [Measure and export a scan](#8-measure-and-export-a-scan)
9. [Record, replay and diagnose a session](#9-record-replay-and-diagnose-a-session)
10. [Synchronize and monitor the PC clock](#10-synchronize-and-monitor-the-pc-clock)
11. [Share live pointing with another application](#11-share-live-pointing-with-another-application)
12. [Find data and troubleshoot issues](#12-find-data-and-troubleshoot-issues)

## 1. Install and start Antrack

1. Close any running copy of Antrack. Download and run the [Windows x64 installer](https://github.com/stephanerey/Antrack/releases/latest/download/Setup.exe) and accept the per-user installation. It includes Python, Qt, initial astronomy data and a private Soapy runtime. The [2.3.0 release](https://github.com/stephanerey/Antrack/releases/tag/2.3.0) includes the installer and SHA-256 checksum for this manual's version.
2. Open **Antrack** from the Start menu or the desktop shortcut. Setup selects the desktop shortcut by default. The default program directory is `%LOCALAPPDATA%\Programs\Antrack`.
3. Open **Tools → Settings → Observer → Observing site** and enter your site's latitude, longitude and altitude. Latitude is positive north, longitude positive east and altitude is in metres. Apply while the antenna and scan are idle.
4. To try the app without an antenna, select **Moon** or **Sun** in **Target** and open **Pass Preview**. Then select **Simulation** in **SDR → IQ input** and press the top-bar SDR **Start** button to try the spectrum and Noise Monitor.

The Windows package supports **Simulation** and **SDRBridge UDP** after installation. A direct connection to SDRplay hardware also requires the separate official SDRplay hardware API. [SDRplay Hardware API](https://www.sdrplay.com/hardware-api/)

### Update, import or uninstall

- For an existing installed copy, close Antrack before running the new installer. Its per-user settings, caches and sessions are stored separately from the program files.
- To import a folder-based 2.1.1 installation, make a backup copy, then import from it before the first launch whenever possible. The importer copies settings, relevant astronomy files and logs. It preserves files already present at the destination, including any settings the first launch has already created. Read the report to see which files were copied or preserved.
- Uninstall from **Windows Settings → Apps → Installed apps**. The installed files and the matching sign-in startup entry are removed. The user profile directory is preserved.

This PowerShell example imports a backup of the old installation using the default program directory.

```powershell
$exe = Join-Path $env:LOCALAPPDATA 'Programs\Antrack\Antrack.exe'
$backup = 'C:\Backups\Antrack 2.1.1'
$report = Join-Path $env:TEMP 'antrack-migration.json'
$importArgs = @('--import-legacy', ('"{0}"' -f $backup), '--report', ('"{0}"' -f $report))
$result = Start-Process -FilePath $exe -ArgumentList $importArgs -Wait -PassThru
Get-Content -LiteralPath $report
$result.ExitCode
```

## 2. Configure the observing site and connect the antenna

**Tools → Settings** groups settings by function. Use **Ctrl+F** to find a label or an older configuration key. **Apply** validates and saves all edited pages together. **OK** saves and closes the window. **Cancel** discards edits made since the last save. **Reset to default** removes a profile override from the draft. Pending changes show both **Active** and **Saved** values and remain accessible from the main window’s **Settings status** button. Select a row to use **Retry group** or review **Restore group’s active values**. **General → Startup & behavior** controls sign-in startup, minimized launch and notification-area behavior. **General → Favorite targets** and **SDR → Noise Monitor** use the same profile.

In **Antenna Link**, choose the mode that matches your controller before pressing **CONNECT**. Verify the endpoint, firmware or version when supplied, and fresh azimuth and elevation feedback before moving the antenna. Disconnect before changing mode.

- **AxisDriver** connects to separate Axis modules over RS485. Set the COM port, baud rate and both slave addresses in **AXIS_DRIVER**. Use **Tools → RS485 Monitor** to inspect exchanges when diagnosing the link.
- **Axis Server** connects to the network Axis controller. Set its address and port in **AXIS_SERVER**.
- **PstRotator** uses the configured host and UDP command and response ports in **PST_ROTATOR**.

In **ANTENNA**, review park coordinates, offsets, forbidden ranges, speeds and pointing tolerances before using **Park**, **GoTo**, **CW**, **CCW** or the elevation jog buttons. Match these values to the actual installation. On AxisDriver, verify the axis reference or index indicators and clear any motor fault before attempting motion. Keep the antenna travel area clear when testing. Use the physical stop circuit when personnel or equipment are at risk.

## 3. Select a target and read the pointing display

1. In **Target**, choose **Solar System**, **Satellites**, **Spacecrafts (DSN)**, **Stars** or **Radiosources**, then choose a subgroup if offered.
2. Type a name or identifier in the filter to narrow the list. Click a row or press Enter on it. The selection becomes the active object and updates **Selected Target** and the gauges. The selection itself sends no movement command.
3. Click **Object**, **Visibility** or **Next AOS** to sort. Click the same column again to reverse the sort. Status labels identify visibility, a missing ephemeris and spacecraft occultation when available.
4. Use the star checkbox to add or remove a favorite without changing the active object. The bottom tabs follow the same catalogue order. The Sun, Moon and planets are checked by default. **Stars** lists the local Hipparcos catalogue, searchable by HIP number or the available common names. Entries without coordinates show no pointing data. Use the page controls when favorites span multiple pages.

To save a fixed pointing position, connect the antenna, open **User References** at the bottom, and select **Save Current Position…**. Confirm the name after checking the measured azimuth and elevation. The tile appears as soon as Antrack saves it to the profile. **Choose favorites** controls which saved references appear. **Delete Reference…** lists all saved references, including hidden ones. Select a name and confirm the deletion to free its slot. To edit a saved position, use **Settings → Antenna Controller → Reference positions**.

The gauges show **Set** for the target or requested pointing position, **Actual** for antenna feedback, and **Error** for the measured difference when both readings are available. After **Stop Tracking**, ephemerides for the selected target continue to update. With the antenna disconnected, the selected target angles are still useful and the measured position and error remain unavailable. Azimuth runs clockwise from true north. A negative elevation means the object is below the geometric horizon.

**Selected Target** also shows the next known event, the relevant AOS and LOS, duration and maximum elevation when available. AOS means acquisition of signal at the site horizon crossing. LOS means loss of signal at the opposite crossing. These are predictions. The range tooltip identifies whether a displayed distance is relative to the observer (topocentric) or to Earth's centre (geocentric).

![Target tab showing the spacecraft catalogue, visibility, and favorites, with the Moon active in Selected Target](manual_images/target.png)

The table is browsing the spacecraft catalogue while the Moon remains the active target. The predicted angles appear under **Set** while the antenna is disconnected.

Choose **Compact View** in the top bar or **View** menu to show side-by-side gauges, the selected target, connection and tracking state, and each axis's motion and rates. **Endstop**, **Index**, and **Motor** use the same colored indicators as in Full View. Hover over a light for its state. **Emergency Stop** remains accessible there. **Full View** restores the main layout.

![Compact View showing the selected target, antenna status, and side-by-side azimuth and elevation gauges](manual_images/compact-view.png)

### Add a custom object

Stop motion and scanning. In **Target**, choose a catalogue and click **+ Add object…**. Enter a name and choose the position source. The category determines where the object appears. The source determines how Antrack calculates its position.

- **Fixed azimuth / elevation** keeps a local pointing direction. Enter decimal degrees or `ddd:mm:ss.s` for AZ and `±dd:mm:ss.s` for EL. **Use current antenna position** copies a live measurement.
- **Fixed right ascension / declination (ICRS)** follows the sky as Earth rotates. Enter RA in hours (`13:17:25.0` or decimal hours) and Dec in degrees (`−00:30:00.0` or decimal degrees). A moving object's own motion requires updated coordinates.
- **JPL Horizons** updates the trajectory by numeric ID. Use **Find target** to verify the identity and current coverage. For asteroids, include the trailing semicolon, as in `469219;`. If you are using one body's trajectory to point at another, check **Approximate another object's position with this target**.
- **Satellite (TLE / NORAD)** uses the latest available elements from a configured TLE group. Enter the NORAD number and click **Find satellite**.
- **CSV ephemeris** follows a [time series for your station](#supply-a-csv-ephemeris).

For either fixed source, click **Preview** to check the current Az/El at your observing site. For example, try RA `13:17:25.0` and Dec `+27:53:57.7` with the antenna disconnected. These example coordinates illustrate the format only.

For Horizons or CSV, clear **Request automatic ephemeris updates** to use the local cache. Use **Find target** or **Check table** to refresh it manually. Another target can update the same shared data. NORAD uses the configured TLE group refresh schedule.

Set **Valid until (UTC)** for a temporary position. Review **Add to favorites**, then click **Save and select**. This sends no motion command. Check **Position source** in **Selected Target**, the site and the predicted angles before starting motion. If the position expires or coverage is lost, Antrack clears the setpoint and stops tracking. Verify the updated position before restarting.

### Update a saved position

1. Stop tracking and scanning. In **Target**, choose the object's category and check **User defined**.
2. Right-click its row and choose **Edit object…**. Replace the RA and Dec, then click **Preview**. For a moving object, check the date of the new coordinates and update **Valid until (UTC)** if needed.
3. Click **Save and select**. Antrack keeps the same object and its favorite. Check the new angles in **Selected Target** before pressing **Start Tracking**.

![Editing a saved RA/Dec direction with an example UTC deadline](manual_images/coordinates.png)

You can change the source in the same editor, for example from fixed RA/Dec to a Horizons ID. Choose **Duplicate object…** to keep both positions. **Delete object…** also removes the favorite. Built-in entries can be duplicated into your personal catalogue.

## 4. Preview passes and configure the site horizon

### Preview a pass

1. Select the object in **Target** and open **Pass Preview**.
2. Choose **Forecast range**. The available periods are **1**, **2**, **5**, **7**, **30** and **365 days**. Forecast coverage is shown below the plots. A long-range forecast can take longer to calculate or fetch.
3. Select a row in **Passes** to show that pass. Read the date, AOS, LOS, maximum elevation and duration. The table uses UTC. If a pass is already in progress or the forecast coverage is partial, some fields can be unavailable.
4. Read the azimuth on the left scale and the elevation on the right scale of the time plot. The polar plot shows the path around the site. Markers identify the horizon crossings, peak elevation and the current position where applicable.

![Pass Preview showing a time plot, a polar track, the orange site horizon, and the UTC pass table](manual_images/pass-preview.png)

The orange profile shows the site horizon. In the polar plot it outlines the obstruction in each direction. The two endpoints of the track mark acquisition and loss of signal.

The spacecraft forecast uses a separate ephemeris window. Check the displayed coverage before inferring that a blank period has no passes. An unavailable interval can mean the target data end before the requested date. Long forecasts for Earth satellites are also sensitive to TLE age and orbital changes.

**Other Site…** lets you try a forecast for different coordinates at a geometric 0° horizon. It is independent of the active observer and does not affect antenna commands. Use **Use Active Site** to return.

### Enter or import a measured horizon

1. Open **Tools → Settings → Artificial Horizon** and check **Use the artificial horizon for this observer**.
2. Enter one azimuth/elevation pair in degrees per line, use **Paste points**, or use **Import file…**. Azimuth increases clockwise from true north. A single pair applies its elevation all the way around. Multiple points are interpolated around the full circle, including across north. Here is a four-point profile.

```text
0, 8
90, 14
180, 6
270, 10
```

3. For a Lady Heather signal map, import the `.sig` file and check the import summary. This format estimates the horizon from the lowest observations by azimuth. Antrack also accepts supported two-column profile files. Review the resulting profile if the signal map is sparse or has gaps.
4. Apply the profile. Antrack updates **Pass Preview** once motion and any scan sequence have ended. The active profile is outlined in orange with a translucent fill, limited to the geometric 0° circle in the polar view. The site profile changes visibility, AOS and LOS wherever it is above the geometric horizon.

The site horizon models line-of-sight obstructions. Antenna travel limits govern where the mechanism can move. Review both before committing to a pass.

## 5. Track a target and inspect mechanical limits

1. Connect the controller and verify its status and position. Select a target and verify its ephemeris, visibility and planned path.
2. Check **Pass Preview → Before Tracking** for sections that fit the site horizon and the antenna's constraints, plus known spacecraft occultation. When valid feedback and a feasible route are available, this panel estimates the waiting point and the earliest reacquisition. **Refresh Plan** recalculates the estimate. Select **Simulate** and move the slider to check the predicted mechanical AZ and EL, positioning, settling, waiting and tracking stages. **Stop Simulation** closes the read-only preview. Automatic movement to the waiting point still requires on-bench qualification.

Within **Simulate**, **Run Rehearsal** runs the positioning, waiting and handoff logic against a virtual axis. **Inject Stale Feedback** lets you check the transition to Hold after a position has expired. **Stop Rehearsal** stops the virtual run. A new rehearsal requires a fresh plan when the current one expires.
3. Press **Start Tracking** in **Selected Target**. Watch the antenna status, setpoint, feedback and error. Driver alarms, invalid references, missing updates or mechanical limits can prevent or interrupt a command.
4. Press **Stop Tracking** to stop the tracking movement and retain live target ephemerides. Use **Emergency Stop** when you need to stop motion immediately. Verify that the physical antenna has stopped, particularly after a connection fault.

### Axis parameters and fallback limits

With AxisDriver connected and the drives stopped, open **Tools → Settings → Antenna Controller → Axis readback** and choose **Read from Axis**. Check AZ and EL separately. The readback shows motion, direction, position, limit state, firmware release, index, motor alarm, and CW and CCW travel limits. It also shows the effective limit source and the readback age.

The **Endstop** indicator is white when monitoring is disabled, green when monitoring is active and the endstop is clear, and red when the endstop is reached or the firmware is forcing a return. The **Motor** indicator is green when the motor alarm is clear and red while the alarm is active. Hover over an indicator for the reported state.

Antrack prefers a complete, valid Axis readback. Registers `108` and `109` report CW and CCW limits in hundredths of a degree. Antrack reads CCW as signed and also handles a wrapped AZ value such as 351° when the signed interpretation exceeds a full turn and the wrapped interpretation defines a valid sector. **Axis Parameters** then shows the wrapped value and the mechanical travel separately. If the readback is unavailable or invalid, Antrack uses the local forbidden ranges. Set **AXIS_REPOSITIONING → Travel limit source** to **Local** to select the local configuration explicitly. For a local repositioning estimate, provide measured AZ travel bounds, conservative rates and a settling allowance. A mathematically short path can still cross a forbidden sector or exceed mechanical travel.

The elevation gauge covers −10° to 100°. **Active forbidden sectors** lists the regions below the lower Axis soft limit and above the upper limit within that displayed range. For a lower limit of −0.2° and an upper limit of 75°, those regions are `-10...-0.2, 75...100`. **Mechanical travel for preview** includes the additional 0° to 90° bounds used by automatic planning.

When AxisDriver reports **Reached** or **Forced return** and Antrack can identify the endstop side, hold the opposite manual jog button to move away and release it to stop. Use **CCW** at the CW endstop, **CW** at the CCW endstop, **Down** at the upper elevation endstop and **Up** at the lower elevation endstop. Both directions are available again once the endstop clears. Hover over a disabled arrow for the reason.

## 6. Work with spacecraft, flyby tables and Doppler

### Spacecraft visibility and range

Open the **Spacecraft** catalogue. The app retrieves missing current trajectories in the background for on-screen or favorited spacecraft. Use **Selected Target** for source, current AZ and EL, and range when present. **Fetching…** means data are being requested. **No data** can indicate missing current coverage, an unavailable response or a source that cannot provide that object. A spacecraft above the site horizon can still be **Occulted** by its primary body. **Unverified** means occultation has not been established. Check tooltips for the body, source and next predicted transition if available.

Antrack uses JPL Horizons for supported observer ephemerides and can use local SPICE kernels with suitable coverage. Horizons occultation samples have minute-scale transition brackets. AOS and LOS refer to the site horizon. Occultation ingress and egress are separate events.

### Locate Tianwen-2 near Kamoʻoalewa

1. In **Target**, clear **User defined** to include built-in objects. Choose **Spacecrafts (DSN) → Active**, search for `Tianwen` and select **Tianwen-2 (via Kamoʻoalewa)**.
2. Wait for a current trajectory. In **Selected Target**, check that **Position source** shows **Approximate** and the Horizons identifier `469219;`. Verify that the probe is still near the asteroid before using this pointing.
3. Use **Approx. Doppler** as an initial tuning estimate. Both pointing and Doppler come from the asteroid's trajectory. The probe's relative motion can shift its signal.

The approximation expires on **1 April 2027 at 00:00 UTC**. The asteroid itself remains available under **Solar System**. Search for `469219` or `2016 HO3`.

### Supply a CSV ephemeris

Choose a local file or a trusted public HTTPS URL and click **Check table**. Use apparent topocentric directions for the active station expressed on ICRF axes. Changing sites requires a matching table. This example illustrates the format only.

```csv
UTC,RA_hms,DEC_dms
2030-01-01T12:00:00Z,13:17:25.0,+27:53:57.7
2030-01-01T12:05:00Z,13:17:25.5,+27:54:03.8
```

Use UTF-8, up to 4 MiB and 2–50,000 samples in strictly increasing UTC order. End each UTC timestamp with `Z` or `+00:00`. Antrack interpolates between samples only. Check spacing and coverage before tracking. When automatic updates are enabled, Antrack checks local files for changes and refreshes HTTPS tables hourly while in use. A failed refresh preserves the last valid table within its original coverage. Use a URL that serves the CSV directly without redirects. Keep credentials and private tokens out of URLs.

### Configure a high-cadence flyby

1. Open **Tools → Settings → Ephemeris → Flyby Precision**.
2. Enable **Flyby precision** and enter the spacecraft's Horizons catalogue name or numeric ID in **Spacecraft target**. Set **Start UTC** and **End UTC** using ISO 8601 timestamps such as `2030-01-01T12:00:00Z`. Use a window of up to 24 hours. Apply once motion and scanning are idle.
3. Select the spacecraft within two hours of the configured window. Antrack can fetch the topocentric Horizons table in advance. During coverage it interpolates samples spaced 10 seconds apart on the PC. The **Horizons · 10 s** source identifies this path. A steady network request every 10 seconds is unnecessary once the table is loaded.
4. On the same page, check the load status, source, UTC coverage, number and interval of samples, gaps and the sample table. Check the table before the flyby. A window with gaps or no overlapping data cannot supply precision samples for those times.

### Apply the Doppler factor in your receiver software

Read the one-way downlink factor in **Selected Target**. Multiply the transmitted frequency by the total factor to estimate the received frequency. For example, `8,492,000,000 Hz × 0.99999 = 8,491,915,080 Hz`. Antrack uses the first-order factor `1 − v_rad / c` with the observer-relative **Radial velocity**. A positive radial velocity in km/s means the target is moving away and the factor is below one.

For an orbiter, **Observer – Planet** and **Spacecraft – Planet** show the contributions projected on the same observer-to-spacecraft line of sight. Antrack uses suitable local SPICE coverage or fetches short Horizons vector tables for recognized orbiters in the background. The terms appear when the vector data match the station geometry and the total range rate. The **Observer – Spacecraft** factor may be available while the terms are loading or their coverage is missing. Use this total factor for tuning. Hover a value to see its source, sample epoch and radial velocity.

### Explore trajectories in Solar System

Use **Spacecraft** to show favorites, all active probes or a manual selection. Select a probe to see its trajectory and point at a marker for distances and an estimated Doppler factor from the center of Earth. **Heliocentric** shows the planets and the probe's orbit around the Sun or the available flight path. In **Planet-centered**, choose a probe and a **Center** to inspect an orbit or the trajectory near a flyby. The caption shows the UTC coverage of the data.

Clear **Live** to choose a UTC date and time. The slider moves within the selected UTC day. Release it to redraw the map. Use **Live** to return to the current time. The map displays available ephemerides for the selected date.

Custom objects in **Solar System** or **Spacecrafts (DSN)** can appear on the map when their Horizons source is valid and automatic updates are enabled. The symbol **≈** marks an approximate trajectory. A fixed direction alone has no distance for the map to plot.

## 7. Connect the SDR and use Noise Monitor

### Choose an IQ input

In **SDR → IQ input**, select one of the sources below. Changing the source stops the current capture. Press **Start** in the SDR controls to begin with the new source.

- **Soapy direct** uses a local radio through the bundled Soapy runtime. For SDRplay, install the official hardware API and make sure another receiver application has released the device. Set the tuning, sample rate and gain in Antrack. The private package can be used alongside a global Soapy installation.
- **SDRBridge UDP** receives IQ from a sender using **SDBU v2**. In SDRBridge, create an SDBU v2 destination that matches the address and port in Antrack's **UDP settings…**, then start the sender and start Antrack's SDR capture. The same-computer defaults are `127.0.0.1` and `7355`. Use separate destination ports for multiple local listeners. SDRBridge controls RF centre frequency and sample rate. Antrack receives normalized CS16 or CF32 and shows the stream status, packet loss and replay information.
- **Simulation** provides synthetic IQ. It lets you try the displays without a radio. It simulates the SDR input only. Antenna motion and scan positioning still require a compatible controller endpoint, which can be supplied by a test fixture.

Read the spectrum for a current frequency view and the waterfall for changes over time. Set the measurement frequency and bandwidth in the SDR controls or select the band in the spectrum. UDP and simulated power use dBFS, which is relative to digital full scale. Compare values at the same gain, bandwidth and sampling settings.

![SDR tab receiving replay IQ from SDRBridge UDP, with the spectrum and waterfall visible](manual_images/sdr.png)

### Measure and compare noise

1. Start the SDR and select a measurement band that fits within the sampled bandwidth. Open **Noise Monitor** and toggle the monitor on.
2. Read the **Absolute** value, unit, and the **Relative** change from the stored reference. Use **Reset Rel.** while the reference conditions are stable to capture a new comparison baseline.
3. Use **Noise avg.** to set the averaging duration for the displayed noise and for each point of the next scan. Set it to **0.0 s** to display the latest FFT and use the minimum of three complete FFT windows for scan points. **Trace avg.** controls the SDR spectrum independently.
4. Use the time window, Y-axis controls and statistics controls for inspection. Select an audio output and **Test Tone** before using audible feedback.

![Noise Monitor showing absolute and relative levels, a stored reference, and a change in the time trace](manual_images/noise-monitor.png)

SDRBridge can replay material as a live UDP stream for spectrum and noise viewing. Monitor the packet counters and stream status when a trace appears discontinuous.

## 8. Measure and export a scan

Connect the antenna and confirm fresh position feedback. In **SDR**, start **Soapy direct** with a connected receiver or **SDRBridge UDP** with a live SDBU v2 sender. Wait for the spectrum to appear. **Receiving replay IQ** means SDRBridge is playing a recording. Switch it to live input before scanning. To test with synthetic IQ, select **Simulation** explicitly.

**Estimated timing** in the Scan tab means the PC timestamps incoming IQ. After the antenna settles, Antrack waits at least 100 ms and discards at least 100 ms of incoming samples before it starts integrating. The two checks run together. Extra buffering in the receiver or network can still delay samples. Increase **Settle (s)** if necessary. The map and peak fit remain available. Precision pointing diagnostics exclude these measurements. Sample CSV and solar JSON exports record the timing source in `iq_time_source`.

For a bench timing test, open **SDR → IQ Timing…** and select **Record 5 s** with reception running. **Export CSV…** saves sample indexes, raw source timestamps, local monotonic receive times, reported losses and mean IQ block power. A labelled clock domain identifies the source's timestamp convention. Use the local monotonic times to align the trace with the observed RF transition and the session journal. The JSON scan records also retain the clock metadata from the first and last blocks used at each point. Import nanosecond columns as text if your spreadsheet rounds large integers.

Open **Analyze Step…** to review a recording or reopen a timing CSV. Use two stable power levels with one sustained change and keep the RF settings fixed during the trace. The plot marks the first block beyond the midpoint between the two levels. Enter the reference event's timestamp in nanoseconds on the same receiver monotonic clock to measure the offset to local reception or read completion. The raw source timestamp has its own clock domain. Qualified acquisition timing requires a separate bench measurement.

### Plan and run

1. In **Scan → Scan Configuration**, choose **Tracking relative** for offsets around a target already being tracked. Use **Current position** for a fixed scan around the latest measured antenna pointing. A tracking-relative scan requires active tracking and valid target ephemerides.
2. Choose **GRID** for a two-dimensional raster. When the raster yields a peak, Antrack takes three additional elevation measurements at the peak azimuth. A 5 × 5 raster can therefore plan 28 points. The small circles on the measured map identify the elevation cut. **Cross (experimental)** takes one cut per axis. Spiral and adaptive modes are also marked experimental in the application.
3. Set the span, angular step and measurement band. Choose **Band power** or a supported experimental SNR metric. Begin with a span and step that cover the expected beam with enough physical samples on both sides of the maximum. Verify that the whole requested region is reachable.
4. Set **Settle (s)** for the stable-position dwell. Set **Noise avg.** in the SDR tab for the measurement that follows. The scan uses the value shown when the scan starts for every point. Antrack clears the measurement buffer after settling, averages fresh IQ for at least that duration and needs at least three complete, non-overlapping FFT windows.

   A temporary SDR read failure allows up to three attempts per point. Each retry checks stability again and starts a fresh measurement window at the same point. After three failed attempts, the scan marks the point with a purple cross and continues. CSV and JSON exports record the missing value and failure reason. Beam measurements and peak fits use the valid points. A change to the SDR source or RF settings stops the scan and reports the cause.

   For slower antennas, open **Tools → Settings → Antenna Controller → Positioning & scans** and adjust **Extra time to reach each scan point** (`SETTLE_TIMEOUT_MARGIN_S`). Each scan uses the saved value when it starts. The maximum wait per point is the margin plus **Settle (s)**. With the default margin of **20 s** and a stable-position dwell of **0.20 s**, the maximum wait is **20.20 s**.
5. Press **Start** in the Scan tab. The status shows **MOVING**, **SETTLING** or **ACQUISITION** as each point runs. Check **Last measurement** and the estimate for completion. Use **Pause**, **Resume** and **Stop** as needed. Uncheck **Repeat While Tracking** for a single pass through a tracking-relative scan. Use **Auto export CSV** only when you want automatic files from a sequence.

If a scan fails, a red banner at the top of the Scan tab shows the cause and the repeat countdown stops. The banner stays visible until the next scan starts.

Settling uses the configured pointing tolerance for each axis. During measurement, the scan accepts errors up to twice that tolerance and checks the position again at the end. A tolerance of 0.05° therefore allows up to 0.10° during integration.

When scanning, the gauges display **Set** (target or scan centre), **Actual** (antenna feedback), **Offset** (commanded scan displacement), **Error** (Actual minus Set) and **Residual** (Actual minus the position requested with the offset). For instance, a +1.30° offset with accurate motion should produce an error near +1.30° and a residual near zero.

### Read, fit and save the result

![Completed simulated GRID scan with an interpolated heatmap, elevation cut, and peak quality report](manual_images/scan.png)

- **Auto fit** estimates the GRID peak from an interior local quadratic fit and the elevation cut. Cross uses the two one-dimensional cuts. Review **Post Process** for quality, the elevation cut azimuth, and any reason the result falls back to the best measured point. Select **Best measured sample** to use a recorded point directly.
- Toggle **Interpolate map** at any time. During a scan, the map and profiles show acquired data. At completion, the checked option fills supported raster cells by bilinear interpolation. White rings identify acquired samples and the cyan diamond identifies the estimated peak. When a fit is available, contrasting dashed curves show its sections through the peak. The automatic GRID estimate uses a local two-dimensional quadratic fit and can refine elevation using the measured elevation cut. CROSS uses one-dimensional quadratic fits.
- During GRID refinement, the elevation profile keeps the raster measurements until a cut at a different azimuth has enough measured points to draw a segment. Refinement samples at the same azimuth can extend the measured profile. A stopped scan keeps its measured results visible and explains that interpolation requires completion.
- **Post Process** shows the strongest measured sample and the interpolated peak separately. With **Interpolate map** checked, **Theoretical Error** uses fitted peaks where available. Clear the checkbox to use measured peaks. The chosen mode carries over to the next scan in Repeat.
- **Save scan** exports the measured data as CSV. After a completed tracking-relative Sun scan, **Save Solar Result…** exports the fitted peak, measurement and acquisition evidence as JSON. This records calibration evidence for later use. The 3D pointing correction remains deferred.

**Measured AZ width (-3 dB)** and **Measured EL width (-3 dB)** show the widths of the measured profiles in antenna angles for any target. Each width includes the source and requires a crossing of the −3 dB level on both sides of the peak. For a tracking-relative Sun scan with **GRID** and **Band power**, **Solar-corrected beam (-3 dB)** also gives the estimated antenna beam widths along azimuth and elevation on the sky and shows the solar diameter used. The azimuth width on the sky is approximately the mechanical azimuth width scaled by the cosine of the elevation for small angles at the same elevation. The tooltip gives the principal axes of the fitted ellipse and their uncertainties. The fit models the measured raster as an elliptical beam convolved with a uniform solar disk and a fitted background in linear power. The solar JSON includes the fitted beam and the measured and predicted pointing directions. If the fit is **Unresolved**, use a finer step or widen the raster until all sides include points off the Sun.

## 9. Record, replay and diagnose a session

### Record and replay

Antrack automatically records one timestamped JSON Lines (`.jsonl`) journal per application session. It includes target positions, antenna samples when available, intended pointing, errors, commands, scan states and measured scan points. The journal stores processed telemetry rather than raw IQ. Missing samples or gaps can appear when a source is disconnected or cannot keep up.

1. Close the application to finish the current journal. Relaunch and open **Tools → Session Replay… → Open session…**. Choose the completed JSONL file. The active live journal is excluded from replay until it is closed.
2. Use **Play**, **Pause** or the slider. The main window shows the recorded gauges and **Selected Target**. If the file captured no target or position at the current time, those fields show unavailable values. Seek to a point with data to inspect it.
3. Close the replay dialog to restore the live display. Replay reads archived values and does not issue recorded motion commands. Stop controls remain available. The pointing server continues to publish live telemetry.

### Motion diagnostics

Open the main **Motion Diagnostics** tab. Use **Live** for current telemetry or **Open session…** for an archive. On **Timeline**, choose AZ or EL and a time window. Compare positions, setpoints, measured rates, errors and orders on a common timeline. Scroll to zoom and drag to pan. Changing the time range in **Live** holds the visible data while telemetry continues recording. Select **Reset View** to resume scrolling. Use **Rates (°/s)** for physical speeds when timing supports them and **Drive setting** for controller values. The latter can use device units. Inspect step response and repeated endpoints to look for oscillation, overshoot, settling, asymmetry or lost motion.

Use **RF pointing** to combine comparable scans across sessions and check evidence for repeatability, backlash, AZ and EL zero offsets, AZ axis tilt, axis non-orthogonality, elevation flexure and periodic residuals. Physical estimates require qualified RF peaks, comparable observing frames and enough AZ/EL and motion-direction coverage. A result that flags missing evidence indicates additional measurements are needed.

After **Analyze RF scans**, open **Correction Preview** to compare measured and estimated corrected pointing errors. The preview predicts each scan's residual from a fit that excludes its 90° azimuth sector. The graph and table link the prediction to its scan and session. The antenna continues to use its existing pointing configuration during this read-only analysis.

For a separate check, open **Independent Validation**, choose **Add validation archives…** and select completed sessions from a separate run. **Validate model** computes its correction from the training scans and evaluates that correction on the validation scans. It checks session and scan IDs, the pointing and RF setup, and coverage within the training AZ/EL range. The result shows before and estimated after error, and lists exclusions separately.

## 10. Synchronize and monitor the PC clock

1. Open **Tools → Time Sync…**. Check **Enable time synchronization** and press **Apply**. The feature is off by default.
2. On **Servers**, add or edit server addresses, protocol, port, location and notes. Enable servers individually, use **Test selected**, and select a fixed server or automatic selection. Prefer **NTP / SNTP** for clock measurements. The Time TCP/UDP and HTTP Date options provide indicative offsets.
3. On **Schedule**, select **Measure only**, then **Measure now** to see the offset, round-trip time and uncertainty without changing the PC clock. The offset is server time minus PC time. A positive value means the PC clock is behind the server.
4. To let Antrack set the clock, choose **Manual correction** or **Automatic correction** and configure a **Maximum correction (s)**. Manual correction uses **Synchronize now**. Corrections require fresh NTP/SNTP measurements and Windows clock privileges. Active tracking, positioning or scan operations defer clock corrections. On a PC where Windows Time manages the clock, use **Measure only** to check its offset independently.
5. Choose **On request**, **Once, then stop** or **Periodic**. Set the interval, timeouts, retry and network checks as needed. **History…** shows measurement, correction and error records, an offset graph and CSV export.

Uncheck **Enable time synchronization** to stop measurements and discard the result of any pending measurement. Press **Apply** to store the disabled state. Within **Windows Time and LAN**, the optional LAN listener uses a private or loopback address. It reports an unsynchronized state until a recent valid NTP/SNTP correction has been applied. Start-with-Windows and tray preferences are under **Tools → Settings → Application**.

## 11. Share live pointing with another application

1. Open **Tools → Settings → Pointing Server**, check **Enable pointing server**, and apply. Confirm the listener status after the update.
2. Open **Tools → Pointing Server…** to check the listener status and the number of connected clients. The default address is `127.0.0.1` and the TCP port is `8877`. The stream has no authentication or encryption. Keep the loopback address when both applications run on the same PC.
3. Connect a compatible client and read complete UTF-8 JSON lines. The stream is read-only. Clients receive the selected object's predicted position, antenna feedback, intended pointing, error, visibility, occultation, Doppler and freshness information. Values can be missing if no suitable recent sample exists. The client can apply the total Doppler factor to its own transmit frequency.

The project includes a Python reference client. From a source checkout, run `py -3.12 scripts/pointing_client.py --host 127.0.0.1 --port 8877 --once` to print a snapshot. The protocol guide describes the units, timestamps and JSON fields. [Antrack 2.2.0 pointing protocol](https://github.com/stephanerey/Antrack/blob/2.2.0/docs/POINTING_PROTOCOL.md)

## 12. Find data and troubleshoot issues

### Installed file locations

- `%LOCALAPPDATA%\Programs\Antrack` holds the installed program at its default location.
- `%LOCALAPPDATA%\Antrack\config\settings.json` is the installed profile by default. **Tools → Settings → General → Startup & behavior** shows the resolved path. An explicit `--settings` path takes precedence over `ANTRACK_CONFIG_PATH`.
- Back up `custom_objects.json` alongside `settings.json`. A named profile such as `station.json` uses `station.custom_objects.json`. Keep any local CSV files separately. The catalogue stores absolute paths, so edit the object after moving a file.
- `%LOCALAPPDATA%\Antrack\data` holds the local astronomy seeds and downloaded caches. Preserve this directory when moving to another machine if you need existing coverage, particularly for offline use.
- `%LOCALAPPDATA%\Antrack\logs\antrack.log` is the application log. Use **Help → Display logs…** to inspect it. `%LOCALAPPDATA%\Antrack\logs\sessions` contains the JSONL journals. The logs directory also holds the local clock history.
- A source run uses repository `config/settings.json`, `src/data` and `src/logs`. Use **Help → About** to verify which application version is running.

### Common symptoms

- **A custom object is missing.** Check the active profile and category, clear the search box and select **User defined**. For a spacecraft choose **Active**. Clear **User defined** to see built-in entries again.
- **A custom object shows no data.** Check the UTC expiry, the coverage of the selected source and the observer settings. Use **Find target**, **Find satellite** or **Check table** in the editor to verify the source. For a local CSV, check the file path.
- **No pointing feedback.** Confirm the mode, endpoint, power and physical link. In AxisDriver, check the COM port, baud rate and both addresses. Compare the firmware, position age, index and alarm in **Axis Parameters**. If the link is unreliable, use **RS485 Monitor** and verify that no other program is using the port.
- **Track or scan is blocked.** Inspect connection, target validity, reference, motor alarm, forbidden ranges and travel. **Pass Preview → Before Tracking** explains preview holds. For scans, check for live SDR samples, fresh position data and an active tracker for **Tracking relative**. If a replay is open, close it and return to the live view before issuing movement commands.
- **Pass list stops before the requested date.** Read the UTC coverage shown under the plots. Check current ephemerides, network access, the chosen date range and the site profile. If you recently applied an artificial horizon, check whether Settings is waiting for motion or scanning to stop.
- **A spacecraft has no rows or distance.** Select the object, wait for its current trajectory to load and check its source and coverage. For a configured flyby, inspect the precise window and the loaded table. Horizons data sufficient to compute position can still lack occultation or a planet/spacecraft Doppler breakdown.
- **UDP input is silent.** Start both the SDRBridge sender and Antrack's SDR, match destination and listening address and port, use SDBU v2, and check that the port can be bound and the packets can reach it. On separate machines, choose the interface and check the Windows firewall on the receiving PC.
- **Direct SDR is unavailable.** Check that the supported hardware is visible to Windows, the official SDRplay API is installed, and the device is free. Inspect the application log for device and runtime discovery details.
- **Replay plays but values are blank.** Pick a completed session that contains target or antenna data. Move the slider past startup and observe the recorded-state fields. A file can contain a valid session with no antenna feedback if the antenna was disconnected.
- **NTP measures but will not correct the clock.** Check the mode, freshness, maximum correction, Windows privileges and whether the antenna or a scan is active. The history records what happened to the request.

When reporting a problem, include the version from **Help → About**, the active backend or SDR source, the approximate UTC time, the visible error and the relevant log or session excerpt. Review site and connection details before sharing logs.
