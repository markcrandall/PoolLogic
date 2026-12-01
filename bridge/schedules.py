"""Panel schedules: the controller's own timetable, read and written over the
ScreenLogic protocol.

screenlogicpy (0.9.x) has no schedule support, so the four messages are
encoded here and sent through gateway.async_send_message(). The layouts are
the ones node-screenlogic uses against real panels (messages/config/
ScheduleMessage.ts and OutgoingMessages.ts there):

    GET    12542  <II  0, schedType>              -> <I count> + count x <8I>
    ADD    12544  <II  0, schedType>              -> <I newScheduleId>
    DELETE 12546  <II  0, scheduleId>             -> ack
    SET    12548  <9I  0, scheduleId, circuitId, start, stop,
                       dayMask, flags, heatCmd, heatSetPoint> -> ack

IDs are passed RAW on the wire and here. node-screenlogic shifts them to
1-based "friendly" numbers (schedule - 699, circuit - 499); we don't, because
the raw circuit number is exactly the ID screenlogicpy, config.json's
circuitIds and /api/panel already use. One numbering scheme end to end.

Everything in this module is pure — bytes in, dicts out, no I/O — so the wire
format and the request validation are testable without a panel, a socket or
aiohttp. The backends own the I/O.
"""

import struct

CODE_GET = 12542
CODE_ADD = 12544
CODE_DELETE = 12546
CODE_SET = 12548

TYPE_RECURRING = 0
TYPE_RUN_ONCE = 1
TYPES = {"recurring": TYPE_RECURRING, "once": TYPE_RUN_ONCE}
TYPE_NAMES = {v: k for k, v in TYPES.items()}

# Flags: bit 0 is the schedule type (mirrors schedType), bit 1 says "apply
# heatSetPoint". The panel ignores heatSetPoint unless bit 1 is set.
FLAG_RUN_ONCE = 0x01
FLAG_SET_HEAT = 0x02

# Same numbering as screenlogicpy's HEAT_MODE. DONT_CHANGE is what a plain
# "turn this circuit on" event carries.
HEAT_OFF, HEAT_SOLAR, HEAT_SOLAR_PREFERRED, HEAT_HEATER, HEAT_DONT_CHANGE = range(5)
HEAT_CMDS = {
    "off": HEAT_OFF,
    "solar": HEAT_SOLAR,
    "solarPreferred": HEAT_SOLAR_PREFERRED,
    "heater": HEAT_HEATER,
    "dontChange": HEAT_DONT_CHANGE,
}
HEAT_NAMES = {v: k for k, v in HEAT_CMDS.items()}

MINUTES_PER_DAY = 24 * 60
EVENT_FMT = "<8I"
EVENT_SIZE = struct.calcsize(EVENT_FMT)


# --- Days ---------------------------------------------------------------------
# The client speaks JavaScript's Date.getDay() numbering (0 = Sunday), the panel
# a bitmask with Monday in bit 0 and Sunday in bit 6. Converted here and only
# here, so neither side has to know the other's convention.

def days_to_mask(days):
    mask = 0
    for d in days:
        mask |= 1 << ((d + 6) % 7)
    return mask


def mask_to_days(mask):
    return sorted(d for d in range(7) if mask & (1 << ((d + 6) % 7)))


# --- Wire encoding ------------------------------------------------------------

def encode_get(sched_type):
    return struct.pack("<II", 0, sched_type)


def encode_add(sched_type):
    return struct.pack("<II", 0, sched_type)


def encode_delete(schedule_id):
    return struct.pack("<II", 0, schedule_id)


def encode_set(schedule_id, event):
    """event is the validated dict parse_event() returns."""
    flags = FLAG_RUN_ONCE if event["type"] == "once" else 0
    if event["setHeat"]:
        flags |= FLAG_SET_HEAT
    return struct.pack(
        "<9I",
        0,
        schedule_id,
        event["circuitId"],
        event["start"],
        event["stop"],
        days_to_mask(event["days"]),
        flags,
        HEAT_CMDS[event["heatMode"]],
        event["heatSetpoint"] if event["setHeat"] else 0,
    )


def decode_add(data):
    return struct.unpack_from("<I", data, 0)[0]


def decode_list(data):
    """Decode a GET reply. Truncated trailing records are dropped rather than
    raising: a short read would otherwise take the whole schedule page down for
    one bad row, and the count is the panel's claim, not a guarantee."""
    if len(data) < 4:
        return []
    (count,) = struct.unpack_from("<I", data, 0)
    events = []
    offset = 4
    for _ in range(count):
        if offset + EVENT_SIZE > len(data):
            break
        sid, cid, start, stop, mask, flags, heat, setpoint = struct.unpack_from(
            EVENT_FMT, data, offset
        )
        offset += EVENT_SIZE
        set_heat = bool(flags & FLAG_SET_HEAT)
        events.append(
            {
                "id": sid,
                "type": "once" if flags & FLAG_RUN_ONCE else "recurring",
                "circuitId": cid,
                "start": start,
                "stop": stop,
                "days": mask_to_days(mask),
                # An unknown heat code is passed through as its number rather
                # than mapped to a guess; the client shows it raw.
                "heatMode": HEAT_NAMES.get(heat, heat),
                "setHeat": set_heat,
                "heatSetpoint": setpoint if set_heat else None,
            }
        )
    return events


# --- Request validation -------------------------------------------------------

def _is_int(v):
    # bool subclasses int; True must not pass as 1. Same trap bridge.py's
    # _valid_temp documents.
    return isinstance(v, int) and not isinstance(v, bool)


def parse_event(body, circuit_ids, setpoint_min, setpoint_max):
    """Validate a client's schedule event. Returns (event, None) or
    (None, error message). circuit_ids is the set the panel reports — a
    schedule for a circuit the panel doesn't have would be accepted by nothing
    and fail as an unexplained BAD_PARAMETER."""
    if not isinstance(body, dict):
        return None, "expected a JSON object"

    sched_type = body.get("type", "recurring")
    if sched_type not in TYPES:
        return None, f"type must be one of {sorted(TYPES)}"

    cid = body.get("circuitId")
    if not _is_int(cid) or cid not in circuit_ids:
        return None, "circuitId must be one of the panel's circuits"

    times = {}
    for key in ("start", "stop"):
        value = body.get(key)
        if not _is_int(value) or not 0 <= value < MINUTES_PER_DAY:
            return None, f"{key} must be minutes after midnight, 0-1439"
        times[key] = value

    days = body.get("days")
    if (
        not isinstance(days, list)
        or not days
        or not all(_is_int(d) and 0 <= d <= 6 for d in days)
    ):
        return None, "days must be a non-empty list of 0-6 (0 = Sunday)"

    heat_mode = body.get("heatMode", "dontChange")
    if heat_mode not in HEAT_CMDS:
        return None, f"heatMode must be one of {sorted(HEAT_CMDS)}"

    set_heat = body.get("setHeat", False)
    if not isinstance(set_heat, bool):
        return None, "setHeat must be true or false"
    setpoint = body.get("heatSetpoint")
    if set_heat:
        if not _is_int(setpoint) or not setpoint_min <= setpoint <= setpoint_max:
            return None, f"heatSetpoint must be an integer {setpoint_min}-{setpoint_max}"
    else:
        setpoint = None

    return (
        {
            "type": sched_type,
            "circuitId": cid,
            "start": times["start"],
            "stop": times["stop"],
            "days": sorted(set(days)),
            "heatMode": heat_mode,
            "setHeat": set_heat,
            "heatSetpoint": setpoint,
        },
        None,
    )
