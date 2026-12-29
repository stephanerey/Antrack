# Antrack settings profile

Open **Tools → Settings → General → Startup & behavior** to see the active settings file. **Open settings folder** opens its directory. Settings are stored as editable UTF-8 JSON. The runtime displays the saved and active values separately while a change is waiting for a safe time to apply.

## Selecting a profile

Antrack looks for a path in this order.

1. The `--settings` launch argument.
2. The `ANTRACK_CONFIG_PATH` environment variable.
3. The default path for the current installation.

| Environment | Default path |
| --- | --- |
| Development checkout | `<repo>/config/settings.json` |
| Windows installation | `%LOCALAPPDATA%\Antrack\config\settings.json` |
| Windows installation with `ANTRACK_USER_DATA_DIR` set | `<ANTRACK_USER_DATA_DIR>\config\settings.json` |

An explicit JSON path is used directly. Passing a historical INI path such as `C:\Station\portable.ini` selects its migration target `C:\Station\config\portable.json`. Historical default paths converge on the default JSON profile. If two INI files have the same stem in the same directory, Antrack checks which file produced the existing JSON profile before using it. Use distinct stems for separate legacy profiles.

## Editing the JSON file

The [bundled first-launch template](../packaging/settings.default.json) is a complete starting profile and uses SDR simulation. This example adds typed values for a horizon, a reference, favorites and a time server. The coordinates and target choices are illustrative.

```json
{
  "schema_version": 1,
  "observer": {
    "name": "Example station",
    "latitude": 51.4779,
    "longitude": -0.0015,
    "altitude": 46.0
  },
  "antenna_connection": {
    "mode": "axis_driver"
  },
  "antenna": {
    "az_tracking_error_threshold": 0.05,
    "el_tracking_error_threshold": 0.05
  },
  "references": {
    "reference_1_name": "Dish check",
    "reference_1_description": "Reference position at the site",
    "reference_1_azimuth": 120.0,
    "reference_1_elevation": 15.0
  },
  "artificial_horizon": {
    "enabled": true,
    "source": "profile",
    "points": [[0.0, 7.0], [90.0, 12.0], [180.0, 6.0], [270.0, 9.0]]
  },
  "favorites": {
    "targets": {
      "Artificial Satellite": [{"query": "25544", "label": "ISS"}],
      "Spacecraft": []
    }
  },
  "noise_monitor": {
    "auto_scale_y": true,
    "y_min": -120.0,
    "y_max": -20.0
  },
  "sdr": {
    "source_mode": "simulation"
  },
  "time_sync": {
    "enabled": false,
    "lan_enabled": false,
    "servers": [{"address": "time.example.org", "protocol": "sntp", "enabled": true}]
  },
  "pointing_server": {
    "enabled": false
  }
}
```

- Use `true` and `false` for switches. Use numbers for angles, heights and measurements. Horizon pairs contain azimuth clockwise from true north, then elevation, both in degrees.
- Keep names, device IDs and favorite queries in quotes. A numeric-looking query can be a text identifier. Keep the `query` and `label` fields together and preserve the order of records within each favorites group.
- Omit a key to use its inherited or built-in value. A value of `false`, `0`, `""` or `[]` is explicit. An empty favorites list leaves that group empty. The reserved `default` section can come from a migrated INI `[DEFAULT]` section.
- Preserve unfamiliar keys and custom TLE group names when editing. The editor shows extension fields separately. The `_migration` section records migration provenance and any values Antrack isolated for review.

JSON keys must be unique. Section and setting names can collide after normalization even if their displayed spelling differs. Antrack rejects duplicate names, non-finite numbers, unreadable JSON and unsupported schema versions. Known values are also validated against their types, ranges and related settings after inheritance. A value such as `"oops"` for `antenna.az_tracking_error_threshold` produces an error with the filename, field and expected correction. The file remains available for correction or recovery.

### Apply external edits to a running session

1. Open the active file from **Startup & behavior** and save a copy before editing.
2. Save your changes in the text editor and choose **Reload from disk** in Antrack.
3. Review the list of changed values. If a Settings draft and the file changed the same setting, resolve the conflict before continuing.
4. Click **Apply**. Check the saved and active values when Antrack reports a pending change. Some values apply after tracking, scanning or a connection reaches the required boundary.

Reload prepares a draft for review. **Apply** requests runtime changes. The file on disk is used on the next launch, so review external changes before restarting.

Independent edits can be saved together on disk. For example, if you edit the AZ tracking speed in Settings while another editor changes the EL tolerance on disk, saving your AZ edit preserves both values on disk. Antrack submits your AZ edit for activation and reports **External changes to review** for EL. Choose **Reload from disk** to review EL against its last reviewed value, then apply the change when you are ready. Closing and reopening Settings during the current session keeps that external change available for review.

### Observing site

Provide latitude in degrees from −90 to 90, longitude from −180 to 180 and a finite altitude in metres. Zero and negative longitudes are valid. **Reset** or **Reset page** removes the selected overrides from the draft. The effective values, including inherited values, must still provide all three coordinates before a change to a configured site can be saved. If the reset would leave the site incomplete, enter the missing coordinates or cancel the draft. Antrack keeps the current site in use while you correct the draft.

A historical profile with missing coordinates shows **Site not configured** and keeps any stored coordinates. Fill in the missing values under **Settings → Observer** to enable astronomical pointing. Antrack applies the site change once motion and scanning are idle.

### Satellite catalogues

Open **Settings → Ephemeris → Satellites & TLE** to check the groups used in the Target catalog. A fresh profile selects `stations`, `active`, `amateur` and `weather`. **Add catalog group…** keeps the checked groups, so adding `cubesat` gives five groups. Unchecking a group shows the pending removal. Keep at least one group checked or use **Restore default groups** to return to the four implicit groups. Existing custom group identifiers and their values are preserved when the selection changes.

TLE groups have individual refresh deadlines based on the age of their cache. Changing the TLE interval recalculates those deadlines. Updating the ATNF or Horizons options keeps the existing TLE groups and their deadlines, including any remaining cache validity. The regular catalogue check downloads groups when they are due. An explicit forced refresh checks every selected group. A failed download keeps the usable local cache available.

### Personal targets

Use **Target → + Add object…** to create an entry. Antrack stores definitions beside the active profile. The default `settings.json` uses `custom_objects.json` and a profile such as `portable.json` uses `portable.custom_objects.json`. These files keep identifiers stable when an object is renamed. Favorites in the settings profile refer to those identifiers.

Back up the profile and its companion file together. Back up referenced local CSVs separately. If a CSV moves, use **User defined → Edit object…** to select the new path. Downloaded CSV tables are cached in `custom_objects.cache` or `portable.custom_objects.cache` beside the profile. Recheck the observing site and coverage after copying a profile to a different station.

## Migration and recovery

On first launch with no JSON profile, Antrack looks for the historical `settings.txt` or the development fallback `src/antrack/settings.cfg`. It also imports the established profile's legacy favorites and Noise Monitor preferences. The original INI and preference store are kept. The migrated file preserves the effective results of resolvable INI interpolation and inheritance. The original comments and interpolation expressions are available in the saved INI copy. Antrack checks critical effective settings during migration and reports any change that would make the conversion unsafe.

- `settings.json.migration-<UTC timestamp>` is the migration backup directory. It contains the original INI, when present, and an export of the relevant historical preferences.
- `settings.json.last-good` is the recovery copy. On first migration it contains the initial valid JSON. On subsequent Antrack saves it contains the valid JSON from before the save.

The JSON file takes precedence once it exists. If validation fails at launch, **Settings recovery** opens before the antenna and other services are initialized. Choose **Open settings folder** to correct the reported field in the JSON and restart. To use a valid backup instead, choose **Restore last valid profile…** and confirm. Antrack validates the backup, archives the current file as `settings.json.damaged-<UTC timestamp>` and restores the selected profile. Restart and review the station, antenna and SDR settings before connecting.

If a running instance encounters an invalid external edit, it reports the error when you try to reload or save. The invalid document stays on disk for correction and the valid recovery copy stays intact. If an INI migration stopped before publishing JSON, correct the reported issue in a copy of the INI and relaunch with that copy as `--settings` to try again.

To go back to an Antrack version that reads INI, close the current version and launch the earlier version with `--settings` pointing to the preserved INI or the copy in the migration backup. Keep the JSON profile and its backups in case you return to the current version. Keep a copy of the old preference store if the earlier version still uses those preferences. Changes saved after migration can be reapplied in the earlier version as needed.

To move settings, data and session logs from an earlier installation, see the [Windows import procedure](../packaging/README.md#import-an-earlier-installation).
