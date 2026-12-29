# Antrack pointing protocol v1

Antrack publishes the selected target, antenna feedback, setpoint, pointing error
and one-way Doppler. The client supplies its own transmit frequency.

## Enable and connect

In **Tools → Settings → Pointing Server**, turn on **Enable pointing server** and apply.
The saved listener configuration is active once Antrack confirms that the TCP port is listening.
The default address is `127.0.0.1`, the TCP port is `8877` and the publication
interval is 0.5 seconds. **Tools → Pointing Server…** shows the listener and
the number of connected clients or the startup error. A numerical IPv4 or IPv6
address selects the listening interface. The stream has no authentication or
encryption. Keep the loopback address for clients on the same machine.

```powershell
py -3.12 scripts/pointing_client.py --host 127.0.0.1 --port 8877 --once
```

Connect with TCP and read UTF-8 JSON objects separated by LF. Assemble complete
lines before decoding. One read can contain part of a line or several lines.
Each connection is read-only. The server closes a connection if it receives
input. It allows eight simultaneous clients, caps each line at 64 KiB including
LF, and holds at most one pending line per client. A client whose send stalls
for over a second is disconnected. Clients may reconnect and receive the most
recent state.

Changing only the publication interval keeps existing connections open. A
listener recreated after a port change, disable or bind recovery continues the
publication sequence for the same journal session. Each publication has one
sequence shared across clients. A client may see gaps when it connects late or
misses frames. A new journal session starts a new sequence.

## Message fields

| Field | Meaning |
| --- | --- |
| `type`, `version` | `pointing`, protocol version `1` |
| `session_id`, `sequence` | Journal session ID and increasing publication sequence within the session |
| `published_at` | UTC when the server built the message |
| `stream` | `live` for the application's live sources or `simulation` for events explicitly marked simulated |
| `target` | Name, object type, predicted azimuth/elevation, distance and its reference when known, ephemeris source, horizon, occultation, next event and Doppler |
| `antenna` | Connection state, backend and feedback azimuth/elevation in the same corrected pointing frame as the setpoint |
| `setpoint` | Desired azimuth/elevation, incorporating active tracking offsets. The target event used is identified by `target_sequence`. |
| `tracking_state` | `stopped`, `tracking`, `suspended`, `positioning` or null. The setpoint is an intended pointing value. |
| `error` | Antenna feedback minus setpoint, with references to the exact `antenna_sequence` and `setpoint_sequence`. |

Angles are in degrees. Azimuth is clockwise from **true north**. Azimuth error
wraps into `[-180°, 180°)`. It measures angular deviation in the pointing
frame. Elevation error is the signed linear difference. Distance is in km.
Antrack marks a setpoint unavailable if its target event differs from the
target event in the frame. A subsequent frame can carry the matching pair.

The target, antenna and setpoint each carry an independent journal `sequence`,
`source`, `sample_at`, `received_at`, `age_s` and `reason`. Times use ISO 8601
UTC. `sample_at` is the ephemeris calculation epoch, host time of the complete
antenna position reply or setpoint observation time, respectively. It may be
null for static targets. `received_at` marks publication to the journal.
Ages use the local monotonic clock and fall back to journal receipt where
needed. The server withholds antenna feedback when the connection is lost or
the measurement exceeds the larger of 2 seconds and three position polling
intervals. Dynamic target and setpoint data expire after 3 seconds. Static
targets retain their point until the selection changes. Unavailable values
are null, with reasons such as `stale_target`, `antenna_disconnected` or
`setpoint_unavailable`. Opening session replay leaves the stream connected to
the live journal.

`target.above_horizon` uses the site's active horizon. `target.visible` also
accounts for known spacecraft occultation. If a spacecraft is above the
horizon and its occultation is indeterminate, `visible` is null and
`visibility_reason` explains why. `target.next_event` reports the next
horizon crossing (AOS/LOS) and its UTC date. An independently predicted
occultation transition, when available, is under
`target.occultation.next_transition` with uncertainty bounds.

## Applying Doppler

Use `target.doppler.factor` as `f_received / f_emitted`. Multiply your
transmit frequency by this number. Antrack computes the first-order geometric
one-way factor `1 - radial_velocity_km_s / 299792.458`, with positive velocity
for a receding target. The Doppler object carries `source`, `sample_utc`,
`quality` (`modeled`, `interpolated`, `approximate` or `unavailable`) and `reason` so
the client can decide when to apply a correction. For spacecraft, Horizons uses
the station-relative apparent range rate from observer quantity 20. The flyby
and ordinary station caches interpolate a 10-second ephemeris window.
[JPL Horizons observer quantities](https://ssd.jpl.nasa.gov/horizons/manual.html#output-quantities-observer-table)

With `quality = approximate`, the velocity belongs to the reference object.
For Tianwen-2, this is asteroid 469219. A receiver can use the factor to
start a search and should allow for relative motion between the two bodies.
Fixed directions and RA/Dec CSV tables lack range rates. Treat a null factor
as unavailable and discard a previous correction when a position expires.

The optional `planet` and `spacecraft` terms provide radial velocities and
their corresponding diagnostic factors along the same station-to-probe
sightline. Antrack can use local SPICE coverage or short Horizons ICRF vector
tables for a recognized orbiter. Horizons vector velocities use the probe's
retarded emission epoch and the station's reception epoch. Antrack checks
the reconstructed sightline against the Horizons topocentric ephemeris and
checks that the two radial velocities sum to the total within 1 m/s.
A term can carry its own `source`
when it is derived from different data than the total. Use the top-level
factor for frequency correction. A null term with
`common_sightline_unavailable` means the total may still be available from
the topocentric trajectory.
[NAIF SPICE observer and light-time model](https://naif.jpl.nasa.gov/pub/naif/toolkit_docs/C/cspice/spkcvo_c.html)
