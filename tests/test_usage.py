"""Usage log: sampling attribution, hour splitting, day types, controller
history wire format and the store. Pure or in-memory SQLite; no panel.

    python -m unittest discover -s tests
"""

import struct
import sys
import unittest
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bridge"))

import usage as U  # noqa: E402

IDS = {"pool": 505, "spa": 500, "cleaner": 507, "spillway": 506, "jets": 501}
SPEEDS = [
    {"circuitId": 505, "speed": 2600, "unit": "rpm"},
    {"circuitId": 500, "speed": 1500, "unit": "rpm"},
    {"circuitId": 507, "speed": 2800, "unit": "rpm"},
    {"circuitId": 506, "speed": 2000, "unit": "rpm"},
]


def state(**circuits):
    base = {k: False for k in IDS}
    base.update(circuits)
    return {"circuits": base, "heat": {"pool": {"active": False}, "spa": {"active": False}}}


def panel(watts, running=True):
    return {"pumps": [{"running": running, "watts": watts, "speeds": SPEEDS}]}


class Sampling(unittest.TestCase):
    def rows(self, st, pn, minutes=1.0):
        return {k: (wh, m) for k, wh, m in U.sample_rows(st, pn, IDS, minutes)}

    def test_pool_alone(self):
        r = self.rows(state(pool=True), panel(960), minutes=60)
        self.assertEqual(r["pump:pool"], (960.0, 60))
        self.assertEqual(r["run:pool"], (0.0, 60))

    def test_cleaner_drives_the_pump_when_faster(self):
        r = self.rows(state(pool=True, cleaner=True), panel(1200))
        self.assertIn("pump:cleaner", r)
        self.assertNotIn("pump:pool", r)
        self.assertIn("run:pool", r)
        self.assertIn("run:cleaner", r)

    def test_spa_with_spillway_is_spillway(self):
        self.assertIn("pump:spillway", self.rows(state(spa=True, spillway=True), panel(430)))

    def test_unexplained_pump_is_other(self):
        self.assertIn("pump:other", self.rows(state(), panel(500)))

    def test_stopped_pump_draws_nothing(self):
        self.assertFalse(any(k.startswith("pump:") for k in self.rows(state(pool=True), panel(0, False))))

    def test_heater_counts_only_firing_with_its_body_on(self):
        st = state(spa=True)
        st["heat"]["spa"]["active"] = True
        st["heat"]["pool"]["active"] = True  # pool circuit off: can't be firing for it
        r = self.rows(st, panel(180))
        self.assertIn("heat:spa", r)
        self.assertNotIn("heat:pool", r)


class Spans(unittest.TestCase):
    def test_split_across_hours(self):
        pieces = U.split_span(datetime(2026, 11, 3, 9, 40), datetime(2026, 11, 3, 11, 15))
        self.assertEqual(pieces, [("2026-11-03", 9, 20.0), ("2026-11-03", 10, 60.0), ("2026-11-03", 11, 15.0)])

    def test_split_across_midnight(self):
        pieces = U.split_span(datetime(2026, 11, 3, 23, 30), datetime(2026, 11, 4, 0, 30))
        self.assertEqual(pieces, [("2026-11-03", 23, 30.0), ("2026-11-04", 0, 30.0)])


class DayTypes(unittest.TestCase):
    def test_weekend_and_weekday(self):
        self.assertEqual(U.day_type("2026-12-05"), "weekend")  # Saturday
        self.assertEqual(U.day_type("2026-12-01"), "weekday")  # Tuesday

    def test_holidays_price_as_weekends(self):
        for d in ("2026-11-26", "2026-09-07", "2026-05-25", "2026-02-16", "2026-12-25", "2026-07-04"):
            self.assertEqual(U.day_type(d), "weekend", d)


class HistoryWire(unittest.TestCase):
    def test_datetime_round_trip(self):
        dt = datetime(2026, 11, 29, 14, 5, 9)  # a Sunday
        raw = U.encode_sl_datetime(dt)
        self.assertEqual(struct.unpack("<8h", raw)[2], 1)  # Sunday = 1, as JS getDay()+1
        self.assertEqual(U.decode_sl_datetime(raw, 0), dt)

    def test_request_layout(self):
        raw = U.encode_history_request(datetime(2026, 11, 1), datetime(2026, 12, 1))
        self.assertEqual(len(raw), 4 + 16 + 16 + 4)

    def build(self, runs):
        buf = b"".join(struct.pack("<i", 0) for _ in U.HISTORY_TEMP_LISTS)
        for name in U.HISTORY_RUN_LISTS:
            items = runs.get(name, [])
            buf += struct.pack("<i", len(items))
            for on, off in items:
                buf += U.encode_sl_datetime(on) + U.encode_sl_datetime(off)
        return buf

    def test_decode_runs(self):
        span = (datetime(2026, 11, 2, 8), datetime(2026, 11, 2, 16))
        out = U.decode_history(self.build({"poolRuns": [span], "heaterRuns": [span]}))
        self.assertEqual(out["poolRuns"], [span])
        self.assertEqual(out["heaterRuns"], [span])
        self.assertEqual(out["spaRuns"], [])

    def test_overrunning_list_is_empty_not_fatal(self):
        buf = struct.pack("<i", 0) * 5 + struct.pack("<i", 99)
        self.assertEqual(U.decode_history(buf)["poolRuns"], [])


class Store(unittest.TestCase):
    def setUp(self):
        self.s = U.UsageStore(":memory:")

    def test_samples_accumulate_and_calibrate(self):
        for minute in range(60):
            self.s.add_sample(datetime(2026, 11, 3, 9, minute), [("pump:pool", 1000 / 60, 1.0), ("run:pool", 0.0, 1.0)])
        rows = self.s.summary("2026-11-01", "2026-11-30")
        pump = [r for r in rows if r[3] == "pump:pool"][0]
        self.assertEqual(pump[:5], ["2026-11", "weekday", 9, "pump:pool", "measured"])
        self.assertAlmostEqual(pump[5], 1000, places=1)
        self.assertEqual(self.s.calibration(), {"pool": 1000})
        self.assertEqual(self.s.first_measured(), datetime(2026, 11, 3, 9, 0))

    def test_history_import_clips_to_cutoff_and_replaces(self):
        hist = {"poolRuns": [(datetime(2026, 11, 2, 8), datetime(2026, 11, 2, 12))]}
        cutoff = datetime(2026, 11, 2, 10, 30)
        for _ in range(2):  # importing twice must not double it
            self.s.import_history(hist, cutoff)
        rows = self.s.summary("2026-11-02", "2026-11-02", by="day")
        self.assertEqual(sum(r[6] for r in rows), 150.0)
        self.assertTrue(all(r[4] == "controller" for r in rows))


class ChangeLog(unittest.TestCase):
    def st(self, **kw):
        base = state(**kw.pop("circuits", {}))
        base["comStatus"] = "ok"
        base["freezeMode"] = kw.get("freeze", False)
        return base

    def test_first_reading_is_recorded_whole(self):
        changes = U.diff_flags(None, U.state_flags(self.st()))
        self.assertIn(("circuit:spa", None, False), changes)
        self.assertIn(("freezeMode", None, False), changes)

    def test_only_changes_after_that(self):
        a = U.state_flags(self.st())
        b = U.state_flags(self.st(circuits={"spa": True}))
        self.assertEqual(U.diff_flags(a, b), [("circuit:spa", False, True)])

    def test_heater_on_and_firing_are_separate(self):
        a = U.state_flags(self.st(circuits={"spa": True}))
        s = self.st(circuits={"spa": True})
        s["heat"]["spa"]["on"] = True
        s["heat"]["spa"]["active"] = True
        self.assertEqual(
            U.diff_flags(a, U.state_flags(s)),
            [("heat:spa:firing", False, True), ("heat:spa:on", False, True)],
        )

    def test_store_round_trip_and_window(self):
        s = U.UsageStore(":memory:")
        s.add_events(datetime(2026, 12, 3, 2, 51, 10), [("circuit:spa", False, True)])
        s.add_events(datetime(2026, 12, 3, 7, 4, 0), [("circuit:spa", True, False)])
        self.assertEqual(
            s.events("2026-12-03T02:00:00", "2026-12-03T03:00:00"),
            [["2026-12-03T02:51:10", "circuit:spa", "False", "True"]],
        )
        self.assertEqual(len(s.events("2026-12-03", "2026-12-04")), 2)
