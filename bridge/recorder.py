"""Usage recorder: samples the pool once a minute into the usage log, and
imports the controller's own history once to cover the time before logging
began. The policy (what a sample means) is in usage.py; this is the loop.

Runs whether or not any client is open — that is the point of doing it here.
"""

import asyncio
import time
from contextlib import suppress
from datetime import datetime, timedelta

import usage

# Readings older than this are the bridge serving cache while the pool link is
# down; sampling them would bill the pump for running through an outage.
STALE_SECONDS = 180
HISTORY_LOOKBACK_DAYS = 366     # ask for a year; the panel returns what it kept
HISTORY_RETRY_SECONDS = 6 * 3600
WATCH_SECONDS = 10              # change log resolution; reads cached state only


def pool_now(tz_name):
    """Naive pool-local time. The Pi may well run on UTC; time-of-use pricing
    happens on the pool's clock, which is also the clock the panel's history
    uses. Falls back to the host clock where the zone database is missing (a
    Windows dev box without tzdata)."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)
    except Exception:
        return datetime.now()


class UsageRecorder:
    def __init__(self, backend, config, store):
        self.backend = backend
        self.store = store
        self.circuit_ids = config["circuitIds"]
        self.tz = config.get("timeZone", "America/Los_Angeles")
        self.interval = max(10, int(config.get("usageSampleSeconds", 60)))
        self._task = None
        self._watch_task = None
        self._flags = None
        self._last = None
        self._history_next = 0.0

    def start(self):
        loop = asyncio.get_event_loop()
        self._task = loop.create_task(self._loop())
        self._watch_task = loop.create_task(self._watch())

    async def stop(self):
        for name in ("_task", "_watch_task"):
            task = getattr(self, name)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
                setattr(self, name, None)

    async def _watch(self):
        """Every WATCH_SECONDS, record what changed since the last reading.
        get_state() serves the bridge's cache, so this adds no traffic to the
        adapter. While the pool link is down only comStatus can change, so an
        outage shows as one event each way rather than as phantom switching."""
        while True:
            try:
                await self.watch_once()
            except Exception as ex:
                print(f"change log failed ({ex!r})", flush=True)
            await asyncio.sleep(WATCH_SECONDS)

    async def watch_once(self):
        state = await self.backend.get_state()
        flags = usage.state_flags(state)
        if state.get("comStatus") != "ok" and self._flags is not None:
            # Cached circuit values aren't news; keep the last real ones.
            flags = dict(self._flags, comStatus=flags["comStatus"])
        changes = usage.diff_flags(self._flags, flags)
        self._flags = flags
        self.store.add_events(pool_now(self.tz), changes)

    async def _loop(self):
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self._tick()
            except Exception as ex:  # a bad sample must never stop the log
                print(f"usage sample failed ({ex!r})", flush=True)
            if self.store.get_meta("historyImported") is None and time.monotonic() >= self._history_next:
                await self._import_history()

    async def _tick(self):
        state = await self.backend.get_state()
        age = state.get("poolAgeSeconds")
        if state.get("comStatus") != "ok" or age is None or age > STALE_SECONDS:
            self._last = None  # don't let the gap be billed on recovery
            return
        now = time.monotonic()
        seconds = self.interval if self._last is None else min(now - self._last, 2 * self.interval)
        self._last = now
        panel = await self.backend.get_panel_info()
        rows = usage.sample_rows(state, panel, self.circuit_ids, seconds / 60.0)
        self.store.add_sample(pool_now(self.tz), rows)

    async def _import_history(self):
        fetch = getattr(self.backend, "fetch_history", None)
        if fetch is None:
            self.store.set_meta("historyImported", "unsupported")
            return
        cutoff = self.store.first_measured()
        if cutoff is None:
            return  # nothing measured yet; import once there is a cutoff
        try:
            history = await fetch(cutoff - timedelta(days=HISTORY_LOOKBACK_DAYS), cutoff)
        except Exception as ex:
            print(f"controller history import failed ({ex!r}); retrying later", flush=True)
            self._history_next = time.monotonic() + HISTORY_RETRY_SECONDS
            return
        n = self.store.import_history(history, cutoff)
        print(f"imported controller history: {n} hour rows before {cutoff:%Y-%m-%d %H:%M}", flush=True)
