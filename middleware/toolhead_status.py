"""
toolhead_status.py — Toolhead spool eject detection via Moonraker API.

Polls Moonraker's /server/spoolman/spool_id endpoint to detect when the
active spool is ejected (set to null via Mainsail or Moonraker API).
Clears the toolhead lock so the scanner accepts new scans.

Covers both 'toolhead' and 'toolhead_stage' scanner actions.

Data flow:
    poll_loop() → GET /server/spoolman/spool_id → _check_eject(spool_id)
                                                     ├── spool_id present → track
                                                     └── spool_id null    → clear lock
"""
from __future__ import annotations

import logging
import threading

import app_state
import moonraker_client
from backoff import backoff_delay
from activation import publish_lock

logger = logging.getLogger(__name__)

POLL_INTERVAL: float = 2.0
RETRY_BASE: float = 2.0
RETRY_MAX: float = 30.0


# Canonical sentinel lives in moonraker_client; re-exported here because
# this module's tests and callers compare against it by identity.
_FETCH_ERROR = moonraker_client.FETCH_ERROR


def _fetch_active_spool_id() -> int | None | object:
    """
    Fetches the current active spool ID from Moonraker.

    Returns:
        int: the active spool ID
        None: no active spool (ejected)
        _FETCH_ERROR: fetch failed (Moonraker unreachable, timeout, etc.)
    """
    return moonraker_client.get_active_spool_id(app_state.cfg.get("moonraker_url", ""))


class ToolheadStatusSync:
    """
    Polls Moonraker's active spool endpoint in a background thread.
    Clears toolhead locks when the spool is ejected.

    Usage:
        sync = ToolheadStatusSync()
        sync.start()
        ...
        sync.stop()
    """

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._last_spool_id: int | None = None

    @property
    def active_spool_id(self) -> int | None:
        """Moonraker's active spool from the last successful poll (None =
        no active spool, or nothing fetched yet)."""
        return self._last_spool_id

    def start(self) -> None:
        """Start the background polling thread."""
        # Initial fetch to establish baseline
        result = _fetch_active_spool_id()
        spool_id = result if result is not _FETCH_ERROR else None
        self._last_spool_id = spool_id
        if isinstance(result, int):
            logger.info(f"Toolhead status: active spool is #{spool_id}")
        else:
            logger.info("Toolhead status: no active spool (or Moonraker unreachable)")

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop,
            name="toolhead-status-sync",
            daemon=True,
        )
        self._thread.start()
        logger.info(f"Toolhead status: polling started (interval={POLL_INTERVAL}s)")

    def stop(self) -> None:
        """Signal the polling thread to stop and wait for it."""
        if self._thread is None:
            return
        self._stop_event.set()
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.warning("Toolhead status: polling thread did not stop cleanly")
        else:
            logger.info("Toolhead status: polling stopped")
        self._thread = None

    def _poll_loop(self) -> None:
        """Background loop that polls active spool at regular intervals."""
        consecutive_failures: int = 0

        while not self._stop_event.is_set():
            # One bad pass must never end the thread (#128).
            try:
                result = _fetch_active_spool_id()

                if result is not _FETCH_ERROR:
                    # Successful fetch — result is int (spool ID) or None (no spool)
                    try:
                        self._check_transition(result)
                    except Exception:
                        logger.exception("Toolhead status: transition check error")
                    consecutive_failures = 0
                    wait = POLL_INTERVAL
                else:
                    # Fetch failed — do NOT treat as eject, just backoff and retry.
                    # No health report here: _FETCH_ERROR includes 404 from
                    # no-Spoolman setups, which is not a Moonraker outage — the
                    # websocket open/close is the moonraker health source (#41).
                    consecutive_failures += 1
                    wait = backoff_delay(consecutive_failures, RETRY_BASE, RETRY_MAX)
                    if consecutive_failures == 1:
                        logger.warning("Toolhead status: poll failed, retrying with backoff")
                    elif consecutive_failures % 10 == 0:
                        logger.warning(
                            f"Toolhead status: {consecutive_failures} consecutive failures, "
                            f"retrying every {wait:.0f}s"
                        )
            except Exception:
                logger.exception("Toolhead status: unexpected error in poll loop")
                wait = RETRY_MAX

            self._stop_event.wait(timeout=wait)

    def _check_transition(self, current_spool_id: int | None) -> None:
        """
        Detect spool eject (non-null → null) and clear the affected toolhead lock.
        """
        prev = self._last_spool_id
        self._last_spool_id = current_spool_id

        if prev is not None and current_spool_id is None:
            # Spool was ejected — find which toolhead had it and clear the lock
            ejected: str | None = None
            with app_state.state_lock:
                for toolhead, spool_id in list(app_state.active_spools.items()):
                    if spool_id == prev:
                        logger.info(
                            f"Toolhead status: spool #{prev} ejected from {toolhead}, clearing lock"
                        )
                        publish_lock(toolhead, "clear")
                        app_state.active_spools[toolhead] = None
                        ejected = toolhead
                        break
            if ejected is not None:
                # Drop the deduction baseline too — persisting it past the
                # eject would let UPDATE_TAG deduct from an unmounted spool
                from tracking_store import clear_tracking
                clear_tracking(ejected)
                return

            # If no toolhead matched, clear all toolhead locks as a fallback
            logger.info(f"Toolhead status: spool #{prev} ejected, clearing all toolhead locks")
            scanners = app_state.cfg.get("scanners", {})
            cleared: list[str] = []
            for scanner_cfg in scanners.values():
                action = scanner_cfg.get("action", "")
                if action in ("toolhead", "toolhead_stage"):
                    target = scanner_cfg.get("toolhead", "")
                    if target and app_state.lane_locks.get(target):
                        publish_lock(target, "clear")
                        cleared.append(target)
            if cleared:
                from tracking_store import clear_tracking
                clear_tracking(*cleared)

        elif prev is None and current_spool_id is not None:
            # Spool was set externally (not via scanner) — just track it
            logger.info(f"Toolhead status: active spool changed to #{current_spool_id}")

        elif prev != current_spool_id and prev is not None and current_spool_id is not None:
            # Global spool_id changed from one spool to another. On multi-toolhead
            # setups this is ambiguous (could be a different tool getting assigned),
            # so we don't touch locks. On single-toolhead there's only one slot —
            # the swap is authoritative, so clear the lock so the user's next scan
            # gets through (#76).
            if _is_single_toolhead_setup():
                target = _single_toolhead_target()
                if target:
                    with app_state.state_lock:
                        was_locked = bool(app_state.lane_locks.get(target))
                        if was_locked:
                            publish_lock(target, "clear")
                        # A scan writes active_spools before this poll can see
                        # the new id — unequal means the swap came from outside
                        externally_driven = (
                            app_state.active_spools.get(target) != current_spool_id
                        )
                        # Track the new spool_id regardless of lock state so
                        # consecutive Mainsail swaps stay consistent.
                        app_state.active_spools[target] = current_spool_id
                    if externally_driven:
                        # The old baseline describes the removed spool — drop
                        # it until the next scan; a scan-driven swap keeps the
                        # baseline the scan just recorded
                        from tracking_store import clear_tracking
                        clear_tracking(target)
                    if was_locked:
                        logger.info(
                            f"Toolhead status: single-toolhead spool swap #{prev} → "
                            f"#{current_spool_id}, clearing lock on {target}"
                        )
                    else:
                        logger.debug(
                            f"Toolhead status: single-toolhead spool swap #{prev} → "
                            f"#{current_spool_id} (no lock to clear)"
                        )
            else:
                logger.debug(
                    f"Toolhead status: global spool changed #{prev} → #{current_spool_id} (no lock change)"
                )


def _toolhead_targets() -> set[str]:
    """Distinct toolhead targets (T0, T1, ...) from `toolhead`-action scanners."""
    return {
        s["toolhead"]
        for s in app_state.cfg.get("scanners", {}).values()
        if isinstance(s, dict) and s.get("action") == "toolhead" and s.get("toolhead")
    }


def _is_single_toolhead_setup() -> bool:
    """True if the config has exactly one toolhead-action target."""
    return len(_toolhead_targets()) == 1


def _single_toolhead_target() -> str | None:
    """Returns the single toolhead target if there is exactly one, else None."""
    targets = _toolhead_targets()
    return next(iter(targets)) if len(targets) == 1 else None
