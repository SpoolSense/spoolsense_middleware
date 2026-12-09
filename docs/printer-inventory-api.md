# Printer inventory API

One middleware installation serves the printer configured in its
`moonraker_url`. Add every middleware installation separately in a companion
app when managing several printers.

## Enable LAN inventory reads

Set the following in the middleware configuration and restart middleware.

```yaml
rest_api:
  enabled: true
  port: 5001
  printer_name: Workshop Klipper
```

The inventory-only listener binds to `0.0.0.0` without authentication. Limit
access to the trusted LAN. It serves only `GET /api/printers`. With
`mobile.enabled: true`, this read endpoint is available on the existing
`mobile.port` alongside the existing mobile and web configuration API. The
`rest_api.port` setting controls the inventory-only listener when Mobile is
disabled. If middleware runs in a container, publish the chosen port on the
trusted host interface.

Set Spoolman's base URL consistently in middleware, Moonraker or the feeder
integration, and the companion app. The inventory response identifies the
configured Spoolman catalogue by a hash without including service URLs or
credentials.

## GET /api/printers

The endpoint reads Moonraker and returns a versioned snapshot. It does not
consume pending scans, write to Spoolman, or send printer commands. A request
can complete successfully while printer state is unavailable.

Snapshots are shared between requests for up to 2 seconds, so polling faster
than that returns the same `observed_at`, and a new pending scan can take that
long to appear in `staged`. Each refresh spends at most about 3 seconds on
Moonraker reads; a read that does not fit is treated like a failed read.
Failed inventory reads are logged at debug level. `Cache-Control: no-store`
still tells HTTP clients not to keep their own copy.

```json
{
  "schema_version": 1,
  "printer": {
    "id": "0f8b2c4e-5d6a-4b7c-8e9f-0a1b2c3d4e5f",
    "name": "Workshop Klipper",
    "type": "klipper"
  },
  "status": "ready",
  "observed_at": "2026-01-01T12:00:00+00:00",
  "spoolman_namespace": "spoolman:0123456789abcdef",
  "slots": [
    {
      "id": "lane1",
      "name": "lane1",
      "position": 1,
      "kind": "afc_lane",
      "state": "loaded",
      "verified_loaded": true,
      "spool_id": 42,
      "observed_at": "2026-01-01T12:00:00+00:00",
      "color_hex": "#2753A5",
      "material": "PLA"
    },
    {
      "id": "lane3",
      "name": "lane3",
      "position": 3,
      "kind": "afc_lane",
      "state": "empty",
      "verified_loaded": false,
      "spool_id": null,
      "observed_at": "2026-01-01T12:00:00+00:00",
      "color_hex": null,
      "material": null
    }
  ],
  "staged": [
    { "kind": "afc_stage", "spool_id": 51 }
  ]
}
```

- `printer.id` is a random UUID created on the first inventory read and saved
  in `~/SpoolSense/printer_id.json`. It stays the same across restarts and
  Moonraker URL or network changes. Deleting the file creates a new ID. Treat
  it as an opaque string.
- `status` is `ready` when all returned positions have known occupancy,
  `partial` when some positions are unverified or discovery is incomplete,
  or `unavailable` when Klipper does not report ready.
- Slot IDs identify physical tools, AFC lanes and Happy Hare gates. Positions
  are one-based. Tool and gate numbers contribute their native index plus one.
  AFC units follow provider order, and lane indexes preserve gaps within each
  unit. Older AFC reports without lane indexes supply configured lane order.
  On mixed configurations, tool positions precede AFC lanes and gates.
- Slot `kind` is `toolhead`, `afc_lane` or `happy_hare_gate`. Staged `kind` is
  `afc_stage`, `toolhead_stage` or `happy_hare_stage`; the two sets do not
  overlap.
- `state` is `loaded`, `empty`, `unknown`, `last_known` or `unavailable`.
  `loaded` describes filament presence. `verified_loaded` also requires a
  Spoolman assignment tied to that live report. Resolve the ID in the matching
  catalogue before using it to identify a filament measurement.
- `observed_at` uses the middleware clock in UTC. A slot timestamp may be
  `null` when only in-memory tracking is available. `color_hex` and
  `material` are optional provider metadata and are reported together: AFC
  lanes include them only while `loaded`, Happy Hare gates while `loaded` or
  `last_known`. Both are `null` otherwise, including during an outage. They do
  not contain optical TD.
- `staged` holds unassigned candidates separately from physical slots. A
  pending scan can coexist with an older loaded spool.
- During a Moonraker outage, cached or configured layout entries keep their
  positions. A cached association remains `last_known` with
  `verified_loaded: false`. Outage assignments reuse IDs observed by this
  endpoint for the same printer and catalogue.

## Source limitations

AFC verifies loads when the live prep and load states indicate presence,
Klipper has a load switch configured for that lane, and the report has a
positive `spool_id` from the matching catalogue. AFC can report load as true
without a load switch, so a load flag alone cannot verify physical presence.
Happy Hare only verifies
the selected gate while its state reports a fully loaded filament, the feeder
is idle, the gate is available without a runout, and an active toolhead or
extruder sensor confirms filament presence. The active filament's spool ID
must match the gate's assignment in the matching Moonraker catalogue.
Other gate records can report last-known mappings.

Klipper saved per-tool spool IDs take precedence. A printer with one
physical toolhead at T0 can opt in to Moonraker's printer-wide active spool
ID when the saved per-tool value is absent. Set `rest_api.single_toolhead: true`
on that installation and configure T0 in `toolheads` or dedicate a scanner
to T0. The setting defaults to false, and the fallback requires the same
Spoolman catalogue in Moonraker and middleware.

Single-toolhead, conventional toolchanger and Bondtech INDX assignments remain
`last_known` and cannot automatically identify an inline TD1S capture.
