# Antrack changelog

## [2.3.1] — 2026-12-31

- Restore spacecraft trajectory downloads from JPL Horizons by quoting request values that contain spaces or commas.
- Show the JPL catalogue update time in both **Active** and **Archived** after the first successful download. The local catalogue remains available offline.

## [2.3.0] — 2026-12-29

- Add, edit, duplicate and delete personal targets in all five catalogues. Filter with **User defined** and update coordinates without recreating a favorite.
- Save a fixed Az/El direction or follow a fixed RA/Dec direction as Earth rotates. Both forms accept sexagesimal or decimal coordinates.
- Follow moving targets using a JPL Horizons ID, a NORAD ID from a configured TLE group, or a dated CSV file from disk or HTTPS. Set a UTC deadline to stop using temporary positions.
- Add **Kamoʻoalewa (469219)** and **Tianwen-2 (via Kamoʻoalewa)**. The probe entry uses the asteroid's pointing and Doppler as an approximation until 1 April 2027 at 00:00 UTC.

## [2.2.12] — 2026-12-18

- Preserve the measured elevation profile during GRID refinement and after an interrupted scan. Include refinement samples at the same azimuth and keep the grid profile until an off-grid cut has a measured segment.
- Explain when a stopped scan cannot show interpolation. Completed scans apply the selected map and fitted profiles automatically, including between Repeat runs.

## [2.2.11] — 2026-12-18

- Show **Endstop**, **Index**, and **Motor** as aligned status lights for both axes in **Compact View**, with the same colors and live states as **Full View**. Keep the short column headings readable and expose the state on hover.

## [2.2.10] — 2026-12-18

- Give Target and the favorite tiles the same categories and order. Separate Stars from Radiosources and make Solar System favorites selectable in Target.
- List all 118,218 local Hipparcos entries in Target, searchable by HIP identifier and available names.
- Add **Save Current Position…** and **Delete Reference…** to **User References**. Save the antenna's measured position as a named tile, or remove a saved reference and free its slot.
- Show independent **Endstop** and **Motor** indicators on each axis in the full and compact views. Align the Endstop indicators with their actual AZ and EL columns.
- Display the lower and upper Axis elevation forbidden sectors in Axis readback and on the −10° to 100° elevation gauge. Show the signed Axis travel separately when the automatic planning envelope is narrower.
- Keep **Interpolate map** available during acquisition and repeat cycles. Apply the selected view at scan completion, with contrasting fitted profiles and fitted pointing error where available.
- Distinguish GRID raster cells from elevation-cut samples and show the planned count for each. When a scan stops, count finished points and identify SDR losses separately.

## [2.2.9] — 2026-12-17

- Apply only the tracking changes approved for the current cycle. Other requests keep their idle boundary. Stop invalidates outstanding cycle approvals and Reload shows differences from the active values.
- Keep independently merged external edits available for review. Validate profile values and offer explicit recovery from the last valid backup. Preserve incomplete legacy site coordinates and keep astronomical pointing unavailable until the site is complete.
- Normalize FFT and plot refresh settings, including Auto. Allow switching to UDP while retaining local Soapy RF preferences for the next local connection.
- Preserve Pointing Server connections when the publication interval changes and keep publication sequences increasing within each journal session. Report LAN time bind failures and retry the saved endpoint.
- Keep existing TLE groups when adding a group and preserve their refresh deadlines through unrelated catalogue changes. Show the effective tracking speed ranges and warn when the intermediate speed is unreachable.
- Show pending changes in the main window and allow retry or restoration by settings group.

## [2.2.8] — 2026-12-17

- Organize **Tools → Settings** by function, with global search, azimuth and elevation matrices, and one draft across all pages. Click a category name to expand its pages while keeping the current page open.
- Store the active profile in `config/settings.json`. Migrate legacy configuration and preferences with backups. Use **Reload from disk** to review manual edits before applying them.
- Apply compatible settings to the running application. Queue changes that require idle motion, a new connection or another safe application point. The application status shows active and saved values and links to the affected settings.

## [2.2.7] — 2026-12-16

- Retry temporary SDR read failures up to three times per scan point, with fresh IQ for every attempt. Mark a lost point in purple on the map, record its failure in exports, and continue scanning. Changes to the RF configuration still stop the scan.
- Show the strongest measured sample and the fitted peak separately, with fitted curves on the AZ and EL profiles. Toggle **Interpolate map** between repeated scans to switch **Theoretical Error** between measured peaks and fitted peaks where available.
- Show separate measured AZ and EL widths at −3 dB. For a qualified solar fit, also show the corrected beam widths along both axes on the sky and the solar diameter used.
- Show the observer-relative radial velocity and the total one-way downlink Doppler factor in **Selected Target**, with separate planet and orbital contributions when available.

## [2.2.6] — 2026-12-16

- Make the scan settling timeout margin configurable for slower antenna drives. **Settings → Configuration file → SCAN → Settle timeout margin** defaults to 20 seconds and applies when the next scan starts. A settling error shows the total wait allowed for the point.

## [2.2.5] — 2026-12-15

- Use **SDR → Noise avg.** for each scan point. After settling, discard buffered IQ, start a fresh average and finish only once the configured duration and minimum FFT window count are met.
- Show scan phase, last measurement and a persistent error message. Retry a point once after a fresh settle period if position feedback is stale. Use twice each configured pointing tolerance during acquisition while retaining the original tolerance during settling.
- Correct scan settling with live AxisDriver travel limits for GRID, CROSS and other strategies.
- Decode wrapped azimuth soft limits from AxisDriver, distinguish effective Axis limits from local settings and display both firmware versions in the connection banner.
- Keep the verified manual retreat direction enabled across reached and forced-return endstop states. Stop the manual jog on release.

Axis soft-limit readback was verified on a connected controller. Physical retreat from a software endstop remains to be tested with the hardware interlock clear.

## [2.2.4] — 2026-12-14

- Stop repeat scans after a failure and keep the original reason visible in the Scan tab for GRID, CROSS, and other strategies.
- When a scan point is outside the available travel, show the measured and requested AZ/EL and indicate whether Axis travel limits or local forbidden ranges are in use.
- Document how Windows updates preserve the existing `settings.txt`. Extend the preservation test to cover changes to the bundled defaults and profiles with custom antenna limits, speeds, and settings.

## [2.2.3] — 2026-12-13

- Added a **Solar System** view with heliocentric and planet-centered spacecraft trajectories, flyby views, a UTC time slider, and filters for favorites, active probes, or a manual selection.
- Added a solar beam fit to **Scan → Post Process**. Tracking-relative Sun scans in **GRID → Band power** estimate the major and minor −3 dB beam widths after accounting for the solar disk. **Save Solar Result…** exports the estimate and measurements.
- Enabled manual AxisDriver retreat in the opposite direction when the reached endstop can be identified. Releasing the jog button stops the axis. Firmware-controlled return retains priority.
- Added synchronized zoom and pan to **Motion Diagnostics**, plus independent-session validation of the pointing model. Pointing corrections can be reviewed and calibration results saved for later analysis.
- Added **Run Rehearsal** in **Before Tracking** to exercise the waiting position, interruption, and resumption on a virtual axis.
- Added **IQ Timing** capture and step analysis, and recorded timing metadata for the first and last IQ blocks used at each scan point.
- Showed separate planet and spacecraft Doppler terms when Horizons vectors match the station-to-probe range rate. Grouped digits in kilometre distances for easier reading.
- Removed the unused **Sky / Map** tab and updated the bundled user manual.

Hardware validation remains open for AxisDriver retreat, automatic repositioning, SDR acquisition timing, and solar beam measurement. Applying the 3D pointing correction remains deferred.

## [2.2.2] — 2026-12-11

- Enabled scans with live SDRBridge SDBU v2 and Soapy direct. Each point drains buffered IQ after settling and opens a separate integration window. Antrack retries the point once if a UDP packet is lost during integration.
- Labeled live scan timing as estimated in the interface and exports. Precision pointing diagnostics still require a qualified acquisition clock. Recorded UDP IQ remains available for spectrum and noise monitoring.
- Fixed the Windows bundled Soapy adapter so it accepts the stream activation parameters supplied by Antrack. The native Windows bundle and the scan workflow were verified with a simulated receiver. Reception with a physical RSPdx remains to be checked.
- Used position readings from the telemetry journal to check intermediate antenna reports during integration. Missing readings and movement outside tolerance still invalidate the measurement.

## [2.2.1] — 2026-12-10

- Illustrated the user manual with six screenshots, available offline in Help. Added screenshots to the GitHub README.
- Added the Antrack icon to the Windows application, executable, installer and shortcuts.
- Added a startup splash with the version, author and license. Antrack is distributed under the GNU GPL v3 or later.
- Windows Setup selects the desktop shortcut by default on a new installation or an update.
- Added a direct Windows installer download and SHA-256 link near the top of the GitHub README.

## [2.2.0] — 2026-12-10

### Targets and pointing

- Selected target ephemerides, target angles and pointing error refresh while tracking is stopped. Stop cancels the tracking command flow and keeps the selected target available for preview.
- Redesigned the target browser with visibility and pass events, sorting, faster background refresh, and favorites. The full Solar System keeps its own tiles. The compact view shows the target, live AZ and EL gauges side by side, and axis status.
- Pass Preview shows time and polar plots, an upcoming-pass table with ranges from 1 to 365 days, ephemeris coverage, and a pre-tracking view of mechanical limits. The elevation plot has its own scale.
- An observing site can have an artificial horizon entered as azimuth/elevation pairs or imported, including from Lady Heather. Pass Preview draws the profile and uses it for visibility and AOS/LOS. Other Site supports a separate prediction.
- Spacecraft have their own tiles, range and visibility data, and occultation predictions where geometry is available. A configured flyby window can use cached topocentric ephemerides sampled every 10 seconds. The selected target shows a downlink Doppler factor, with planet and spacecraft contributions when the required geometry is available.
- Axis Parameters reads RS485 registers 101–109. Valid Axis limits take precedence over configured defaults. Before Tracking previews the waiting position and the anticipated resumption across a forbidden zone.

### SDR, scans and diagnostics

- Added SDRBridge UDP (SDBU v2) and Simulation alongside Soapy direct. The Noise Monitor replaces the former power-meter integration and supports an instantaneous display with averaging set to 0 seconds.
- Precision scans start a fresh measurement window once the antenna has settled. GRID adds an elevation cut at the measured azimuth peak. Optional interpolation makes the scan map denser and preserves the measured points. Fit quality and fallback are visible.
- Gauges distinguish the target reference, scan offset, antenna position and errors. Motion Diagnostics plots positions, rates, commands and pointing errors, supports replay, and can save solar pointing evidence for later analysis.

### Logging, settings and installation

- Added versioned JSONL session logging and read-only replay. The optional TCP/JSON Lines pointing server publishes live target and antenna positions, pointing error, visibility, occultation and Doppler for external clients.
- Tools → Settings exposes the application configuration. Tools → Time Sync adds configurable NTP/SNTP, offset measurement and history, and optional Windows clock correction. Time sync can be disabled.
- The Windows x64 installer bundles Python 3.12, Qt, initial astronomy data and a private Soapy runtime. Direct SDRplay reception uses the separately installed official SDRplay Hardware API. Windows updates and uninstallation preserve the per-user data directory, and the importer can copy data from a 2.1.1 installation.
- The [user manual](src/antrack/USER_MANUAL.md) is available on GitHub and offline from **Help → User Manual**.

### Validation status

- Precision scans are qualified in Simulation. Soapy direct and SDRBridge UDP require a qualified acquisition timestamp for precision scans. Both can provide spectrum and Noise Monitor displays.
- Physical Axis limits, automatic motion to the waiting position, SDRplay hardware reception, and live Windows clock correction remain bench or isolated-system validation items. The Windows installer was tested in an isolated profile on the development host.

## [2.1.1]

- Previous Windows release of antenna control, target tracking, SDR noise monitoring and scan workflows.

## [2.1.0]

- First phase of the Python application refactor, covering paths, logging and threads.

[2.3.1]: https://github.com/stephanerey/Antrack/compare/2.3.0...2.3.1
[2.3.0]: https://github.com/stephanerey/Antrack/compare/2.2.12...2.3.0
[2.2.12]: https://github.com/stephanerey/Antrack/compare/2.2.11...2.2.12
[2.2.11]: https://github.com/stephanerey/Antrack/compare/2.2.10...2.2.11
[2.2.10]: https://github.com/stephanerey/Antrack/compare/2.2.9...2.2.10
[2.2.9]: https://github.com/stephanerey/Antrack/compare/2.2.8...2.2.9
[2.2.8]: https://github.com/stephanerey/Antrack/compare/2.2.7...2.2.8
[2.2.7]: https://github.com/stephanerey/Antrack/compare/2.2.6...2.2.7
[2.2.6]: https://github.com/stephanerey/Antrack/compare/2.2.5...2.2.6
[2.2.5]: https://github.com/stephanerey/Antrack/compare/2.2.4...2.2.5
[2.2.4]: https://github.com/stephanerey/Antrack/compare/2.2.3...2.2.4
[2.2.3]: https://github.com/stephanerey/Antrack/compare/2.2.2...2.2.3
[2.2.2]: https://github.com/stephanerey/Antrack/compare/2.2.1...2.2.2
[2.2.1]: https://github.com/stephanerey/Antrack/compare/2.2.0...2.2.1
[2.2.0]: https://github.com/stephanerey/Antrack/compare/2.1.1...2.2.0
[2.1.1]: https://github.com/stephanerey/Antrack/compare/2.1.0...2.1.1
[2.1.0]: https://github.com/stephanerey/Antrack/tree/2.1.0
