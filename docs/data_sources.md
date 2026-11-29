# Ephemeris and target data sources

Antrack distinguishes static reference data from time-dependent data. The Target tab
shows the local acquisition date, its age in days, and the configured refresh mode.
Remote sources are checked hourly in a background task; each source then applies its
own refresh interval, and a failed download leaves the previous cache untouched.

| Target type | Local data | Upstream source | Refresh behavior |
| --- | --- | --- | --- |
| Solar System | `src/data/ephemeris/de440s.bsp` | JPL DE440s | Static kernel; downloaded by Skyfield if missing |
| Star | `src/data/ephemeris/hip_main.dat` | ESA Hipparcos through Skyfield | Static mission catalogue; downloaded if missing |
| Artificial Satellite | `src/data/tle/celestrak_<group>.tle` | CelesTrak GP service | Automatic, every 6 hours by default |
| Radio Source / Pulsars_atnf | `src/data/radiosources/Pulsars_atnf.csv` | CSIRO ATNF Pulsar Catalogue | Automatic, every 7 days by default |
| Radio Source / Calibrators | `src/data/radiosources/Calibrators.csv` | Curated list, checked against NRAO references | Static and manually validated |
| Spacecraft | `src/data/spacecrafts/horizons_cache/` | NASA/JPL Horizons API | Target catalogue every 24 hours; selected trajectory every 6 hours |

## Why static catalogues are not periodically downloaded

DE440s and Hipparcos are versioned scientific data products, not live feeds. Their
contents do not become more accurate when the same file is downloaded again. Antrack
therefore verifies that they exist and downloads them when missing. Moving to another
JPL DE release or another stellar catalogue is an application upgrade that should be
validated explicitly.

The small calibrator list is also intentionally curated. It mixes standard radio
calibrators and well-known extended sources, so replacing it automatically with a
larger upstream catalogue would change its meaning.

The Hipparcos catalogue contains 118,218 numeric entries and is not expanded into a
very large drop-down. The Star selector accepts an identifier such as `HIP 11767` in
addition to the common-name shortcuts.

## Spacecraft and Horizons

CelesTrak is used for Earth-orbiting objects represented by GP/TLE data. Deep-space,
lunar, and planetary spacecraft use JPL Horizons instead. The list shown in Target
merges the curated `spacecrafts.txt` list with the complete Horizons spacecraft
catalogue. Its optional `Horizons_ID` column maps familiar local display names to a
stable JPL target ID and prevents duplicates. Newly published Horizons targets thus
appear automatically, while local-only targets remain available. Antrack then
retrieves a 48-hour geocentric RA/DEC table for the selected spacecraft at five-minute
spacing and interpolates between samples. A local RA/DEC value is retained as a
fallback when Horizons is unavailable or when an entry is intentionally static (for
example the approximate Curiosity landing site).
The cached table is retained when the network is unavailable.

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

Refresh intervals are configured in `settings.txt`:

```ini
[TLE]
REFRESH_HOURS = 6.0
DOWNLOAD_TIMEOUT_S = 8.0

[EPHEMERIS_DATA]
ATNF_REFRESH_DAYS = 7.0
CATALOG_DOWNLOAD_TIMEOUT_S = 60.0
HORIZONS_CATALOG_REFRESH_HOURS = 24.0
HORIZONS_TRACK_REFRESH_HOURS = 6.0
HORIZONS_DOWNLOAD_TIMEOUT_S = 20.0
```
