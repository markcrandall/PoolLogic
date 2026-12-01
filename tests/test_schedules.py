"""Panel schedule wire format and request validation. schedules.py is pure,
so this needs no panel, no screenlogicpy and no aiohttp:

    python -m unittest discover -s tests
"""

import struct
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bridge"))

import schedules as S  # noqa: E402

CIRCUITS = {500, 501, 505, 507}


def good(**over):
    body = {
        "type": "recurring",
        "circuitId": 505,
        "start": 9 * 60,
        "stop": 17 * 60,
        "days": [1, 2, 3, 4, 5],
        "heatMode": "dontChange",
        "setHeat": False,
    }
    body.update(over)
    return body


class Days(unittest.TestCase):
    def test_monday_is_bit_zero_sunday_bit_six(self):
        self.assertEqual(S.days_to_mask([1]), 0x01)
        self.assertEqual(S.days_to_mask([0]), 0x40)
        self.assertEqual(S.days_to_mask([6]), 0x20)

    def test_every_day_is_127(self):
        self.assertEqual(S.days_to_mask(range(7)), 127)

    def test_round_trip_all_masks(self):
        for mask in range(128):
            self.assertEqual(S.days_to_mask(S.mask_to_days(mask)), mask)


class Wire(unittest.TestCase):
    def test_set_layout(self):
        ev, _ = S.parse_event(good(), CIRCUITS, 40, 104)
        raw = S.encode_set(701, ev)
        self.assertEqual(
            struct.unpack("<9I", raw),
            (0, 701, 505, 540, 1020, 0x1F, 0, S.HEAT_DONT_CHANGE, 0),
        )

    def test_set_heat_raises_flag_and_sends_setpoint(self):
        ev, _ = S.parse_event(
            good(circuitId=500, heatMode="heater", setHeat=True, heatSetpoint=101),
            CIRCUITS, 40, 104,
        )
        fields = struct.unpack("<9I", S.encode_set(702, ev))
        self.assertEqual(fields[6], S.FLAG_SET_HEAT)
        self.assertEqual(fields[7], S.HEAT_HEATER)
        self.assertEqual(fields[8], 101)

    def test_run_once_flag(self):
        ev, _ = S.parse_event(good(type="once"), CIRCUITS, 40, 104)
        self.assertEqual(struct.unpack("<9I", S.encode_set(1, ev))[6], S.FLAG_RUN_ONCE)

    def test_decode_round_trips_encode(self):
        ev, _ = S.parse_event(
            good(heatMode="heater", setHeat=True, heatSetpoint=99), CIRCUITS, 40, 104
        )
        record = S.encode_set(705, ev)[4:]  # drop the leading controller 0
        (out,) = S.decode_list(struct.pack("<I", 1) + record)
        self.assertEqual(out["id"], 705)
        for key in ("type", "circuitId", "start", "stop", "days",
                    "heatMode", "setHeat", "heatSetpoint"):
            self.assertEqual(out[key], ev[key], key)

    def test_decode_drops_truncated_record(self):
        rec = struct.pack("<8I", 700, 505, 0, 60, 127, 0, 4, 0)
        self.assertEqual(len(S.decode_list(struct.pack("<I", 2) + rec + rec[:10])), 1)

    def test_decode_empty(self):
        self.assertEqual(S.decode_list(b""), [])
        self.assertEqual(S.decode_list(struct.pack("<I", 0)), [])

    def test_unknown_heat_code_passes_through_raw(self):
        rec = struct.pack("<8I", 700, 505, 0, 60, 127, 0, 9, 0)
        self.assertEqual(S.decode_list(struct.pack("<I", 1) + rec)[0]["heatMode"], 9)

    def test_setpoint_hidden_without_flag(self):
        rec = struct.pack("<8I", 700, 505, 0, 60, 127, 0, 3, 88)
        self.assertIsNone(S.decode_list(struct.pack("<I", 1) + rec)[0]["heatSetpoint"])

    def test_add_get_delete_payloads(self):
        self.assertEqual(S.encode_get(0), struct.pack("<II", 0, 0))
        self.assertEqual(S.encode_add(1), struct.pack("<II", 0, 1))
        self.assertEqual(S.encode_delete(703), struct.pack("<II", 0, 703))
        self.assertEqual(S.decode_add(struct.pack("<I", 706)), 706)


class Validation(unittest.TestCase):
    def bad(self, body):
        ev, err = S.parse_event(body, CIRCUITS, 40, 104)
        self.assertIsNone(ev)
        self.assertTrue(err)

    def test_accepts_good(self):
        ev, err = S.parse_event(good(days=[5, 1, 1]), CIRCUITS, 40, 104)
        self.assertIsNone(err)
        self.assertEqual(ev["days"], [1, 5])

    def test_rejects_unknown_circuit(self):
        self.bad(good(circuitId=999))

    def test_rejects_bool_as_int(self):
        self.bad(good(start=True))
        self.bad(good(circuitId=True))
        self.bad(good(days=[True]))

    def test_rejects_out_of_range_times(self):
        self.bad(good(start=-1))
        self.bad(good(stop=1440))

    def test_rejects_empty_or_bad_days(self):
        self.bad(good(days=[]))
        self.bad(good(days=[7]))
        self.bad(good(days="mon"))

    def test_setpoint_checked_only_when_set(self):
        self.bad(good(setHeat=True, heatSetpoint=200))
        self.bad(good(setHeat=True))
        ev, _ = S.parse_event(good(heatSetpoint=200), CIRCUITS, 40, 104)
        self.assertIsNone(ev["heatSetpoint"])

    def test_rejects_unknown_type_and_mode(self):
        self.bad(good(type="weekly"))
        self.bad(good(heatMode="boil"))

    def test_rejects_non_object(self):
        self.bad([1, 2])


if __name__ == "__main__":
    unittest.main()
