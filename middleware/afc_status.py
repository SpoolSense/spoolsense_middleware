"""
afc_status.py — AFC lane state sync via Moonraker API.

Replaces the file watcher (watchdog on AFC.var.unit) with HTTP polling of
Moonraker's /printer/afc/status endpoint. Runs in a background thread,
polling every few seconds to detect lane state changes (spool loaded,
spool ejected) and updating lock/clear state accordingly.

Structured with a clean start/stop interface so the polling can be
swapped for Moonraker websocket subscription in the future (see #11).

Data flow:
    poll_loop() → GET /printer/afc/status → _sync_lane_state(data)
                                               ├── spool_id present → lock
                                               └── spool_id empty   → unlock
"""
from __future__ import annotations

import logging
import threading
import time

import requests

import app_state
from activation import publish_lock
from backoff import backoff_delay
from publishers.klipper import _send_afc_lane_data

logger = logging.getLogger(__name__)

# Polling interval in seconds. 2s is responsive enough for detecting
# spool load/eject events (which take seconds of physical action).
POLL_INTERVAL: float = 2.0

# Retry backoff on connection errors: start at 2s, double each failure, cap at 30s.
RETRY_BASE: float = 2.0
RETRY_MAX: float = 30.0


# ── AFC response parsing ─────────────────────────────────────────────────────

def _extract_afc_data(data: dict) -> dict | None:
    """Navigate AFC's response structure to get the unit/lane dict.
    AFC has a quirk: the status key has a trailing colon ('status:')."""
    status_block = data.get("status:") or data.get("status")
    if isinstance(status_block, dict):
        afc_data = status_block.get("AFC")
        if isinstance(afc_data, dict):
            return afc_data
    # Maybe already unwrapped (e.g., direct AFC block)
    return data.get("AFC", data) if isinstance(data, dict) else None


_SKIP_KEYS = {"system", "Tools"}


def _send_lane_data_delayed(lane_name: str, pending: dict, source: str) -> None:
    """Send spool data to an AFC lane after a short delay.

    Called via threading.Timer 2s after a lane load transition to let AFC's own
    load sequence finish first — if sent too early, AFC overwrites the data
    during its load process.

    Order matters: SET_SPOOL_ID is sent first to link the spool in AFC/Spoolman,
    then after a 3s pause (for AFC's async Spoolman lookup to finish),
    SET_COLOR/SET_MATERIAL/SET_WEIGHT overwrite with our known-good values.
    """
    spoolman_id = pending.get("spoolman_id")

    # Send SET_SPOOL_ID first — links spool in AFC for Mainsail tooltip display
    if spoolman_id is not None:
        moonraker_url = app_state.cfg.get("moonraker_url", "")
        if moonraker_url:
            try:
                from moonraker_client import send_gcode
                send_gcode(moonraker_url, f"SET_SPOOL_ID LANE={lane_name} SPOOL_ID={spoolman_id}")
                logger.info("AFC %s: sent SET_SPOOL_ID LANE=%s SPOOL_ID=%s", source, lane_name, spoolman_id)
            except Exception:
                logger.exception("AFC %s: failed to send SET_SPOOL_ID for %s", source, lane_name)

            # Wait for AFC's async Spoolman lookup to complete before sending
            # direct values — otherwise AFC overwrites our data after we set it.
            # 3s accounts for network latency when Spoolman is on a remote host.
            time.sleep(3.0)

    # Send color/material/weight directly — overwrites any stale values from
    # AFC's Spoolman lookup and works whether or not AFC has Spoolman configured
    moonraker_url = app_state.cfg.get("moonraker_url", "")
    if not moonraker_url:
        logger.debug("AFC %s: skipped lane data for %s — moonraker_url not configured", source, lane_name)
        return

    _send_afc_lane_data(
        moonraker_url,
        lane_name,
        pending.get("color_hex", ""),
        pending.get("material", ""),
        pending.get("remaining_g"),
    )
    logger.info("AFC %s: sent lane data to %s (color/material/weight)", source, lane_name)


# ── Lane action publishing ───────────────────────────────────────────────────

def _publish_lane_actions(lane_name: str, action: str | None, pending: dict | None,
                          newly_loaded: bool, source: str) -> None:
    """Publish lock/clear state and push pending tag data. Shared by poll and websocket paths."""
    if action == "lock":
        logger.info(f"AFC {source}: {lane_name} has spool, locking")
        publish_lock(lane_name, "lock")
    elif action == "clear":
        logger.info(f"AFC {source}: {lane_name} empty, clearing")
        publish_lock(lane_name, "clear")

    if newly_loaded and pending:
        # Deduction baseline for UPDATE_TAG (#109) — the staged scan carried
        # the uid; recording on lane-load matches what dedicated afc_lane
        # scanners do at scan time. The baseline comes from baseline_g, the
        # Spoolman-preferred value chosen at scan time (#119), and is recorded
        # even when None so deduction routing still keys off the uid. A
        # uid-less pending still clears any previous baseline — it describes
        # a removed spool.
        uid = pending.get("uid")
        if uid:
            from tracking_store import record_tracking
            record_tracking(lane_name, uid, pending.get("device_id", ""),
                            pending.get("baseline_g"),
                            pending.get("diameter_mm"), pending.get("density"),
                            pending.get("tag_format"))
        else:
            from tracking_store import clear_tracking
            clear_tracking(lane_name)
        # Delayed 2s to let AFC's own load sequence finish first — if sent too early,
        # AFC overwrites material/weight during its load process.
        logger.info(f"AFC {source}: {lane_name} just loaded — scheduling lane data (2s delay)")
        threading.Timer(2.0, _send_lane_data_delayed, args=(lane_name, pending, source)).start()


# ── Full sync (HTTP polling) ────────────────────────────────────────────────

def _sync_lane_state(data: dict) -> None:
    """Process the full AFC status response — iterates all units and lanes."""
    afc_data = _extract_afc_data(data)
    if not isinstance(afc_data, dict):
        return

    for unit_name, unit_data in afc_data.items():
        if unit_name in _SKIP_KEYS or not isinstance(unit_data, dict):
            continue

        for lane_name, lane_data in unit_data.items():
            if lane_name == "system" or not isinstance(lane_data, dict):
                continue

            # AFC reports 0 for "no spool" — normalize once so the lock/
            # clear/swap/consumption logic below all see one empty value
            # (the websocket path already treats 0 as removal)
            spool_id       = lane_data.get("spool_id") or None
            status         = lane_data.get("status")
            lane_is_loaded = lane_data.get("load", False)

            # Compute state change under lock, then publish outside it
            action: str | None   = None
            pending: dict | None = None
            newly_loaded: bool   = False
            swapped: bool        = False

            with app_state.state_lock:
                was_loaded = app_state.lane_load_states.get(lane_name, False)
                is_locked  = app_state.lane_locks.get(lane_name, False)
                prev_spool = app_state.active_spools.get(lane_name)
                app_state.lane_statuses[lane_name]    = status
                app_state.lane_load_states[lane_name] = lane_is_loaded

                if spool_id is not None:
                    if not is_locked:
                        action = "lock"
                    # Externally-driven swap — same rule as the websocket
                    # path: a scan updates active_spools first, so unequal
                    # means the change came from outside
                    if spool_id and prev_spool and spool_id != prev_spool:
                        swapped = True
                    app_state.active_spools[lane_name] = spool_id
                elif not (lane_is_loaded and not was_loaded
                          and app_state.pending_spool_afc):
                    if is_locked:
                        action = "clear"
                    app_state.active_spools[lane_name] = None

                # Consume staged afc_stage data on any unloaded → loaded
                # transition. A Spoolman-backed staged load reports load=true
                # AND a spool_id in the same poll (SET_NEXT_SPOOL_ID landed
                # first), so consumption can't live in an else-branch keyed
                # off spool_id being absent. But a lane loading a DIFFERENT
                # Spoolman spool (assigned externally) must not eat the
                # staged one — only consume when the ids agree or either
                # side is tag-only.
                # A lane reporting an id only consumes staged data whose id
                # agrees — a tag-only staged spool must not be claimed by an
                # externally-assigned Spoolman spool. A lane with no id yet
                # consumes anything (SET_NEXT_SPOOL_ID may land after load).
                if lane_is_loaded and not was_loaded and app_state.pending_spool_afc:
                    staged_id = app_state.pending_spool_afc.get("spoolman_id")
                    if spool_id is None or staged_id == spool_id:
                        newly_loaded = True
                        pending = app_state.pending_spool_afc
                        app_state.pending_spool_afc = None

            # Unload transition must clear independently of lock/spool-id
            # state: tag-only staged lanes (#109) have neither, so the
            # action-based clear below never fires for them
            unloaded = was_loaded and not lane_is_loaded
            if action == "clear" or swapped or unloaded:
                # Spool left the lane (or was swapped from outside) — drop its
                # deduction baseline so a restart can't resurrect it (#91)
                from tracking_store import clear_tracking
                clear_tracking(lane_name)

            _publish_lane_actions(lane_name, action, pending, newly_loaded, "Sync")


# ── Single lane sync (websocket) ────────────────────────────────────────────

def _sync_lane_state_single(lane_name: str, data: dict) -> None:
    """Process a single lane's state update from a websocket delta."""
    spool_id   = data.get("spool_id")
    load_state = data.get("load")

    action: str | None   = None
    pending: dict | None = None
    newly_loaded: bool   = False
    swapped: bool        = False

    with app_state.state_lock:
        prev_spool = app_state.active_spools.get(lane_name)
        prev_load  = app_state.lane_load_states.get(lane_name, False)

        # Update spool tracking. Key presence matters: absent means
        # "unchanged" (partial delta), while an explicit null/0 is a
        # removal and must clear the cached id — otherwise a later
        # load-only delta compares staged spools against a stale id.
        if "spool_id" in data:
            if spool_id and not prev_spool:
                app_state.active_spools[lane_name] = spool_id
                action = "lock"
            elif not spool_id and prev_spool:
                app_state.active_spools.pop(lane_name, None)
                action = "clear"
            elif spool_id and spool_id != prev_spool:
                # Externally-driven swap (a scan updates active_spools before
                # this delta arrives, so unequal means the change came from
                # outside) — the old baseline describes the removed spool
                app_state.active_spools[lane_name] = spool_id
                action = "lock"
                swapped = True

        # Track load transitions
        unloaded = False
        if load_state is not None:
            if load_state and not prev_load:
                newly_loaded = True
            elif prev_load and not load_state:
                unloaded = True
            app_state.lane_load_states[lane_name] = load_state

        # Consume pending afc_stage data on load transition — same id-match
        # rule as the poll path: never eat a staged spool while the lane
        # holds a different Spoolman id. Deltas are partial: an absent
        # spool_id key means "unchanged", so compare against the cached id;
        # an explicit null means the lane has no spool.
        if newly_loaded and app_state.pending_spool_afc:
            staged_id = app_state.pending_spool_afc.get("spoolman_id")
            # AFC uses 0 for "no spool" — normalize before matching
            lane_id = (spool_id or None) if "spool_id" in data else (prev_spool or None)
            if lane_id is None or staged_id == lane_id:
                pending = app_state.pending_spool_afc
                app_state.pending_spool_afc = None

        # Update lane status if present in delta
        status = data.get("status")
        if status is not None:
            app_state.lane_statuses[lane_name] = status

    # Unload must clear independently of lock/spool-id state — tag-only
    # staged lanes (#109) have neither, so action never becomes "clear"
    if action == "clear" or swapped or unloaded:
        from tracking_store import clear_tracking
        clear_tracking(lane_name)

    _publish_lane_actions(lane_name, action, pending, newly_loaded, "WS")


def _fetch_afc_status(timeout: float = 5.0, quiet: bool = False) -> dict | None:
    """
    Fetches the current AFC status from Moonraker.

    Returns the parsed JSON response dict, or None on error.
    """
    moonraker_url = app_state.cfg.get("moonraker_url", "")
    if not moonraker_url:
        return None

    try:
        response = requests.get(
            f"{moonraker_url}/printer/afc/status",
            timeout=timeout,
        )
        response.raise_for_status()
        result = response.json()

        # Unwrap the Moonraker "result" envelope
        if isinstance(result, dict) and "result" in result:
            return result["result"]
        return result

    except requests.ConnectionError:
        logger.debug("AFC status: Moonraker not reachable")
        return None
    except requests.Timeout:
        logger.log(logging.DEBUG if quiet else logging.WARNING,
                   "AFC status: Moonraker request timed out")
        return None
    except requests.HTTPError as e:
        # 404 likely means AFC is not installed
        if e.response is not None and e.response.status_code == 404:
            logger.log(logging.DEBUG if quiet else logging.WARNING,
                       "AFC status: endpoint not found — AFC may not be installed")
        else:
            logger.log(logging.DEBUG if quiet else logging.ERROR,
                       "AFC status: HTTP error", exc_info=True)
        return None
    except Exception:
        logger.log(logging.DEBUG if quiet else logging.ERROR,
                   "AFC status: unexpected error", exc_info=True)
        return None


def resync_lock_state() -> None:
    """
    Re-publishes the current lock/clear state for all tracked AFC lanes.

    Called from on_connect() after an MQTT reconnect so that scanners
    (and any other subscribers) get the correct lock state without
    waiting for the next lane state change.
    """
    with app_state.state_lock:
        snapshot = dict(app_state.lane_locks)

    for lane, is_locked in snapshot.items():
        state = "lock" if is_locked else "clear"
        publish_lock(lane, state)
        logger.info(f"AFC resync: re-published {state} for {lane}")


class AfcStatusSync:
    """
    Monitors AFC lane state via Moonraker websocket (primary) or HTTP polling (fallback).

    Usage:
        sync = AfcStatusSync()
        sync.start()                # HTTP polling mode
        sync.start(use_ws=True)     # websocket mode (expects callbacks)
        ...
        sync.stop()
    """

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._use_ws = False

    def on_ws_lane_update(self, lane_name: str, data: dict) -> None:
        """Callback for MoonrakerWebsocket — processes a single lane's delta."""
        try:
            _sync_lane_state_single(lane_name, data)
        except Exception:
            logger.exception(f"AFC websocket: error processing update for {lane_name}")

    def start(self, use_ws: bool = False) -> None:
        """Start monitoring. If use_ws=True, skip polling (websocket provides data)."""
        self._use_ws = use_ws

        if use_ws:
            logger.info("AFC status: using websocket (no polling thread)")
            return

        # HTTP polling fallback
        data = _fetch_afc_status()
        if data is not None:
            _sync_lane_state(data)
            logger.info("AFC status: initial sync complete")
        else:
            logger.warning(
                "AFC status: initial sync failed — will retry in background. "
                "AFC lane state may be stale until Moonraker is reachable."
            )

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="afc-status-sync",
            daemon=True,
        )
        self._thread.start()
        logger.info(f"AFC status: polling started (interval={POLL_INTERVAL}s)")

    def stop(self) -> None:
        """Signal the polling thread to stop and wait for it."""
        if self._use_ws:
            logger.info("AFC status: websocket mode stopped")
            return
        if self._thread is None:
            return
        self._stop_event.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.warning("AFC status: polling thread did not stop cleanly")
        else:
            logger.info("AFC status: polling stopped")
        self._thread = None

    def _poll_loop(self) -> None:
        """Background loop that polls AFC status at regular intervals."""
        consecutive_failures: int = 0

        while not self._stop_event.is_set():
            # One bad pass must never end the thread (#128).
            try:
                data = _fetch_afc_status()

                if data is not None:
                    try:
                        _sync_lane_state(data)
                    except Exception:
                        logger.exception("AFC status: sync error")
                    consecutive_failures = 0
                    wait = POLL_INTERVAL
                else:
                    consecutive_failures += 1
                    # Exponential backoff: 2s, 4s, 8s, 16s, 30s (capped)
                    wait = backoff_delay(consecutive_failures, RETRY_BASE, RETRY_MAX)
                    if consecutive_failures == 1:
                        logger.warning("AFC status: poll failed, retrying with backoff")
                    elif consecutive_failures % 10 == 0:
                        logger.warning(
                            f"AFC status: {consecutive_failures} consecutive failures, "
                            f"retrying every {wait:.0f}s"
                        )
            except Exception:
                logger.exception("AFC status: unexpected error in poll loop")
                wait = RETRY_MAX

            self._stop_event.wait(timeout=wait)
