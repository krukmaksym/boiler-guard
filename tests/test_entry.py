"""entry.py's state transitions, with the Workers runtime (js, pyodide, workers)
replaced by small stubs and KV by a dict. Deye and Shelly are faked per test."""

import json
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _stub_runtime():
    js = types.ModuleType("js")
    js.AbortSignal = types.SimpleNamespace(timeout=lambda ms: None)
    js.Object = types.SimpleNamespace(fromEntries=dict)
    pyodide = types.ModuleType("pyodide")
    ffi = types.ModuleType("pyodide.ffi")
    ffi.to_js = lambda value, dict_converter=None: value
    pyodide.ffi = ffi
    workers = types.ModuleType("workers")

    class WorkerEntrypoint:
        def __init__(self, ctx=None, env=None):
            self.ctx, self.env = ctx, env

    class DurableObject:
        def __init__(self, ctx=None, env=None):
            self.ctx, self.env = ctx, env

    async def fetch(*args, **kwargs):
        raise AssertionError("tests must not reach the network")

    workers.WorkerEntrypoint = WorkerEntrypoint
    workers.DurableObject = DurableObject
    workers.Response = lambda body, status=200: (status, body)
    workers.fetch = fetch
    for name, module in {"js": js, "pyodide": pyodide, "pyodide.ffi": ffi, "workers": workers}.items():
        sys.modules.setdefault(name, module)


_stub_runtime()

import bot  # noqa: E402
import entry  # noqa: E402
import logic  # noqa: E402

SECRETS = {name: f"test-{name.lower()}" for name in entry.REQUIRED_SECRETS}
SECRETS["SHELLY_HOST"] = "shelly-1-eu.shelly.cloud"
# The voltage thresholds have no fallback in code, so every test Worker sets them.
VOLTS = {"OFF_VOLTAGE": "205", "ON_VOLTAGE": "210", "HIGH_ON_VOLTAGE": "255", "HIGH_OFF_VOLTAGE": "265"}


class FakeKV:
    def __init__(self, data=None):
        self.data = dict(data or {})

    async def get(self, key):
        return self.data.get(key)

    async def put(self, key, value, options=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


class FakeStorage(FakeKV):
    """A Durable Object's ctx.storage: same get/put/delete, any value type."""


class FakeNamespace:
    """A Durable Object namespace binding running the real PlugState on FakeStorage."""

    def __init__(self, data=None, kv=None, migrated=True):
        self.data = dict(data or {})
        if migrated:
            self.data[entry.MIGRATED_KEY] = "1"
        ctx = types.SimpleNamespace(storage=FakeStorage())
        ctx.storage.data = self.data
        self.object = entry.PlugState(ctx, types.SimpleNamespace(STATE=kv))
        self.names = []

    def idFromName(self, name):  # noqa: N802 - the Workers API name
        self.names.append(name)
        return name

    def get(self, object_id):
        return self.object


def split_state(state):
    """(KV data, plug state data) from one dict of initial values."""
    state = dict(state or {})
    plug = {key: state.pop(key) for key in list(state) if key in entry.PLUG_KEYS}
    return state, plug


def shelly_status(output, power=None, energy=None):
    switch = {"output": output}
    if power is not None:
        switch["apower"] = power
    if energy is not None:
        switch["aenergy"] = {"total": energy}
    return {"id": SECRETS["DEVICE_ID"], "gen": "G3", "online": 1, "status": {"switch:0": switch}}


class EntryTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sleep = mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock())
        sleep.start()
        self.addCleanup(sleep.stop)
        entry.MEMO.clear()

    def worker(self, state=None, prod_state=None, plug=logic.OFF, voltage=230.0):
        kv_data, plug_data = split_state(state)
        env = types.SimpleNamespace(STATE=FakeKV(kv_data), SHELLY_CHANNEL="0", **SECRETS, **VOLTS)
        env.PLUG = FakeNamespace(plug_data, kv=env.STATE)
        if prod_state is not None:
            env.PROD_PLUG = FakeNamespace(prod_state)
        worker = entry.Default(None, env)
        worker.plug_data = env.PLUG.data  # the plug state, for assertions
        self.switched = []
        self.plug = plug
        self.power, self.energy = None, None  # what the fake Shelly reports (W, Wh)

        async def read(secrets):
            return shelly_status(self.plug == logic.ON, self.power, self.energy)

        async def switch(secrets, channel, turn):
            self.switched.append(turn)
            self.plug = turn

        worker.shelly_status, worker.shelly_switch = read, switch
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(voltage, soc=80.0, load=0.0))
        return worker


def no_shelly(worker):
    """Replace both Shelly calls with mocks, for asserting that neither is made."""
    worker.shelly_status, worker.shelly_switch = mock.AsyncMock(), mock.AsyncMock()


def assert_no_shelly(worker):
    worker.shelly_status.assert_not_awaited()
    worker.shelly_switch.assert_not_awaited()


class ManualOnTest(EntryTestCase):
    async def held_with_grid_then_on_while_blind(self):
        """⛔ with grid present (no grid transition), then ✅ while Deye has no fresh data."""
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        await worker.apply_control(logic.OFF, {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)
        reply = await worker.apply_control(logic.ON, {"voltage": None})
        self.assertEqual(reply, bot.AUTO_WAIT_MESSAGE)
        self.assertNotIn(entry.MODE_KEY, worker.plug_data)
        self.assertEqual(self.switched, [logic.OFF])
        self.switched.clear()
        return worker

    async def test_on_without_fresh_data_lets_the_next_run_switch_on(self):
        worker = await self.held_with_grid_then_on_while_blind()
        outbox = []
        await worker.check({}, outbox, {})  # next cron run: fresh reading, grid present
        self.assertEqual(self.switched, [logic.ON])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual([m for m in outbox if m], [])  # grid didn't change: nothing to announce

    async def test_a_failed_switch_on_after_the_hold_is_reported_once(self):
        worker = await self.held_with_grid_then_on_while_blind()
        offline = mock.AsyncMock(return_value={"id": SECRETS["DEVICE_ID"], "online": 0})
        worker.shelly_status, state, outbox = offline, {}, []
        await worker.check(state, outbox, {})
        await worker.check(state, outbox, {})
        self.assertEqual([m for m in outbox if m], [entry.notify.RESUME_FAILED_MESSAGE])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)  # retried

        back = self.worker(plug=logic.OFF)  # Shelly is back
        worker.shelly_status, worker.shelly_switch = back.shelly_status, back.shelly_switch
        await worker.check(state, outbox, {})
        self.assertNotIn("switch_failed", state)

    async def test_grid_lost_after_that_is_still_announced(self):
        worker = await self.held_with_grid_then_on_while_blind()
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(0.0, soc=80.0, load=0.0))  # grid gone
        outbox = []
        await worker.check({}, outbox, {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertEqual(len([m for m in outbox if m and "Зникло світло" in m]), 1)

    async def test_hold_keeps_the_plug_off_without_polling_shelly(self):
        worker = self.worker({entry.MODE_KEY: logic.OFF, entry.DESIRED_KEY: entry.HELD_ON})
        no_shelly(worker)
        await worker.check({}, [], {})
        assert_no_shelly(worker)

    async def test_on_on_battery_keeps_the_off_desired_state(self):
        worker = self.worker({entry.MODE_KEY: logic.OFF, entry.DESIRED_KEY: logic.OFF})
        await worker.apply_control(logic.ON, {"voltage": 150.0, "desired": logic.OFF})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.OFF)
        self.assertEqual(self.switched, [])

    async def test_on_with_grid_switches_on(self):
        worker = self.worker({entry.MODE_KEY: logic.OFF, entry.DESIRED_KEY: entry.HELD_ON})
        reply = await worker.apply_control(logic.ON, {"voltage": 230.0, "desired": logic.ON})
        self.assertEqual(self.switched, [logic.ON])
        self.assertTrue(reply.startswith("🔌 Бойлер увімкнено."))

    async def test_off_holds_and_the_cron_keeps_it_off(self):
        worker = self.worker(plug=logic.ON)
        await worker.apply_control(logic.OFF, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(worker.plug_data[entry.MODE_KEY], logic.OFF)
        self.switched.clear()
        worker.plug_data[entry.DESIRED_KEY] = logic.OFF  # grid was gone, now it's back
        outbox = []
        await worker.check({}, outbox, {})
        self.assertEqual(self.switched, [])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)
        self.assertTrue(any(m and "вимкнули вручну" in m for m in outbox))


class ProductionHoldTest(EntryTestCase):
    async def test_test_worker_never_switches_on_against_the_production_hold(self):
        worker = self.worker(prod_state={entry.MODE_KEY: logic.OFF})
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [])
        reply = await worker.apply_control(logic.ON, {"voltage": 230.0, "desired": logic.ON})
        self.assertEqual(reply, bot.PROD_HOLD_MESSAGE)
        self.assertEqual(self.switched, [])

    async def test_a_switch_on_racing_the_production_hold_is_undone(self):
        # The test Worker switched on just before production's ⛔ landed.
        worker = self.worker(
            {entry.DESIRED_KEY: logic.ON}, prod_state={entry.MODE_KEY: logic.OFF}, plug=logic.ON
        )
        await worker.check({}, [], {})  # grid unchanged: only the hold enforcement runs
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)

    async def test_the_production_hold_does_not_poll_shelly_every_minute(self):
        state = {entry.DESIRED_KEY: entry.HELD_ON}
        worker = self.worker(state, prod_state={entry.MODE_KEY: logic.OFF})
        no_shelly(worker)
        await worker.check({}, [], {})
        assert_no_shelly(worker)

    async def test_without_a_production_hold_it_switches_on(self):
        worker = self.worker(prod_state={})
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.ON])


class VoltageCooldownTest(EntryTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        clock = mock.patch.object(entry.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def at(self, worker, voltage, minutes):
        self.now = 1_800_000_000.0 + minutes * 60
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(voltage, soc=80.0, load=0.0))

    async def fill(self, worker, voltage, first, last, state=None, outbox=None):
        """A reading every minute from first to last, as the cron gives one: the wait
        restarts after a gap between uploads."""
        for minute in range(first, last + 1):
            self.at(worker, voltage, minute)
            await worker.check({} if state is None else state, [] if outbox is None else outbox, {})

    async def low_voltage_off(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=190.0)
        outbox = []
        await worker.check({}, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertIn("протримається 10 хв", [m for m in outbox if m][0])
        return worker

    async def test_switches_on_only_after_the_voltage_stays_in_range(self):
        worker = await self.low_voltage_off()
        for minute in range(1, 11):
            self.at(worker, 230.0, minute)
            await worker.check({}, [], {})
            self.assertEqual(self.switched, [logic.OFF])  # still waiting
        self.at(worker, 230.0, 11)  # 10 min after it came back
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertNotIn(entry.ON_PENDING_KEY, worker.plug_data)

    async def test_a_dip_during_the_wait_restarts_it(self):
        worker = await self.low_voltage_off()
        self.at(worker, 230.0, 1)
        await worker.check({}, [], {})
        self.at(worker, 207.0, 6)  # in the dead band: not back in range
        await worker.check({}, [], {})
        self.assertNotIn(entry.ON_PENDING_KEY, worker.plug_data)
        await self.fill(worker, 230.0, 7, 15)
        self.at(worker, 230.0, 16)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF])
        self.at(worker, 230.0, 17)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_high_voltage_switches_off_and_waits_too(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=268.0)
        outbox = []
        await worker.check({}, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertIn("Висока напруга", [m for m in outbox if m][0])
        self.at(worker, 245.0, 1)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF])

    async def test_grid_lost_waits_too(self):
        """A short outage and reconnect would flap the boiler just like low voltage."""
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=6.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertIn("протримається 10 хв", outbox[-1])
        self.at(worker, 221.0, 1)
        await worker.check(state, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(  # announced as soon as the grid is back, not after the wait
            outbox[-1],
            "✅ Світло повернулося (мережа 221 В). Світла не було 1 хв. "
            "Бойлер увімкнеться за 10 хв, якщо напруга буде стабільною.",
        )
        sent = len([m for m in outbox if m])
        await self.fill(worker, 221.0, 2, 10, state, outbox)
        self.assertEqual(len([m for m in outbox if m]), sent)  # nothing during the wait
        self.at(worker, 221.0, 11)
        await worker.check(state, outbox, {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])
        self.assertEqual(outbox[-1], "🔥 Бойлер знову увімкнено: напруга стабільна вже 10 хв.")

    async def test_grid_lost_again_during_the_wait_is_announced_once(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 225.0, 1)
        await worker.check(state, outbox, {})  # "back"
        self.at(worker, 0.0, 3)
        await worker.check(state, outbox, {})
        self.assertEqual(outbox[-1], "⚡️ Світло знову зникло (мережа 0 В). Бойлер лишається вимкненим.")
        self.at(worker, 0.0, 4)
        await worker.check(state, outbox, {})
        self.assertEqual(len([m for m in outbox if m and "знову зникло" in m]), 1)  # once
        self.at(worker, 225.0, 30)
        await worker.check(state, outbox, {})
        self.assertIn("Світла не було 27 хв", outbox[-1])  # since it went away again

    async def test_inverter_off_grid_again_during_the_wait_is_announced_once(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 230.0, 1)
        await worker.check(state, outbox, {})  # "back"
        for minute in (3, 4):
            self.now = 1_800_000_000.0 + minute * 60
            worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(240.0, relay="Break"))
            await worker.check(state, outbox, {})
        relay = [m for m in outbox if m and "знову відключився" in m]
        self.assertEqual(len(relay), 1)
        self.assertIn("протримається 10 хв", relay[0])
        self.at(worker, 230.0, 20)  # relay back ("Pull-in" implied by no relay key)
        await worker.check(state, outbox, {})
        self.assertIn(
            "✅ Інвертор знову підключився до мережі (230.0 В). Відключення тривало 17 хв.", outbox[-1]
        )
        self.assertEqual(self.switched, [logic.OFF])  # still waiting for the cooldown

    async def test_grid_back_at_low_voltage_after_an_outage(self):
        """What happened on 2026-11-05: an outage at 19:02, the grid back at low voltage
        for hours, 210 V only at 23:50. The outage must not be counted as 4 h 48 min."""
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})  # 19:02 outage
        self.at(worker, 196.0, 130)  # back at 196 V after 2 h 10 min
        await worker.check(state, outbox, {})
        self.assertEqual(
            outbox[-1],
            "💡 Світло повернулося (мережа 196 В), але напруга низька для бойлера. "
            "Світла не було 2 год 10 хв. Бойлер увімкнеться, коли напруга підніметься до 210 В "
            "і протримається 10 хв.",
        )
        sent = len([m for m in outbox if m])
        for minute, volts in ((140, 201.0), (200, 207.0)):  # still low or in the dead band
            self.at(worker, volts, minute)
            await worker.check(state, outbox, {})
        self.assertEqual(len([m for m in outbox if m]), sent)  # said once
        self.at(worker, 212.0, 288)  # 210 V+ at last
        await worker.check(state, outbox, {})
        self.assertIn(
            "✅ Напруга в мережі відновилася (212.0 В). Низька напруга трималася 2 год 38 хв.", outbox[-1]
        )
        await self.fill(worker, 214.0, 289, 297, state, outbox)
        self.at(worker, 216.0, 298)
        await worker.check(state, outbox, {})
        self.assertEqual(outbox[-1], "🔥 Бойлер знову увімкнено: напруга стабільна вже 10 хв.")

    async def test_grid_lost_again_after_back_at_low_voltage_is_announced(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 196.0, 10)
        await worker.check(state, outbox, {})
        self.at(worker, 0.0, 20)
        await worker.check(state, outbox, {})
        self.assertIn("Світло знову зникло", outbox[-1])
        self.at(worker, 225.0, 30)
        await worker.check(state, outbox, {})
        self.assertIn("✅ Світло повернулося (мережа 225 В). Світла не було 10 хв.", outbox[-1])

    async def test_a_dip_below_on_after_back_stays_silent(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 230.0, 5)
        await worker.check(state, outbox, {})  # "back"
        sent = len([m for m in outbox if m])
        self.at(worker, 207.0, 7)  # dead band: the wait restarts
        await worker.check(state, outbox, {})
        self.assertEqual(len([m for m in outbox if m]), sent)

    async def test_the_status_says_when_the_wait_is_over(self):
        worker = await self.low_voltage_off()
        await self.fill(worker, 230.0, 1, 10)
        self.at(worker, 230.0, 11.5)  # an upload at 11 min: the wait is over, the next run switches on
        upload = 1_800_000_000.0 + 11 * 60
        snapshot = await worker.status_snapshot({"voltage": 230.0, "desired": logic.ON, "uploaded": upload})
        self.assertEqual(snapshot["wait_seconds"], 0)

    async def test_a_voltage_dip_during_the_wait_is_silent(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=190.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 230.0, 1)
        await worker.check(state, outbox, {})
        self.assertIn("✅ Напруга в мережі відновилася (230.0 В)", outbox[-1])
        sent = len([m for m in outbox if m])
        self.at(worker, 200.0, 4)  # dips again: the wait restarts, no message
        await worker.check(state, outbox, {})
        self.at(worker, 230.0, 5)
        await worker.check(state, outbox, {})
        self.assertEqual(len([m for m in outbox if m]), sent)

    async def test_back_while_held_says_it_stays_off(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON, entry.MODE_KEY: logic.OFF}, voltage=0.0)
        state, outbox = {}, []
        await worker.check(state, outbox, {})
        self.at(worker, 230.0, 1)
        await worker.check(state, outbox, {})
        self.assertIn("Бойлер лишається вимкненим: його вимкнули вручну.", outbox[-1])
        await self.fill(worker, 230.0, 2, 10, state, outbox)
        self.at(worker, 230.0, 11)
        outbox.clear()
        await worker.check(state, outbox, {})
        self.assertEqual([m for m in outbox if m], [])  # nothing new to say
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)

    async def test_an_old_plain_off_gets_the_cooldown(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF, voltage=0.0)
        await worker.check({}, [], {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    async def test_grid_back_but_too_low_after_an_outage_waits(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF, voltage=190.0)
        await worker.check({}, [], {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.at(worker, 230.0, 1)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [])

    async def test_an_open_grid_relay_switches_off_and_waits(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(240.0, relay="Break"))
        outbox = []
        await worker.check({}, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertIn("Інвертор відключився від мережі", outbox[-1])
        self.at(worker, 240.0, 1)  # relay closed again (the default reading has no relay)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF])  # cooldown
        await self.fill(worker, 240.0, 2, 10)
        self.at(worker, 240.0, 11)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_admin_on_while_off_grid_says_so(self):
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF, entry.MODE_KEY: logic.OFF})
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(240.0, relay="Break"))
        reply = await worker.apply_control(logic.ON, {})
        self.assertEqual(reply, bot.AUTO_WAIT_OFF_GRID_MESSAGE)
        self.assertEqual(self.switched, [])

    async def test_status_shows_the_battery_current(self):
        worker = self.worker()
        run = {"voltage": 230.0, "load": 1930.0, "battery_voltage": 53.0}
        snapshot = await worker.status_snapshot(run)
        self.assertAlmostEqual(snapshot["load_amps"], 1930 / 53 / 0.95)

    async def test_status_takes_everything_from_deye(self):
        worker = self.worker()
        run = {"voltage": 215.2, "soc": 93.0, "battery": -1036.0, "grid_power": 1173.0}
        run.update(grid_current=5.54, battery_capacity_ah=100.0, battery_current=-19.09)
        snapshot = await worker.status_snapshot(run)
        self.assertEqual(snapshot["grid_power"], 1173.0)
        self.assertEqual(snapshot["grid_current"], 5.54)
        self.assertAlmostEqual(snapshot["full_seconds"], 7 / 19.09 * 3600)  # 7 Ah at 19.09 A: ~22 min
        del run["battery_capacity_ah"]  # Deye doesn't report it: no estimate
        self.assertIsNone((await worker.status_snapshot(run))["full_seconds"])

    async def test_status_time_to_the_shutdown_charge(self):
        worker = self.worker()
        run = {"voltage": 0.0, "soc": 70.0, "battery": 1000.0, "battery_capacity_ah": 100.0}
        run["battery_current"] = 20.0
        snapshot = await worker.status_snapshot(run)
        self.assertEqual(snapshot["empty_percent"], 10)  # the default
        self.assertAlmostEqual(snapshot["empty_seconds"], 3 * 3600)  # 60 Ah at 20 A
        worker.env.BATTERY_EMPTY_PERCENT = "40"
        self.assertAlmostEqual((await worker.status_snapshot(run))["empty_seconds"], 1.5 * 3600)
        for bad in ("12.5", "100", "-1", "20%"):
            worker.env.BATTERY_EMPTY_PERCENT = bad
            with mock.patch.object(entry, "log") as logged:
                self.assertEqual((await worker.status_snapshot(run))["empty_percent"], 10)
            self.assertIn(repr(bad), logged.call_args.args[0])

    async def test_no_time_to_the_shutdown_charge_on_grid(self):
        worker = self.worker()
        run = {"voltage": 230.0, "soc": 70.0, "battery": 1000.0, "battery_capacity_ah": 100.0}
        self.assertIsNone((await worker.status_snapshot(run))["empty_seconds"])  # Deye stops at "Low Batt"
        run["grid_power"] = 0.0  # nothing drawn, relay unknown: no guess, the battery may cover the house
        self.assertIsNone((await worker.status_snapshot(run))["empty_seconds"])
        run["relay"] = "Break"  # grid present, but the inverter has disconnected from it
        self.assertAlmostEqual(
            (await worker.status_snapshot(run))["empty_seconds"], 60 / (1000 / 51.2) * 3600
        )

    async def test_refused_on_in_the_dead_band_names_the_threshold(self):
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF})
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(209.0, relay="Pull-in"))
        reply = await worker.apply_control(logic.ON, {})
        self.assertIn("нижча за поріг увімкнення бойлера (210 В)", reply)
        self.assertIn("підніметься до 210 В і протримається 10 хв.", reply)
        worker.env.ON_VOLTAGE = "212"
        reply = await worker.apply_control(logic.ON, {})
        self.assertIn("(212 В)", reply)  # follows the configured threshold

    async def test_no_cooldown_when_set_to_zero(self):
        worker = await self.low_voltage_off()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "0"
        self.at(worker, 230.0, 1)
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_admin_on_ends_the_wait(self):
        worker = await self.low_voltage_off()
        self.at(worker, 230.0, 1)
        run = {}
        await worker.check({}, [], run)
        await worker.apply_control(logic.ON, run)
        self.assertEqual(self.switched, [logic.OFF, logic.ON])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertNotIn(entry.ON_PENDING_KEY, worker.plug_data)

    async def test_switch_on_message_counts_on_this_clock_with_late_data(self):
        worker = await self.low_voltage_off()
        outbox = []
        for minute in range(1, 12):  # every reading 5 minutes late
            self.now = 1_800_000_000.0 + minute * 60
            late = logic.Reading(230.0, data_age=300, uploaded=self.now - 300)
            worker.deye_reading = mock.AsyncMock(return_value=late)
            await worker.check({}, outbox, {})
        self.assertEqual(self.switched, [logic.OFF, logic.ON])
        # Back in range on arrival at minute 1, on at minute 11: 10 min, not 15.
        self.assertIn("стабільна вже 10 хв", [m for m in outbox if m][-1])

    async def upload_at(self, worker, minute, upload):
        """A run at `minute` served an in-range upload made at `upload` (epoch s)."""
        self.now = 1_800_000_000.0 + minute * 60
        reading = logic.Reading(230.0, data_age=self.now - upload, uploaded=upload)
        worker.deye_reading = mock.AsyncMock(return_value=reading)
        await worker.check({}, [], {})

    async def test_a_logger_clock_ahead_of_this_one_still_counts(self):
        # Uploads stamped 2 min ahead and served 40 s late: every data age is -80 s.
        worker = await self.low_voltage_off()
        for minute in range(1, 12):
            await self.upload_at(worker, minute, 1_800_000_000.0 + minute * 60 + 80)
        self.assertEqual(self.switched, [logic.OFF, logic.ON])  # 10 uploads 60 s apart: 600 s

    async def test_an_upload_time_glitch_is_dropped_when_the_uploads_fall_back(self):
        worker = await self.low_voltage_off()
        base = 1_800_000_000.0
        for minute in (1, 2):
            await self.upload_at(worker, minute, base + minute * 60)
        with mock.patch.object(entry, "log") as logged:
            await self.upload_at(worker, 3, base + 3 * 60 + 300)  # stamped 300 s ahead
        self.assertIn(
            "upload time jumped 360s; waiting for the next upload to confirm it",
            [call.args[0] for call in logged.call_args_list],
        )
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.counted), (base + 120, 60.0))
        self.assertEqual(pending.suspect, base + 3 * 60 + 300)  # held, not counted yet
        # The next real upload is behind it, so it was a glitch: the count goes on from
        # the trusted uploads, not from the glitch or an upload already counted.
        with mock.patch.object(entry, "log") as logged:
            await self.upload_at(worker, 4, base + 4 * 60)
        self.assertIn(
            "the upload time fell back 240s; ignoring the jump",
            [call.args[0] for call in logged.call_args_list],
        )
        dropped = await worker.pending_state()
        self.assertEqual(
            (dropped.last, dropped.counted, dropped.suspect),
            (base + 240, 60.0 + logic.COOLDOWN_COUNTED_STEP_SECONDS, 0.0),
        )
        # A real jump past MAX_DATA_AGE_SECONDS (uploads missing until minute 13, then on
        # time) starts the count again, but only once the next upload confirms the stream
        # kept moving.
        far = base + 13 * 60
        await self.upload_at(worker, 13, far)
        self.assertEqual(logic.parse_pending(worker.plug_data[entry.ON_PENDING_KEY]).counted, dropped.counted)
        await self.upload_at(worker, 14, far + 60)
        restarted = await worker.pending_state()
        # The count starts at the real upload that jumped, not at the one that confirmed
        # it: the first gap after the restart counts too.
        self.assertEqual((restarted.first, restarted.last, restarted.counted), (far, far + 60, 60.0))

    async def test_a_future_stamped_upload_does_not_stall_the_wait(self):
        """Deye's own clock can glitch within MAX_DATA_AGE_SECONDS; the uploads fall back
        behind the glitched stamp, so it is dropped and the count goes on instead of
        waiting for this clock to catch up."""
        worker = await self.low_voltage_off()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "300"
        del worker.deye_reading  # the real Deye path
        base = 1_800_000_000.0

        async def latest(secrets, force=False):
            ahead = 300 if self.now - base == 180 else 0  # one upload stamped 5 min ahead
            return {
                "success": True,
                "deviceDataList": [
                    {
                        "deviceSn": SECRETS["INVERTER_SN"],
                        "deviceState": 1,
                        "collectionTime": int(self.now - 30 + ahead),
                        "dataList": [{"key": "GridVoltageL1L2", "value": "230"}],
                    }
                ],
            }

        worker.deye_latest = latest
        switched_at = None
        for minute in range(1, 13):
            self.now = base + minute * 60
            await worker.check({}, [], {})
            if switched_at is None and logic.ON in self.switched:
                switched_at = minute
        self.assertEqual(switched_at, 7)  # one run to drop the glitch, not a stall
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_reading_the_same_future_stamp_again_does_not_satisfy_the_wait(self):
        """After a glitch Deye can stop uploading while returning the same future-stamped
        reading; it must not count as a new upload on every run."""
        worker = await self.low_voltage_off()
        del worker.deye_reading  # the real Deye path
        base = 1_800_000_000.0
        glitched = base + 3 * 60 + 300

        async def latest(secrets, force=False):
            uploaded = glitched if self.now - base >= 180 else self.now - 30
            return {
                "success": True,
                "deviceDataList": [
                    {
                        "deviceSn": SECRETS["INVERTER_SN"],
                        "deviceState": 1,
                        "collectionTime": int(uploaded),
                        "dataList": [{"key": "GridVoltageL1L2", "value": "230"}],
                    }
                ],
            }

        worker.deye_latest = latest
        for minute in range(1, 16):
            self.now = base + minute * 60
            await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF])  # one reading can't complete the wait
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.counted), (base + 90, 60.0))
        self.assertEqual(pending.suspect, glitched)

    async def test_a_glitch_and_an_old_upload_never_satisfy_the_wait(self):
        """Deye can alternate a stamped-ahead record with one it already served; neither
        is a new upload, so the wait must not move."""
        worker = await self.low_voltage_off()
        base = 1_800_000_000.0
        await self.upload_at(worker, 1, base + 60)  # the wait starts on a real upload
        for minute in range(2, 20):
            await self.upload_at(worker, minute, base + 480)  # stamped well ahead
            await self.upload_at(worker, minute, base + 60)  # already counted
        self.assertEqual(self.switched, [logic.OFF])
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.counted, pending.suspect), (base + 60, 0.0, 0.0))

    async def test_a_glitch_hidden_by_late_data_does_not_stall_the_wait(self):
        """Deye's data runs ~330 s late, so a stamp 300 s ahead is still behind this clock
        and the next real upload is behind it; the wait must go on, not stall."""
        worker = await self.low_voltage_off()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "300"
        base = 1_800_000_000.0
        switched_at = None
        for minute in range(1, 11):
            stamp = base + minute * 60 - 330
            if minute == 3:
                stamp += 300  # still 30 s behind the Worker clock
            await self.upload_at(worker, minute, stamp)
            if switched_at is None and logic.ON in self.switched:
                switched_at = minute
        self.assertEqual(switched_at, 7)  # the glitch costs one run, not the ~280 s stall
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_a_glitch_on_the_first_upload_does_not_stall_the_wait(self):
        """The first upload of a wait is trusted without a check; when the uploads behind
        it are real, the count moves to them instead of waiting for this clock."""
        worker = await self.low_voltage_off()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "300"
        base = 1_800_000_000.0
        switched_at = None
        for minute in range(1, 13):
            stamp = base + minute * 60 - 30
            if minute == 1:
                stamp += 300  # the wait's first upload is stamped 5 min ahead
            await self.upload_at(worker, minute, stamp)
            if switched_at is None and logic.ON in self.switched:
                switched_at = minute
        self.assertEqual(switched_at, 7)  # one run to drop the glitch, not a ~280 s stall
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_a_record_from_before_the_dip_cannot_start_the_count_early(self):
        """Deye can re-serve an in-range upload from before the dip right after the wait
        starts. It is no glitched first stamp, so the count must not move back to it."""
        worker = await self.low_voltage_off()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "300"
        base = 1_800_000_000.0
        switched_at = None
        # Runs every 70 s; the uploads keep coming every 70 s as well. The second run
        # serves a record from before the dip instead of the next upload.
        for run, upload in enumerate((40, -30, 110, 180, 250, 320, 390, 460), start=1):
            self.now = base + run * 70
            reading = logic.Reading(230.0, data_age=self.now - base - upload, uploaded=base + upload)
            worker.deye_reading = mock.AsyncMock(return_value=reading)
            await worker.check({}, [], {})
            if switched_at is None and logic.ON in self.switched:
                switched_at = run
        self.assertEqual(switched_at, 7)  # the pre-dip record counts for nothing
        self.assertEqual(self.switched, [logic.OFF, logic.ON])

    async def test_a_dropped_glitch_in_a_six_field_wait_is_removed(self):
        worker = await self.low_voltage_off()
        base = 1_800_000_000.0
        # As the first build of this branch saved it: five fields plus the held glitch.
        worker.plug_data[entry.ON_PENDING_KEY] = f"{base}|{base + 60}|60.0|{base}|{base}|{base + 480}"
        await self.upload_at(worker, 2, base + 60)  # the uploads fall back behind the glitch
        self.assertEqual(worker.plug_data[entry.ON_PENDING_KEY], f"{base}|{base + 60}|60.0|{base}|{base}")
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.counted, pending.suspect), (base + 60, 60.0, 0.0))

    async def test_a_held_jump_does_not_outlive_its_wait_across_a_rollback(self):
        """A rollback to main clears only the five-field wait, leaving a held jump in its
        own key; the next wait must start clean, not inherit it."""
        worker = await self.low_voltage_off()
        base = 1_800_000_000.0
        worker.plug_data.pop(entry.ON_PENDING_KEY, None)
        worker.plug_data[entry.ON_SUSPECT_KEY] = f"{base + 480}|{base}"
        await self.upload_at(worker, 1, base + 60)
        self.assertNotIn(entry.ON_SUSPECT_KEY, worker.plug_data)
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.suspect), (base + 60, 0.0))

    async def test_a_held_jump_from_an_earlier_wait_is_not_attached(self):
        """When main started the new wait before this version was redeployed, the old
        jump is still there; it was first seen before this wait arrived, so it isn't its."""
        worker = await self.low_voltage_off()
        base = 1_800_000_000.0
        arrived = base + 60
        worker.plug_data[entry.ON_PENDING_KEY] = f"{arrived}|{arrived}|0.0|{arrived}|{arrived}"
        worker.plug_data[entry.ON_SUSPECT_KEY] = f"{base + 480}|{base}"
        pending = await worker.pending_state()
        self.assertEqual((pending.last, pending.suspect), (arrived, 0.0))

    async def test_a_dip_without_a_wait_does_not_touch_the_held_key(self):
        """clear_on_pending runs every minute of a long low-voltage spell; only the run
        that ends a real wait should ask the Durable Object to delete a held jump."""
        worker = await self.low_voltage_off()
        await self.upload_at(worker, 1, 1_800_000_000.0 + 60)  # a wait is in progress
        worker.plug_data[entry.ON_SUSPECT_KEY] = "1800000180.0|1800000060.0"
        delete = mock.AsyncMock(wraps=worker.state_delete)
        with mock.patch.object(worker, "state_delete", delete):
            self.at(worker, 207.0, 2)  # the dip ends the wait
            await worker.check({}, [], {})
            self.at(worker, 207.0, 3)  # the next run has nothing to clear
            await worker.check({}, [], {})
        # The held jump goes from the Durable Object alone (no KV mirror), once.
        self.assertEqual(
            [call.args[0] for call in delete.call_args_list],
            [entry.ON_PENDING_KEY, entry.ON_PENDING_KEY],
        )
        self.assertNotIn(entry.ON_SUSPECT_KEY, worker.plug_data)

    async def test_a_wait_saved_by_main_is_not_announced_again(self):
        worker = await self.low_voltage_off()
        worker.plug_data[entry.ON_PENDING_KEY] = str(self.now)  # as main saves it
        self.at(worker, 230.0, 1)
        outbox = []
        with mock.patch.object(entry, "log") as logged:
            await worker.check({}, outbox, {})
        self.assertEqual([m for m in outbox if m], [])
        lines = [call.args[0] for call in logged.call_args_list]
        self.assertIn("wait saved by an older version: counting from this upload", lines)
        self.assertFalse([line for line in lines if "inf" in line])
        self.assertEqual(logic.parse_pending(worker.plug_data[entry.ON_PENDING_KEY])[3], 1_800_000_000.0)

    async def test_count_updates_skip_the_kv_mirror(self):
        worker = await self.low_voltage_off()
        await self.fill(worker, 230.0, 1, 4)
        self.assertEqual(logic.parse_pending(worker.plug_data[entry.ON_PENDING_KEY])[2], 180)
        mirrored = logic.parse_pending(worker.env.STATE.data[entry.ON_PENDING_KEY])
        self.assertEqual(mirrored[2], 0)  # written once, when the wait began

    async def test_status_shows_the_wait(self):
        worker = await self.low_voltage_off()
        await self.fill(worker, 230.0, 1, 4)  # in-range uploads from 1 to 4 min
        self.at(worker, 230.0, 4.5)
        snapshot = await worker.status_snapshot({"voltage": 230.0})
        self.assertEqual(snapshot["wait_seconds"], 7 * 60)  # no reading this run: uploads seen so far
        in_range = {"voltage": 230.0, "desired": logic.ON}
        snapshot = await worker.status_snapshot({**in_range, "uploaded": self.now})
        self.assertEqual(snapshot["wait_seconds"], 6.5 * 60)  # this run's newer upload counts too
        snapshot = await worker.status_snapshot({**in_range, "uploaded": self.now - 120})
        self.assertEqual(snapshot["wait_seconds"], 7 * 60)  # an older one adds nothing
        stale = {"voltage": None, "data_age": 0, "uploaded": None, "problem": ("stale", "x")}
        snapshot = await worker.status_snapshot(stale)
        self.assertEqual(snapshot["wait_seconds"], 7 * 60)  # an untrusted reading adds nothing
        dead_band = {"voltage": 207.0, "desired": logic.OFF, "uploaded": self.now}
        snapshot = await worker.status_snapshot(dead_band)
        self.assertIsNone(snapshot["wait_seconds"])  # the next run ends the wait


class PlugStateTest(EntryTestCase):
    async def test_plug_state_lives_in_the_durable_object_not_kv(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=190.0)
        await worker.check({}, [], {})  # low voltage: switch off, cooldown state saved
        await worker.apply_control(logic.OFF, {})  # admin hold + verify window
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertEqual(worker.plug_data[entry.MODE_KEY], logic.OFF)
        self.assertIn(entry.VERIFY_OFF_KEY, worker.plug_data)
        for key in (entry.DESIRED_KEY, entry.MODE_KEY, entry.VERIFY_OFF_KEY):  # mirrored for a rollback
            self.assertEqual(worker.env.STATE.data[key], worker.plug_data[key])
        self.assertEqual(set(worker.env.PLUG.names), {entry.PLUG_OBJECT_NAME})

    async def test_first_call_copies_the_kv_values_once(self):
        kv = FakeKV(
            {
                entry.DESIRED_KEY: entry.HELD_ON,
                entry.MODE_KEY: logic.OFF,
                entry.VERIFY_OFF_KEY: "1",
                entry.TOKEN_KEY: "not-plug-state",
            }
        )
        namespace = FakeNamespace(kv=kv, migrated=False)
        store = namespace.get(namespace.idFromName("plug"))
        self.assertEqual(await store.get_value(entry.DESIRED_KEY), entry.HELD_ON)
        self.assertEqual(await store.get_value(entry.MODE_KEY), logic.OFF)
        self.assertEqual(await store.get_value(entry.VERIFY_OFF_KEY), "1")
        self.assertIn(entry.VERIFY_OFF_KEY + entry.EXPIRES_SUFFIX, namespace.data)  # window restarts
        self.assertNotIn(entry.TOKEN_KEY, namespace.data)
        self.assertEqual(kv.data[entry.DESIRED_KEY], entry.HELD_ON)  # KV kept for a rollback
        await store.put_value(entry.DESIRED_KEY, logic.ON)
        kv.data[entry.DESIRED_KEY] = logic.OFF
        self.assertEqual(await store.get_value(entry.DESIRED_KEY), logic.ON)  # copied only once

    async def test_values_expire_like_kv_ttl(self):
        namespace = FakeNamespace()
        store = namespace.get("plug")
        with mock.patch.object(entry.time, "time", return_value=1000.0):
            await store.put_value(entry.VERIFY_OFF_KEY, "1", 180)
            await store.put_value(entry.DESIRED_KEY, logic.ON)
        with mock.patch.object(entry.time, "time", return_value=1179.0):
            self.assertEqual(await store.get_value(entry.VERIFY_OFF_KEY), "1")
        with mock.patch.object(entry.time, "time", return_value=1180.0):
            self.assertEqual(await store.get_value(entry.VERIFY_OFF_KEY), "")
            self.assertEqual(await store.get_value(entry.DESIRED_KEY), logic.ON)  # no expiry
        self.assertNotIn(entry.VERIFY_OFF_KEY, namespace.data)
        await store.put_value(entry.VERIFY_OFF_KEY, "1")  # a later put without ttl keeps it
        self.assertNotIn(entry.VERIFY_OFF_KEY + entry.EXPIRES_SUFFIX, namespace.data)

    async def test_only_plug_keys_are_accepted(self):
        store = FakeNamespace().get("plug")
        for call in (store.get_value(entry.TOKEN_KEY), store.put_value("anything", "x")):
            with self.assertRaises(ValueError):
                await call

    async def test_kv_mirror_follows_deletes_without_extra_writes(self):
        worker = self.worker({entry.ON_PENDING_KEY: "123"})
        worker.env.STATE.data[entry.ON_PENDING_KEY] = "123"
        await worker.clear_on_pending()
        self.assertNotIn(entry.ON_PENDING_KEY, worker.plug_data)
        self.assertNotIn(entry.ON_PENDING_KEY, worker.env.STATE.data)
        worker.env.STATE.delete = mock.AsyncMock()
        await worker.clear_on_pending()  # nothing to clear: no KV write
        worker.env.STATE.delete.assert_not_awaited()

    async def test_a_failed_kv_mirror_does_not_break_the_run(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        worker.env.STATE.put = mock.AsyncMock(side_effect=OSError("kv down"))
        await worker.check({}, [], {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    async def test_deleting_a_missing_key_writes_nothing(self):
        namespace = FakeNamespace()
        store = namespace.get("plug")
        storage = store.ctx.storage
        storage.delete = mock.AsyncMock()
        self.assertEqual(await store.delete_value(entry.ON_PENDING_KEY), "")
        storage.delete.assert_not_awaited()
        namespace.data[entry.ON_PENDING_KEY] = "123"
        self.assertEqual(await store.delete_value(entry.ON_PENDING_KEY), "123")  # the deleted value
        storage.delete.assert_awaited_once_with(entry.ON_PENDING_KEY)

    async def test_the_migrated_flag_is_read_once(self):
        namespace = FakeNamespace()
        store = namespace.get("plug")
        await store.get_value(entry.DESIRED_KEY)
        del namespace.data[entry.MIGRATED_KEY]  # would re-copy from KV if read again
        await store.get_value(entry.DESIRED_KEY)
        self.assertNotIn(entry.MIGRATED_KEY, namespace.data)

    def losing_reads(self, worker):
        """A store whose writes succeed but whose reads come back empty."""
        worker.env.PLUG.object.get_value = mock.AsyncMock(return_value="")

    async def test_a_store_that_loses_values_fails_loudly(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        self.losing_reads(worker)
        with self.assertRaises(logic.ApiError) as raised:
            await worker.check({}, [], {})
        self.assertIn("plug state not saved", str(raised.exception))
        self.assertEqual(self.switched, [logic.OFF])  # the plug was still switched first
        detail = entry.error_summary(raised.exception)[1]
        self.assertIn("plug state not saved", entry.notify.error_message(detail))

    async def test_a_hold_that_is_not_saved_says_so(self):
        worker = self.worker(plug=logic.ON)
        self.losing_reads(worker)
        self.assertEqual(await worker.apply_control(logic.OFF, {}), bot.STATE_FAILED_MESSAGE)
        self.assertEqual(self.switched, [logic.OFF])

    async def test_a_working_store_reads_back_without_errors(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        await worker.check({}, [], {})
        self.assertEqual(await worker.apply_control(logic.OFF, {}), bot.control_message("off", "off", False))

    async def test_missing_binding_is_a_config_error(self):
        worker = self.worker()
        del worker.env.PLUG
        with self.assertRaises(entry.ConfigError):
            await worker.check({}, [], {})


class UnreadableStoreTest(EntryTestCase):
    """The saved state can't be read (Durable Object down): switching off must still
    work, since it is always safe; switching on waits for the store and the cooldown.
    The first run that reads the store after a failed one asks Shelly whether a
    switch-off happened that the store couldn't save."""

    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        clock = mock.patch.object(entry.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def unreachable_store(self, worker):
        """A store whose reads raise, like a Durable Object that is down."""
        worker.env.PLUG.object.get_value = mock.AsyncMock(side_effect=RuntimeError("Durable Object down"))

    def at(self, worker, minutes, voltage=230.0, relay=None):
        self.now = 1_800_000_000.0 + minutes * 60
        worker.deye_reading = mock.AsyncMock(
            return_value=logic.Reading(voltage, soc=80.0, load=0.0, relay=relay)
        )

    async def step(self, worker, state, minutes, voltage, down, relay=None):
        """One cron run at `minutes` with the store down or up, handled as scheduled()
        does: a failure leaves "error" in the state, a run that succeeds clears it.
        Returns the messages check() queued (not the error alert); self.failed is the
        run's exception, if any."""
        if down:
            self.unreachable_store(worker)
        elif "get_value" in vars(worker.env.PLUG.object):
            del worker.env.PLUG.object.get_value  # the real method answers again
        self.at(worker, minutes, voltage, relay)
        outbox = []
        self.failed = None
        try:
            await worker.check(state, outbox, {})
        except Exception as exc:  # noqa: BLE001 - recorded like scheduled() does
            self.failed = exc
            entry.notify.on_error(state, *entry.error_summary(exc), self.now)
        else:
            entry.notify.on_success(state)
        return [m for m in outbox if m]

    async def switched_on_at(self, worker, state, minutes, voltage=230.0, down=()):
        """Run each minute in `minutes`; the first one after which the plug is on."""
        for minute in minutes:
            await self.step(worker, state, minute, voltage, down=minute in down)
            if self.plug == logic.ON:
                return minute
        return None

    # --- switching off while the store is down ------------------------------

    async def test_grid_loss_switches_off_without_the_saved_state(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        told = await self.step(worker, state, 0, 0.0, down=True)
        self.assertIsInstance(self.failed, RuntimeError)  # the store's own error, one alert signature
        self.assertEqual(self.switched, [logic.OFF])
        self.assertTrue(any("Зникло світло" in m and "Бойлер вимкнено" in m for m in told))
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)  # nothing could be saved

    async def test_the_precautionary_off_is_announced_once_per_outage(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        self.assertTrue(await self.step(worker, state, 0, 0.0, down=True))
        self.assertEqual(await self.step(worker, state, 1, 0.0, down=True), [])  # plug already off

    async def test_relay_break_switches_off_without_the_saved_state(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        told = await self.step(worker, {}, 0, 230.0, down=True, relay="Break")
        self.assertEqual(self.switched, [logic.OFF])
        self.assertTrue(any("Інвертор відключився" in m for m in told))

    async def test_in_range_or_band_never_switches_without_the_saved_state(self):
        for voltage in (230.0, 207.0):  # in range, then the hysteresis band
            worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
            no_shelly(worker)
            await self.step(worker, {}, 0, voltage, down=True)
            self.assertIsInstance(self.failed, RuntimeError)  # the original error stands
            assert_no_shelly(worker)
            self.assertEqual(self.switched, [])

    async def test_a_plug_already_off_is_not_commanded_but_still_raises(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.OFF)
        await self.step(worker, {}, 0, 0.0, down=True)
        self.assertIsInstance(self.failed, RuntimeError)
        self.assertEqual(self.switched, [])  # no control call: already off

    async def test_the_no_data_fail_safe_switches_off_without_the_saved_state(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        self.unreachable_store(worker)
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        state = {"blind_since": self.now - 3600, "blind_notified": True}  # blind past BLIND_OFF_SECONDS
        outbox = []
        with self.assertRaises(RuntimeError):  # the store's own error, one alert signature
            await worker.check(state, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertTrue(any("бойлер вимкнено про всяк випадок" in m for m in outbox if m))

    async def test_shelly_offline_or_failing_is_retried_next_run(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        good = worker.shelly_status
        worker.shelly_status = mock.AsyncMock(return_value={"id": SECRETS["DEVICE_ID"], "online": 0})
        told = await self.step(worker, state, 0, 0.0, down=True)
        self.assertEqual(self.switched, [])
        self.assertTrue(any("не вдалося вимкнути бойлер" in m for m in told))
        worker.shelly_status = mock.AsyncMock(side_effect=logic.ApiError("Shelly down"))
        await self.step(worker, state, 1, 0.0, down=True)
        self.assertEqual(self.switched, [])
        worker.shelly_status = good
        await self.step(worker, state, 2, 0.0, down=True)
        self.assertEqual(self.switched, [logic.OFF])  # retried and switched off

    async def test_the_family_is_told_in_the_chat_when_the_store_is_down(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        self.unreachable_store(worker)
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        sent = []

        async def telegram(method, payload):
            if method == "sendMessage":
                sent.append(payload["text"])
            return True, {"ok": True, "result": []}

        worker.telegram = telegram
        with self.assertRaises(RuntimeError):
            await worker.scheduled(None)
        self.assertEqual(self.switched, [logic.OFF])
        # The clear "boiler switched off" notice reaches the chat, not just the error.
        self.assertTrue(any("Зникло світло" in m and "Бойлер вимкнено" in m for m in sent))
        # ...and the state the next run goes by is saved: the error and the off episode.
        saved = json.loads(worker.env.STATE.data[entry.NOTIFY_KEY])
        self.assertIn("error", saved)
        self.assertIn("off_since", saved)

    async def test_one_error_signature_while_the_voltage_flaps(self):
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, plug=logic.OFF)
        signatures = set()
        for minute, voltage in enumerate((204.0, 206.0, 204.0)):
            await self.step(worker, {}, minute, voltage, down=True)
            signatures.add(entry.error_summary(self.failed)[0])
        self.assertEqual(len(signatures), 1)

    async def test_the_fail_safe_keeps_an_outage_already_told(self):
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, plug=logic.OFF)
        state = {"off_since": self.now - 7200, "blind_since": self.now - 3600, "blind_notified": True}
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        self.unreachable_store(worker)
        outbox = []
        with self.assertRaises(RuntimeError):
            await worker.check(state, outbox, {})
        self.assertEqual([m for m in outbox if m], [])
        self.assertNotIn("blind_off", state)

    # --- the first run that reads the store again ---------------------------

    async def test_recovery_saves_the_cooldown_then_switches_on_after_the_wait(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)
        told = await self.step(worker, state, 10, 230.0, down=False)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertTrue(any("Світло повернулося" in m and "Світла не було 10 хв" in m for m in told))
        self.assertEqual(await self.switched_on_at(worker, state, range(11, 30)), 20)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)

    async def test_recovery_with_an_admin_hold_stays_off(self):
        worker = self.worker({entry.DESIRED_KEY: entry.HELD_ON, entry.MODE_KEY: logic.OFF}, plug=logic.OFF)
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)
        self.assertIsNone(await self.switched_on_at(worker, state, range(10, 30)))  # the hold wins
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.HELD_ON)

    async def test_a_plug_switched_off_by_hand_stays_off_after_a_failed_run(self):
        # Saved "on", plug off, no off episode told: the Shelly app, not the guard.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.OFF)
        state = {"error": {"sig": "RuntimeError:RuntimeError", "at": self.now}}
        self.assertEqual(await self.step(worker, state, 0, 230.0, down=False), [])
        self.assertIsNone(await self.switched_on_at(worker, state, range(1, 20)))
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)

    async def test_a_plug_switched_on_during_the_outage_keeps_its_saved_on(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)
        self.plug = logic.ON  # switched on by hand while the store was down
        self.switched.clear()
        await self.step(worker, state, 10, 230.0, down=False)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual(self.switched, [])
        await self.step(worker, state, 11, 0.0, down=False)  # a grid loss: the ordinary path
        self.assertEqual(self.switched, [logic.OFF])

    async def test_shelly_offline_at_recovery_is_checked_again_next_run(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)
        await self.step(worker, state, 10, 230.0, down=True)  # back, store still down
        good = worker.shelly_status
        worker.shelly_status = mock.AsyncMock(return_value={"id": SECRETS["DEVICE_ID"], "online": 0})
        await self.step(worker, state, 20, 230.0, down=False)
        self.assertIsInstance(self.failed, logic.ApiError)
        self.assertIn("error", state)  # so the next run checks again
        worker.shelly_status = good
        told = await self.step(worker, state, 21, 230.0, down=False)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertTrue(any("Світла не було 10 хв" in m for m in told))  # the return seen at m10

    async def test_recovery_on_a_run_without_a_reading(self):
        # The store is back but Deye isn't: the run succeeds, so "error" would be
        # cleared; the saved state is fixed before that.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)
        del worker.env.PLUG.object.get_value  # the store answers again
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        self.now += 300
        await worker.check(state, [], {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    async def test_a_store_that_comes_and_goes_doesnt_repeat_the_notice(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        self.assertEqual(len(await self.step(worker, state, 0, 0.0, down=False)), 1)  # ordinary notice
        for minute, down in ((1, True), (2, False), (3, True)):
            self.assertEqual(await self.step(worker, state, minute, 0.0, down), [])
        told = await self.step(worker, state, 60, 230.0, down=False)
        self.assertTrue(any("Світла не було 1 год" in m for m in told))

    async def test_a_return_seen_while_the_store_is_down_ends_the_outage(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        for minute in range(0, 60):
            await self.step(worker, state, minute, 0.0 if minute < 10 else 230.0, down=True)
        told = await self.step(worker, state, 60, 230.0, down=False)
        self.assertTrue(any("Світла не було 10 хв" in m for m in told))

    async def test_a_return_seen_before_a_low_reading_ends_the_outage(self):
        # The grid was back at m10 (seen while the store was down), then sagged to
        # 206 V: the "back but low" message must count the outage to m10, not the
        # whole store outage.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=False)  # outage told, plug off
        for minute in range(1, 10):
            await self.step(worker, state, minute, 0.0, down=True)
        await self.step(worker, state, 10, 230.0, down=True)  # grid back, seen
        for minute in range(11, 60):
            await self.step(worker, state, minute, 206.0, down=True)  # sagged, still down
        told = await self.step(worker, state, 60, 206.0, down=False)
        self.assertTrue(any("Світла не було 10 хв" in m for m in told))

    async def test_a_new_outage_while_the_store_is_down_is_told(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=False)  # outage told
        told = await self.step(worker, state, 30, 230.0, down=False)
        self.assertTrue(any("Світло повернулося" in m for m in told))
        told = await self.step(worker, state, 32, 0.0, down=True)
        self.assertTrue(any("Світло знову зникло" in m for m in told))
        told = await self.step(worker, state, 35, 230.0, down=False)
        self.assertTrue(any("Світло повернулося" in m for m in told))

    async def test_a_failed_run_restarts_a_cooldown_already_counting(self):
        # A dip a failed run saw restarts the wait, even one into the hysteresis band
        # that switches nothing (unseen_dip).
        for dip in (0.0, 205.0):
            entry.MEMO.clear()
            worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
            state = {}
            await self.step(worker, state, 0, 0.0, down=False)  # ordinary switch-off
            on_at = None
            for minute in range(10, 40):
                down = minute in (16, 17)
                await self.step(worker, state, minute, dip if down else 230.0, down=down)
                if on_at is None and self.plug == logic.ON:
                    on_at = minute
            self.assertEqual(on_at, 28, f"dip to {dip} V")  # m18 + the 10-minute wait

    async def test_a_failed_run_in_range_keeps_the_wait(self):
        # No dip among the failed runs: the wait goes on (their minutes aren't counted).
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        await self.step(worker, state, 0, 0.0, down=False)  # ordinary switch-off
        on_at = await self.switched_on_at(worker, state, range(10, 40), down=(16, 17))
        self.assertEqual(on_at, 22)  # m20 plus the 90 s of the m15-m18 gap not counted (m28 if restarted)
        self.assertNotIn("unseen_dip", state)

    async def test_a_single_lost_read_is_retried(self):
        # Production saw "Network connection lost." on one read, the next one fine.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        real, calls = worker.env.PLUG.object.get_value, []

        async def flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise RuntimeError("Network connection lost.")
            return await real(key)

        worker.env.PLUG.object.get_value = flaky
        self.at(worker, 0, 0.0)
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            await worker.check({}, [], {})  # no error
        self.assertEqual(calls[:2], [entry.DESIRED_KEY, entry.DESIRED_KEY])
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    async def test_a_retried_read_uses_a_fresh_stub(self):
        # A stub can stay broken after "Network connection lost.", so the retry must
        # ask the namespace for a new one instead of reusing the failed stub.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        real, calls = worker.env.PLUG.object.get_value, []

        async def flaky(key):
            calls.append(key)
            if len(calls) == 1:
                raise RuntimeError("Network connection lost.")
            return await real(key)

        worker.env.PLUG.object.get_value = flaky
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            self.assertEqual(await worker.state_get(entry.DESIRED_KEY), logic.ON)
        self.assertEqual(len(worker.env.PLUG.names), 2)  # one stub per attempt

    async def test_errors_marked_not_retryable_are_not_retried(self):
        # An overloaded object only gets busier, and .retryable False means the runtime
        # has already given up: one attempt, no sleep, no second stub.
        for flag, value in (("overloaded", True), ("retryable", False)):
            with self.subTest(flag=flag):
                worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
                error = RuntimeError("do not retry")
                setattr(error, flag, value)
                worker.env.PLUG.object.get_value = mock.AsyncMock(side_effect=error)
                sleep = mock.AsyncMock()
                with mock.patch.object(entry.asyncio, "sleep", sleep):
                    with self.assertRaises(RuntimeError):
                        await worker.state_get(entry.DESIRED_KEY)
                self.assertEqual(len(worker.env.PLUG.names), 1)
                sleep.assert_not_awaited()

    async def test_a_switch_off_the_store_cannot_save_is_recovered(self):
        # The plug is switched off, but saving that fails. off_since must already be in
        # the notify state (the announcement comes first), so the next run that reads
        # the store finds the plug off and saves the cooldown switch-off. Without it the
        # saved "on" would stay and the guard would think the boiler is on.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {}
        put = worker.env.PLUG.object.put_value
        worker.env.PLUG.object.put_value = mock.AsyncMock(side_effect=RuntimeError("write failed"))
        told = await self.step(worker, state, 0, 0.0, down=False)
        worker.env.PLUG.object.put_value = put
        self.assertIsInstance(self.failed, RuntimeError)
        self.assertEqual(self.switched, [logic.OFF])
        self.assertIn("off_since", state)
        self.assertTrue(any("Зникло світло" in m and "Бойлер вимкнено" in m for m in told))
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)  # nothing was saved
        # The store answers again while Deye has no reading: the saved state is fixed,
        # and the outage isn't announced a second time.
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        outbox = []
        await worker.check(state, outbox, {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        self.assertFalse(any("Зникло світло" in m for m in outbox if m))

    async def test_a_saved_on_closes_the_off_episode(self):
        # The admin's ✅ during a wait saves "on" without the notify state: the next run
        # closes the episode, so a later failed run doesn't take a plug switched off by
        # hand for its own precautionary off.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {"off_since": self.now - 600}
        await self.step(worker, state, 0, 230.0, down=False)
        self.assertNotIn("off_since", state)
        self.plug = logic.OFF  # switched off by hand in the Shelly app
        await self.step(worker, state, 1, 230.0, down=True)
        await self.step(worker, state, 2, 230.0, down=False)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual((self.plug, self.switched), (logic.OFF, []))

    async def test_an_admin_on_closes_the_off_episode_before_the_store_can_fail(self):
        # The race the cron-side pop can't cover: ✅ saves "on", then the store fails
        # before any successful run clears off_since. The press records it in the
        # Durable Object (not in KV), and the first run that reads the store drops the
        # episode, so a hand switch-off during the outage isn't taken for a precautionary
        # one and switched back on.
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, plug=logic.OFF)
        worker.env.STATE.data[entry.NOTIFY_KEY] = json.dumps({"off_since": self.now - 600})
        await worker.apply_control(logic.ON, {"voltage": 230.0, "desired": logic.ON})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual(self.plug, logic.ON)
        # The command path leaves the notify state alone; the record is in the store.
        self.assertEqual(json.loads(worker.env.STATE.data[entry.NOTIFY_KEY]), {"off_since": self.now - 600})
        self.assertEqual(worker.plug_data[entry.OFF_CLOSED_KEY], str(self.now))
        self.switched.clear()
        state = json.loads(worker.env.STATE.data[entry.NOTIFY_KEY])  # as scheduled() loads it
        await self.step(worker, state, 1, 230.0, down=True)  # store fails right after the press
        self.plug = logic.OFF  # switched off by hand during the outage
        await self.step(worker, state, 2, 230.0, down=False)  # store back
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual((self.plug, self.switched), (logic.OFF, []))  # left off, not switched on

    async def test_an_old_admin_on_record_does_not_close_a_new_off_episode(self):
        # A ✅ record must not close an episode that started after it, or a later
        # voltage switch-off would be mistaken for a hand one.
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, plug=logic.OFF)
        worker.env.STATE.data[entry.NOTIFY_KEY] = json.dumps({"off_since": self.now - 600})
        await worker.apply_control(logic.ON, {"voltage": 230.0, "desired": logic.ON})
        self.plug = logic.OFF  # switched off by hand after a new episode was told
        state = {"off_since": self.now + 60, "error": {"sig": "x", "at": self.now}}
        await self.step(worker, state, 2, 230.0, down=False)
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    def unreadable_record(self, worker):
        """Only the ✅ record can't be read (both attempts); the rest of the store answers."""
        real = worker.env.PLUG.object.get_value

        async def get_value(key):
            if key == entry.OFF_CLOSED_KEY:
                raise RuntimeError("Network connection lost.")
            return await real(key)

        worker.env.PLUG.object.get_value = get_value
        return real

    async def test_an_unreadable_admin_on_record_fails_the_run_instead_of_asking_shelly(self):
        # Without the record a hand switch-off after the ✅ would look like the
        # precautionary one and be switched back on: the run fails and checks again.
        worker = self.worker({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, plug=logic.OFF)
        worker.env.STATE.data[entry.NOTIFY_KEY] = json.dumps({"off_since": self.now - 600})
        await worker.apply_control(logic.ON, {"voltage": 230.0, "desired": logic.ON})
        self.plug = logic.OFF  # switched off by hand after the ✅
        self.switched.clear()
        state = {"off_since": self.now - 600, "error": {"sig": "x", "at": self.now}}
        self.unreadable_record(worker)
        self.at(worker, 2)
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            with self.assertRaises(RuntimeError):
                await worker.check(state, [], {})
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)  # not taken for a switch-off
        await self.step(worker, state, 3, 230.0, down=False)  # the record answers again
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)
        self.assertEqual((self.plug, self.switched), (logic.OFF, []))

    async def test_a_failed_recovery_does_not_hold_up_the_no_data_fail_safe(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {
            "off_since": self.now - 3600,
            "error": {"sig": "x", "at": self.now},
            "blind_since": self.now - 1000,  # past BLIND_OFF_SECONDS
        }
        self.unreadable_record(worker)
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            with self.assertRaises(RuntimeError):  # the recovery's error, after the fail-safe
                await worker.check(state, [], {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)

    async def test_a_grid_loss_switches_off_even_when_the_admin_on_record_is_unreadable(self):
        # The recovery check can't read the ✅ record, but switching off must not wait
        # for it: a clear off reading still switches the plug off and tells the family.
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        state = {"off_since": self.now - 600, "error": {"sig": "x", "at": self.now}}
        self.unreadable_record(worker)
        self.at(worker, 1, voltage=0.0)
        outbox = []
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            with self.assertRaises(RuntimeError):  # the store's own error stands
                await worker.check(state, outbox, {})
        self.assertEqual(self.switched, [logic.OFF])
        self.assertTrue(any("Зникло світло" in m and "Бойлер вимкнено" in m for m in outbox if m))

    async def test_the_recovered_switch_off_reaches_the_timeline(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        await worker.track(boiler={"state": logic.ON, "certain": True, "wh": 100.0})
        real_track = worker.env.PLUG.object.track
        worker.env.PLUG.object.track = mock.AsyncMock(side_effect=RuntimeError("Durable Object down"))
        state = {}
        await self.step(worker, state, 0, 0.0, down=True)  # the whole object is down
        worker.env.PLUG.object.track = real_track
        await self.step(worker, state, 10, 230.0, down=False)
        self.assertEqual((await worker.track())["boiler"]["state"], logic.OFF)

    async def test_the_recovery_check_paces_a_second_shelly_call(self):
        worker = self.worker(
            {entry.DESIRED_KEY: logic.ON, entry.MODE_KEY: logic.OFF, entry.VERIFY_OFF_KEY: "1"},
            plug=logic.OFF,
        )
        state = {"error": {"sig": "x", "at": self.now}, "off_since": self.now - 600}
        calls = []
        read = worker.shelly_status

        async def logged(secrets):
            calls.append("status")
            return await read(secrets)

        async def sleep(seconds):
            calls.append("sleep")

        worker.shelly_status = logged
        with mock.patch.object(entry.asyncio, "sleep", sleep):
            await self.step(worker, state, 0, 230.0, down=False)
        self.assertEqual(calls, ["status", "sleep", "status"])


class MessagesFollowConfigTest(EntryTestCase):
    """Every number a message names comes from the Worker's variables, read on each
    call, so changing the config changes the next message (no hard-coded values)."""

    CONFIG = {
        "OFF_VOLTAGE": "197",
        "ON_VOLTAGE": "214",
        "HIGH_ON_VOLTAGE": "250",
        "HIGH_OFF_VOLTAGE": "260",
        "VOLTAGE_COOLDOWN_SECONDS": "300",
    }

    def configured(self, *args, **kwargs):
        worker = self.worker(*args, **kwargs)
        for name, value in self.CONFIG.items():
            setattr(worker.env, name, value)
        return worker

    async def test_switch_off_alerts(self):
        for volts, expected in (
            (
                196.0,
                "196.0 В, нижча за 197 В, тож бойлер вимкнено. Він увімкнеться, коли напруга "
                "підніметься до 214 В і протримається 5 хв.",
            ),
            (262.0, "262.0 В, вища за 260 В, тож бойлер вимкнено."),
        ):
            worker = self.configured({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=volts)
            outbox = []
            await worker.check({}, outbox, {})
            self.assertIn(expected, outbox[-1])
        self.assertIn("опуститься до 250 В і протримається 5 хв", outbox[-1])

    async def test_status_and_refused_on(self):
        worker = self.configured({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, voltage=205.0)
        snapshot = await worker.status_snapshot({"voltage": 205.0})
        for key, value in (("off_below", 197.0), ("on_at", 214.0), ("high_on", 250.0), ("high_off", 260.0)):
            self.assertEqual(snapshot[key], value)
        status = bot.status_message(**snapshot)
        self.assertIn(
            "⏳ Бойлер увімкнеться сам, коли напруга підніметься до 214 В і протримається 5 хв", status
        )
        reply = await worker.apply_control(logic.ON, {})
        self.assertIn("нижча за поріг увімкнення бойлера (214 В)", reply)
        self.assertIn("протримається 5 хв.", reply)

    async def test_a_change_shows_up_in_the_next_message(self):
        worker = self.configured({entry.DESIRED_KEY: entry.COOLDOWN_OFF}, voltage=205.0)
        first = bot.status_message(**await worker.status_snapshot({"voltage": 205.0}))
        worker.env.ON_VOLTAGE = "208"  # e.g. edited in the Cloudflare dashboard
        second = bot.status_message(**await worker.status_snapshot({"voltage": 205.0}))
        self.assertIn("до 214 В", first)
        self.assertIn("до 208 В", second)


class DurationsTest(EntryTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        clock = mock.patch.object(entry.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def at(self, worker, voltage, minutes, battery=None, soc=60.0):
        self.now = 1_800_000_000.0 + minutes * 60
        worker.deye_reading = mock.AsyncMock(
            return_value=logic.Reading(voltage, soc=soc, load=100.0, battery=battery)
        )

    async def status(self, worker):
        return bot.status_message(**await worker.status_snapshot({}))

    async def test_grid_and_battery_durations(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF})
        self.at(worker, 0.0, 0, battery=640.0)  # first seen: started at some unknown time
        await worker.check({}, [], {})
        self.at(worker, 0.0, 30, battery=640.0)
        text = await self.status(worker)
        # Already so when tracking began (e.g. right after a deploy): no misleading
        # "понад 30 хв" while it may have lasted for hours.
        self.assertIn("⚡️ Світла немає (мережа 0 В)", text)
        self.assertIn("розряджається: 640 Вт", text)
        self.at(worker, 225.0, 40, battery=-1000.0)  # grid back: an exact change
        await worker.check({}, [], {})
        self.at(worker, 225.0, 85, battery=-1000.0)
        text = await self.status(worker)
        self.assertIn("💡 Світло є 45 хв (мережа 225 В)", text)
        self.assertIn("заряджається 45 хв: 1000 Вт", text)

    async def test_boiler_on_time_and_heating_time(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF)
        self.energy = 5000.0
        self.at(worker, 230.0, 0)
        await worker.check({}, [], {})  # the cron switches it on
        self.assertEqual(self.switched, [logic.ON])
        # 2 h later: it heated for 1 h 30 min in total (2700 Wh at 1800 W, 230 V), idle now
        self.energy, self.power = 5000.0 + 2700.0, 0.0
        self.at(worker, 230.0, 120)
        text = await self.status(worker)
        self.assertIn("🔥 Бойлер увімкнений 2 год, з них нагрівав воду 1 год 30 хв", text)
        self.assertIn("(вода нагріта)", text)

    async def test_idle_heating_power_follows_the_grid_voltage(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF)
        self.energy = 0.0
        self.at(worker, 230.0, 0)
        await worker.check({}, [], {})
        watts_at_207 = 1800.0 * (207 / 230) ** 2  # ≈ 1458 W
        self.energy, self.power = watts_at_207, 0.0  # one hour's worth at 207 V
        self.at(worker, 207.0, 90)
        self.assertIn("з них нагрівав воду 1 год\n", await self.status(worker))

    async def test_charging_time_survives_the_taper_near_full(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF})
        self.at(worker, 230.0, 0, battery=640.0)
        await worker.check({}, [], {})  # discharging known
        self.at(worker, 230.0, 10, battery=-1000.0, soc=80.0)
        await worker.check({}, [], {})  # charging starts: an exact change
        for minute, watts in ((60, -15.0), (61, -25.0), (62, -12.0)):  # taper wobbles around 20 W
            self.at(worker, 230.0, minute, battery=watts, soc=99.0)
            await worker.check({}, [], {})
        self.at(worker, 230.0, 70, battery=-30.0, soc=99.0)
        self.assertIn("заряджається 1 год: 30 Вт", await self.status(worker))

    async def test_a_change_seen_after_a_data_gap_has_no_duration(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF})
        state = {}
        self.at(worker, 230.0, 0)
        await worker.check(state, [], {})
        self.at(worker, None, 1)  # Deye silent: the outage starts somewhere in here
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("stale", "no upload")))
        await worker.check(state, [], {})
        self.at(worker, 0.0, 30)
        await worker.check(state, [], {})  # first seen after the gap
        self.at(worker, 0.0, 40)
        self.assertIn("⚡️ Світла немає (мережа 0 В)", await self.status(worker))
        self.at(worker, 225.0, 50)
        await worker.check(state, [], {})  # an ordinary change again: exact
        self.at(worker, 225.0, 60)
        self.assertIn("💡 Світло є 10 хв", await self.status(worker))

    async def test_a_change_seen_after_a_short_data_gap_keeps_its_duration(self):
        """The 16:12 screenshot: a few minutes without data (a Deye limit pause) as the
        outage began hid how long it had lasted."""
        worker = self.worker({entry.DESIRED_KEY: logic.OFF})
        state = {}
        self.at(worker, 230.0, 0, battery=-30.0)
        await worker.check(state, [], {})
        fetch = worker.deye_reading
        self.at(worker, None, 1)
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("limit", "backing off")))
        await worker.check(state, [], {})
        worker.deye_reading = fetch
        self.at(worker, 0.0, 5, battery=640.0)
        await worker.check(state, [], {})  # first seen 4 min into the gap
        self.at(worker, 0.0, 65, battery=640.0)
        text = await self.status(worker)
        self.assertIn("⚡️ Світла немає 1 год (мережа 0 В)", text)
        self.assertIn("розряджається 1 год: 640 Вт", text)

    async def test_heating_time_uses_the_measured_power_while_heating(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF)
        self.energy = 100.0
        self.at(worker, 230.0, 0)
        await worker.check({}, [], {})
        self.energy, self.power = 100.0 + 700.0, 1400.0  # 30 min at 1400 W
        self.at(worker, 230.0, 30)
        self.assertIn("з них нагрівав воду 30 хв", await self.status(worker))

    async def test_a_boiler_already_on_shows_no_duration_until_switched(self):
        """The 2026-11-08 screenshot: on since before the deploy, first seen by /status."""
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        self.energy, self.power = 50.0, 1534.0
        self.at(worker, 220.0, 0)
        await self.status(worker)  # first seen on here
        self.energy = 50.0 + 825.0
        self.at(worker, 220.0, 60)
        text = await self.status(worker)
        self.assertIn("🔥 Бойлер увімкнений\n", text)
        self.assertNotIn("нагрівав", text)

    async def test_a_change_first_seen_by_status_itself_is_shown(self):
        """The clock moves on between calls: the change's own timestamp must not count
        as "in the future" and be dropped (the bug in the first version)."""
        worker = self.worker({entry.DESIRED_KEY: logic.OFF})
        self.at(worker, 0.0, 0)
        await worker.check({}, [], {})  # outage known
        self.at(worker, 225.0, 5)
        ticks = iter(self.now + n * 0.001 for n in range(100))
        with mock.patch.object(entry.time, "time", lambda: next(ticks)):
            text = await self.status(worker)  # the grid's return is first seen here
        self.assertIn("💡 Світло є 1 хв (мережа 225 В)", text)

    async def test_no_energy_counter_means_no_heating_time(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF)
        self.at(worker, 230.0, 0)
        await worker.check({}, [], {})
        self.at(worker, 230.0, 20)
        text = await self.status(worker)
        self.assertIn("🔥 Бойлер увімкнений 20 хв\n", text)

    async def test_a_broken_timeline_never_breaks_the_run(self):
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        worker.env.PLUG.object.track = mock.AsyncMock(side_effect=RuntimeError("storage"))
        await worker.check({}, [], {})
        self.assertEqual(self.switched, [logic.OFF])  # switched off anyway
        self.assertNotIn("понад", bot.status_message(**await worker.status_snapshot({})))


class ConfigCheckTest(EntryTestCase):
    async def test_on_voltage_below_off_voltage_is_a_config_error(self):
        worker = self.worker()
        worker.env.ON_VOLTAGE, worker.env.OFF_VOLTAGE = "200", "205"
        with self.assertRaises(entry.ConfigError):
            await worker.check({}, [], {})
        self.assertEqual(self.switched, [])

    async def test_high_thresholds_out_of_order_are_a_config_error(self):
        for high_on, high_off in (("252", "250"), ("209", "265")):
            worker = self.worker()
            worker.env.HIGH_ON_VOLTAGE, worker.env.HIGH_OFF_VOLTAGE = high_on, high_off
            with self.assertRaises(entry.ConfigError):
                await worker.check({}, [], {})

    async def test_a_bad_number_names_its_variable(self):
        for name in ("OFF_VOLTAGE", "SHELLY_CHANNEL", "BLIND_OFF_SECONDS", "MAX_DATA_AGE_SECONDS"):
            worker = self.worker()
            setattr(worker.env, name, "abc")
            worker.deye_latest = mock.AsyncMock(return_value={})
            del worker.deye_reading  # the real one, which reads MAX_DATA_AGE_SECONDS
            with self.assertRaisesRegex(entry.ConfigError, name):
                await worker.check({}, [], {})

    async def test_a_missing_threshold_is_a_config_error_not_a_silent_default(self):
        for name in VOLTS:
            worker = self.worker(plug=logic.ON, voltage=0.0)
            delattr(worker.env, name)
            with self.assertRaisesRegex(entry.ConfigError, f"missing the {name} variable"):
                await worker.check({}, [], {})
            self.assertEqual(self.switched, [])
            self.assertEqual(worker.reply_limits(), {})  # replies still work, without numbers

    async def test_negative_cooldown_is_a_config_error(self):
        worker = self.worker()
        worker.env.VOLTAGE_COOLDOWN_SECONDS = "-5"
        with self.assertRaises(entry.ConfigError):
            await worker.check({}, [], {})

    async def test_a_button_press_with_bad_config_still_gets_a_reply(self):
        worker = self.worker({entry.MODE_KEY: logic.OFF}, plug=logic.ON)
        worker.env.SHELLY_HOST = "evil.example.com"
        for action in (logic.ON, logic.OFF):
            self.assertEqual(await worker.apply_control(action, {}), bot.CONFIG_FAILED_MESSAGE)
        self.assertEqual(self.switched, [])
        self.assertEqual(worker.plug_data[entry.MODE_KEY], logic.OFF)  # nothing changed

    async def test_corrupted_offset_does_not_stop_polling(self):
        worker = self.worker({entry.OFFSET_KEY: "garbage"})
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        worker.telegram = mock.AsyncMock(return_value=(True, {"ok": True, "result": [{"update_id": 9}]}))
        self.assertIsNone(await worker.answer_commands({}))
        self.assertNotIn("offset", worker.telegram.await_args.args[1])
        self.assertEqual(worker.env.STATE.data[entry.OFFSET_KEY], "10")


class BlindFailSafeTest(EntryTestCase):
    """No trustworthy Deye reading for BLIND_OFF_SECONDS: the boiler is switched off."""

    BLIND = logic.Reading(problem=("stale", "last upload 20 min ago"))

    def blind_worker(self, state=None, plug=logic.ON):
        worker = self.worker({entry.DESIRED_KEY: logic.ON} if state is None else state, plug=plug)
        worker.deye_reading = mock.AsyncMock(return_value=self.BLIND)
        return worker

    async def run_at(self, worker, state, at):
        outbox = []
        with mock.patch.object(entry.time, "time", return_value=at):
            await worker.check(state, outbox, {})
        return [m for m in outbox if m]

    async def test_switches_off_once_after_the_limit(self):
        worker, state = self.blind_worker(), {}
        self.assertEqual(await self.run_at(worker, state, 1000), [])
        alert = await self.run_at(worker, state, 1000 + 5 * 60)
        self.assertIn("ще 10 хв", alert[0])  # the blind alert says the switch-off follows
        self.assertEqual(await self.run_at(worker, state, 1000 + 14 * 60), [])
        self.assertEqual(self.switched, [])
        told = await self.run_at(worker, state, 1000 + 15 * 60)
        self.assertEqual(self.switched, [logic.OFF])
        self.assertIn("немає вже 15 хв, тож бойлер вимкнено", told[0])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], entry.COOLDOWN_OFF)
        no_shelly(worker)
        self.assertEqual(await self.run_at(worker, state, 1000 + 16 * 60), [])
        assert_no_shelly(worker)  # done: no Shelly call for the rest of the gap

    async def test_stale_alert_shows_the_data_age(self):
        worker, state = self.blind_worker(), {}
        stale = logic.Reading(problem=("stale", "last upload 5 min ago"), data_age=290)
        worker.deye_reading.return_value = stale
        await self.run_at(worker, state, 1000)
        alert = await self.run_at(worker, state, 1000 + 5 * 60)
        self.assertIn("останні дані — 5 хв тому", alert[0])

    async def test_zero_turns_it_off(self):
        worker, state = self.blind_worker(), {}
        worker.env.BLIND_OFF_SECONDS = "0"
        await self.run_at(worker, state, 1000)
        alert = await self.run_at(worker, state, 1000 + 3600)
        self.assertNotIn("про всяк випадок", alert[0])
        self.assertEqual(self.switched, [])

    async def test_a_boiler_the_guard_already_keeps_off_is_left_alone(self):
        for saved in (entry.COOLDOWN_OFF, entry.HELD_ON, None):
            worker = self.blind_worker({entry.DESIRED_KEY: saved} if saved else {}, plug=logic.OFF)
            no_shelly(worker)
            state = {"blind_since": 0, "blind_notified": True}
            self.assertEqual(await self.run_at(worker, state, 3600), [])
            assert_no_shelly(worker)

    async def test_shelly_offline_or_failing_is_retried_quietly(self):
        worker, state = self.blind_worker(), {"blind_since": 0, "blind_notified": True}
        good = worker.shelly_status
        worker.shelly_status = mock.AsyncMock(return_value={"id": SECRETS["DEVICE_ID"], "online": 0})
        self.assertEqual(await self.run_at(worker, state, 3600), [])
        worker.shelly_status = mock.AsyncMock(side_effect=logic.ApiError("Shelly down"))
        self.assertEqual(await self.run_at(worker, state, 3660), [])
        self.assertEqual(worker.plug_data[entry.DESIRED_KEY], logic.ON)  # not saved: retried
        worker.shelly_status = good
        self.assertEqual(len(await self.run_at(worker, state, 3720)), 1)
        self.assertEqual(self.switched, [logic.OFF])

    async def switched_off_blind(self):
        worker, state = self.blind_worker(), {"blind_since": 0, "blind_notified": True}
        await self.run_at(worker, state, 3600)
        self.assertEqual(self.switched, [logic.OFF])
        self.switched.clear()
        return worker, state

    async def uploads(self, worker, state, runs, uploaded):
        """Runs once a minute over `runs`; uploaded(at) is the upload each one is served."""
        for at in runs:
            age = at - uploaded(at)
            reading = logic.Reading(230.0, data_age=age, uploaded=uploaded(at))
            worker.deye_reading = mock.AsyncMock(return_value=reading)
            await self.run_at(worker, state, at)

    async def test_data_back_in_range_switches_on_after_the_cooldown(self):
        worker, state = await self.switched_off_blind()
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(230.0))
        back = await self.run_at(worker, state, 4000)
        self.assertIn("знову надходять", back[0])
        self.assertIn("вимкнений через відсутність даних, увімкнеться за 10 хв", back[1])
        self.assertNotIn("Світло повернулося", "".join(back))  # no outage was seen
        for at in range(4060, 4600, 60):
            await self.run_at(worker, state, at)
        self.assertEqual(self.switched, [])
        on = await self.run_at(worker, state, 4000 + 600)
        self.assertEqual(self.switched, [logic.ON])
        self.assertIn("Бойлер знову увімкнено", on[0])
        self.assertNotIn("blind_off", state)

    async def test_the_cooldown_counts_only_what_uploads_cover(self):
        worker, state = await self.switched_off_blind()  # a 10-minute cooldown here
        await self.uploads(worker, state, range(4000, 4301, 60), lambda at: at - 60)
        self.assertEqual(worker.plug_data[entry.ON_PENDING_KEY], "3940.0|4240.0|300.0|4000.0|4000.0")
        self.assertNotIn(entry.ON_SUSPECT_KEY, worker.plug_data)
        # As on 2026-12-05 10:10-10:13: the same upload served for 3 runs, then a jump.
        await self.uploads(worker, state, range(4360, 4481, 60), lambda at: 4240)
        await self.uploads(worker, state, [4540], lambda at: 4480)  # 240 s on: held for a run
        self.assertEqual(worker.plug_data[entry.ON_PENDING_KEY], "3940.0|4240.0|300.0|4000.0|4000.0")
        self.assertEqual(worker.plug_data[entry.ON_SUSPECT_KEY], "4480.0|4540.0")
        with mock.patch.object(entry, "log") as logged:
            await self.uploads(worker, state, range(4600, 4721, 60), lambda at: at - 60)  # 570 s
        # The held gap and this one both count: the line names what really counted.
        self.assertIn(
            "300s between uploads; 150s of it counts",
            [call.args[0] for call in logged.call_args_list],
        )
        self.assertEqual(self.switched, [])
        await self.uploads(worker, state, [4780], lambda at: at - 60)  # 630 s
        self.assertEqual(self.switched, [logic.ON])

    async def test_stable_for_counts_from_a_restart(self):
        worker, state = await self.switched_off_blind()  # a 10-minute cooldown
        await self.uploads(worker, state, range(4000, 4301, 60), lambda at: at - 60)
        await self.uploads(worker, state, range(4800, 5341, 60), lambda at: at - 60)  # restart at 4860
        self.assertEqual(self.switched, [])
        on = await self.uploads_messages(worker, state, [5400, 5460])  # 4860..5400: 540 s, then 600
        self.assertEqual(self.switched, [logic.ON])
        self.assertIn("стабільна вже 10 хв", on[-1])  # from 4860, not from 4000 (23 min)

    async def uploads_messages(self, worker, state, runs):
        messages = []
        for at in runs:
            reading = logic.Reading(230.0, data_age=60, uploaded=at - 60)
            worker.deye_reading = mock.AsyncMock(return_value=reading)
            messages += await self.run_at(worker, state, at)
        return messages

    async def test_a_long_gap_restarts_the_cooldown(self):
        worker, state = await self.switched_off_blind()
        await self.uploads(worker, state, range(4000, 4301, 60), lambda at: at - 60)
        await self.uploads(worker, state, [4800], lambda at: 4700)  # 460 s: over MAX_DATA_AGE
        self.assertEqual(worker.plug_data[entry.ON_PENDING_KEY], "3940.0|4240.0|300.0|4000.0|4000.0")
        self.assertEqual(worker.plug_data[entry.ON_SUSPECT_KEY], "4700.0|4800.0")
        await self.uploads(worker, state, [4860], lambda at: 4760)  # the next upload confirms it
        # The count starts at the real upload that jumped (4700), and the upload that
        # confirmed it (4760) counts too, so no real upload is thrown away.
        self.assertEqual(worker.plug_data[entry.ON_PENDING_KEY], "4700.0|4760.0|60.0|4000.0|4800.0")
        self.assertNotIn(entry.ON_SUSPECT_KEY, worker.plug_data)

    async def test_a_restart_followed_by_another_jump_is_logged_as_a_restart(self):
        worker, state = await self.switched_off_blind()
        await self.uploads(worker, state, range(4000, 4301, 60), lambda at: at - 60)
        await self.uploads(worker, state, [4800], lambda at: 4700)  # 460 s: held
        with mock.patch.object(entry, "log") as logged:
            # The next upload (on the clock, 40 s old) confirms the long gap and is itself
            # another big jump: the count restarts at 4700, and 5360 is held for the run after.
            await self.uploads(worker, state, [5400], lambda at: 5360)
        lines = [call.args[0] for call in logged.call_args_list]
        self.assertIn("no in-range upload for 460s; the wait starts again", lines)
        self.assertFalse([line for line in lines if "first upload of the wait" in line])

    async def test_data_back_without_grid_is_told_as_the_outage_it_is(self):
        worker, state = await self.switched_off_blind()
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(0.0))
        back = await self.run_at(worker, state, 4000)
        self.assertIn("Зникло світло", back[1])
        self.assertIn("уже був вимкнений", back[1])
        self.assertEqual(await self.run_at(worker, state, 4060), [])  # once
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(230.0))
        returned = await self.run_at(worker, state, 4600)
        self.assertIn("Світло повернулося", returned[0])
        self.assertIn("Світла не було 10 хв", returned[0])

    async def test_data_back_between_the_thresholds_says_what_the_boiler_waits_for(self):
        worker, state = await self.switched_off_blind()
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(207.0))  # 205..210: stays off
        back = await self.run_at(worker, state, 4000)
        self.assertIn("Світло є (мережа 207 В), але напруга низька", back[1])
        self.assertNotIn("Світла не було", back[1])
        self.assertEqual(self.switched, [])


class DeyeReloginTest(EntryTestCase):
    async def test_a_fresh_token_refused_too_backs_off_instead_of_logging_in_every_minute(self):
        worker = self.worker({entry.TOKEN_KEY: "cached"})
        logins = []

        async def deye_post(path, payload, token=None, query=None):
            if path == "/v1.0/account/token":
                logins.append(1)
                return 200, {"success": True, "accessToken": "fresh", "expiresIn": "5184000"}
            return 200, {"success": False, "msg": "auth invalid token"}

        worker.deye_post = deye_post
        await worker.deye_latest(SECRETS)
        self.assertEqual(len(logins), 1)
        for _ in range(3):
            with self.assertRaises(logic.ApiError):
                await worker.deye_latest(SECRETS)
        self.assertEqual(len(logins), 1)


class ShellyPacingTest(EntryTestCase):
    async def test_a_failed_shelly_call_still_counts_for_pacing(self):
        worker = self.worker({entry.VERIFY_OFF_KEY: "1", entry.MODE_KEY: logic.OFF})
        worker.shelly_status = mock.AsyncMock(side_effect=logic.ApiError("Shelly down"))
        run = {}
        await worker.enforce_hold(SECRETS, 0, run)
        self.assertIn("plug", run)  # so a status reply this run waits before calling again


class ShellyRequestTest(EntryTestCase):
    """The real Default.shelly_status / shelly_switch, with http_json answering once."""

    def worker(self, answer):
        self.http = mock.AsyncMock(return_value=answer)
        self.enterContext(mock.patch.object(entry, "http_json", self.http))
        return entry.Default(None, types.SimpleNamespace())

    def switch(self, answer, channel, turn):
        return self.worker(answer).shelly_switch(SECRETS, channel, turn)

    def read(self, answer):
        return self.worker(answer).shelly_status(SECRETS)

    def sent(self):
        (url,), kwargs = self.http.await_args
        return url, kwargs

    async def test_a_switch_goes_to_the_v2_api_as_json(self):
        self.assertIsNone(await self.switch((200, None), "0", logic.ON))  # v2 answers 200 with no body
        url, kwargs = self.sent()
        self.assertEqual(url, "https://shelly-1-eu.shelly.cloud/v2/devices/api/set/switch")
        self.assertNotIn("auth_key", url)  # the key stays out of URLs
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
        self.assertEqual(
            json.loads(kwargs["body"]),
            {"id": SECRETS["DEVICE_ID"], "auth_key": SECRETS["SHELLY_AUTH_KEY"], "channel": 0, "on": True},
        )

    async def test_switching_off_sends_on_false(self):
        await self.switch((200, None), 0, logic.OFF)
        self.assertIs(json.loads(self.sent()[1]["body"])["on"], False)

    async def test_a_failed_switch_raises_with_shellys_error_code(self):
        answer = (400, {"error": "DEVICE_OFFLINE", "data": {"messages": ["offline"]}})
        with self.assertRaisesRegex(logic.ApiError, r"HTTP 400, DEVICE_OFFLINE"):
            await self.switch(answer, 0, logic.ON)
        self.assertEqual(self.http.await_count, 1)

    async def test_a_status_read_goes_to_the_v2_api_as_json(self):
        device = shelly_status(True)
        self.assertEqual(await self.read((200, [device])), device)
        url, kwargs = self.sent()
        self.assertEqual(url, "https://shelly-1-eu.shelly.cloud/v2/devices/api/get")
        self.assertNotIn("auth_key", url)  # the key stays out of URLs
        self.assertEqual(kwargs["headers"], {"Content-Type": "application/json"})
        self.assertEqual(
            json.loads(kwargs["body"]),
            {"ids": [SECRETS["DEVICE_ID"]], "select": ["status"], "auth_key": SECRETS["SHELLY_AUTH_KEY"]},
        )

    async def test_the_device_id_matches_whatever_its_case(self):
        device = shelly_status(True) | {"id": SECRETS["DEVICE_ID"].upper()}
        self.assertEqual(await self.read((200, [{"id": "other"}, device])), device)

    async def test_a_failed_status_read_raises_with_shellys_error_code(self):
        with self.assertRaisesRegex(logic.ApiError, r"HTTP 401, None"):
            await self.read((401, None))
        with self.assertRaisesRegex(logic.ApiError, r"HTTP 404, DEVICE_NOT_FOUND"):
            await self.read((404, {"error": "DEVICE_NOT_FOUND"}))

    async def test_an_odd_or_empty_status_response_raises(self):
        with self.assertRaisesRegex(logic.ApiError, r"HTTP 200"):
            await self.read((200, {"isok": True}))  # a v1-shaped answer
        for answer in ([], [None, {"id": "other"}]):
            with self.assertRaisesRegex(logic.ApiError, "device not in the response"):
                await self.read((200, answer))


class DeyeLoginBackoffTest(EntryTestCase):
    async def login(self, status, data):
        worker = self.worker()
        worker.deye_post = mock.AsyncMock(return_value=(status, data))
        with self.assertRaises(logic.ApiError):
            await worker.deye_token(SECRETS)
        return worker.env.STATE.data

    async def test_server_error_does_not_back_off(self):
        self.assertNotIn(entry.TOKEN_BACKOFF_KEY, await self.login(502, None))

    async def test_refused_login_backs_off(self):
        data = await self.login(200, {"success": False, "msg": "bad password"})
        self.assertIn(entry.TOKEN_BACKOFF_KEY, data)

    async def test_server_fault_code_does_not_back_off(self):
        data = await self.login(200, {"success": False, "code": "3201001"})
        self.assertNotIn(entry.TOKEN_BACKOFF_KEY, data)


class DeyeLimitTest(EntryTestCase):
    """Rate and quota refusals: named as "limit" in alerts, and data calls back off."""

    def limited_worker(self, latest):
        worker = self.worker()
        del worker.deye_reading  # the real one
        worker.deye_latest = latest
        return worker

    async def reading_at(self, worker, at):
        with mock.patch.object(entry.time, "time", return_value=at):
            return await worker.deye_reading(SECRETS)

    async def test_a_login_refused_for_a_limit_is_named_and_remembered(self):
        worker = self.worker()
        del worker.deye_reading
        worker.deye_post = mock.AsyncMock(return_value=(200, {"success": False, "code": "2101045"}))
        self.assertEqual((await self.reading_at(worker, 1000)).problem[0], "limit")
        self.assertEqual(worker.env.STATE.data[entry.TOKEN_BACKOFF_KEY], "limit")
        entry.MEMO.clear()  # a new isolate: the pause's kind must come from KV
        # By 1200 the 2-minute data backoff has run out, so this reaches the login pause.
        self.assertEqual((await self.reading_at(worker, 1200)).problem[0], "limit_pause")
        self.assertEqual(worker.deye_post.await_count, 1)  # no login during the pause
        # The pause refused without asking Deye: not a second refusal, so still 2 minutes.
        self.assertTrue(worker.env.STATE.data[entry.LIMIT_BACKOFF_KEY].startswith("1|1120"))

    async def test_a_login_limit_pauses_for_minutes_not_the_fail_safe(self):
        worker = self.worker()
        worker.kv_put = mock.AsyncMock()
        with mock.patch.object(entry.time, "time", return_value=1000):
            await worker.back_off_login("limit")
        worker.kv_put.assert_awaited_once_with(entry.TOKEN_BACKOFF_KEY, "limit", 240)
        self.assertEqual(entry.MEMO["backoff_until"], 1240)
        self.assertLess(entry.LOGIN_LIMIT_BACKOFF_SECONDS, entry.notify.BLIND_AFTER_SECONDS)
        await worker.back_off_login()  # bad credentials still wait the full 15 minutes
        worker.kv_put.assert_awaited_with(entry.TOKEN_BACKOFF_KEY, "1", entry.TOKEN_BACKOFF_SECONDS)

    async def test_a_limit_code_on_data_is_not_taken_for_an_auth_error(self):
        worker = self.worker({entry.TOKEN_KEY: "cached"})
        del worker.deye_reading
        refused = {"success": False, "code": "2101010", "msg": "token quota exceeded"}
        worker.deye_post = mock.AsyncMock(return_value=(200, refused))
        self.assertEqual((await self.reading_at(worker, 1000)).problem[0], "limit")
        self.assertEqual(worker.deye_post.await_count, 1)  # no fresh login on a limit
        self.assertNotIn(entry.TOKEN_BACKOFF_KEY, worker.env.STATE.data)

    async def test_http_429_on_data_is_a_limit(self):
        worker = self.worker({entry.TOKEN_KEY: "cached"})
        del worker.deye_reading
        worker.deye_post = mock.AsyncMock(return_value=(429, None))
        self.assertEqual((await self.reading_at(worker, 1000)).problem[0], "limit")

    async def test_data_calls_back_off_longer_then_clear(self):
        limited = {"success": False, "code": "2101010", "msg": "exceed appId dayLimit"}
        latest = mock.AsyncMock(return_value=limited)
        worker = self.limited_worker(latest)
        self.assertEqual((await self.reading_at(worker, 1000)).problem[0], "limit")
        await self.reading_at(worker, 1060)  # within 2 min: skipped
        self.assertEqual(latest.await_count, 1)
        await self.reading_at(worker, 1120)  # refused again: now 4 min
        await self.reading_at(worker, 1300)
        self.assertEqual(latest.await_count, 2)
        latest.return_value = {"success": False, "code": "3201001"}  # another answer
        self.assertEqual((await self.reading_at(worker, 1360)).problem[0], "api")
        self.assertNotIn(entry.LIMIT_BACKOFF_KEY, worker.env.STATE.data)

    async def test_a_refusal_in_the_early_start_slack_waits_longer(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "1001001"})
        worker = self.limited_worker(latest)
        await self.reading_at(worker, 1000)  # count 1, until 1120
        await self.reading_at(worker, 1116)  # a cron run starting early: refused again
        self.assertEqual(latest.await_count, 2)
        self.assertTrue(worker.env.STATE.data[entry.LIMIT_BACKOFF_KEY].startswith("2|1356"))
        await self.reading_at(worker, 1176)  # the 4-minute pause, not another call
        self.assertEqual(latest.await_count, 2)

    async def test_a_network_error_keeps_the_count(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "1001001"})
        worker = self.limited_worker(latest)
        await self.reading_at(worker, 1000)
        latest.side_effect = RuntimeError("timeout")
        self.assertEqual((await self.reading_at(worker, 1120)).problem[0], "unreachable")
        latest.side_effect = None
        await self.reading_at(worker, 1180)  # refused again: second in a row, so 4 min
        await self.reading_at(worker, 1360)
        self.assertEqual(latest.await_count, 3)

    async def test_an_old_count_in_memory_expires_like_kv(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "1001001"})
        worker = self.limited_worker(latest)
        await self.reading_at(worker, 1000)
        await self.reading_at(worker, 1120)  # count 2, until 1360
        worker.env.STATE.data.pop(entry.LIMIT_BACKOFF_KEY)  # KV's TTL expired it
        await self.reading_at(worker, 1360 + entry.LIMIT_BACKOFF_TTL_SECONDS)  # count 1 again
        await self.reading_at(worker, 1360 + entry.LIMIT_BACKOFF_TTL_SECONDS + 120)
        self.assertEqual(latest.await_count, 4)  # 2 min, not 4

    async def test_memory_wins_over_a_cached_not_found_in_kv(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "1001001"})
        worker = self.limited_worker(latest)
        await self.reading_at(worker, 1000)
        worker.env.STATE.data.pop(entry.LIMIT_BACKOFF_KEY)  # KV still says "not found"
        await self.reading_at(worker, 1060)
        self.assertEqual(latest.await_count, 1)

    async def test_backs_off_in_memory_while_kv_is_down(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "2101045"})
        worker = self.limited_worker(latest)
        worker.env.STATE.get = mock.AsyncMock(side_effect=RuntimeError("KV down"))
        worker.env.STATE.put = mock.AsyncMock(side_effect=RuntimeError("KV down"))
        await self.reading_at(worker, 1000)
        await self.reading_at(worker, 1060)
        self.assertEqual(latest.await_count, 1)

    async def test_a_forced_call_ignores_the_data_pause(self):
        latest = mock.AsyncMock(return_value={"success": False, "code": "1001001"})
        worker = self.limited_worker(latest)
        await self.reading_at(worker, 1000)  # count 1, paused until 1120
        with mock.patch.object(entry.time, "time", return_value=1060):
            await worker.deye_reading(SECRETS, force=True)
        self.assertEqual(latest.await_count, 2)

    async def test_a_forced_call_logs_in_during_a_limit_pause_only(self):
        worker = self.worker()
        del worker.deye_reading
        worker.deye_post = mock.AsyncMock(return_value=(200, {"success": False, "code": "2101045"}))
        await self.reading_at(worker, 1000)  # login refused for a limit: logins paused 240 s
        with mock.patch.object(entry.time, "time", return_value=1130):  # data pause over
            await worker.deye_reading(SECRETS, force=True)
        self.assertEqual(worker.deye_post.await_count, 2)
        worker.deye_post.return_value = (200, {"success": False, "msg": "bad password"})
        with mock.patch.object(entry.time, "time", return_value=1500):
            await worker.deye_reading(SECRETS)  # a 15-minute pause for bad credentials
        with mock.patch.object(entry.time, "time", return_value=1560):
            reading = await worker.deye_reading(SECRETS, force=True)
        self.assertEqual(worker.deye_post.await_count, 3)  # never forced: account lockout
        self.assertEqual(reading.problem[0], "unreachable")

    async def test_check_forces_the_call_that_would_fire_the_alert(self):
        worker = self.worker()
        cases = ((240, 0, False), (298, 0, True), (420, 0, True), (420, 300, False), (897, 300, True))
        for blind_for, forced, expected in cases:
            worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(problem=("limit", "x")))
            state = {"blind_since": 10_000.0 - blind_for, "blind_forced": forced}
            with mock.patch.object(entry.time, "time", return_value=10_000.0):
                await worker.check(state, [], {})
            self.assertEqual(worker.deye_reading.call_args.kwargs["force"], expected, blind_for)
            self.assertEqual(state["blind_forced"], max(forced, 300 if blind_for >= 300 else 0))

    async def test_a_forced_login_is_logged(self):
        worker = self.worker()
        login = {"success": True, "accessToken": "t", "expiresIn": "60"}
        worker.deye_post = mock.AsyncMock(return_value=(200, login))
        with mock.patch.object(entry.time, "time", return_value=1000):
            await worker.back_off_login("limit")
        with mock.patch.object(entry, "log") as logged:
            self.assertEqual(await worker.deye_token(SECRETS, force=True), "t")
        self.assertIn("logging in anyway", logged.call_args_list[0].args[0])

    async def minutes_of_limits(self, refused, stale_until, skipped=(), minutes=17):
        """Runs check() each minute (+0.5 s) from T0 with the real deye_reading: Deye's
        data is stale until T0 + stale_until, and data calls at the `refused` offsets get
        a limit refusal. Returns the alerts sent and whether the boiler was switched off."""
        t0 = 1_800_000_000.0
        clock = [t0]
        worker = self.worker({entry.TOKEN_KEY: "cached", entry.DESIRED_KEY: logic.ON}, plug=logic.ON)
        worker.env.MAX_DATA_AGE_SECONDS = "420"
        worker.env.BLIND_OFF_SECONDS = "900"
        del worker.deye_reading

        async def latest(secrets, force=False):
            at = clock[0] - t0
            if any(abs(at - r) < 1 for r in refused):
                raise logic.DeyeLimitError("refused")
            uploaded = clock[0] - (1000 if at < stale_until else 30)
            return {
                "success": True,
                "deviceDataList": [
                    {
                        "deviceSn": SECRETS["INVERTER_SN"],
                        "deviceState": 1,
                        "collectionTime": int(uploaded),
                        "dataList": [{"key": "GridVoltageL1L2", "value": "230"}],
                    }
                ],
            }

        worker.deye_latest = latest
        state, alerts = {}, []
        with mock.patch.object(entry.asyncio, "sleep", mock.AsyncMock()):
            for minute in range(minutes):
                if minute * 60 in skipped:
                    continue
                clock[0] = t0 + minute * 60 + 0.5
                outbox = []
                with mock.patch.object(entry.time, "time", lambda: clock[0]):
                    await worker.check(state, outbox, {})
                alerts += [m for m in outbox if m]
        return alerts, logic.OFF in self.switched

    async def test_back_to_back_limits_raise_no_alert_once_deye_is_back(self):
        # Stale data from T0, refusals at +60 and +180 (a pause until +420), fresh data after.
        alerts, off = await self.minutes_of_limits(refused=(60.5, 180.5), stale_until=181)
        self.assertEqual((alerts, off), ([], False))

    async def test_a_skipped_run_at_the_alert_still_gets_a_forced_call(self):
        alerts, off = await self.minutes_of_limits(refused=(60.5, 180.5), stale_until=181, skipped=(300,))
        self.assertEqual((alerts, off), ([], False))

    async def test_a_silent_deye_still_alerts_and_fails_safe(self):
        alerts, off = await self.minutes_of_limits(refused=(60.5, 180.5), stale_until=10_000)
        self.assertEqual(len(alerts), 2)  # the 5-minute "no data" alert, then the fail-safe notice
        self.assertTrue(off)  # and the fail-safe after BLIND_OFF_SECONDS

    async def test_status_says_why_there_is_no_data(self):
        worker = self.worker()
        snapshot = await worker.status_snapshot({"voltage": None, "problem": ("limit", "x")})
        self.assertIn("ліміт API", bot.status_message(**snapshot))


class StatusWithoutDataTest(EntryTestCase):
    """A /status whose own Deye read fails says protection is down only if the cron's
    check is without data too (its notify state has "blind_since")."""

    UNREACHABLE = logic.Reading(problem=("unreachable", "TimeoutError"))

    async def status(self, notify_state=None, run=None):
        state = {} if notify_state is None else {entry.NOTIFY_KEY: json.dumps(notify_state)}
        worker = self.worker(state)
        worker.deye_reading = mock.AsyncMock(return_value=self.UNREACHABLE)
        return bot.status_message(**await worker.status_snapshot({} if run is None else run))

    async def test_on_demand_failure_while_the_cron_has_data(self):
        for state in (None, {"off_since": 1000.0}):  # no notify state yet, or one without a gap
            text = await self.status(state)
            self.assertIn("Для цієї відповіді не вдалося отримати дані", text)
            self.assertIn("Deye Cloud не відповідає", text)
            self.assertIn("🛡 Автоматичний захист працює", text)

    async def test_failing_cron_runs_are_not_called_working(self):
        """The cron read Deye but its runs fail (store, Shelly): "error" without a gap.
        The reply must not claim protection works."""
        text = await self.status({"error": {"sig": "ApiError", "at": 1000.0}})
        self.assertIn("Немає свіжих даних", text)
        self.assertIn("тимчасово не працює", text)

    async def test_on_demand_failure_while_the_cron_is_blind(self):
        text = await self.status({"blind_since": 1000.0})
        self.assertIn("Немає свіжих даних", text)
        self.assertIn("тимчасово не працює", text)

    async def test_unreadable_notify_state_is_taken_as_down(self):
        worker = self.worker()
        worker.deye_reading = mock.AsyncMock(return_value=self.UNREACHABLE)
        worker.load_notify_state = mock.AsyncMock(return_value=None)
        self.assertIn("тимчасово не працює", bot.status_message(**await worker.status_snapshot({})))

    async def test_the_crons_own_failed_reading_is_down(self):
        # Polling mode: the reply shows the cron run's reading, which had no voltage.
        text = await self.status(None, run={"voltage": None, "problem": ("unreachable", "x")})
        self.assertIn("тимчасово не працює", text)


class DeyeTokenWithoutKvTest(EntryTestCase):
    """A KV outage must not blind the guard (no token) or make it log in every minute."""

    def kv_down(self, worker):
        worker.env.STATE.get = mock.AsyncMock(side_effect=RuntimeError("KV down"))
        worker.env.STATE.put = mock.AsyncMock(side_effect=RuntimeError("KV down"))

    async def test_logs_in_once_and_reuses_the_token_from_memory(self):
        worker = self.worker()
        self.kv_down(worker)
        login = {"success": True, "accessToken": "fresh", "expiresIn": "5184000"}
        worker.deye_post = mock.AsyncMock(return_value=(200, login))
        self.assertEqual(await worker.deye_token(SECRETS), "fresh")
        self.assertEqual(await worker.deye_token(SECRETS), "fresh")
        self.assertEqual(worker.deye_post.await_count, 1)

    async def test_a_refused_login_backs_off_in_memory(self):
        worker = self.worker()
        self.kv_down(worker)
        worker.deye_post = mock.AsyncMock(return_value=(200, {"success": False, "msg": "bad password"}))
        for _ in range(3):
            with self.assertRaises(logic.ApiError):
                await worker.deye_token(SECRETS)
        self.assertEqual(worker.deye_post.await_count, 1)


class DataWatchTest(EntryTestCase):
    """A /status reply saying Deye has no data makes the cron tell when data is back."""

    NO_DATA = logic.Reading(problem=("unreachable", "AbortError"))

    def chat_worker(self):
        worker = self.worker({entry.DESIRED_KEY: logic.OFF}, plug=logic.OFF)
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        self.sent = []

        async def send_telegram(text, reply_to=None, markup=None):
            self.sent.append(text)
            return True

        worker.send_telegram = send_telegram
        return worker

    async def ask_status(self, worker, at, reading):
        worker.deye_reading = mock.AsyncMock(return_value=reading)
        update = {"message": {"chat": {"id": -100}, "message_id": 7, "from": {"id": 1}, "text": "/status"}}
        with mock.patch.object(entry.time, "time", return_value=at):
            await worker.handle_updates([update], {}, live=True)

    async def cron(self, worker, state, at, reading):
        worker.deye_reading = mock.AsyncMock(return_value=reading)
        outbox = []
        with mock.patch.object(entry.time, "time", return_value=at):
            await worker.check(state, outbox, {})
        return [m for m in outbox if m]

    async def test_no_data_reply_is_followed_by_the_return_message(self):
        worker, state = self.chat_worker(), {}
        await self.ask_status(worker, 1000, self.NO_DATA)
        self.assertIn("\n❔ ", self.sent[0])  # the reply's "no data" line, either wording
        self.assertEqual(worker.plug_data[entry.DATA_WATCH_KEY], "1000")
        # The cron's own blind runs keep the watch; the first one with data tells.
        self.assertEqual(await self.cron(worker, state, 1030, self.NO_DATA), [])
        self.assertIn(entry.DATA_WATCH_KEY, worker.plug_data)
        told = await self.cron(worker, state, 1100, logic.Reading(5.5))
        self.assertEqual(len(told), 1)
        self.assertIn("знову надходять", told[0])
        self.assertNotIn(entry.DATA_WATCH_KEY, worker.plug_data)
        self.assertEqual(await self.cron(worker, state, 1160, logic.Reading(5.5)), [])  # once

    async def test_the_watch_is_set_in_one_store_call(self):
        """A reply that finds an older watch can't skip its write and then lose it to a
        cron run taking that watch in between: check and write are one DO request."""
        worker = self.chat_worker()
        store = worker.plug()
        get, put = store.get_value, store.put_value

        async def get_value(key):
            self.assertNotEqual(key, entry.DATA_WATCH_KEY, "checked apart from the write")
            return await get(key)

        async def put_value(key, value, ttl=0):
            self.assertNotEqual(key, entry.DATA_WATCH_KEY, "written apart from the check")
            return await put(key, value, ttl)

        store.get_value, store.put_value = get_value, put_value
        store.put_if_absent = mock.AsyncMock(return_value="1")
        await self.ask_status(worker, 1000, self.NO_DATA)
        store.put_if_absent.assert_awaited_once_with(entry.DATA_WATCH_KEY, "1000")

    async def test_put_if_absent_keeps_an_existing_value(self):
        store = FakeNamespace().get("plug")
        self.assertEqual(await store.put_if_absent(entry.DATA_WATCH_KEY, "1000"), "1")
        self.assertEqual(await store.put_if_absent(entry.DATA_WATCH_KEY, "1100"), "")
        self.assertEqual(await store.get_value(entry.DATA_WATCH_KEY), "1000")
        await store.delete_value(entry.DATA_WATCH_KEY)
        self.assertEqual(await store.put_if_absent(entry.DATA_WATCH_KEY, "1200"), "1")

    async def test_while_runs_fail_the_return_does_not_claim_protection(self):
        """A reply during failing runs says protection is down; the follow-up must not
        contradict it. When the run then succeeds, the recovery note goes out with it."""
        worker = self.chat_worker()
        failing = {"error": {"sig": "ApiError", "at": 900.0}}
        worker.env.STATE.data[entry.NOTIFY_KEY] = json.dumps(failing)
        await self.ask_status(worker, 1000, self.NO_DATA)
        self.assertIn("тимчасово не працює", self.sent[0])
        self.sent.clear()
        worker.deye_reading = mock.AsyncMock(return_value=logic.Reading(5.5))
        with mock.patch.object(entry.time, "time", return_value=1100):
            await worker.scheduled(None)
        back = [m for m in self.sent if "знову надходять" in m]
        self.assertEqual(len(back), 1)
        self.assertNotIn("Захист бойлера працює", back[0])
        self.assertIn(entry.notify.RECOVERED_MESSAGE, self.sent)  # this run got through
        self.assertLess(self.sent.index(back[0]), self.sent.index(entry.notify.RECOVERED_MESSAGE))

    async def test_the_first_unanswered_reply_is_kept(self):
        worker = self.chat_worker()
        await self.ask_status(worker, 1000, self.NO_DATA)
        await self.ask_status(worker, 1100, self.NO_DATA)
        self.assertEqual(worker.plug_data[entry.DATA_WATCH_KEY], "1000")

    async def test_a_reply_with_data_sets_no_watch(self):
        worker = self.chat_worker()
        await self.ask_status(worker, 1000, logic.Reading(230.0, soc=80.0, load=0.0))
        self.assertNotIn(entry.DATA_WATCH_KEY, worker.plug_data)

    async def test_after_the_blind_alert_the_return_is_told_once(self):
        worker, state = self.chat_worker(), {"blind_since": 400, "blind_notified": True}
        await self.ask_status(worker, 1000, self.NO_DATA)
        told = await self.cron(worker, state, 1600, logic.Reading(5.5))
        self.assertEqual(len([m for m in told if "знову надходять" in m]), 1)
        self.assertIn("не було 20 хв", told[0])

    async def test_a_store_error_never_breaks_the_reply_or_the_run(self):
        worker, state = self.chat_worker(), {}
        store, delete = worker.plug(), worker.plug().delete_value
        store.put_if_absent = mock.AsyncMock(side_effect=RuntimeError("Network connection lost."))
        await self.ask_status(worker, 1000, self.NO_DATA)
        self.assertEqual(len(self.sent), 1)  # the reply still went out
        self.assertEqual(store.put_if_absent.await_count, 2)  # retried once

        async def failing_delete(key):
            if key == entry.DATA_WATCH_KEY:
                raise RuntimeError("Network connection lost.")
            return await delete(key)

        store.delete_value = failing_delete
        self.assertEqual(await self.cron(worker, state, 1100, logic.Reading(5.5)), [])  # the run goes on


class WebhookReplayTest(EntryTestCase):
    async def test_duplicate_update_is_handled_once(self):
        worker = self.worker()
        worker.handle_updates = mock.AsyncMock()
        await worker.handle_webhook_update({"update_id": 5})
        await worker.handle_webhook_update({"update_id": 5})
        await worker.handle_webhook_update({"update_id": 4})
        self.assertEqual(worker.handle_updates.await_count, 1)

    async def test_the_guard_expires_before_telegram_restarts_its_ids(self):
        """After a week without updates Telegram picks the next update_id at random; a
        guard without an expiry would drop a lower one as a replay for good."""
        worker = self.worker()
        worker.handle_updates = mock.AsyncMock()
        worker.kv_put = mock.AsyncMock()
        await worker.handle_webhook_update({"update_id": 900_000_000})
        ttl = worker.kv_put.await_args.kwargs["ttl"]
        self.assertTrue(60 <= ttl < 7 * 24 * 3600)


class WebhookSecretTest(EntryTestCase):
    def test_weak_secret_means_polling(self):
        worker = self.worker()
        worker.env.TELEGRAM_WEBHOOK_SECRET = "short"  # noqa: S105 - deliberately invalid
        self.assertIsNone(worker.webhook_secret())
        worker.env.TELEGRAM_WEBHOOK_SECRET = "a" * 40
        self.assertEqual(worker.webhook_secret(), "a" * 40)

    def telegram_worker(self, secret=None):
        worker = self.worker()
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        if secret:
            worker.env.TELEGRAM_WEBHOOK_SECRET = secret
        return worker

    async def test_polling_reports_conflict_ok_or_unknown(self):
        worker = self.telegram_worker()
        worker.telegram = mock.AsyncMock(return_value=(False, REFUSED))
        self.assertEqual(await worker.answer_commands({}), "conflict")
        worker.telegram = mock.AsyncMock(return_value=(False, None))  # timeout, 5xx, ...
        self.assertIs(await worker.answer_commands({}), entry.UNKNOWN)
        worker.telegram = mock.AsyncMock(return_value=(True, {"ok": True, "result": []}))
        self.assertIsNone(await worker.answer_commands({}))

    async def test_webhook_mode_checks_the_webhook_hourly(self):
        secret = "s" * 40
        worker = self.telegram_worker(secret)
        info = {"ok": True, "result": {"url": "https://x.workers.dev" + entry.webhook.webhook_path(secret)}}
        worker.telegram = mock.AsyncMock(return_value=(True, info))
        on_the_hour = 1_800_000_000 - 1_800_000_000 % 3600 + 5
        self.assertIsNone(await worker.check_webhook(secret, on_the_hour))
        self.assertIs(await worker.check_webhook(secret, on_the_hour + 60), entry.UNKNOWN)
        self.assertEqual(worker.telegram.await_count, 1)  # other minutes: no call, no KV
        worker.telegram = mock.AsyncMock(return_value=(True, {"ok": True, "result": {"url": ""}}))
        self.assertEqual(await worker.check_webhook(secret, on_the_hour + 3600), "missing")


class ScheduledTimeTest(unittest.TestCase):
    def test_uses_the_cron_time_not_the_clock(self):
        controller = types.SimpleNamespace(scheduledTime=1_800_000_000_000)
        self.assertEqual(entry.scheduled_time(controller), 1_800_000_000)
        with mock.patch.object(entry.time, "time", return_value=42.0):
            self.assertEqual(entry.scheduled_time(None), 42.0)


REFUSED = {"ok": False, "error_code": 409, "description": "Conflict: webhook is active"}


class ScheduledTest(EntryTestCase):
    def scheduled_worker(self, telegram_result):
        worker = self.worker()
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        self.events = []

        async def check(state, outbox, run):
            outbox.append("grid alert")

        async def send_telegram(text, reply_to=None, markup=None):
            self.events.append(text)
            return True

        async def telegram(method, payload):
            self.events.append(method)
            return telegram_result

        worker.check, worker.send_telegram, worker.telegram = check, send_telegram, telegram
        return worker

    async def test_alerts_go_out_before_commands_are_handled(self):
        worker = self.scheduled_worker((True, {"ok": True, "result": []}))
        await worker.scheduled(None)
        self.assertEqual(self.events, ["grid alert", "getUpdates"])

    def saved_state(self, worker):
        return entry.json.loads(worker.env.STATE.data[entry.NOTIFY_KEY])

    async def test_an_unsent_alert_is_kept_and_sent_first_by_a_later_run(self):
        worker = self.scheduled_worker((False, REFUSED))
        telegram_up = False

        async def send(text, reply_to=None, markup=None):
            self.events.append(text)
            return telegram_up

        worker.send_telegram = send
        await worker.scheduled(None)
        warning = entry.notify.WEBHOOK_PROBLEM_MESSAGES["conflict"]
        # The warning queues up behind the alert instead of overtaking or replacing it.
        self.assertEqual(self.events, ["grid alert", "getUpdates", "grid alert"])
        self.assertEqual([m["text"] for m in self.saved_state(worker)["unsent"]], ["grid alert", warning])

        async def quiet_check(state, outbox, run):
            pass

        worker.check, telegram_up = quiet_check, True
        self.events.clear()
        await worker.scheduled(None)
        self.assertEqual(self.events, ["grid alert", warning, "getUpdates"])
        self.assertNotIn("unsent", self.saved_state(worker))
        self.events.clear()
        await worker.scheduled(None)
        self.assertEqual(self.events, ["getUpdates"])  # sent once, not again

    async def test_an_alert_that_waited_says_how_late_it_is(self):
        worker = self.scheduled_worker((True, {"ok": True, "result": []}))
        old = {"unsent": [{"text": "grid alert", "at": entry.time.time() - 15 * 60}]}
        worker.env.STATE.data[entry.NOTIFY_KEY] = entry.json.dumps(old)

        async def quiet_check(state, outbox, run):
            pass

        worker.check = quiet_check
        await worker.scheduled(None)
        self.assertIn("затрималося на 15 хв", self.events[0])
        self.assertTrue(self.events[0].endswith("grid alert"))

    async def test_a_kv_outage_does_not_stop_the_plug_logic(self):
        """Grid lost while KV can't be read: the boiler is still switched off, the
        alert still goes out, and nothing is saved over the unread notify state."""
        worker = self.worker({entry.DESIRED_KEY: logic.ON}, plug=logic.ON, voltage=0.0)
        worker.env.TELEGRAM_BOT_TOKEN = "123456789:" + "A" * 35
        worker.env.TELEGRAM_CHAT_ID = "-100"
        sent = []

        async def telegram(method, payload):
            if method == "sendMessage":
                sent.append(payload["text"])
            return True, {"ok": True, "result": []}

        worker.telegram = telegram
        worker.env.STATE.get = mock.AsyncMock(side_effect=RuntimeError("KV down"))
        worker.env.STATE.put = mock.AsyncMock(side_effect=RuntimeError("KV down"))
        await worker.scheduled(None)
        self.assertEqual(self.switched, [logic.OFF])
        self.assertEqual(len([m for m in sent if "Зникло світло" in m]), 1)
        self.assertNotIn(entry.NOTIFY_KEY, worker.env.STATE.data)

    async def test_a_blip_does_not_repeat_the_conflict_warning(self):
        worker = self.scheduled_worker((False, REFUSED))
        await worker.scheduled(None)
        warning = entry.notify.WEBHOOK_PROBLEM_MESSAGES["conflict"]
        self.assertEqual(self.events.count(warning), 1)
        worker.telegram = mock.AsyncMock(return_value=(False, None))  # a blip
        await worker.scheduled(None)
        worker.telegram = mock.AsyncMock(return_value=(False, REFUSED))
        await worker.scheduled(None)
        self.assertEqual(self.events.count(warning), 1)


if __name__ == "__main__":
    unittest.main()
