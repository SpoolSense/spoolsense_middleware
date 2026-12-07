# REST API for companion apps

The middleware has a small HTTP API. The mobile app uses it for scanning, and
companion apps such as SpoolSense Chroma use `GET /api/printers` to read which
spool is in which slot.

One middleware install talks to one Klipper printer. An app that wants several
printers connects to several middleware installs. Bambu printers are not
covered: the middleware never sees Bambu AMS trays.

## Turning it on

The API starts when either of these is set in `~/SpoolSense/config.yaml`:

```yaml
# Read-only use by companion apps, mobile scanning stays off
rest_api:
  enabled: true
  port: 5001                          # optional, default 5001
  printer_name: "YOUR_PRINTER_NAME"   # optional
  printer_id: "YOUR_PRINTER_ID"       # optional, letters, digits, . _ -
```

```yaml
# Mobile app scanning (unchanged)
mobile:
  enabled: true
```

With `mobile.enabled: true` the server listens on `mobile.port`, as before.
With only `rest_api.enabled: true` it listens on `rest_api.port`, and the
mobile scanning endpoints answer `503`. Check the result with
`python3 ~/SpoolSense/middleware/spoolsense.py --check-config`.

## Security

**The API has no authentication and listens on every network interface
(`0.0.0.0`).** Anyone who can reach the port can use it. Enabling it starts the
whole server, not only `/api/printers`: that includes the web config panel,
which can show the config file (MQTT credentials included) and save a new one.
Only enable it on a network you trust, and do not forward the port to the
internet.

`GET /api/printers` itself is read-only. It answers from state the middleware
already holds and never contacts Moonraker, Spoolman or the printer, so reading
it cannot trigger a scan, a load, an assignment or a printer command.

## GET /api/printers

```bash
curl http://YOUR_MIDDLEWARE_IP:5001/api/printers
```

```json
{
  "generated_at": 1765000000.123,
  "printers": [
    {
      "id": "3f9a1c0b7e2d",
      "name": "YOUR_PRINTER_NAME",
      "type": "klipper",
      "stale": false,
      "sources": {
        "moonraker": "connected",
        "klipper": "ready",
        "spoolman": "connected",
        "mqtt": "connected"
      },
      "slots": [
        {
          "id": "lane1",
          "kind": "lane",
          "index": null,
          "state": "loaded",
          "spoolman_id": 42,
          "tag_uid": "04a1b2c3d4e5f6",
          "verified_by": "afc_load_sensor",
          "updated_at": 1764999000.5
        },
        {
          "id": "lane2",
          "kind": "lane",
          "index": null,
          "state": "empty",
          "spoolman_id": null,
          "tag_uid": null,
          "verified_by": null,
          "updated_at": 1764990000.0
        }
      ],
      "staged": [
        {"kind": "afc_stage", "spoolman_id": 44, "tag_uid": "04ffeeddccbbaa"}
      ]
    }
  ]
}
```

### Printer

| Field | Meaning |
|-------|---------|
| `id` | Stable id for this printer. `rest_api.printer_id` if set, otherwise derived from `moonraker_url` and the scanner ids, so it changes if either changes. Set `printer_id` to pin it. |
| `name` | `rest_api.printer_name` if set, otherwise the host from `moonraker_url`. |
| `type` | Always `klipper`. |
| `stale` | `true` when Moonraker is not `connected` or Klipper is not `ready`. Slot data is then last-known only. |
| `sources` | Connection state of each service. `unknown` means not checked yet. |
| `slots` | Every tool, AFC lane and Happy Hare gate, in printer order: tools by number, lanes in the order the printer reports them, gates by number. |
| `staged` | Spools that were scanned and are waiting for a slot. |

`printers` always has exactly one entry. Times are Unix epoch seconds.

### Slot

| Field | Meaning |
|-------|---------|
| `id` | Slot name: `T0`, `lane1`, `G0`. Stable for as long as the printer config is. |
| `kind` | `tool`, `lane` or `gate`. |
| `index` | Tool or gate number, `null` for lanes. |
| `state` | See below. |
| `spoolman_id` | Spoolman spool id, or `null`. |
| `tag_uid` | UID of the NFC tag scanned for this slot, when known. |
| `verified_by` | Why the slot counts as `loaded`, otherwise `null`. |
| `updated_at` | When the middleware last saw this slot's spool (or AFC load sensor) change. `null` if it has seen nothing yet. Resets when the middleware restarts. |

| `state` | Meaning |
|---------|---------|
| `loaded` | The printer confirms this spool is the one in the slot. Check `verified_by` for how. |
| `assigned` | A spool is assigned to the slot, but nothing confirms it is loaded. This is last-known data. |
| `empty` | The printer reports no spool in the slot. |
| `unknown` | No data for the slot yet, or an AFC lane has filament but no Spoolman spool linked. |

| `verified_by` | Evidence |
|---------------|----------|
| `afc_load_sensor` | AFC reports filament loaded in the lane and a spool id for it. |
| `active_tool` | Bondtech INDX reports this tool as mounted and it has a spool bound. |
| `selected_gate` | Happy Hare has this gate selected and it has a spool mapped. Happy Hare's filament sensors are not read. |
| `moonraker_active_spool` | Moonraker's active spool is this tool's spool, and no other slot has the same spool. |

A slot is never `loaded` while `stale` is `true`.

### Staged spools are not loaded spools

A spool scanned on a shared scanner (`afc_stage`, `toolhead_stage`) or staged
from the phone for Happy Hare is only a candidate. It is listed under `staged`
with its `kind` and never as a slot's spool. It moves into a slot once the
printer reports the assignment, and becomes `loaded` once the printer confirms
it.

### Detecting changes

To check that a slot did not change between two reads, compare `spoolman_id`,
`state` and `updated_at`. `updated_at` also changes when the same spool is
removed and put back.

### When things are offline

- Moonraker or Klipper down: the endpoint still answers `200` with
  `stale: true` and the last-known assignments.
- Spoolman down: no effect, the endpoint does not use Spoolman.
- Without the Moonraker websocket (HTTP polling fallback) the middleware cannot
  tell whether its data is current, so the response is always `stale`.
