import copy
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import logic  # noqa: E402

SN = "1234567890"
NOW = 1_800_000_000


def deye(voltage="223.20", collected=NOW - 60, state=1, sn=SN):
    """Synthetic /device/latest response shaped like the real one."""
    return {
        "code": "1000000",
        "msg": "success",
        "success": True,
        "deviceDataList": [
            {
                "deviceSn": sn,
                "deviceType": "INVERTER",
                "deviceState": state,
                "collectionTime": collected,
                "dataList": [
                    {"key": "ACVoltageRUA", "value": "230.00", "unit": "V"},
                    {"key": "GridVoltageL1L2", "value": voltage, "unit": "V"},
                    {"key": "LoadVoltageL1L2", "value": "230.00", "unit": "V"},
                    {"key": "GenVoltage", "value": "105.20", "unit": "V"},
                ],
            }
        ],
    }


def shelly(output=True, online=True):
    switch = {"id": 0, "output": output}
    return {"id": "abc", "gen": "G3", "online": int(online), "status": {"switch:0": switch}}


class GridVoltageTest(unittest.TestCase):
    def test_reads_grid_key_only(self):
        self.assertEqual(logic.grid_voltage(deye("0.00"), SN, NOW), 0.0)
        self.assertEqual(logic.grid_voltage(deye("223.20"), SN, NOW), 223.2)

    def test_unavailable_cases_return_none(self):
        self.assertIsNone(logic.grid_voltage(None, SN, NOW))
        self.assertIsNone(logic.grid_voltage({"success": False, "msg": "x"}, SN, NOW))
        self.assertIsNone(logic.grid_voltage(deye(sn="other"), SN, NOW))
        self.assertIsNone(logic.grid_voltage(deye(state=2), SN, NOW))
        self.assertIsNone(logic.grid_voltage(deye(collected=NOW - 3600), SN, NOW))
        self.assertIsNone(logic.grid_voltage(deye(collected=None), SN, NOW))
        self.assertIsNone(logic.grid_voltage(deye(collected=NOW + 3600), SN, NOW))  # never "fresh" for good
        self.assertEqual(logic.grid_voltage(deye(collected=NOW + 30), SN, NOW), 223.2)  # clock skew is fine
        self.assertIsNone(logic.grid_voltage(deye(voltage="n/a"), SN, NOW))

    def test_missing_grid_key_is_none_not_load_voltage(self):
        data = deye()
        items = data["deviceDataList"][0]["dataList"]
        data["deviceDataList"][0]["dataList"] = [i for i in items if i["key"] != "GridVoltageL1L2"]
        self.assertIsNone(logic.grid_voltage(data, SN, NOW))

    def test_reading_problem(self):
        def code(data, now=NOW):
            problem = logic.reading_problem(data, SN, now)
            return problem and problem[0]

        self.assertIsNone(logic.reading_problem(deye(), SN, NOW))
        self.assertEqual(code(None), "api")
        self.assertEqual(code({"success": False, "msg": "x"}), "api")
        for limit in ("1001001", "2101002", "2101045", "2101010", 2101045):
            self.assertEqual(code({"success": False, "code": limit, "msg": "x"}), "limit")
        self.assertEqual(code({"success": False, "code": "3201001", "msg": "x"}), "api")
        self.assertEqual(code(deye(sn="other")), "missing")
        self.assertEqual(code(deye(state=2)), "offline")
        self.assertEqual(code(deye(collected=None)), "no_time")
        self.assertEqual(code(deye(collected=NOW + 3600)), "clock")
        for bad in (math.nan, math.inf, -math.inf):  # json.loads accepts NaN and Infinity
            self.assertEqual(code(deye(collected=bad)), "no_time")
        stale = logic.reading_problem(deye(collected=NOW - 1800), SN, NOW)
        self.assertEqual(stale, ("stale", "last upload 30 min ago"))
        self.assertEqual(code(deye(voltage="n/a")), "no_value")

    def test_battery_soc(self):
        data = deye()
        data["deviceDataList"][0]["dataList"].append({"key": "SOC", "value": "87", "unit": "%"})
        self.assertEqual(logic.battery_soc(data, SN, NOW), 87.0)
        self.assertIsNone(logic.battery_soc(deye(), SN, NOW))  # no SOC key
        self.assertIsNone(logic.battery_soc(data, SN, NOW + 3600))  # stale

    def test_backup_load(self):
        data = deye()
        data["deviceDataList"][0]["dataList"].append({"key": "UPSLoadPower", "value": "640", "unit": "W"})
        self.assertEqual(logic.backup_load(data, SN, NOW), 640.0)
        self.assertIsNone(logic.backup_load(deye(), SN, NOW))  # no load key
        self.assertIsNone(logic.backup_load(data, SN, NOW + 3600))  # stale
        self.assertIsNone(logic.backup_load(data, SN, NOW, key="OtherLoad"))

    def test_millisecond_timestamp(self):
        self.assertEqual(logic.grid_voltage(deye(collected=(NOW - 60) * 1000), SN, NOW), 223.2)


class OddDeyeResponseTest(unittest.TestCase):
    """Malformed responses read as "no data" (so the blind alert still runs), never crash."""

    def test_non_dict_entries_are_skipped(self):
        data = deye()
        data["deviceDataList"].insert(0, None)
        data["deviceDataList"][1]["dataList"].insert(0, "junk")
        self.assertEqual(logic.grid_voltage(data, SN, NOW), 223.2)

    def test_odd_containers_are_no_data(self):
        for devices in ({"deviceSn": SN}, "x", [None]):
            data = deye()
            data["deviceDataList"] = devices
            self.assertEqual(logic.reading_problem(data, SN, NOW)[0], "missing")
        data = deye()
        data["deviceDataList"][0]["dataList"] = {"key": "GridVoltageL1L2"}
        self.assertEqual(logic.reading_problem(data, SN, NOW)[0], "no_value")

    def test_non_finite_values_are_no_value(self):
        for value in ("NaN", "inf", "-inf"):
            self.assertIsNone(logic.grid_voltage(deye(value), SN, NOW))
            self.assertEqual(logic.reading_problem(deye(value), SN, NOW)[0], "no_value")


class TimelineTest(unittest.TestCase):
    def test_plug_energy(self):
        gen2 = {"online": 1, "status": {"switch:0": {"aenergy": {"total": 12.5}}}}
        self.assertEqual(logic.plug_energy(gen2), 12.5)
        gen1 = {"online": 1, "status": {"meters": [{"total": 600}]}}
        self.assertEqual(logic.plug_energy(gen1), 10.0)  # watt-minutes
        self.assertIsNone(logic.plug_energy(shelly()))
        self.assertIsNone(logic.plug_energy(None))

    def test_battery_state(self):
        self.assertEqual(logic.battery_state(100.0, -47.0), "full")
        self.assertEqual(logic.battery_state(99.0, -47.0), "charging")
        self.assertEqual(logic.battery_state(50.0, 640.0), "discharging")
        self.assertEqual(logic.battery_state(50.0, 5.0), "idle")
        self.assertIsNone(logic.battery_state(50.0, None))

    def test_battery_direction(self):
        self.assertEqual(logic.battery_direction(50.0, -1000.0), "charging")
        self.assertEqual(logic.battery_direction(50.0, 640.0), "discharging")
        self.assertIsNone(logic.battery_direction(99.0, -15.0))  # idle: not a change
        self.assertIsNone(logic.battery_direction(100.0, -47.0))  # full: not a change
        self.assertIsNone(logic.battery_direction(50.0, None))

    def test_grid_presence(self):
        self.assertEqual(logic.grid_presence(0.0), "absent")
        self.assertEqual(logic.grid_presence(190.0), "present")
        self.assertIsNone(logic.grid_presence(None))

    def test_track(self):
        timeline = {}
        self.assertTrue(logic.track(timeline, {"grid": {"state": "present", "exact": True}}, 100.0))
        self.assertEqual(timeline["grid"], {"state": "present", "since": 100.0, "exact": False, "wh": None})
        self.assertFalse(logic.track(timeline, {"grid": {"state": "present", "exact": True}}, 200.0))
        self.assertTrue(logic.track(timeline, {"grid": {"state": "absent", "exact": True}}, 300.0))
        self.assertEqual(timeline["grid"]["since"], 300.0)
        self.assertTrue(timeline["grid"]["exact"])  # a change from a known state
        logic.track(timeline, {"boiler": {"state": "on", "certain": True, "wh": 5.0}}, 400.0)
        self.assertEqual(timeline["boiler"], {"state": "on", "since": 400.0, "exact": True, "wh": 5.0})
        self.assertFalse(logic.track(timeline, {"battery": {"state": None}}, 500.0))  # unknown: skipped
        logic.track(timeline, {"boiler": {"state": "off"}}, 600.0)
        self.assertFalse(timeline["boiler"]["exact"])  # switched by hand: noticed later

    def test_track_battery_pause(self):
        pause = logic.BATTERY_PAUSE_SECONDS

        def seen(timeline, state, now):
            return logic.track(timeline, {"battery": {"state": state, "exact": True, "pause": pause}}, now)

        timeline = {"battery": {"state": "discharging", "since": 0.0, "exact": True, "wh": None}}
        self.assertTrue(seen(timeline, None, 100.0))  # full/idle: the stretch pauses
        self.assertEqual(timeline["battery"]["paused"], 100.0)
        self.assertFalse(seen(timeline, None, 200.0))  # already paused: no write
        self.assertTrue(seen(timeline, "discharging", 100.0 + pause))  # a short lull: same stretch
        self.assertEqual(timeline["battery"]["since"], 0.0)
        self.assertNotIn("paused", timeline["battery"])
        # Full overnight, then an outage: a new stretch, not the evening's one.
        seen(timeline, None, 1000.0)
        self.assertTrue(seen(timeline, "discharging", 1001.0 + pause))
        self.assertEqual(
            timeline["battery"], {"state": "discharging", "since": 1001.0 + pause, "exact": True, "wh": None}
        )


class HysteresisTest(unittest.TestCase):
    def test_thresholds(self):
        self.assertEqual(logic.desired_state(210.0, None), logic.ON)
        self.assertEqual(logic.desired_state(204.9, None), logic.OFF)
        self.assertEqual(logic.desired_state(0.0, logic.ON), logic.OFF)

    def test_dead_band_keeps_previous(self):
        for previous in (logic.ON, logic.OFF, None):
            self.assertEqual(logic.desired_state(205.0, previous), previous)
            self.assertEqual(logic.desired_state(209.9, previous), previous)

    def test_high_voltage_side(self):
        self.assertEqual(logic.desired_state(265.1, logic.ON), logic.OFF)
        self.assertEqual(logic.desired_state(265.0, logic.ON), logic.ON)  # band keeps previous
        self.assertEqual(logic.desired_state(256.0, logic.OFF), logic.OFF)
        self.assertEqual(logic.desired_state(255.0, logic.OFF), logic.ON)

    def test_grid_condition(self):
        self.assertIsNone(logic.grid_condition(None))
        self.assertEqual(logic.grid_condition(0.0), "lost")
        self.assertEqual(logic.grid_condition(190.0), "low")
        self.assertEqual(logic.grid_condition(230.0), "ok")
        self.assertEqual(logic.grid_condition(265.0), "ok")
        self.assertEqual(logic.grid_condition(265.5), "high")

    def test_unknown_voltage(self):
        self.assertIsNone(logic.desired_state(None, logic.ON))


class GridRelayTest(unittest.TestCase):
    def test_relay_open(self):
        self.assertIs(logic.relay_open("Pull-in"), False)
        self.assertIs(logic.relay_open(" pull-in "), False)
        self.assertIs(logic.relay_open("Break"), True)
        self.assertIs(logic.relay_open("break"), True)
        for unknown in (None, "", "--", "Pull-out"):
            self.assertIsNone(logic.relay_open(unknown))

    def test_open_relay_means_off(self):
        self.assertEqual(logic.desired_state(230.0, logic.ON, disconnected=True), logic.OFF)
        self.assertEqual(logic.desired_state(230.0, logic.OFF, disconnected=False), logic.ON)

    def test_odd_relay_values_are_none(self):
        data = deye()
        data["deviceDataList"][0]["dataList"].append({"key": "GridRelayStatus", "value": 1})
        self.assertIsNone(logic.grid_relay(data, SN, NOW))


class BatteryAmpsTest(unittest.TestCase):
    def test_amps_from_the_real_voltage_with_losses(self):
        self.assertAlmostEqual(logic.battery_amps(1930.0, 53.0), 1930 / 53 / 0.95)
        self.assertAlmostEqual(logic.battery_amps(1930.0), 1930 / 51.2 / 0.95)  # voltage unknown
        self.assertAlmostEqual(logic.battery_amps(1930.0, 0.0), 1930 / 51.2 / 0.95)
        self.assertEqual(logic.battery_amps(-5.0, 53.0), 0.0)
        self.assertIsNone(logic.battery_amps(None, 53.0))


class CooldownTest(unittest.TestCase):
    def test_cooldown_left(self):
        self.assertEqual(logic.cooldown_left(None, NOW, 600), 600)
        self.assertEqual(logic.cooldown_left(NOW - 120, NOW, 600), 480)
        self.assertEqual(logic.cooldown_left(NOW - 900, NOW, 600), 0)
        self.assertEqual(logic.cooldown_left(NOW + 999, NOW, 600), 600)  # clock skew: capped
        self.assertEqual(logic.cooldown_left(None, NOW, 0), 0)

    def test_parse_pending(self):
        parse = logic.parse_pending
        self.assertEqual(parse("100.5|160|45|130|140|170"), (100.5, 160.0, 45.0, 130.0, 140.0, 170.0, 0.0))
        self.assertEqual(parse("100.5|160|45|130"), (100.5, 160.0, 45.0, 130.0, 130.0, 0.0, 0.0))
        self.assertEqual(parse("100|160"), (100.0, 160.0, 60.0, 100.0, 100.0, 0.0, 0.0))
        for bad in (None, "", "garbage", "1|x", "1|2|x", "1|2|3|4|5|6|7"):
            self.assertIsNone(parse(bad))

    def test_parse_suspect(self):
        self.assertEqual(logic.parse_suspect("100|130"), (100.0, 130.0))
        for bad in (None, "", "100", "100|x", "1|2|3"):
            self.assertEqual(logic.parse_suspect(bad), (0.0, 0.0))

    def test_a_wait_saved_by_main_keeps_its_arrival_and_counts_from_the_next_upload(self):
        pending = logic.parse_pending("100")  # main's plain Worker-clock start
        self.assertEqual(pending[3], 100.0)
        # An upload from before that time (data running late) starts the count, not a stall.
        self.assertEqual(
            logic.track_cooldown(pending, 40, 300, 420, 130), (logic.Pending(40, 40, 0.0, 100.0, 130), 300)
        )
        self.assertEqual(logic.track_cooldown(pending, -math.inf, 300, 420)[1], 300)  # /status, no reading

    def test_track_cooldown_counts_the_time_uploads_cover(self):
        track = logic.track_cooldown
        self.assertEqual(
            track(None, NOW - 70, 300, 420, NOW), (logic.Pending(NOW - 70, NOW - 70, 0.0, NOW, NOW), 300)
        )
        moved = track(logic.Pending(NOW, NOW + 60, 60.0, NOW + 9, NOW + 9), NOW + 130, 300, 420, NOW + 999)
        self.assertEqual(moved, (logic.Pending(NOW, NOW + 130, 130.0, NOW + 9, NOW + 9), 170))  # arrival kept
        self.assertEqual(track(logic.Pending(NOW, NOW + 240, 240.0, NOW, NOW), NOW + 300, 300, 420)[1], 0)
        self.assertEqual(track(None, NOW, 0, 420)[1], 0)

    def test_a_glitched_first_upload_is_replaced_by_the_real_one_behind_it(self):
        first = logic.track_cooldown(None, NOW + 300, 300, 420, NOW)[0]
        self.assertEqual(first, logic.Pending(NOW + 300, NOW + 300, 0.0, NOW, NOW))
        # The next real upload is behind it: the count moves there, with nothing counted.
        adopted, left = logic.track_cooldown(first, NOW + 60, 300, 420, NOW + 60)
        self.assertEqual(adopted, logic.Pending(NOW + 60, NOW + 60, 0.0, NOW, NOW))
        counted, left = logic.track_cooldown(adopted, NOW + 120, 300, 420, NOW + 120)
        self.assertEqual((counted.last, counted.counted, left), (NOW + 120, 60.0, 240))

    def test_a_first_upload_further_ahead_than_max_gap_is_still_replaced(self):
        """The real upload behind can be more than max_gap behind the glitch (a stamp up
        to MAX_DATA_AGE_SECONDS ahead, data a minute old): it must still take over."""
        first = logic.Pending(NOW + 450, NOW + 450, 0.0, NOW, NOW)
        adopted = logic.track_cooldown(first, NOW - 60, 420, 480, NOW)[0]  # 510 s behind it
        self.assertEqual(adopted, logic.Pending(NOW - 60, NOW - 60, 0.0, NOW, NOW))

    def test_a_restarted_first_upload_is_judged_against_this_count(self):
        """A restart keeps the original `arrived` but resets `counting`; an upload that
        is on time for this count is not a glitch just because the wait began earlier."""
        restarted = logic.Pending(1600, 1600, 0.0, 1030, 1600, 1800, 1700)  # next jump held
        dropped = logic.Pending(1600, 1600, 0.0, 1030, 1600)  # 1250 falls behind and is dropped
        self.assertEqual(logic.track_cooldown(restarted, 1250, 300, 420, 1740), (dropped, 300))

    def test_an_older_record_does_not_replace_a_recent_first_upload(self):
        """Deye can serve an in-range record from before the dip right after the wait
        starts; it is only a plausible first upload when that start was stamped far
        ahead of this clock, not when it arrived on time (or a little late)."""
        pending = logic.Pending(NOW, NOW, 0.0, NOW + 30, NOW + 30)  # first upload 30 s late
        for seen in (NOW - 70, NOW - 300):
            self.assertEqual(logic.track_cooldown(pending, seen, 300, 420, NOW + 60), (pending, 300))

    def test_a_gap_counts_one_step_and_a_long_one_restarts(self):
        track, step = logic.track_cooldown, logic.COOLDOWN_COUNTED_STEP_SECONDS
        pending = logic.Pending(NOW, NOW + 60, 60.0, NOW + 9, NOW + 9)
        # 2026-12-05 10:04 -> 10:08: Deye skipped ~4 minutes of uploads. A jump that big is
        # held for one run, then counted as one step once the next upload moves on.
        held, left = track(pending, NOW + 300, 300, 420)
        self.assertEqual((held.last, held.counted, held.suspect, left), (NOW + 60, 60.0, NOW + 300, 240))
        confirmed, left = track(held, NOW + 360, 300, 420)
        self.assertEqual(
            (confirmed.last, confirmed.counted, confirmed.suspect, left),
            (NOW + 360, 60.0 + step + 60, 0.0, 90),
        )
        # Longer than MAX_DATA_AGE_SECONDS without an upload: the count starts again. The
        # grid didn't go away, so the arrival stays; "stable for" counts from the restart.
        late = NOW + 481
        held = track(pending, late, 300, 420, late)[0]
        self.assertEqual(
            (held.last, held.counted, held.suspect, held.suspect_at), (NOW + 60, 60.0, late, late)
        )
        # The restart begins at the held upload, which was real, not at the next one.
        restarted = track(held, late + 70, 300, 420, late + 140)[0]
        self.assertEqual(restarted, logic.Pending(late, late + 70, 70.0, NOW + 9, late))

    def test_the_same_or_an_older_upload_adds_nothing(self):
        pending = logic.Pending(NOW, NOW + 120, 120.0, NOW, NOW)
        for seen in (NOW + 120, NOW + 30):
            self.assertEqual(logic.track_cooldown(pending, seen, 300, 420), (pending, 180))

    def test_the_same_future_stamp_read_again_adds_nothing(self):
        """One glitched upload ahead of the Worker clock must not look new on every run:
        otherwise a single reading could satisfy the whole cooldown."""
        pending = logic.Pending(NOW, NOW + 60, 60.0, NOW, NOW)
        glitched = NOW + 480
        held, left = logic.track_cooldown(pending, glitched, 300, 420, NOW + 180)
        self.assertEqual((held.last, held.counted, held.suspect, left), (NOW + 60, 60.0, glitched, 240))
        for minute in range(4, 16):
            tracked, left = logic.track_cooldown(held, glitched, 300, 420, NOW + minute * 60)
            self.assertEqual((tracked.last, tracked.counted, left), (NOW + 60, 60.0, 240), minute)

    def test_a_glitch_is_dropped_when_the_uploads_fall_back(self):
        glitched = logic.Pending(NOW, NOW + 120, 60.0, NOW, NOW)
        held, left = logic.track_cooldown(glitched, NOW + 480, 300, 420, NOW + 180)
        self.assertEqual((held.last, held.counted, held.suspect, left), (NOW + 120, 60.0, NOW + 480, 240))
        # The next real upload is behind the glitch: it is dropped, and the count goes on
        # from the trusted uploads, not from the glitch or an upload already counted.
        dropped, left = logic.track_cooldown(held, NOW + 180, 300, 420, NOW + 240)
        self.assertEqual((dropped.last, dropped.counted, dropped.suspect, left), (NOW + 180, 120.0, 0.0, 180))

    def test_a_second_glitch_ahead_of_the_clock_does_not_confirm_the_first(self):
        """Two glitched stamps in a row, each later than the last, look like a real
        stream by upload times alone; the second is ahead of the Worker clock, so it is
        held instead, and the real uploads falling back drop both."""
        pending = logic.Pending(NOW, NOW + 60, 60.0, NOW, NOW)  # last real upload: NOW + 60
        held = logic.track_cooldown(pending, NOW + 360, 300, 480, NOW + 120)[0]
        self.assertEqual((held.last, held.suspect), (NOW + 60, NOW + 360))
        again = logic.track_cooldown(held, NOW + 460, 300, 480, NOW + 180)[0]  # 280 s ahead
        self.assertEqual((again.last, again.counted, again.suspect), (NOW + 60, 60.0, NOW + 460))
        real, left = logic.track_cooldown(again, NOW + 120, 300, 480, NOW + 240)
        self.assertEqual((real.last, real.counted, real.suspect, left), (NOW + 120, 120.0, 0.0, 180))

    def test_a_glitch_and_an_already_counted_upload_never_finish_the_wait(self):
        """Deye can alternate a stamped-ahead record with an old one it has served before;
        neither is a new upload, so the wait must not move."""
        pending = logic.Pending(NOW, NOW + 60, 60.0, NOW, NOW)
        glitched, old = NOW + 480, NOW + 60
        for minute in range(1, 20):
            pending = logic.track_cooldown(pending, glitched, 300, 420, NOW + minute * 60)[0]
            pending = logic.track_cooldown(pending, old, 300, 420, NOW + minute * 60)[0]
            self.assertEqual((pending.last, pending.counted), (NOW + 60, 60.0), minute)

    def test_a_stamp_far_ahead_is_not_a_long_gap(self):
        """A stamp far enough ahead to look like more than MAX_DATA_AGE_SECONDS must not
        start the count again: the next upload shows whether the jump was real."""
        pending = logic.Pending(NOW, NOW + 60, 60.0, NOW, NOW)
        held, left = logic.track_cooldown(pending, NOW + 600, 300, 420, NOW + 120)
        self.assertEqual((held.first, held.counted, held.suspect, left), (NOW, 60.0, NOW + 600, 240))
        dropped = logic.track_cooldown(held, NOW + 120, 300, 420, NOW + 180)[0]
        self.assertEqual((dropped.first, dropped.counted, dropped.suspect), (NOW, 120.0, 0.0))

    def test_parse_time(self):
        self.assertEqual(logic.parse_time("1800000000.5"), 1800000000.5)
        for bad in (None, "", "garbage", "nan", "inf"):
            self.assertIsNone(logic.parse_time(bad))


class PlanTest(unittest.TestCase):
    """The run's decision for every saved state, without any I/O."""

    def test_nothing_to_do_while_the_reading_agrees_with_what_is_saved(self):
        for saved, desired in (
            (logic.ON, logic.ON),
            (logic.COOLDOWN_OFF, logic.OFF),
            (logic.OFF, logic.OFF),
            (logic.ON, None),
            (None, None),
        ):
            self.assertEqual(logic.plan(saved, desired, held=False), logic.Step(logic.KEEP), (saved, desired))

    def test_a_switch_off_is_applied_whatever_the_hold(self):
        for saved in (logic.ON, logic.HELD_ON, None):
            for held in (False, True):
                step = logic.plan(saved, logic.OFF, held)
                self.assertEqual(step, logic.Step(logic.APPLY, logic.OFF), (saved, held))

    def test_back_in_range_waits_out_the_cooldown_then_switches_on(self):
        self.assertEqual(logic.plan(logic.COOLDOWN_OFF, logic.ON, False, wait_left=600.0).action, logic.WAIT)
        self.assertEqual(logic.plan(logic.COOLDOWN_OFF, logic.ON, True, wait_left=1.0).action, logic.WAIT)
        self.assertEqual(logic.plan(logic.COOLDOWN_OFF, logic.ON, False), logic.Step(logic.APPLY, logic.ON))

    def test_the_hold_wins_over_the_grid_returning(self):
        held = logic.Step(logic.APPLY, logic.OFF, held=True)
        for saved in (logic.COOLDOWN_OFF, logic.OFF, None):
            self.assertEqual(logic.plan(saved, logic.ON, held=True), held, saved)

    def test_a_held_boiler_stays_as_it_is_until_the_hold_ends(self):
        self.assertEqual(logic.plan(logic.HELD_ON, logic.ON, held=True), logic.Step(logic.KEEP))
        resumed = logic.Step(logic.APPLY, logic.ON, resume=True)
        self.assertEqual(logic.plan(logic.HELD_ON, logic.ON, held=False), resumed)

    def test_the_first_run_applies_what_the_grid_says(self):
        self.assertEqual(logic.plan(None, logic.ON, held=False), logic.Step(logic.APPLY, logic.ON))

    def test_a_legacy_off_switches_on_without_a_wait(self):
        step = logic.plan(logic.OFF, logic.ON, held=False, wait_left=0.0)
        self.assertEqual(step, logic.Step(logic.APPLY, logic.ON))


class PlugPowerTest(unittest.TestCase):
    def test_gen3_apower(self):
        data = shelly(True)
        data["status"]["switch:0"]["apower"] = 1712.4
        self.assertEqual(logic.plug_power(data), 1712.4)

    def test_gen1_meters(self):
        data = {"online": 1, "status": {"meters": [{"power": 5}]}}
        self.assertEqual(logic.plug_power(data), 5.0)

    def test_unknown(self):
        self.assertIsNone(logic.plug_power(shelly(True)))  # no apower field
        self.assertIsNone(logic.plug_power(shelly(online=False)))
        self.assertIsNone(logic.plug_power([]))
        data = shelly(True)
        data["status"]["switch:0"]["apower"] = "lots"
        self.assertIsNone(logic.plug_power(data))


class ControlTargetTest(unittest.TestCase):
    def test_off_always_switches_off(self):
        for desired in (logic.ON, logic.OFF, None):
            self.assertEqual(logic.control_target(logic.OFF, desired), logic.OFF)

    def test_on_only_with_grid(self):
        self.assertEqual(logic.control_target(logic.ON, logic.ON), logic.ON)
        self.assertIsNone(logic.control_target(logic.ON, logic.OFF))  # on battery: never from the bot
        self.assertIsNone(logic.control_target(logic.ON, None))  # no fresh Deye data
        self.assertIsNone(logic.control_target("explode", logic.ON))


class PlugStateTest(unittest.TestCase):
    def test_gen3_switch(self):
        self.assertEqual(logic.plug_state(shelly(True)), logic.ON)
        self.assertEqual(logic.plug_state(shelly(False)), logic.OFF)

    def test_online_true_is_accepted_too(self):
        data = shelly(True) | {"online": True}
        self.assertEqual(logic.plug_state(data), logic.ON)

    def test_gen1_relays(self):
        data = {"online": 1, "status": {"relays": [{"ison": False}]}}
        self.assertEqual(logic.plug_state(data), logic.OFF)

    def test_unknown(self):
        self.assertIsNone(logic.plug_state(shelly(online=False)))
        self.assertIsNone(logic.plug_state([]))
        broken = copy.deepcopy(shelly())
        del broken["status"]["switch:0"]["output"]
        self.assertIsNone(logic.plug_state(broken))


class OddShellyResponseTest(unittest.TestCase):
    def test_odd_shapes_are_unknown_not_a_crash(self):
        bodies = [
            {"online": 1, "status": ["x"]},
            {"online": 1, "status": "x"},
            {"online": 1, "status": {"relays": [None], "meters": [7]}},
            {"online": 1, "status": {"switch:0": "on"}},
            {"online": "1", "status": {"switch:0": {"output": True}}},  # online must be 1 or true
            {"isok": True, "data": {"online": True, "device_status": {"switch:0": {"output": True}}}},  # v1
        ]
        for data in bodies:
            self.assertIsNone(logic.plug_state(data))
            self.assertIsNone(logic.plug_power(data))

    def test_non_finite_power_is_unknown(self):
        data = shelly(True)
        data["status"]["switch:0"]["apower"] = float("nan")
        self.assertIsNone(logic.plug_power(data))


class ShellyHostTest(unittest.TestCase):
    def test_accepts_cloud_hosts(self):
        host = "shelly-1-eu.shelly.cloud"
        self.assertEqual(logic.validate_shelly_host(host), host)
        self.assertEqual(logic.validate_shelly_host(f"https://{host}/"), host)

    def test_rejects_others(self):
        for host in ("evil.com", "shelly.cloud.evil.com", "a.shelly.cloud/x", "a.shelly.cloud@evil.com", ""):
            with self.assertRaises(logic.ApiError):
                logic.validate_shelly_host(host)


class DeyeUrlTest(unittest.TestCase):
    BASE = "https://eu1-developer.deyecloud.com"

    def test_allows_read_only_paths(self):
        self.assertEqual(
            logic.deye_url(self.BASE, "/v1.0/device/latest"),
            "https://eu1-developer.deyecloud.com/v1.0/device/latest",
        )
        self.assertEqual(
            logic.deye_url(self.BASE, "/v1.0/account/token", {"appId": "1"}),
            "https://eu1-developer.deyecloud.com/v1.0/account/token?appId=1",
        )
        self.assertTrue(logic.deye_url("http://localhost:8790", "/v1.0/device/latest"))

    # Every endpoint in https://eu1-developer.deyecloud.com/v2/api-docs (2026-10-18)
    # that can change inverter settings, the station or the account.
    DEYE_WRITE_ENDPOINTS = (
        "/v1.0/order/battery/modeControl",
        "/v1.0/order/battery/parameter/update",
        "/v1.0/order/battery/type/update",
        "/v1.0/order/customControl",  # raw Modbus: can write any register
        "/v1.0/order/gridPeakShaving/control",
        "/v1.0/order/smartload/update",
        "/v1.0/order/sys/energyPattern/update",
        "/v1.0/order/sys/limitControl",
        "/v1.0/order/sys/power/update",
        "/v1.0/order/sys/solarSell/control",
        "/v1.0/order/sys/tou/switch",
        "/v1.0/order/sys/tou/update",
        "/v1.0/order/sys/workMode/update",
        "/v1.0/strategy/dynamicControl",
        "/v1.0/device/addLogger",
        "/v1.0/device/deleteLogger",
        "/v1.0/device/register",
        "/v1.0/station/create",
    )

    def test_refuses_every_write_endpoint(self):
        for path in self.DEYE_WRITE_ENDPOINTS:
            with self.assertRaises(logic.ApiError, msg=path):
                logic.deye_url(self.BASE, path)

    def test_refuses_path_tricks(self):
        for path in (
            "/v1.0/device/latest/../../order/sys/workMode/update",
            "/v1.0/device/latest?x=1",
            "/v1.0/Device/latest",
        ):
            with self.assertRaises(logic.ApiError):
                logic.deye_url(self.BASE, path)

    def test_refuses_foreign_or_odd_bases(self):
        for base in (
            "http://eu1-developer.deyecloud.com",
            "https://evil.com",
            "https://deyecloud.com.evil.com",
            "https://user:pw@eu1-developer.deyecloud.com",
            "https://eu1-developer.deyecloud.com/prefix",
            "http://evil.com",
            "",
        ):
            with self.assertRaises(logic.ApiError):
                logic.deye_url(base, "/v1.0/device/latest")


class DeyeTokenTest(unittest.TestCase):
    def test_parse(self):
        response = {"success": True, "accessToken": "t", "expiresIn": "5183999"}
        token, ttl = logic.parse_deye_token(200, response)
        self.assertEqual(token, "t")
        self.assertEqual(ttl, 5183999 - 86400)

    def test_failure(self):
        with self.assertRaises(logic.ApiError):
            logic.parse_deye_token(200, {"success": False, "msg": "bad password"})

    def test_failure_cuts_deyes_message(self):  # it goes to the logs
        with self.assertRaises(logic.ApiError) as caught:
            logic.parse_deye_token(200, {"success": False, "msg": "x" * 5000})
        self.assertLess(len(str(caught.exception)), 200)

    def test_login_backoff(self):
        self.assertTrue(logic.deye_login_backoff(200))  # Deye refused: bad credentials
        self.assertTrue(logic.deye_login_backoff(401))
        self.assertTrue(logic.deye_login_backoff(429))
        self.assertTrue(logic.deye_login_backoff(302))  # redirects aren't followed
        self.assertFalse(logic.deye_login_backoff(500))  # Deye's own outage: retry next run
        self.assertFalse(logic.deye_login_backoff(503))

    def test_deye_server_fault_codes_do_not_back_off(self):
        # Deye reports its own outages as HTTP 200 with a code: retry next run, as for a 5xx.
        for code in ("3201001", "3501004"):
            self.assertFalse(logic.deye_login_backoff(200, {"success": False, "code": code}))
        for code in ("2101019", "2101045", "1001001", 2101025):  # refusals, limits: pause
            self.assertTrue(logic.deye_login_backoff(200, {"success": False, "code": code}))
        self.assertTrue(logic.deye_login_backoff(200, None))

    def test_auth_error_detection(self):
        self.assertTrue(logic.is_deye_auth_error(401, None))
        self.assertTrue(logic.is_deye_auth_error(200, {"success": False, "msg": "token expired"}))
        self.assertFalse(logic.is_deye_auth_error(200, {"success": False, "msg": "device not found"}))
        # Real response for a read-only user hitting a settings endpoint.
        self.assertFalse(
            logic.is_deye_auth_error(
                200, {"success": False, "code": "2101042", "msg": "auth no operation permission"}
            )
        )
        self.assertFalse(logic.is_deye_auth_error(200, deye()))


class TimeToFullTest(unittest.TestCase):
    def test_missing_ah_over_the_charging_current(self):
        self.assertAlmostEqual(logic.time_to_full(93.0, -1036.0, 100.0, -19.09), 7 / 19.09 * 3600)  # ~22 min
        self.assertAlmostEqual(logic.time_to_full(80.0, -1000.0, 100.0, -20.0, 50.0), 3600)

    def test_a_current_out_of_step_with_the_power_is_ignored(self):
        computed = 20 / (1000 / 50) * 3600  # the power over the voltage
        self.assertAlmostEqual(logic.time_to_full(80.0, -1000.0, 100.0, 20.0, 50.0), computed)  # wrong sign
        self.assertAlmostEqual(
            logic.time_to_full(80.0, -1000.0, 100.0, -0.2, 50.0), computed
        )  # far too small
        self.assertAlmostEqual(logic.time_to_full(80.0, -1000.0, 100.0, -60.0, 50.0), computed)  # far too big

    def test_without_the_current_the_power_over_the_voltage(self):
        self.assertAlmostEqual(logic.time_to_full(80.0, -1000.0, 100.0, None, 50.0), 3600)
        self.assertAlmostEqual(logic.time_to_full(80.0, -1024.0, 100.0), 3600)  # nominal 51.2 V

    def test_none_unless_charging_with_a_known_capacity(self):
        self.assertIsNone(logic.time_to_full(80.0, 500.0, 100.0, 10.0))  # discharging
        self.assertIsNone(logic.time_to_full(80.0, -5.0, 100.0))  # idle
        self.assertIsNone(logic.time_to_full(100.0, -40.0, 100.0))  # full: a trickle
        self.assertIsNone(logic.time_to_full(None, -1000.0, 100.0))
        self.assertIsNone(logic.time_to_full(80.0, None, 100.0))
        self.assertIsNone(logic.time_to_full(80.0, -1000.0, None))
        self.assertIsNone(logic.time_to_full(80.0, -1000.0, 0))


class OffGridTest(unittest.TestCase):
    def test_by_relay_then_voltage_then_grid_power(self):
        self.assertIsNone(logic.off_grid(None, "Break"))
        self.assertTrue(logic.off_grid(0.0, "Pull-in"))  # no grid at all
        self.assertTrue(logic.off_grid(230.0, "Break"))
        self.assertFalse(logic.off_grid(268.0, "Pull-in"))  # the relay says it's on grid
        self.assertTrue(logic.off_grid(268.0, None))  # relay unknown: above its high limit
        self.assertFalse(logic.off_grid(150.0, None))  # relay unknown: no guess below the high limit
        self.assertFalse(logic.off_grid(230.0, None))  # nothing says otherwise


class BlindThresholdDueTest(unittest.TestCase):
    def test_every_run_from_a_threshold_until_it_has_passed(self):
        due = logic.blind_threshold_due
        self.assertFalse(due(None, (300, 900)))
        self.assertFalse(due(239.5, (300, 900)))
        self.assertTrue(due(296, (300, 900)))  # a run starting a little early
        self.assertTrue(due(354, (300, 900)))
        self.assertTrue(due(420, (300, 900)))  # the runs at 300 and 360 were skipped
        self.assertFalse(due(420, (300, 900), forced=300))  # the alert already fired
        self.assertTrue(due(899.5, (300, 900), forced=300))
        self.assertFalse(due(899.5, (300, 0), forced=300))  # BLIND_OFF_SECONDS = 0: no fail-safe

    def test_passed_is_the_highest_threshold_reached(self):
        passed = logic.blind_threshold_passed
        self.assertEqual(passed(296, (300, 900)), 0)  # early: the next run asks again
        self.assertEqual(passed(301, (300, 900)), 300)
        self.assertEqual(passed(950, (300, 900)), 900)
        self.assertEqual(passed(301, (300, 900), forced=900), 900)
        self.assertEqual(passed(950, (300, 0)), 300)


class TimeToEmptyTest(unittest.TestCase):
    def test_ah_left_over_the_discharging_current(self):
        self.assertAlmostEqual(logic.time_to_empty(70.0, 1000.0, 100.0, 10.0, 20.0), 3 * 3600)
        self.assertAlmostEqual(
            logic.time_to_empty(70.0, 1000.0, 100.0, 10.0, 0.2, 50.0), 3 * 3600
        )  # out of step
        self.assertAlmostEqual(
            logic.time_to_empty(70.0, 1000.0, 100.0, 10.0, -20.0, 50.0), 3 * 3600
        )  # wrong sign
        self.assertAlmostEqual(logic.time_to_empty(60.0, 1024.0, 100.0, 0.0), 3 * 3600)  # nominal 51.2 V

    def test_none_unless_discharging_above_the_cut_off(self):
        self.assertIsNone(logic.time_to_empty(70.0, -1000.0, 100.0, 10.0, -20.0))  # charging
        self.assertIsNone(logic.time_to_empty(70.0, 5.0, 100.0, 10.0))  # idle
        self.assertIsNone(logic.time_to_empty(10.0, 500.0, 100.0, 10.0))  # at the cut-off
        self.assertIsNone(logic.time_to_empty(None, 500.0, 100.0, 10.0))
        self.assertIsNone(logic.time_to_empty(70.0, None, 100.0, 10.0))
        self.assertIsNone(logic.time_to_empty(70.0, 500.0, None, 10.0))


class DeviceReadingsTest(unittest.TestCase):
    def test_matches_the_single_value_functions(self):
        with_load = deye()
        with_load["deviceDataList"][0]["dataList"] += [
            {"key": "SOC", "value": "87", "unit": "%"},
            {"key": "UPSLoadPower", "value": "640", "unit": "W"},
            {"key": "BatteryPower", "value": "-1200", "unit": "W"},
            {"key": "GridRelayStatus", "value": "Pull-in", "unit": ""},
            {"key": "BatteryVoltage", "value": "56.39", "unit": "V"},
            {"key": "TotalGridPower", "value": "1840", "unit": "W"},
            {"key": "GridCurrentL1L2", "value": "8.12", "unit": "A"},
            {"key": "BatteryRatedCapacity", "value": "100", "unit": "Ah"},
            {"key": "BatteryCurrent", "value": "-21.3", "unit": "A"},
        ]
        responses = [
            with_load,
            deye(),
            deye(voltage="n/a"),
            deye(collected=NOW - 3600),
            deye(state=2),
            deye(sn="other"),
            {"success": False, "msg": "busy"},
            None,
        ]
        for data in responses:
            reading = logic.device_readings(data, SN, NOW)
            self.assertEqual(reading.voltage, logic.grid_voltage(data, SN, NOW))
            self.assertEqual(reading.soc, logic.battery_soc(data, SN, NOW))
            self.assertEqual(reading.load, logic.backup_load(data, SN, NOW))
            self.assertEqual(reading.battery, logic.battery_power(data, SN, NOW))
            self.assertEqual(reading.relay, logic.grid_relay(data, SN, NOW))
            self.assertEqual(reading.grid_power, logic.grid_power(data, SN, NOW))
            self.assertEqual(reading.problem, logic.reading_problem(data, SN, NOW))
        expected = logic.Reading(
            223.2,
            87.0,
            640.0,
            -1200.0,
            "Pull-in",
            None,
            data_age=60,
            battery_voltage=56.39,
            grid_power=1840.0,
            grid_current=8.12,
            battery_capacity_ah=100.0,
            battery_current=-21.3,
            uploaded=NOW - 60,
        )
        self.assertEqual(logic.device_readings(with_load, SN, NOW), expected)


if __name__ == "__main__":
    unittest.main()
