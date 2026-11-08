"""Automate: whether playback carries on into the next song.

With automate on, go-librespot plays through as usual. With it off, go-librespot holds each
song at its true end (its hold_at_end setting): the next song is loaded paused at 0 and plays
only when an admin presses Play. This module keeps that setting in step with automate:

- The hold is set when automate changes, when go-librespot's event stream (re)connects, and
  on any check where /status disagrees (for example after a go-librespot restart).
- go-librespot's /events stream wakes the loop at once on track and playback events.
- With automate off, a track that starts playing without a skip or previous request of ours
  is paused and rewound to 0. This covers a song that began without the hold. A track that
  arrives already paused (the hold) is left alone.
"""
import asyncio
import json
import logging
import time
from typing import Optional

import websockets

from librespot import LIBRESPOT_API_URL, LibrespotClient
from storage import read_automate, write_automate

logger = logging.getLogger(__name__)

# A track change this soon after a skip or previous command was requested by us.
REQUEST_WINDOW_SECS = 10.0
# A song first seen playing this early after a restart, with automate off and no request
# of ours, is rewound to 0 rather than left to run.
FRESH_START_MS = 10000
IDLE_POLL_SECS = 1.0
RETRY_SECS = 0.2
EVENT_RECONNECT_SECS = 2.0
# go-librespot /events types that can move playback; each one wakes the loop at once.
WAKE_EVENTS = frozenset(
    {"metadata", "will_play", "playing", "paused", "not_playing", "seek", "stopped"}
)


def _observe(status: Optional[dict]) -> Optional[dict]:
    """The watched fields of a go-librespot /status response, or None without a track."""
    track = status.get("track") if status else None
    if not track:
        return None
    return {
        "songid": (track.get("uri") or "").split(":")[-1],
        "playing": not status.get("paused", False) and not status.get("stopped", False),
        "position_ms": track.get("position") or 0,
    }


def _events_url(base_url: str) -> str:
    """The go-librespot websocket event stream for an http(s) base URL."""
    scheme, _, rest = base_url.partition("://")
    return ("wss" if scheme == "https" else "ws") + f"://{rest}/events"


def _is_wake_event(message) -> bool:
    if not isinstance(message, str):
        return False
    try:
        event = json.loads(message)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") in WAKE_EVENTS


class AutomateController:
    """Keeps go-librespot's hold in step with automate. All calls share one lock."""

    def __init__(self, librespot: LibrespotClient):
        self._librespot = librespot
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last: Optional[dict] = None  # the last observed song, see _observe

    async def run(self) -> None:
        """Background loop; started from the API lifespan."""
        listener = asyncio.create_task(self._listen_events())
        try:
            while True:
                self._wake.clear()
                delay = IDLE_POLL_SECS
                try:
                    delay = await self.tick()
                except Exception:
                    logger.exception("Automate check failed")
                    delay = RETRY_SECS
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            listener.cancel()

    async def _listen_events(self) -> None:
        """Wake the loop on go-librespot playback events. The poll covers any gap."""
        url = _events_url(LIBRESPOT_API_URL)
        while True:
            try:
                async with websockets.connect(url, open_timeout=5) as ws:
                    await self._hold_on_connect()
                    self._wake.set()
                    async for message in ws:
                        if _is_wake_event(message):
                            self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"go-librespot event stream closed: {e}")
            await asyncio.sleep(EVENT_RECONNECT_SECS)

    async def _hold_on_connect(self) -> None:
        """A (re)connected go-librespot may have lost its hold: set it without waiting for a check."""
        async with self._lock:
            enabled = await asyncio.to_thread(read_automate)
            try:
                await self._librespot.set_hold_at_end(not enabled)
            except ValueError as e:
                # The next tick compares the hold again and retries.
                logger.warning(f"Could not set hold at end on connect: {e}")

    async def tick(self) -> float:
        """One check. Returns the number of seconds until the next one."""
        async with self._lock:
            enabled = await asyncio.to_thread(read_automate)
            now_mono = time.monotonic()
            status = await self._librespot.get_status()
            await self._sync_hold(enabled, status)
            now = _observe(status)
            last, self._last = self._last, now
            try:
                await self._check(enabled, last, now, now_mono)
            except Exception:
                # Look at this song again on the next check, so a failed pause is retried.
                self._last = last
                raise
            return IDLE_POLL_SECS

    async def _sync_hold(self, enabled: bool, status: Optional[dict]) -> None:
        """Post the hold only when go-librespot's hold_at_end differs from what automate wants."""
        if status is None:
            return  # no session to read the flag from; the next check that has one fixes it
        if bool(status.get("hold_at_end")) != (not enabled):
            await self._librespot.set_hold_at_end(not enabled)

    async def _check(self, enabled: bool, last: Optional[dict], now: Optional[dict],
                     now_mono: float) -> None:
        if now is None or (last is not None and last["songid"] == now["songid"]):
            return

        requested = self._consume_request(now_mono)
        if enabled or requested or not now["playing"]:
            # Automate on, a change we asked for, or a track that arrived paused (the hold).
            return
        fresh_start = now["position_ms"] <= FRESH_START_MS
        if last is not None or fresh_start:
            # A song started that no request of ours caused: do not let it play on.
            await self._librespot.pause()
            await self._librespot.seek(0)

    def _consume_request(self, now_mono: float) -> bool:
        """Whether a track change happening now was requested by a skip or previous command."""
        requested_at = self._librespot.track_request_at
        self._librespot.track_request_at = 0.0
        return requested_at > 0 and now_mono - requested_at <= REQUEST_WINDOW_SECS

    async def set_enabled(self, enabled: bool) -> None:
        async with self._lock:
            await asyncio.to_thread(write_automate, enabled)
            await self._librespot.set_hold_at_end(not enabled)
            if enabled:
                await self._resume_if_paused()
            # Re-check now under the new setting rather than at the old poll time.
            self._wake.set()

    async def _resume_if_paused(self) -> None:
        """Turning automate on: resume a paused player, as Play does, and nothing else. No skip
        and no seek. A playing player is left alone."""
        now = _observe(await self._librespot.get_status())
        if now is not None and not now["playing"]:
            await self._librespot.resume()

    async def player_action(self, action: str) -> None:
        """Transport control for the admin panel: next, prev or playpause."""
        async with self._lock:
            if action == "next":
                await self._librespot.skip()
            elif action == "prev":
                await self._librespot.previous()
            elif action == "playpause":
                await self._librespot.play_pause()
            else:
                raise ValueError(f"Unknown playback action: {action}")
