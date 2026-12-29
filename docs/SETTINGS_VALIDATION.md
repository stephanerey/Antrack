# Settings activation and acceptance

The Settings dialog edits one profile. **Apply** submits edits from every page together. A successful write records a saved value. **Application status** and the main window’s status button show active values, saved values and activation conditions. **Retry group** reattempts the selected group. **Restore group’s active values** previews the fields it will restore and requires confirmation. Other groups keep their saved changes.

For storage, explicit paths, native JSON values, backups and recovery, see [Profiles, migration and recovery](SETTINGS_PROFILE.md).

| Settings | Activation | Verification |
|---|---|---|
| Tracking speeds, approach thresholds and AZ/EL tracking tolerances | At the next safe tracking cycle after explicit confirmation of the displayed values, or at rest. Each field keeps its own authorization. A scan, positioner, jog, rewind or interlock defers activation. | With AZ speed 450 saved for idle and EL tolerance 0.03° approved for the next cycle, the AxisDriver double uses the active AZ speed 500. Check the inverse order and Stop before consumption or acknowledgment. Reload compares to effective active values. |
| Manual speed, positioning tolerances and scan settling timeout | At the next gesture or operation. Positioning and scan use their own operation settings. | Positioner, manual movement and scan tests with separate active and configured values. |
| Parking, offsets, forbidden sectors and repositioning | At rest, after any scan repetitions and after the backend reports a safe motion state. AxisDriver uses fresh state when applying a mechanical change. | Simulated AZ/EL offset updates together. Feedback from the old calibration frame is discarded. The settings change issues no motion command. |
| AxisDriver, AxisServer and PstRotator profiles | Prepare immediately when disconnected, or on the next connection. An inactive profile can be edited while the active backend remains connected. | Deferred Axis configuration and the subsequent connection arguments are checked with a fake backend. |
| Observer, horizon, Flyby Precision and references | At rest. Site-dependent preparation runs outside the UI thread. A new site invalidates old pose revisions and pass previews. A configured site's effective latitude, longitude and altitude must remain valid before saving a reset. | A simulated scan applies only the final horizon. An invalid Observer reset leaves the complete site in use. Tests cover inherited values, zero and negative longitude, Flyby cache and observer geometry. |
| TLE, ATNF and Horizons refresh settings | At the next age-checked catalogue refresh. The scheduler keeps unchanged TLE groups and recalculates affected deadlines from the cache age or last successful refresh. | Offline repository tests cover a fresh cache, adding a group, shortening the interval, forced refresh and fallback. The attached diagnostic intercepted zero CelesTrak requests after an ATNF-only change. |
| SDR display and Noise Monitor scales | On Apply. A display-only change preserves acquisition. The SDR page shows the effective scheduler cadence and the shared performance cap separately. | A fresh profile accepts FFT rate 13, plot rate 6 and Auto. Tests verify the effective cap and the previous values after a failed activation. |
| SDR gain, FFT, integration and input | After the scan sequence. Structural changes and center-frequency readback can require the operator to stop SDR. Antrack reports receiver readback failures and local RF values wait while the UDP sender owns those controls. | Simulation verifies that RF/DSP edits wait through scan repetitions, then apply. UDP and scan freshness regression tests stay enabled. |
| Pointing Server | Cadence changes preserve open clients and the session’s sequence. A new endpoint becomes active after confirmed bind. An occupied port reports an error and attempts to restore the previous listener. | Two Windows loopback clients keep receiving frames with increasing sequences. Rebind, restoration, retry, disable and new session are covered. |
| Time Sync, startup and tray | LAN listener activation requires a successful bind. Reference freshness has its own status. Startup registration uses the resolved profile path. Start minimized takes effect at launch. | A loopback UDP conflict reports Error. Retry uses the same endpoint. Simulated Time Sync records zero clock corrections. |
| Shared worker count | At launch to preserve in-flight work in the shared pool. | The settings state reports the next launch as the activation point. |

The [2.2.8 audit report](ANTRACK_228_AUDIT_VALIDATION.md) records the tracking benchmark, repeatable setup and station qualification limits.

## Profile and catalogue regressions

| Case | Verification on temporary profiles and caches |
|---|---|
| A03 | The Settings diagnostic merges AZ speed 450 with an external EL tolerance of 0.03°. The saved values include both changes. The runtime receives only AZ, reports the external change for review and keeps EL at 0.05° until approval. Storage tests reject simultaneous conflicting edits to the same key. |
| A04 | The Settings diagnostic rejects **Reset page** on a site whose coordinates would be removed. The existing site reloads and is usable for geometry. Storage tests check a single-coordinate reset and a reset that falls back to valid inherited coordinates. |
| A05 | A JSON tracking tolerance of `"oops"` is rejected before the antenna or workers initialize. The Settings diagnostic confirms that an unrelated name edit cannot replace the valid 0.05° backup. Storage tests cover explicit repair, restore of unreadable JSON with a copy of the damaged file retained, concurrent replacement and repeated migration. |
| A10 | On the bundled sample profile, the Settings diagnostic adds `cubesat` and reloads the five selected groups in order, starting with `stations`, `active`, `amateur` and `weather`. |
| A11 | Repository tests preserve four hours of TLE cache validity through ATNF or Horizons changes. They refresh only a new group or an overdue group and retain the cache following a timeout or an invalid upstream response. |

## Simulation acceptance

1. Copy `packaging/settings.default.json` into a temporary directory. Run Antrack with that copy using `python -m antrack.main --settings C:\Temp\antrack-qa\settings.json`. In **SDR → Input & SDRbridge**, select **Simulation**. Leave **Time Sync** and **Pointing Server** off unless the test specifically uses doubles or loopback.
2. Edit settings on two pages, introduce an invalid value, and press **Apply**. Check that Settings focuses the failing field and keeps both edits. Correct it, apply, check the JSON, then close and reopen Settings.
3. Change a favorite from the main window while an independent observer edit is open. Save both. Edit an EL tolerance on disk while an AZ speed edit is open in Settings. Save the speed, then use **Reload from disk** to review the tolerance. Verify that the displayed active tolerance stays in place until **Apply** and the approved activation boundary.
4. Start a simulated tracking or repeated-scan session using the relevant test doubles. Edit timing, geometry and tolerances, then check **Active** and **Saved**. End the sequence and verify the final revision is applied once. Compare the active temporary profile after relaunch.
5. For a Windows installer check, use the isolated validation installer and `packaging/validate_installer.ps1`. The validation uses its own registration, profile and desktop shortcut. It tests a new profile, legacy import, upgrade and uninstall.

## Custom object acceptance

1. With the antenna disconnected, create a fixed RA/Dec object, save it as a favorite and note the calculated Az/El.
2. Select **User defined**, right-click the object and choose **Edit object…**. Change the RA, use **Preview**, then **Save and select**. Verify that the setpoint changes, motion stays idle and the same favorite remains selected.
3. Reopen the temporary profile. Confirm the new coordinates. Duplicate the entry as fixed Az/El and verify that editing or deleting the copy leaves the original intact.
4. With a simulated controller only, set a near-term UTC deadline. Verify that expiry clears the setpoint, stops tracking and leaves no usable Doppler estimate. Check that the independent Kamoʻoalewa entry remains available after the Tianwen-2 deadline.

Station acceptance still includes real AxisDriver movement and interlocks, mechanical limits, driver-specific Soapy readbacks, the actual audio devices and any LAN or hardware clock configuration used on site.
