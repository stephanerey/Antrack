# Ephemeris and target data sources

The Target tab shows the catalogue update date when available. Selected Target
identifies the position source. Each source applies its own refresh interval.
Cached trajectory samples remain usable only within their coverage.

| Target type | Local data | Upstream source | Refresh behavior |
| --- | --- | --- | --- |
| Solar System | `src/data/ephemeris/de440s.bsp` | JPL DE440s | Static kernel; downloaded by Skyfield if missing |
| Star | `src/data/ephemeris/hip_main.dat` | ESA Hipparcos through Skyfield | Static mission catalogue; downloaded if missing |
| Artificial Satellite | `src/data/tle/celestrak_<group>.tle` | CelesTrak GP service | Automatic, every 6 hours by default |
| Radio Source / Pulsars_atnf | `src/data/radiosources/Pulsars_atnf.csv` | CSIRO ATNF Pulsar Catalogue | Automatic, every 7 days by default |
| Radio Source / Calibrators | `src/data/radiosources/Calibrators.csv` | Curated list, checked against NRAO references | Static and manually validated |
| Spacecraft | `src/data/spacecrafts/horizons_cache/` | NASA/JPL Horizons API | Target catalogue every 24 hours; selected trajectory every 6 hours |
| User defined | [Personal catalogue](SETTINGS_PROFILE.md#personal-targets) | Coordinates, JPL Horizons, TLE group or CSV | Depends on the position source |

## Personal targets

The five categories share a single editor. The category sets the display
location. The source determines how Antrack computes Az/El.

- **Fixed Az/El** keeps the antenna pointed in a local direction. **Fixed RA/Dec** tracks a celestial direction in ICRS. For a moving object, [edit the coordinates](../src/antrack/USER_MANUAL.md#update-a-saved-position) or select a trajectory source.
- **NORAD** uses the latest matching TLE in the configured satellite groups.
- **JPL Horizons** accepts a numeric ID. To specify a numbered asteroid, append a semicolon, as in `469219;`. Antrack uses the station table when available and corrects geocentric samples for the station position using the range.
- **CSV** takes apparent directions for the observing site in ICRF axes. Antrack interpolates between UTC samples on the shorter great-circle arc. It checks active local files for changes and refreshes active HTTPS tables hourly by default. See the [CSV format](../src/antrack/USER_MANUAL.md#supply-a-csv-ephemeris).

For **Tianwen-2 (via Kamoʻoalewa)**, both pointing and Doppler use the trajectory
of asteroid 469219. The approximation expires on 1 April 2027 at 00:00 UTC
in anticipation of the [planned departure in April](https://www.cnsa.gov.cn/n6758823/n6758838/c10820602/content.html).
The asteroid remains a separate target in **Solar System**.

## Why static catalogues are not periodically downloaded

DE440s and Hipparcos are versioned scientific data products, not live feeds. Their
contents do not become more accurate when the same file is downloaded again. Antrack
therefore verifies that they exist and downloads them when missing. Moving to another
JPL DE release or another stellar catalogue is an application upgrade that should be
validated explicitly.

The small calibrator list is also intentionally curated. It mixes standard radio
calibrators and well-known extended sources, so replacing it automatically with a
larger upstream catalogue would change its meaning.

The Stars table lists 118,218 Hipparcos entries. Search by an identifier such
as `HIP 11767` or by a known common name.

## Spacecraft and Horizons

CelesTrak is used for Earth-orbiting objects represented by GP/TLE data. Deep-space,
lunar, and planetary spacecraft use JPL Horizons instead. The list shown in Target
merges the curated `spacecrafts.txt` list with the complete Horizons spacecraft
catalogue. Its optional `Horizons_ID` column maps familiar local display names to a
stable JPL target ID and prevents duplicates. Newly published Horizons targets thus
appear automatically, while local-only targets remain available. Antrack then
retrieves roughly four days of geocentric directions and ranges for the selected
spacecraft at five-minute spacing and interpolates between samples. Dated
Horizons targets require coverage at the requested time. A local entry without
a Horizons ID can supply fixed catalogue coordinates.

The Target tab separates spacecraft into `Active` and `Archived`. Curated local
targets start as active. A successful current Horizons query promotes another target
to active; an explicit out-of-coverage response marks it archived. Unknown catalogue
entries are conservatively placed in Archived until validated. This classification is
stored in `horizons_cache/spacecraft_availability.csv` and survives restarts.

Horizons trajectories are supplied by individual flight projects. Depending on the
mission, JPL may revise them weekly, monthly, or less often. The date shown by Antrack
is the local cache acquisition date, not a guarantee that the mission trajectory was
revised on that date.

## Configuration

Configure refresh intervals in **Tools → Settings → Ephemeris**. Antrack
saves the values in the [active JSON profile](SETTINGS_PROFILE.md).
The per-object automatic update option controls requests for Horizons and
CSV sources. Other targets can refresh the same shared data.
