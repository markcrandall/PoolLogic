"""Pool energy log: what ran, for how long, and how many watt-hours the pump
drew, kept by the hour on the Pi so it survives every client being closed.

Energy only, never money. Rates change, plans get compared, and a price is an
interpretation of usage rather than a fact about it, so dollars are the
client's job (DESIGN.md, "Usage log"). What lives here is what was measured,
plus what the controller's own history can supply for the time before
logging started — each row says which it is.

Keys (one row per pool-local day, hour, key and source):
    pump:<circuit>   watt-hours the pump drew while <circuit> set its speed
                     (the panel runs the pump at the highest speed among the
                     circuits that are on), "other" when none of them did
    run:<circuit>    minutes the circuit was on (pool, spa, cleaner, spillway,
                     jets) — the cleaner's booster pump and any relay pump
                     are priced from these, since the panel can't meter them
    heat:<body>      minutes the heater was actually firing for that body
    heat:any         heater minutes from controller history, which doesn't
                     say which body

Sources: "measured" (sampled by the bridge) and "controller" (imported from
the panel's history, which records on/off times but never power).

Pure functions plus one SQLite store; the sampler loop and the panel I/O live
in bridge.py and the backends.
"""

import sqlite3
import struct
from datetime import date, datetime, timedelta

RUN_CIRCUITS = ("pool", "spa", "cleaner", "spillway", "jets")
SOURCE_MEASURED = "measured"
SOURCE_CONTROLLER = "controller"

# ScreenLogic history: request 12534 (acked 12535), then the data arrives as an
# unsolicited 12502. Layouts as node-screenlogic reads them
# (EquipmentConfig.decodeGetHistory / OutgoingMessages.sendGetHistoryMessage).
CODE_HISTORY_REQUEST = 12534
CODE_HISTORY_DATA = 12502
SL_DATETIME = struct.Struct("<8h")  # year, month, weekday(1=Sun), day, h, m, s, ms

HISTORY_TEMP_LISTS = ("airTemps", "poolTemps", "poolSetPointTemps", "spaTemps", "spaSetPointTemps")
HISTORY_RUN_LISTS = ("poolRuns", "spaRuns", "solarRuns", "heaterRuns", "lightRuns")
HISTORY_KEYS = {"poolRuns": "run:pool", "spaRuns": "run:spa", "heaterRuns": "heat:any"}


# --- Sampling (pure) ------------------------------------------------------------

def sample_rows(state, panel, circuit_ids, minutes):
    """One sample's worth of rows: [(key, wh, minutes)]. `minutes` is how long
    this sample stands for. state is /api/state's shape, panel /api/panel's."""
    on = {name for name, value in (state.get("circuits") or {}).items() if value}
    rows = [("run:" + c, 0.0, minutes) for c in RUN_CIRCUITS if c in on]

    heat = state.get("heat") or {}
    for body in ("pool", "spa"):
        # "active" is the heater firing, not merely armed (DESIGN.md 5.1), and
        # it only fires with water moving through it.
        if (heat.get(body) or {}).get("active") and body in on:
            rows.append(("heat:" + body, 0.0, minutes))

    name_by_id = {cid: name for name, cid in circuit_ids.items()}
    for pump in panel.get("pumps") or []:
        watts = pump.get("watts") or 0
        if not pump.get("running") or watts <= 0:
            continue
        rows.append(("pump:" + driver(pump, on, name_by_id), watts * minutes / 60.0, minutes))
    return rows


def driver(pump, on, name_by_id):
    """The circuit setting this pump's speed: highest speed among those on."""
    best = None
    for slot in pump.get("speeds") or []:
        name = name_by_id.get(slot.get("circuitId"))
        if name in on and (best is None or (slot.get("speed") or 0) > best[0]):
            best = (slot.get("speed") or 0, name)
    return best[1] if best else "other"


def split_span(start, end):
    """Split a naive-local [start, end) span into (day, hour, minutes) pieces."""
    pieces = []
    t = start
    while t < end:
        next_hour = t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        stop = min(end, next_hour)
        pieces.append((t.date().isoformat(), t.hour, (stop - t).total_seconds() / 60.0))
        t = stop
    return pieces


# --- SDG&E-style day types --------------------------------------------------------
# Weekends and these holidays share the weekend time-of-use schedule. Computed
# here because SQLite can't, and so the client never has to guess.

def _nth_weekday(year, month, weekday, n):
    d = date(year, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(year, month, weekday):
    d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def holidays(year):
    return {
        date(year, 1, 1),
        _nth_weekday(year, 2, 0, 3),   # Presidents' Day
        _last_weekday(year, 5, 0),     # Memorial Day
        date(year, 7, 4),
        _nth_weekday(year, 9, 0, 1),   # Labor Day
        date(year, 11, 11),            # Veterans Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        date(year, 12, 25),
    }


def day_type(day_iso):
    d = date.fromisoformat(day_iso)
    return "weekend" if d.weekday() >= 5 or d in holidays(d.year) else "weekday"


# --- Controller history wire format (pure) ------------------------------------------

def encode_sl_datetime(dt):
    return SL_DATETIME.pack(
        dt.year, dt.month, (dt.weekday() + 1) % 7 + 1, dt.day,
        dt.hour, dt.minute, dt.second, dt.microsecond // 1000,
    )


def decode_sl_datetime(data, offset):
    y, mo, _wd, d, h, mi, s, ms = SL_DATETIME.unpack_from(data, offset)
    try:
        return datetime(y, mo, d, h, mi, s, max(0, ms) * 1000)
    except ValueError:
        return None  # an unset slot; dropped by the caller


def encode_history_request(start, end):
    return struct.pack("<I", 0) + encode_sl_datetime(start) + encode_sl_datetime(end) + struct.pack("<I", 0)


def decode_history(data):
    """{list name: [...]} — temperature lists as (datetime, temp), run lists as
    (on, off). A list whose claimed length overruns the buffer is returned
    empty, as node-screenlogic does, rather than failing the whole import."""
    out = {}
    offset = 0

    def count():
        nonlocal offset
        if offset + 4 > len(data):
            return 0
        (n,) = struct.unpack_from("<i", data, offset)
        offset += 4
        return max(n, 0)

    for name in HISTORY_TEMP_LISTS:
        n, items = count(), []
        if offset + n * 20 <= len(data):
            for _ in range(n):
                t = decode_sl_datetime(data, offset)
                (temp,) = struct.unpack_from("<i", data, offset + 16)
                offset += 20
                if t:
                    items.append((t, temp))
        out[name] = items
    for name in HISTORY_RUN_LISTS:
        n, items = count(), []
        if offset + n * 32 <= len(data):
            for _ in range(n):
                on, off = decode_sl_datetime(data, offset), decode_sl_datetime(data, offset + 16)
                offset += 32
                if on and off and off > on:
                    items.append((on, off))
        out[name] = items
    return out


# --- Change log (pure) ---------------------------------------------------------------
# Exact times of every state change, for questions the hourly usage rows can't
# answer: what switched on at 2:51, did it flicker, did freeze mode or the
# heater change with it. The panel never says *who* changed a circuit; when
# and alongside what is the most the bridge can know.

def state_flags(state):
    """The watched facts of one /api/state reading, as {name: value}."""
    flags = {"comStatus": state.get("comStatus"), "freezeMode": bool(state.get("freezeMode"))}
    for name, on in (state.get("circuits") or {}).items():
        flags["circuit:" + name] = bool(on)
    for body, h in (state.get("heat") or {}).items():
        flags[f"heat:{body}:on"] = bool((h or {}).get("on"))
        flags[f"heat:{body}:firing"] = bool((h or {}).get("active"))
    for key in ("poolDelay", "spaDelay", "cleanerDelay"):
        if key in state:
            flags[key] = state.get(key)
    return flags


def diff_flags(old, new):
    """[(name, old, new)] for every fact that changed. The first reading
    (old is None) is recorded whole, so the log always starts from a known
    state rather than from a change."""
    if old is None:
        return [(k, None, v) for k, v in sorted(new.items())]
    return [(k, old.get(k), v) for k, v in sorted(new.items()) if old.get(k) != v]


# --- Store ------------------------------------------------------------------------

class UsageStore:
    SCHEMA = """
        CREATE TABLE IF NOT EXISTS usage (
            day TEXT NOT NULL, hour INTEGER NOT NULL, key TEXT NOT NULL,
            source TEXT NOT NULL, wh REAL NOT NULL DEFAULT 0,
            minutes REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (day, hour, key, source));
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS events (
            at TEXT NOT NULL, name TEXT NOT NULL, old TEXT, new TEXT);
        CREATE INDEX IF NOT EXISTS events_at ON events (at);
    """
    UPSERT = """
        INSERT INTO usage (day, hour, key, source, wh, minutes) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (day, hour, key, source)
        DO UPDATE SET wh = wh + excluded.wh, minutes = minutes + excluded.minutes
    """

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript(self.SCHEMA)
        self.db.commit()

    def close(self):
        self.db.close()

    def get_meta(self, k):
        row = self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return row[0] if row else None

    def set_meta(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, str(v)))
        self.db.commit()

    def add_sample(self, when, rows):
        """when: naive pool-local datetime the sample ends at."""
        if not rows:
            return
        if self.get_meta("firstMeasured") is None:
            self.set_meta("firstMeasured", when.isoformat(timespec="minutes"))
        day, hour = when.date().isoformat(), when.hour
        self.db.executemany(
            self.UPSERT,
            [(day, hour, key, SOURCE_MEASURED, wh, minutes) for key, wh, minutes in rows],
        )
        self.db.commit()

    def first_measured(self):
        v = self.get_meta("firstMeasured")
        return datetime.fromisoformat(v) if v else None

    def import_history(self, history, cutoff):
        """Controller run spans, clipped to before `cutoff` (when measuring
        began) so the two sources never cover the same minute. Replaces any
        earlier import: the panel's history is re-requested whole, and adding
        it twice would double it."""
        self.db.execute("DELETE FROM usage WHERE source = ?", (SOURCE_CONTROLLER,))
        rows = {}
        for list_name, key in HISTORY_KEYS.items():
            for on, off in history.get(list_name, []):
                off = min(off, cutoff)
                for day, hour, minutes in split_span(on, off):
                    k = (day, hour, key)
                    rows[k] = rows.get(k, 0.0) + minutes
        self.db.executemany(
            self.UPSERT,
            [(d, h, k, SOURCE_CONTROLLER, 0.0, m) for (d, h, k), m in rows.items()],
        )
        self.db.commit()
        self.set_meta("historyImported", cutoff.isoformat(timespec="minutes"))
        return len(rows)

    def summary(self, start_day, end_day, by="month"):
        """Rows grouped by period (YYYY-MM or YYYY-MM-DD), day type and hour —
        everything a time-of-use price needs, and nothing per-minute."""
        cur = self.db.execute(
            "SELECT day, hour, key, source, SUM(wh), SUM(minutes) FROM usage "
            "WHERE day >= ? AND day <= ? GROUP BY day, hour, key, source",
            (start_day, end_day),
        )
        agg = {}
        for day, hour, key, source, wh, minutes in cur:
            period = day[:7] if by == "month" else day
            k = (period, day_type(day), hour, key, source)
            a = agg.setdefault(k, [0.0, 0.0])
            a[0] += wh
            a[1] += minutes
        return [
            [p, t, h, k, s, round(wh, 2), round(m, 2)]
            for (p, t, h, k, s), (wh, m) in sorted(agg.items())
        ]

    def add_events(self, when, changes):
        """when: naive pool-local datetime; changes: diff_flags() output."""
        if not changes:
            return
        at = when.isoformat(timespec="seconds")
        self.db.executemany(
            "INSERT INTO events (at, name, old, new) VALUES (?, ?, ?, ?)",
            [(at, n, None if o is None else str(o), None if v is None else str(v)) for n, o, v in changes],
        )
        self.db.commit()

    def events(self, start, end, limit=5000):
        """Changes with start <= at < end (ISO strings, pool-local)."""
        cur = self.db.execute(
            "SELECT at, name, old, new FROM events WHERE at >= ? AND at < ? ORDER BY at, rowid LIMIT ?",
            (start, end, limit),
        )
        return [list(r) for r in cur]

    def calibration(self):
        """Average measured pump watts per driving circuit — how the client
        prices controller-history run time, which has hours but no watts."""
        cur = self.db.execute(
            "SELECT key, SUM(wh), SUM(minutes) FROM usage WHERE source = ? AND key LIKE 'pump:%' "
            "GROUP BY key", (SOURCE_MEASURED,),
        )
        return {key[5:]: round(wh * 60 / minutes) for key, wh, minutes in cur if minutes}
