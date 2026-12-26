"""Pure decision logic: no I/O, no Workers runtime imports, so it is unit-testable."""

import math
import re
from typing import NamedTuple
from urllib.parse import urlencode, urlparse

ON = "on"
OFF = "off"

# The only Deye endpoints this Worker may ever call. Everything that changes
# inverter settings lives under /order/* and /strategy/*, and is refused here.
DEYE_READ_ONLY_PATHS = frozenset({"/v1.0/account/token", "/v1.0/device/latest"})

_SHELLY_HOST_RE = re.compile(r"^[a-z0-9-]+\.shelly\.cloud$")
_DEYE_HOST_RE = re.compile(r"^[a-z0-9-]+\.deyecloud\.com$")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})  # scripts/mock_deye.py


class ApiError(Exception):
    """An upstream API returned something we can't use. Never carries secrets."""


class DeyeLimitError(ApiError):
    """Deye refused for a rate or quota limit (HTTP 429 or a DEYE_LIMIT_CODES code)."""


class DeyeLimitPause(DeyeLimitError):
    """No Deye call was made: logins are paused after Deye refused one for a limit."""


def deye_url(base, path, query=None):
    """Build a Deye URL, refusing any endpoint outside DEYE_READ_ONLY_PATHS
    and any host other than *.deyecloud.com (or a local mock over http)."""
    if path not in DEYE_READ_ONLY_PATHS:
        raise ApiError(f"refusing Deye endpoint {path!r}: not in the read-only allowlist")
    parsed = urlparse(base or "")
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ApiError("DEYE_BASE_URL must be a bare origin like 'https://eu1-developer.deyecloud.com'")
    https_deye = parsed.scheme == "https" and _DEYE_HOST_RE.match(host)
    local_mock = parsed.scheme == "http" and host in _LOCAL_HOSTS
    if not (https_deye or local_mock):
        raise ApiError("DEYE_BASE_URL must be https://*.deyecloud.com")
    url = f"{parsed.scheme}://{parsed.netloc}{path}"
    return f"{url}?{urlencode(query)}" if query else url


def validate_shelly_host(host):
    """Only ever send the Shelly auth key to a *.shelly.cloud host."""
    host = (host or "").strip().lower()
    host = host.removeprefix("https://").rstrip("/")
    if not _SHELLY_HOST_RE.match(host):
        raise ApiError("SHELLY_HOST must look like 'shelly-<n>-<region>.shelly.cloud'")
    return host


def parse_deye_token(status, data):
    """Return (access_token, ttl_seconds) from a Deye /account/token response."""
    if status != 200 or not isinstance(data, dict) or not data.get("success"):
        msg = data.get("msg") if isinstance(data, dict) else None
        error = DeyeLimitError if deye_limited(status, data) else ApiError
        # msg is Deye's text and ends up in the logs: cut like the data path's.
        raise error(
            f"Deye token request failed (HTTP {status}, code={deye_code(data)}, msg={str(msg)[:80]!r})"
        )
    token = data.get("accessToken")
    if not isinstance(token, str) or not token:
        raise ApiError("Deye token response has no accessToken")
    try:
        expires_in = int(data.get("expiresIn") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    # Refresh a day early; fall back to 1 day if Deye doesn't say.
    ttl = max(expires_in - 86400, 3600) if expires_in else 86400
    return token, ttl


# Deye's own server faults, which it reports as HTTP 200 with success: false
# (3201001 "Service Currently Unavailable", 3501004 "remote rpc exception").
DEYE_SERVER_ERROR_CODES = frozenset({"3201001", "3501004"})
# Deye refusing for rate or quota limits (too many requests, client too frequent,
# quota exceeded, the appId's daily limit).
DEYE_LIMIT_CODES = frozenset({"1001001", "2101002", "2101045", "2101010"})


def deye_code(data):
    """Deye's response code as text ("1000000" is success), or None."""
    code = data.get("code") if isinstance(data, dict) else None
    return None if code is None else str(code)


def deye_limited(status, data):
    """True when Deye refused for a rate or quota limit."""
    return status == 429 or deye_code(data) in DEYE_LIMIT_CODES


def deye_login_backoff(status, data=None):
    """True when a failed Deye login should pause further logins. Deye answering and
    refusing (bad credentials, rate limit, odd response) risks an account lockout if
    retried every minute; a 5xx, or a server-fault code, is Deye's own outage and must
    not blind the guard for the whole backoff once Deye is back."""
    if isinstance(status, int) and 500 <= status <= 599:
        return False
    return deye_code(data) not in DEYE_SERVER_ERROR_CODES


DEYE_NO_PERMISSION_CODE = "2101042"  # "auth no operation permission"


def is_deye_auth_error(status, data):
    """True when a fresh token might help. A permission denial is not one of those:
    re-logging in every minute would never fix it and just hammers Deye's login."""
    if status in (401, 403):
        return True
    if isinstance(data, dict) and data.get("success") is False:
        msg = str(data.get("msg") or "").lower()
        if str(data.get("code")) == DEYE_NO_PERMISSION_CODE or "permission" in msg:
            return False
        return "token" in msg or "auth" in msg
    return False


def grid_voltage(data, sn, now, key="GridVoltageL1L2", max_age_seconds=180):
    """Grid voltage from a Deye /device/latest response, or None if Deye can't be trusted.

    Matches `key` exactly: LoadVoltage*/ACVoltage* are the inverter's own output
    and stay ~230V on battery, so they must never be mistaken for grid.
    None covers: failed response, SN missing, inverter offline, stale or missing reading.
    """
    return device_readings(data, sn, now, key=key, max_age_seconds=max_age_seconds).voltage


def battery_soc(data, sn, now, key="SOC", max_age_seconds=180):
    """Battery state of charge (%) from the same response, or None."""
    return device_readings(data, sn, now, soc_key=key, max_age_seconds=max_age_seconds).soc


def backup_load(data, sn, now, key="UPSLoadPower", max_age_seconds=180):
    """Power (W) the inverter is feeding to its backup (UPS) output, or None."""
    return device_readings(data, sn, now, load_key=key, max_age_seconds=max_age_seconds).load


def grid_power(data, sn, now, key="TotalGridPower", max_age_seconds=180):
    """Power (W) the inverter draws from the grid, its own battery charging included,
    or None. Deye's sign; with no solar panels it never feeds the grid."""
    return device_readings(data, sn, now, grid_power_key=key, max_age_seconds=max_age_seconds).grid_power


def battery_power(data, sn, now, key="BatteryPower", max_age_seconds=180):
    """Battery power (W) from the same response, or None. Deye's sign: negative while
    charging, positive while discharging."""
    return device_readings(data, sn, now, battery_key=key, max_age_seconds=max_age_seconds).battery


def reading_problem(data, sn, now, key="GridVoltageL1L2", max_age_seconds=180):
    """Why grid_voltage() gives None, as (code, log detail); None when it doesn't.

    Codes: "api" (Deye said no), "limit" (Deye refused for a rate or quota limit;
    entry.py adds "limit_pause" for logins paused after one),
    "missing" (inverter not in the response), "offline" (Deye marks the inverter
    offline), "stale" (no fresh upload), "no_time" (no upload time), "clock" (upload
    time in the future), "no_value" (the voltage key is missing or not a number).
    """
    return device_readings(data, sn, now, key=key, max_age_seconds=max_age_seconds).problem


def grid_relay(data, sn, now, key="GridRelayStatus", max_age_seconds=180):
    """The inverter's grid relay status text (e.g. "Pull-in"), or None."""
    return device_readings(data, sn, now, relay_key=key, max_age_seconds=max_age_seconds).relay


# What Deye reports for the inverter's grid relay: "Pull-in" while connected to the
# grid, "Break" once it has disconnected itself.
RELAY_STATES = {"pull-in": False, "break": True}


def relay_open(status):
    """True when the inverter has disconnected itself from the grid ("Break"), False
    while connected ("Pull-in"), None when not reported or an unknown value (then the
    voltage limits decide, so an odd value can't keep the boiler off)."""
    if not isinstance(status, str):
        return None
    return RELAY_STATES.get(status.strip().lower())


class Reading(NamedTuple):
    """What one Deye /device/latest lookup gives. Only voltage drives the plug; the
    rest is shown in /status. problem: (code, log detail) when voltage is None."""

    voltage: float | None = None
    soc: float | None = None  # battery %
    load: float | None = None  # backup output W
    battery: float | None = None  # battery W, negative while charging
    relay: str | None = None  # grid relay text: "Pull-in" or "Break"
    problem: tuple | None = None
    data_age: float | None = None  # seconds since the inverter's last upload, when Deye says
    battery_voltage: float | None = None  # V
    grid_power: float | None = None  # W drawn from the grid
    grid_current: float | None = None  # A on the grid input, as Deye measures it
    battery_capacity_ah: float | None = None  # the battery's rated capacity
    battery_current: float | None = None  # A, negative while charging
    uploaded: float | None = None  # the inverter's upload time (epoch s, its clock), when trusted


def device_readings(
    data,
    sn,
    now,
    key="GridVoltageL1L2",
    soc_key="SOC",
    load_key="UPSLoadPower",
    battery_key="BatteryPower",
    relay_key="GridRelayStatus",
    battery_voltage_key="BatteryVoltage",
    grid_power_key="TotalGridPower",
    grid_current_key="GridCurrentL1L2",
    battery_capacity_key="BatteryRatedCapacity",
    battery_current_key="BatteryCurrent",
    max_age_seconds=180,
):
    """A Reading from one device lookup; the functions above each return one field."""
    device, uploaded, problem = _fresh_device(data, sn, now, max_age_seconds)
    data_age = now - uploaded if uploaded is not None else None
    voltage = _reading(device, key)
    if problem is None and voltage is None:
        problem = ("no_value", f"no {key} value")
    return Reading(
        voltage=voltage,
        soc=_reading(device, soc_key),
        load=_reading(device, load_key),
        battery=_reading(device, battery_key),
        relay=_text(device, relay_key),
        problem=problem,
        data_age=data_age,
        battery_voltage=_reading(device, battery_voltage_key),
        grid_power=_reading(device, grid_power_key),
        grid_current=_reading(device, grid_current_key),
        battery_capacity_ah=_reading(device, battery_capacity_key),
        battery_current=_reading(device, battery_current_key),
        uploaded=uploaded if device is not None else None,
    )


NOMINAL_BATTERY_VOLTS = 51.2  # a 16-cell LiFePO4 pack, when Deye doesn't report the voltage
INVERTER_EFFICIENCY = 0.95  # battery W per backup-output W, roughly, at these loads


def battery_amps(load_watts, battery_volts=None):
    """Current the battery would supply for this backup load if the inverter ran on
    battery alone (relay "Break"), or None when the load is unknown. Rounded up a
    little by the inverter's losses, so it errs on the safe side."""
    if load_watts is None:
        return None
    volts = battery_volts if battery_volts and battery_volts > 0 else NOMINAL_BATTERY_VOLTS
    return max(load_watts, 0.0) / volts / INVERTER_EFFICIENCY


def _fresh_device(data, sn, now, max_age_seconds):
    """(the inverter's entry, its upload time in epoch seconds, None) if the response is
    successful, online and fresh, else (None, upload time or None, (code, detail)) saying
    why not. The upload time is on the inverter's clock, as Deye reports it."""
    if not isinstance(data, dict) or not data.get("success"):
        msg = data.get("msg") if isinstance(data, dict) else None
        code = deye_code(data)
        kind = "limit" if code in DEYE_LIMIT_CODES else "api"
        return None, None, (kind, f"Deye returned no data (code={code}, msg={str(msg)[:80]!r})")
    device = next(
        (d for d in _dicts(data.get("deviceDataList")) if str(d.get("deviceSn")) == str(sn)),
        None,
    )
    if device is None:
        return None, None, ("missing", "inverter not in Deye response")
    if device.get("deviceState") != 1:
        return None, None, ("offline", f"inverter offline (deviceState={device.get('deviceState')!r})")

    collected = device.get("collectionTime")
    # Not finite (json.loads accepts NaN and Infinity): every comparison below would pass
    # NaN as fresh, and the cooldown would count NaN seconds.
    if not isinstance(collected, (int, float)) or isinstance(collected, bool) or not math.isfinite(collected):
        return None, None, ("no_time", "no collectionTime")
    if collected > 1e12:  # milliseconds
        collected /= 1000
    age = now - collected
    if age > max_age_seconds:
        return None, collected, ("stale", f"last upload {age / 60:.0f} min ago")
    if -age > max_age_seconds:  # beyond clock skew: it would count as fresh for good
        return None, None, ("clock", f"upload time {-age / 60:.0f} min in the future")
    return device, collected, None


def _reading(device, key):
    """The key's value as a finite float, else None ("NaN" would slip past every threshold)."""
    if device is None:
        return None
    for item in _dicts(device.get("dataList")):
        if item.get("key") == key:
            try:
                value = float(item.get("value"))
            except (TypeError, ValueError):
                return None
            return value if math.isfinite(value) else None
    return None


def _text(device, key):
    """The key's value as a short string, else None."""
    if device is None:
        return None
    for item in _dicts(device.get("dataList")):
        if item.get("key") == key:
            value = item.get("value")
            if not isinstance(value, str):
                return None
            return value.strip()[:40] or None
    return None


def _dicts(value):
    """The dict items of a list from an upstream response; anything else is skipped,
    so an odd response reads as "no data" instead of crashing the run."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _dict(value):
    return value if isinstance(value, dict) else {}


PLUG_RELAY = 0  # the plug's only relay, not the inverter's grid relay (RELAY_STATES)


def _relay_status(device):
    """(Gen2/3 switch:0 dict, Gen1 entries) from a Shelly cloud v2
    /v2/devices/api/get device entry, or None when the plug is offline or the entry is
    missing. v2 documents online as 0/1; true is accepted too, so a switch to a
    boolean can't make the plug look offline."""
    if not isinstance(device, dict) or device.get("online") not in (1, True):
        return None
    status = _dict(device.get("status"))

    def gen1(name):
        items = status.get(name)
        return _dict(items[PLUG_RELAY]) if isinstance(items, list) and len(items) > PLUG_RELAY else {}

    return _dict(status.get(f"switch:{PLUG_RELAY}")), gen1("relays"), gen1("meters")


# Below this the grid is gone; at or above it the grid is present (maybe out of range).
GRID_LOST_BELOW = 100.0


def grid_condition(voltage, off_below=205.0, high_off=265.0):
    """None (no reading), "lost", "low" (present, below OFF_VOLTAGE), "high" (present,
    above HIGH_OFF_VOLTAGE, the inverter's own limit) or "ok"."""
    if voltage is None:
        return None
    if voltage < GRID_LOST_BELOW:
        return "lost"
    if voltage < off_below:
        return "low"
    if voltage > high_off:
        return "high"
    return "ok"


def desired_state(
    voltage, previous, on_at=210.0, off_below=205.0, high_on=255.0, high_off=265.0, disconnected=False
):
    """Hysteresis on both sides: OFF below off_below or above high_off, ON within
    [on_at, high_on], otherwise keep previous (may be None). disconnected: the
    inverter's grid relay is open, so the house runs on battery whatever the voltage."""
    if voltage is None:
        return None
    if disconnected or voltage < off_below or voltage > high_off:
        return OFF
    if on_at <= voltage <= high_on:
        return ON
    return previous


# What is saved as the desired state besides ON and OFF.
# HELD_ON: saved instead of ON when grid is back but the admin holds the plug off, so
# once the hold ends (by any path) the next run with grid sees work to do and switches on.
HELD_ON = "on:held"
# COOLDOWN_OFF: saved instead of OFF by every switch-off. Switching back on then waits
# until the voltage has stayed in range for VOLTAGE_COOLDOWN_SECONDS, so a voltage
# hovering around a threshold can't flip the boiler on and off every minute. This
# covers outages too: a short outage and reconnect flaps the same way. (A plain OFF is
# from before this existed.)
COOLDOWN_OFF = "off:cooldown"


def saved_meaning(saved):
    """The desired state a saved value stands for: HELD_ON counts as ON, COOLDOWN_OFF as OFF."""
    return {HELD_ON: ON, COOLDOWN_OFF: OFF}.get(saved, saved)


WAIT = "wait"  # in range again after a switch-off, but not for long enough yet
KEEP = "keep"  # nothing to do
APPLY = "apply"  # bring the plug to Step.target and save the new desired state


class Step(NamedTuple):
    """What one run should do about the plug (see plan)."""

    action: str
    target: str | None = None  # APPLY: the plug state to produce
    held: bool = False  # APPLY: the grid says on, but the admin's hold keeps it off
    resume: bool = False  # APPLY: the grid didn't change; the hold that kept it off ended


def plan(saved, desired, held, wait_left=0.0):
    """The run's decision, from what was saved and what this reading asks for.

    saved: the saved desired state (ON, HELD_ON, COOLDOWN_OFF, a legacy OFF, or None
    on the very first run). desired: desired_state() for this reading (None: no
    opinion). held: the admin holds the boiler off (only looked at when desired is
    ON). wait_left: cooldown_left() when desired is ON after a switch-off.
    """
    if desired == ON and saved == COOLDOWN_OFF and wait_left > 0:
        return Step(WAIT)
    resume = saved == HELD_ON and desired == ON and not held
    if desired is None or (desired == saved_meaning(saved) and not resume):
        return Step(KEEP)
    held = desired == ON and held and not resume  # the admin's manual off wins over grid returning
    return Step(APPLY, OFF if held else desired, held, resume)


def parse_time(text):
    """Epoch seconds saved in KV as text, or None when missing or garbage."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def cooldown_left(since, now, cooldown_seconds):
    """Seconds the voltage must still stay in range before the boiler may switch back
    on after a voltage switch-off (0: it may now). since: when the voltage came back
    in range, or None when that wasn't recorded yet (the wait starts now)."""
    if since is None:
        return float(cooldown_seconds)
    return min(max(cooldown_seconds - (now - since), 0.0), float(cooldown_seconds))


# How much of the time between two in-range uploads the cooldown counts: about one upload
# interval (~70 s, measured 2026-12-05) with some slack. A longer gap went partly unseen
# (on 2026-12-05 Deye once skipped ~4 minutes of uploads while running late), so only
# this much of it counts and the wait gets longer instead of trusting minutes nobody saw.
COOLDOWN_COUNTED_STEP_SECONDS = 90

# An upload that jumps further than this past the latest one is not trusted straight
# away: Deye has returned stamped-ahead records, and counting one would move the wait
# ahead of the uploads the inverter really made. The next upload decides: if the stream
# kept moving past it, the jump was real (a gap); if it fell back, it was a glitch and is
# dropped. Two upload intervals, so ordinary spacing (one may be missed) isn't held up.
COOLDOWN_TRUSTED_GAP_SECONDS = 2 * COOLDOWN_COUNTED_STEP_SECONDS

# The upload that confirms a held jump must not itself be stamped more than this ahead of
# the Worker clock: two glitched stamps in a row, each later than the one before, look
# just like a real stream by upload times alone, but a real upload is never from the
# future. "Time Sync" keeps the inverter's clock on time; this is slack for a little skew.
COOLDOWN_CLOCK_SKEW_SECONDS = COOLDOWN_COUNTED_STEP_SECONDS


class Pending(NamedTuple):
    """The cooldown's saved wait (see parse_pending and track_cooldown)."""

    first: float  # upload time of the first trusted in-range reading of this count
    last: float  # upload time of the latest trusted one (-inf: none yet)
    counted: float  # seconds of the uploads the wait has counted
    arrived: float  # Worker clock: when the first in-range reading arrived (outage length)
    counting: float  # Worker clock: when this count began ("stable for")
    suspect: float = 0.0  # a jump too big to trust yet, until the next upload says (0: none)
    suspect_at: float = 0.0  # Worker clock: when that jump was first seen (0: unknown)


def parse_pending(text):
    """(first, last, counted, arrived, counting, suspect, suspect_at) for the cooldown.
    Entry saves "first|last|counted|arrived|counting", so a version that only reads five
    fields (main) can still take over: the first and latest trusted in-range upload times,
    the seconds of them the wait has counted, and on the Worker's clock when the first
    in-range reading arrived (for the outage's length) and when this count began (for how
    long the voltage was seen stable). A sixth field, saved by an earlier version of this
    branch, is read as `suspect`; `suspect_at` then stays 0. None when missing or garbage.
    A plain time, as main saves the wait, is only an arrival: the count starts at the
    next upload."""
    parts = str(text).split("|") if text else []
    if not 1 <= len(parts) <= 6:
        return None
    values = [parse_time(part) for part in parts]
    if any(value is None for value in values):
        return None
    if len(values) == 1:
        return Pending(values[0], -math.inf, 0.0, values[0], values[0])  # -inf: any upload restarts
    first, last = values[0], values[1]
    counted = values[2] if len(values) >= 3 else last - first
    arrived = values[3] if len(values) >= 4 else first
    counting = values[4] if len(values) >= 5 else arrived
    suspect = values[5] if len(values) == 6 else 0.0
    return Pending(first, last, counted, arrived, counting, suspect)


def parse_suspect(text):
    """(upload time, Worker time) of a jump held for confirmation, saved as
    "suspect|arrived": the upload that jumped and when it was first seen. (0, 0) when
    missing or garbage. Entry keeps this in its own key, apart from the wait's five
    fields, so a rollback to a version that only reads those five still works."""
    parts = str(text).split("|") if text else []
    if len(parts) != 2:
        return 0.0, 0.0
    values = [parse_time(part) for part in parts]
    if any(value is None for value in values):
        return 0.0, 0.0
    return values[0], values[1]


def track_cooldown(
    pending, seen, cooldown_seconds, max_gap, arrived=None, step=COOLDOWN_COUNTED_STEP_SECONDS
):
    """The cooldown after a switch-off, run on the inverter's upload times: the boiler
    may switch back on once in-range uploads add up to cooldown_seconds, each gap
    between two of them counting at most `step` seconds. pending: parse_pending()'s value
    or None; seen: this in-range reading's upload time; arrived: now on the Worker's
    clock. The first arrival is kept (a long gap doesn't change when the grid came
    back); a restart records its own. Returns (pending to save, seconds left).

    A gap over max_gap (data that old isn't trusted at all) starts the count again, and
    any jump over COOLDOWN_TRUSTED_GAP_SECONDS (max_gap included) is only acted on once
    the next upload shows the stream kept moving, with that upload not stamped ahead of
    the Worker clock (see COOLDOWN_CLOCK_SKEW_SECONDS and Pending.suspect). Deye has served
    uploads stamped ahead of the Worker clock and re-served old records, so a jump is not
    trusted on its own: a repeated stamp or one behind `last` adds nothing, and a glitch
    is dropped when the uploads fall back behind it. The first upload of a count is the
    only one trusted unchecked; one stamped so far ahead that it can't be a clock skew is
    replaced by the real upload behind it while nothing has been counted, so it doesn't
    stall the wait (a record from before the dip, or a clock a little ahead, never
    qualifies). A
    confirmed jump past max_gap restarts at the upload that jumped, not at the later one
    that confirmed it, so that real upload is not thrown away."""
    now = seen if arrived is None else arrived
    if pending is None:
        tracked = Pending(seen, seen, 0.0, now, now)
    else:
        tracked = pending
        if pending.suspect != 0.0:
            if pending.suspect < seen <= now + COOLDOWN_CLOCK_SKEW_SECONDS:
                # the uploads kept moving, and not into the future: the jump was real
                gap = pending.suspect - pending.last
                if gap > max_gap:
                    # Too old to count from: start again at the upload that jumped (it is
                    # real) rather than at this next one, which would throw it away.
                    began = pending.suspect_at or now
                    tracked = Pending(pending.suspect, pending.suspect, 0.0, pending.arrived, began)
                else:
                    tracked = pending._replace(
                        last=pending.suspect,
                        counted=pending.counted + min(gap, step),
                        suspect=0.0,
                        suspect_at=0.0,
                    )
            elif seen < pending.suspect:  # the stream fell back behind it: a glitch, drop it
                tracked = pending._replace(suspect=0.0, suspect_at=0.0)
            # seen == suspect: the same record again; keep waiting for a newer one. Past
            # it but ahead of the clock: another glitch, held below in its place, so the
            # uploads falling back behind it drop both.
        if tracked.last == -math.inf:  # main saved only an arrival: any upload starts
            tracked = Pending(seen, seen, 0.0, tracked.arrived, now)
        elif seen > tracked.last:
            gap = seen - tracked.last
            if gap > max_gap or gap > COOLDOWN_TRUSTED_GAP_SECONDS:
                if tracked.suspect != seen or not tracked.suspect_at:
                    tracked = tracked._replace(suspect=seen, suspect_at=now)  # hold it
            else:
                tracked = tracked._replace(last=seen, counted=tracked.counted + min(gap, step))
        elif (
            tracked.counted == 0.0
            and tracked.first == tracked.last
            and tracked.first - tracked.counting > COOLDOWN_TRUSTED_GAP_SECONDS
            and seen >= tracked.counting - max_gap
        ):
            # The first upload of this count was stamped further ahead of the clock when
            # this count began than a real gap can be (a logger's clock may run a little
            # ahead, not this far): count from the real upload behind it instead of
            # stalling until the clock catches up. A record from before the dip is no
            # such stamp, so it can't pull the count back, and the upload behind is bounded
            # by the clock when the count began, not by how far ahead the glitch was (that
            # can pass max_gap and stall the wait); comparing with `counting` (not
            # `arrived`) keeps a restarted count's own start out of it. `arrived`/
            # `counting` stay: the grid came back when it did.
            tracked = tracked._replace(first=seen, last=seen, suspect=0.0, suspect_at=0.0)
        # else: the same upload again, or an older one: nothing new seen
    left = min(max(cooldown_seconds - tracked.counted, 0.0), float(cooldown_seconds))
    return tracked, left


def blind_threshold_due(blind_for, thresholds, forced=0, slack=5):
    """True when a run without data could cross one of `thresholds` (seconds without a
    trustworthy reading; 0 or None: unused) not yet passed (`forced`, from
    blind_threshold_passed): that run asks Deye even during a limit pause, so the alert or
    fail-safe fires only when Deye really is still silent. Unlike a fixed window this
    still holds when the cron skips or delays the run at the threshold. `slack` allows
    for a run that starts a little early. blind_for: None when not blind."""
    if blind_for is None:
        return False
    return any(t and forced < t <= blind_for + slack for t in thresholds)


def blind_threshold_passed(blind_for, thresholds, forced=0):
    """The highest of `thresholds` that blind_for has reached (at least `forced`): those
    have fired (or found Deye back), so later runs need not ask Deye during a pause."""
    return max([forced] + [t for t in thresholds if t and blind_for >= t])


def plug_state(data):
    """ON/OFF from a Shelly cloud v2 device entry; None if offline/unknown."""
    found = _relay_status(data)
    if found is None:
        return None
    switch, relay, _ = found
    output = switch.get("output")  # Gen2/Gen3
    if output is None:
        output = relay.get("ison")  # Gen1
    if not isinstance(output, bool):
        return None
    return ON if output else OFF


def plug_power(data):
    """Live power draw in watts from a Shelly cloud v2 device entry, or None."""
    found = _relay_status(data)
    if found is None:
        return None
    switch, _, meter = found
    power = switch.get("apower")  # Gen2/Gen3
    if power is None:
        power = meter.get("power")  # Gen1
    if not isinstance(power, (int, float)) or isinstance(power, bool) or not math.isfinite(power):
        return None
    return float(power)


def plug_energy(data):
    """The plug's energy counter in Wh from a Shelly cloud v2 device entry, or
    None. Only differences matter (the heating time since a switch-on)."""
    found = _relay_status(data)
    if found is None:
        return None
    switch, _, meter = found
    total = _dict(switch.get("aenergy")).get("total")  # Gen2/Gen3: Wh
    if total is None:
        total = meter.get("total")  # Gen1: watt-minutes
        if isinstance(total, (int, float)) and not isinstance(total, bool):
            total = total / 60
    if not isinstance(total, (int, float)) or isinstance(total, bool) or not math.isfinite(total):
        return None
    return float(total)


def days_text(days):
    """ "1 день", "3 дні", "5 днів", "21 день" (Ukrainian plural)."""
    if days % 10 == 1 and days % 100 != 11:
        return f"{days} день"
    if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
        return f"{days} дні"
    return f"{days} днів"


def duration_text(seconds):
    """ "45 хв", "2 год 5 хв", or from 24 h on "2 дні 3 год" (minutes dropped); at least 1 хв."""
    minutes = max(round(seconds / 60), 1)
    hours, minutes = divmod(minutes, 60)
    if hours >= 24:
        days, hours = divmod(hours, 24)
        return f"{days_text(days)} {hours} год" if hours else days_text(days)
    if not hours:
        return f"{minutes} хв"
    return f"{hours} год {minutes} хв" if minutes else f"{hours} год"


BATTERY_IDLE_WATTS = 20  # battery power below this (either way) counts as neither charging nor discharging
BATTERY_FULL_PERCENT = 100  # at 100% a trickle charge (or idle) reads as "fully charged"


def battery_state(soc, watts):
    """ "full", "charging", "discharging", "idle", or None when the power is unknown.
    Deye's sign: negative while charging. A full battery's trickle isn't "charging"."""
    if watts is None:
        return None
    if soc is not None and soc >= BATTERY_FULL_PERCENT and watts < BATTERY_IDLE_WATTS:
        return "full"
    if watts <= -BATTERY_IDLE_WATTS:
        return "charging"
    if watts >= BATTERY_IDLE_WATTS:
        return "discharging"
    return "idle"


def battery_direction(soc, watts):
    """ "charging" or "discharging" for the battery's duration, else None. Idle and full
    don't count as a change: while the charge tapers off near full, the power wobbles
    around BATTERY_IDLE_WATTS, and every "idle" reading would restart "заряджається"."""
    state = battery_state(soc, watts)
    return state if state in ("charging", "discharging") else None


CURRENT_MATCH_RATIO = 2.0  # Deye's current times the voltage may differ from its power by this factor


def current_matches(amps, computed):
    """True when a measured current (A, unsigned) agrees with the one computed from the
    power: within CURRENT_MATCH_RATIO either way. A reading taken as the load jumps, or
    a stale or zero one, may not."""
    if not amps or not computed or computed <= 0:
        return False
    return 1 / CURRENT_MATCH_RATIO <= abs(amps) / computed <= CURRENT_MATCH_RATIO


def _battery_current(watts, amps, volts):
    """The battery current (A, unsigned): Deye's measured one when it agrees with the
    power (same sign, Deye's: negative while charging, and current x voltage within
    CURRENT_MATCH_RATIO of it; a reading taken as the load jumps may not), else the
    power over the battery voltage (volts, else the nominal pack voltage)."""
    volts = volts if volts and volts > 0 else NOMINAL_BATTERY_VOLTS
    computed = abs(watts) / volts
    if amps and (amps > 0) == (watts > 0) and current_matches(amps, computed):
        return abs(amps)
    return computed


def time_to_full(soc, watts, capacity_ah, amps=None, volts=None):
    """Seconds until the battery reaches 100% at this charging rate, or None when it
    isn't charging or the charge or capacity is unknown: the missing Ah over the
    charging current, so no voltage is needed. Without the current (amps), the power
    over the battery voltage (volts, else the nominal pack voltage). A rough figure:
    the current tapers off near full, so the last percent or two take longer."""
    if battery_state(soc, watts) != "charging" or soc is None or not capacity_ah or capacity_ah <= 0:
        return None
    missing_ah = max(BATTERY_FULL_PERCENT - soc, 0.0) / 100 * capacity_ah
    return missing_ah / _battery_current(watts, amps, volts) * 3600


def time_to_empty(soc, watts, capacity_ah, empty_percent, amps=None, volts=None):
    """Seconds until the battery falls to empty_percent (the inverter's shutdown charge)
    at this discharging rate, or None when it isn't discharging, the charge or capacity
    is unknown, or it is already at that charge. Like time_to_full: the Ah left above
    empty_percent over the discharging current. A rough figure: the load changes."""
    if battery_state(soc, watts) != "discharging" or soc is None or not capacity_ah or capacity_ah <= 0:
        return None
    if soc <= empty_percent:
        return None
    left_ah = (soc - empty_percent) / 100 * capacity_ah
    return left_ah / _battery_current(watts, amps, volts) * 3600


def off_grid(voltage, relay, high_off=265.0):
    """True when the inverter runs the house from the battery: no grid, or its grid
    relay open ("Break"). With the relay not reported, only a voltage above high_off
    (its own limit) says so: nothing drawn from the grid doesn't, since the battery can
    cover the house while the inverter stays on grid. False on grid; None without a
    reading."""
    condition = grid_condition(voltage, float("-inf"), high_off)
    if condition is None:
        return None
    if condition == "lost":
        return True
    opened = relay_open(relay)
    if opened is not None:
        return opened
    return condition == "high"


def grid_presence(voltage):
    """ "present" (any voltage from GRID_LOST_BELOW up), "absent", or None (no reading)."""
    condition = grid_condition(voltage)
    if condition is None:
        return None
    return "absent" if condition == "lost" else "present"


BATTERY_PAUSE_SECONDS = 600  # idle/full for longer than this ends a charging or discharging stretch


def track(timeline, updates, now):
    """Apply observations to a timeline {name: {"state", "since", "exact", "wh", "paused"}}
    in place; True when anything changed. updates: {name: {"state", "exact", "certain",
    "wh", "pause"}}. A state seen for the first time gets exact False (it began at some
    unknown time before) unless "certain" (the bot itself just switched it); a change from
    a known state is exact when the caller says so (the cron sees grid and battery
    changes within a minute; a boiler switched by hand is only noticed later). "wh":
    the plug's energy counter when the boiler was seen switching on.

    A None state is skipped, unless "pause" (seconds) is given: then it notes when the
    state was last lost ("paused"), and the same state seen again after more than
    "pause" seconds starts afresh. Without this a battery that went full or idle kept
    its old "discharging" start: the next outage showed it discharging for 10 hours."""
    changed = False
    for name, update in updates.items():
        state = update.get("state")
        stored = timeline.get(name)
        stored = stored if isinstance(stored, dict) else None
        pause = update.get("pause")
        if state is None:
            if pause is not None and stored is not None and stored.get("state") is not None:
                if "paused" not in stored:
                    stored["paused"] = now
                    changed = True
            continue
        if stored is not None and stored.get("state") == state:
            paused = stored.get("paused")
            if paused is None:
                continue
            if pause is None or (isinstance(paused, (int, float)) and now - paused <= pause):
                del stored["paused"]  # a short lull (the charge tapering off): the same stretch
                changed = True
                continue
        known = stored is not None and stored.get("state") is not None
        timeline[name] = {
            "state": state,
            "since": now,
            "exact": bool(update.get("certain") or (known and update.get("exact"))),
            "wh": update.get("wh"),
        }
        changed = True
    return changed


def control_target(action, desired_now):
    """Plug state an admin's button press should produce, or None to leave it.

    'off' always switches off. 'on' switches on only while grid is present right now
    (this run's desired state is ON); on battery or without fresh data the boiler is
    never turned on from the bot, it just goes back to automatic control.
    """
    if action == OFF:
        return OFF
    if action == ON and desired_now == ON:
        return ON
    return None
