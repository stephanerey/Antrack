# Settings activation and acceptance

The Settings dialog edits one profile. **Apply** submits edits from every page together. A successful write records a saved value. Pending or failed consumers show their active value, requested value and activation status. **Retry** reattempts failed activation. **Restore active values** writes the last active values back for the settings shown in the pending list.

For storage, explicit paths, native JSON values, backups and recovery, see [Profiles, migration and recovery](SETTINGS_PROFILE.md).

| Settings | Activation | Verification |
|---|---|---|
| Tracking speeds, approach thresholds and AZ/EL tracking tolerances | At the next safe tracking cycle after explicit confirmation, or at rest. An in-progress scan, positioner, jog, rewind or interlock defers the revision. | Simulated tracking changes both tolerances from 0.05° to 0.03° together, updates speed within the same tracking phase and protects Stop. A superseded revision cannot remain latched. |
| Manual speed, positioning tolerances and scan settling timeout | At the next gesture or operation. Positioning and scan use their own operation settings. | Positioner, manual movement and scan tests with separate active and configured values. |
| Parking, offsets, forbidden sectors and repositioning | At rest, after any scan repetitions and after the backend reports a safe motion state. AxisDriver uses fresh state when applying a mechanical change. | Simulated AZ/EL offset updates together. Feedback from the old calibration frame is discarded. The settings change issues no motion command. |
| AxisDriver, AxisServer and PstRotator profiles | Prepare immediately when disconnected, or on the next connection. An inactive profile can be edited while the active backend remains connected. | Deferred Axis configuration and the subsequent connection arguments are checked with a fake backend. |
| Observer, horizon, Flyby Precision and references | At rest. Site-dependent preparation runs outside the UI thread. A new site invalidates old pose revisions and pass previews. | Rapid edits during a simulated scan activate only the final horizon. Existing Flyby cache and observer geometry tests stay enabled. |
| TLE, ATNF and Horizons refresh settings | At the next age-checked catalogue refresh. Existing cached data stays available. | Repository tests cover cache freshness and unavailable network. |
| SDR display and Noise Monitor scales | On Apply. Display changes do not reopen acquisition. | Windows Qt controls and profile editors checked with an isolated profile. |
| SDR gain, FFT, integration and input | After the scan sequence. Structural changes and center-frequency readback can require the operator to stop SDR. Antrack reports receiver readback failures and local RF values wait while the UDP sender owns those controls. | Simulation verifies that RF/DSP edits wait through scan repetitions, then apply. UDP and scan freshness regression tests stay enabled. |
| Pointing Server | A new endpoint is active after a confirmed bind. A rejected endpoint reports the error and attempts to restore the previous listener. An explicit disable closes the listener. | Windows loopback bind, occupied port, restoration, retry and disable exercised. |
| Time Sync, startup and tray | Schedule and tray changes apply through their existing services. Startup registration uses the resolved profile path. Start minimized takes effect at launch. | Time Sync, fake Windows startup and settings integration tests. No clock adjustment required for acceptance. |
| Shared worker count | At launch to preserve in-flight work in the shared pool. | The settings state reports the next launch as the activation point. |

The tracking loop uses in-memory snapshots. In an isolated benchmark of three runs of 8,000 simulated tracking cycles, the median/p95 was 44.7/57.0 µs on 2.2.7 and 46.4/58.9 µs with the new settings code. With 90 concurrent atomic JSON saves, the new loop measured 47.0/62.6 µs. These timings describe the simulated loop. Station I/O and driver latency require a separate measurement.

## Simulation acceptance

1. Copy `packaging/settings.default.json` into a temporary directory. Run Antrack with that copy using `python -m antrack.main --settings C:\Temp\antrack-qa\settings.json`. In **SDR → Input & SDRbridge**, select **Simulation**. Leave **Time Sync** and **Pointing Server** off unless the test specifically uses doubles or loopback.
2. Edit settings on two pages, introduce an invalid value, and press **Apply**. Check that Settings focuses the failing field and keeps both edits. Correct it, apply, check the JSON, then close and reopen Settings.
3. Change a favorite from the main window while an independent observer edit is open. Save both. Then edit a field on disk and use **Reload from disk**. Verify that reviewing the diff leaves the displayed active values in place until **Apply**.
4. Start a simulated tracking or repeated-scan session using the relevant test doubles. Edit timing, geometry and tolerances, then check **Active** and **Saved**. End the sequence and verify the final revision is applied once. Compare the active temporary profile after relaunch.
5. For a Windows installer check, use the isolated validation installer and `packaging/validate_installer.ps1`. The validation uses its own registration, profile and desktop shortcut. It tests a new profile, legacy import, upgrade and uninstall.

Station acceptance still includes real AxisDriver movement and interlocks, mechanical limits, driver-specific Soapy readbacks, the actual audio devices and any LAN or hardware clock configuration used on site.
