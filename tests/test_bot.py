import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import bot

CHAT = "-1001234567890"


ADMIN = 111
NOW = 1_800_000_000


def update(update_id, text, chat_id=CHAT, message_id=None, user_id=ADMIN):
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id or update_id,
            "from": {"id": user_id},
            "chat": {"id": int(chat_id)},
            "text": text,
        },
    }


def press(update_id, data="boiler:off", user_id=ADMIN, chat_id=CHAT, panel_date=NOW - 60):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"q{update_id}",
            "from": {"id": user_id},
            "data": data,
            "message": {"message_id": 50, "date": panel_date, "chat": {"id": int(chat_id)}},
        },
    }


LIMITS = {"off_below": 205.0, "high_off": 265.0, "on_at": 210.0, "high_on": 255.0}


class CommandParsingTest(unittest.TestCase):
    def test_command_of(self):
        self.assertEqual(bot.command_of("/status"), "/status")
        self.assertEqual(bot.command_of("/status@elecricity_guard_bot please"), "/status")
        self.assertEqual(bot.command_of("/STATUS"), "/status")
        self.assertIsNone(bot.command_of("status"))
        self.assertIsNone(bot.command_of(None))

    def test_only_allowed_chat_and_known_commands(self):
        updates = [
            update(1, "/status"),
            update(2, "/status", chat_id="555"),  # stranger in a private chat
            update(3, "hello"),
            update(4, "/turn_off"),  # unknown / not supported: ignored
            update(5, "/help@elecricity_guard_bot"),
            {"update_id": 6, "edited_message": {"text": "/status"}},
            update(7, "/boiler", user_id=222),
        ]
        self.assertEqual(
            bot.requests(updates, CHAT), [("/status", 1, ADMIN), ("/help", 5, ADMIN), ("/boiler", 7, 222)]
        )

    def test_one_reply_per_kind_to_the_latest(self):
        found = [
            ("/status", 10, 1),
            ("/start", 11, 1),
            ("/status", 12, 2),
            ("/help", 13, 1),
            ("/boiler", 14, 1),
        ]
        self.assertEqual(
            bot.replies(found),
            {
                "status": {"reply_to": 12, "user": 2},
                "help": {"reply_to": 13, "user": 1},
                "boiler": {"reply_to": 14, "user": 1},
            },
        )

    def test_keyboard_buttons_map_to_commands(self):
        self.assertEqual(bot.command_of("📊 Покажи поточний статус"), "/status")
        self.assertEqual(bot.command_of(" 🎛 Покажи панель керування "), "/boiler")
        self.assertIsNone(bot.command_of("покажи поточний статус"))  # only the exact button text
        updates = [update(1, bot.KEYBOARD_STATUS), update(2, bot.KEYBOARD_BOILER, user_id=222)]
        self.assertEqual(bot.requests(updates, CHAT), [("/status", 1, ADMIN), ("/boiler", 2, 222)])

    def test_reply_keyboard_matches_handled_texts(self):
        texts = {b["text"] for row in bot.REPLY_KEYBOARD["keyboard"] for b in row}
        self.assertEqual(texts, set(bot.KEYBOARD_COMMANDS))
        self.assertTrue(bot.REPLY_KEYBOARD["is_persistent"])

    def test_next_offset(self):
        self.assertEqual(bot.next_offset([update(7, "x"), update(9, "y")], 0), 10)
        self.assertEqual(bot.next_offset([], 42), 42)


class AdminButtonsTest(unittest.TestCase):
    ADMINS = frozenset({str(ADMIN)})

    def test_admin_ids(self):
        self.assertEqual(bot.admin_ids(" 111, 222 ,x,, "), {"111", "222"})
        self.assertEqual(bot.admin_ids(None), frozenset())
        self.assertEqual(bot.admin_ids(""), frozenset())

    def test_taps_only_from_allowed_chat_and_known_buttons(self):
        updates = [
            press(1),
            press(2, chat_id="555"),
            press(3, data="boiler:explode"),
            press(4, data="boiler:on"),
        ]
        found = bot.taps(updates, CHAT)
        self.assertEqual([t["action"] for t in found], ["off", "on"])
        self.assertEqual(
            found[0], {"id": "q1", "user": ADMIN, "action": "off", "panel": 50, "panel_date": NOW - 60}
        )

    def test_verdicts(self):
        self.assertEqual(bot.tap_verdict(bot.taps([press(1)], CHAT)[0], self.ADMINS, NOW), "ok")
        stranger = bot.taps([press(1, user_id=222)], CHAT)[0]
        self.assertEqual(bot.tap_verdict(stranger, self.ADMINS, NOW), "not_admin")
        self.assertEqual(bot.tap_verdict(stranger, frozenset(), NOW), "not_admin")  # no admins configured
        old = bot.taps([press(1, panel_date=NOW - bot.PANEL_TTL_SECONDS - 1)], CHAT)[0]
        self.assertEqual(bot.tap_verdict(old, self.ADMINS, NOW), "stale")
        undated = bot.taps([press(1, panel_date=None)], CHAT)[0]
        self.assertEqual(bot.tap_verdict(undated, self.ADMINS, NOW), "stale")

    def test_webhook_panels_expire_sooner(self):
        two_min = bot.taps([press(1, panel_date=NOW - 120)], CHAT)[0]
        self.assertEqual(bot.tap_verdict(two_min, self.ADMINS, NOW), "ok")  # polling
        live = bot.PANEL_TTL_LIVE_SECONDS
        self.assertEqual(bot.tap_verdict(two_min, self.ADMINS, NOW, live), "stale")
        fresh = bot.taps([press(1, panel_date=NOW - live)], CHAT)[0]
        self.assertEqual(bot.tap_verdict(fresh, self.ADMINS, NOW, live), "ok")

    def test_panel_message_states_the_real_ttl(self):
        self.assertTrue(bot.panel_message("s").endswith("Кнопки діють 3 хв."))
        self.assertTrue(bot.panel_message("s", bot.PANEL_TTL_LIVE_SECONDS).endswith("Кнопки діють 1 хв."))

    def test_control_message_says_switched_or_already(self):
        self.assertTrue(bot.control_message("on", "on", switched=True).startswith("🔌 Бойлер увімкнено."))
        already_on = bot.control_message("on", "on", switched=False)
        self.assertEqual(already_on, "🔌 Бойлер вже увімкнено. Ним керує автоматичний захист.")
        self.assertTrue(
            bot.control_message("off", "off", switched=True).startswith("⛔ Бойлер вимкнено вручну.")
        )
        already_off = bot.control_message("off", "off", switched=False)
        self.assertTrue(already_off.startswith("⛔ Бойлер вже вимкнено."))
        self.assertIn("не увімкнеться сам", already_off)
        self.assertEqual(bot.control_message("on", None, switched=False), bot.AUTO_WAIT_MESSAGE)  # on battery

    def test_refused_on_says_why(self):
        def reply(voltage, off_grid=False):
            limits = {"on_at": 210.0, "high_on": 255.0}
            return bot.control_message("on", None, False, voltage=voltage, off_grid=off_grid, limits=limits)

        self.assertEqual(reply(240.0, off_grid=True), bot.AUTO_WAIT_OFF_GRID_MESSAGE)
        self.assertIn("напруга (196 В) нижча за поріг увімкнення бойлера (210 В)", reply(196.0))
        band = reply(209.0)  # dead band after a low-voltage switch-off: not "out of range"
        self.assertIn("напруга (209 В) нижча за поріг увімкнення бойлера (210 В)", band)
        self.assertIn("коли напруга підніметься до 210 В.", band)
        self.assertNotIn("поза нормою", band)
        # Thresholds unknown (a config error): no guessed numbers.
        unknown = bot.control_message("on", None, False, voltage=196.0)
        self.assertEqual(unknown, bot.AUTO_WAIT_CONFIG_MESSAGE)
        high = reply(258.0)
        self.assertIn("напруга (258 В) вища за поріг увімкнення бойлера (255 В)", high)
        self.assertIn("коли напруга опуститься до 255 В.", high)
        waits = bot.control_message(
            "on",
            None,
            False,
            voltage=209.0,
            limits={"on_at": 210.0, "high_on": 255.0, "cooldown_minutes": 10},
        )
        self.assertIn("підніметься до 210 В і протримається 10 хв.", waits)
        for no_grid in (None, 0.0):
            self.assertEqual(reply(no_grid), bot.AUTO_WAIT_MESSAGE)
            self.assertEqual(reply(no_grid, off_grid=True), bot.AUTO_WAIT_MESSAGE)  # an outage

    def test_not_admin_message_shows_id(self):
        self.assertIn("222", bot.not_admin_message(222, configured=True))
        self.assertIn("не налаштоване", bot.not_admin_message(222, configured=False))


class StatusMessageTest(unittest.TestCase):
    def test_grid_ok(self):
        text = bot.status_message(226.4, "on", 87.0)
        self.assertIn("Світло є (мережа 226 В)", text)
        self.assertIn("Бойлер увімкнений", text)
        self.assertIn("Батарея 87%", text)
        self.assertIn("захист працює", text)

    def test_outage(self):
        text = bot.status_message(0.0, "off", 64.0)
        self.assertIn("Світла немає (мережа 0 В)", text)
        self.assertIn("Бойлер вимкнений", text)

    def test_unknowns(self):
        text = bot.status_message(None, None, None)
        self.assertIn("Немає свіжих даних", text)
        self.assertIn("Стан бойлера невідомий", text)
        self.assertNotIn("Батарея", text)
        self.assertIn("тимчасово не працює", text)

    def test_failed_reply_read_while_the_guard_has_data(self):
        # Only this reply's own Deye read failed: the every-minute check still reads Deye.
        text = bot.status_message(
            None, "off", None, no_data_reason="Deye Cloud не відповідає", guard_has_data=True
        )
        self.assertIn(
            "Для цієї відповіді не вдалося отримати дані від інвертора Deye: Deye Cloud не відповідає", text
        )
        self.assertIn("🛡 Автоматичний захист працює", text)
        self.assertNotIn("тимчасово не працює", text)
        for unknown in (False, None):  # the guard is without data too, or nobody knows
            text = bot.status_message(None, "off", None, guard_has_data=unknown)
            self.assertIn("Немає свіжих даних", text)
            self.assertIn("тимчасово не працює", text)

    def test_power_line(self):
        heating = bot.status_message(226.0, "on", 90.0, power=1712.4)
        self.assertIn("⚡️ Потужність: 1712 Вт (гріє воду)", heating)
        self.assertIn("⚡️ Потужність: 1 Вт (вода нагріта)", bot.status_message(226.0, "on", 90.0, power=1.4))
        self.assertNotIn("Потужність", bot.status_message(226.0, "on", 90.0))  # unknown power
        self.assertNotIn("Потужність", bot.status_message(0.0, "off", 90.0, power=0.0))  # off: obvious

    def test_backup_load_line(self):
        text = bot.status_message(0.0, "off", 64.0, load=642.6)
        self.assertIn("🏠 Навантаження на резервний вихід інвертора: 643 Вт", text)
        self.assertNotIn("резервний вихід", bot.status_message(226.0, "on", 90.0))  # unknown load

    def test_manual_off_line(self):
        self.assertIn("Ручний режим", bot.status_message(226.0, "off", 80.0, manual_off=True))
        self.assertNotIn("Ручний режим", bot.status_message(226.0, "on", 80.0))

    def test_low_and_high_voltage_with_grid_present(self):
        low = bot.status_message(190.0, "off", 80.0, **LIMITS)
        self.assertIn("Світло є, але напруга занизька для бойлера: 190 В\n", low)
        self.assertNotIn("поріг", low)  # only the ⏳ line names a threshold: the switch-on one
        self.assertNotIn("Інвертор", low)  # its own low limit (180 V) is far below OFF_VOLTAGE
        high = bot.status_message(268.0, "off", 80.0, **LIMITS)
        self.assertIn("Світло є, але напруга зависока для бойлера: 268 В\n", high)
        self.assertNotIn("поріг", high)
        self.assertIn("Інвертор відключився від мережі", high)  # relay unknown: by voltage

    def test_grid_relay(self):
        def text(voltage, relay):
            return bot.status_message(voltage, "off", 80.0, relay=relay)

        self.assertIn("Інвертор відключився від мережі", text(240.0, "Break"))
        self.assertNotIn("Інвертор", text(240.0, "Pull-in"))
        self.assertNotIn("Інвертор", text(240.0, "--"))  # unknown value: voltage decides
        self.assertNotIn("Інвертор", text(268.0, "Pull-in"))  # the relay says it's still on grid
        self.assertNotIn("Інвертор", text(0.0, "Break"))  # an outage, not a cut-off
        self.assertNotIn("Інвертор", bot.status_message(230.0, "on", 80.0))

    def test_battery_line(self):
        def text(soc, watts):
            return bot.status_message(230.0, "on", soc, battery=watts)

        self.assertIn("🔋 Батарея 80%, заряджається: 1200 Вт", text(80.0, -1200.4))
        self.assertIn("🔋 Батарея 64%, розряджається: 640 Вт", text(64.0, 640.0))
        self.assertIn("🔋 Батарея 100%, повністю заряджена", text(100.0, -47.0))  # a trickle, not "charging"
        self.assertIn("🔋 Батарея 100%, повністю заряджена", text(100.0, -5.0))
        self.assertIn("🔋 Батарея 100%, розряджається: 300 Вт", text(100.0, 300.0))
        self.assertIn("🔋 Батарея 99%, заряджається: 47 Вт", text(99.0, -47.0))
        self.assertIn("🔋 Батарея 60%, не заряджається і не розряджається", text(60.0, -5.0))
        self.assertIn("🔋 Батарея заряджається: 300 Вт", text(None, -300.0))
        self.assertIn("🔋 Батарея 80%\n", text(80.0, None))  # power unknown
        self.assertNotIn("Батарея", text(None, None))

    def test_time_to_full_replaces_the_charging_time(self):
        def text(**kwargs):
            return bot.status_message(
                230.0, "on", 80.0, battery=-1000.0, durations={"battery": (2700, True)}, **kwargs
            )

        self.assertIn("🔋 Батарея 80%, заряджається: 1000 Вт, до 100% ≈ 2 год\n", text(full_seconds=7200))
        self.assertIn("🔋 Батарея 80%, заряджається 45 хв: 1000 Вт\n", text())  # capacity unknown

    def test_time_to_empty_follows_the_discharging_time(self):
        def text(**kwargs):
            return bot.status_message(
                0.0, "off", 70.0, battery=900.0, durations={"battery": (2700, True)}, **kwargs
            )

        self.assertIn(
            "🔋 Батарея 70%, розряджається 45 хв: 900 Вт, до 10% ≈ 3 год 20 хв\n",
            text(empty_seconds=12000, empty_percent=10),
        )
        self.assertIn("🔋 Батарея 70%, розряджається 45 хв: 900 Вт\n", text())  # capacity unknown

    def test_grid_power_line(self):
        text = bot.status_message(230.0, "on", 80.0, grid_power=2415.0, load=640.0)
        self.assertIn("🔌 Споживання з мережі: 2415 Вт (≈10 А)\n🏠 Навантаження", text)
        negative = bot.status_message(230.0, "on", 80.0, grid_power=-2415.0)  # no solar: still drawn
        self.assertIn("🔌 Споживання з мережі: 2415 Вт (≈10 А)", negative)
        self.assertNotIn("🔌", bot.status_message(0.0, "off", 80.0, grid_power=3.0))  # an outage
        self.assertNotIn("🔌", bot.status_message(230.0, "on", 80.0))  # unknown

    def test_grid_line_prefers_deyes_measured_current(self):
        text = bot.status_message(215.2, "on", 93.0, grid_power=1173.0, grid_current=5.54)
        self.assertIn("🔌 Споживання з мережі: 1173 Вт (≈6 А)", text)  # computed: 1173 / 215.2 = 5.45
        computed = bot.status_message(215.2, "on", 93.0, grid_power=1173.0)
        self.assertIn("🔌 Споживання з мережі: 1173 Вт (≈5 А)", computed)

    def test_grid_current_out_of_step_is_ignored(self):
        def line(amps):
            return bot.grid_power_line(2400.0, 240.0, amps)

        self.assertEqual(line(10.4), "🔌 Споживання з мережі: 2400 Вт (≈10 А)")  # measured
        self.assertEqual(line(0.0), "🔌 Споживання з мережі: 2400 Вт (≈10 А)")  # stale or zero: computed
        self.assertEqual(line(40.0), "🔌 Споживання з мережі: 2400 Вт (≈10 А)")  # far too big: computed
        self.assertEqual(line(-11.0), "🔌 Споживання з мережі: 2400 Вт (≈11 А)")  # either sign
        self.assertEqual(bot.grid_power_line(0.0, 240.0, 0.0), "🔌 Споживання з мережі: 0 Вт (≈0 А)")

    def test_no_grid_line_while_off_grid(self):
        cut_off = bot.status_message(270.0, "off", 80.0, grid_power=150.0, relay="Break", **LIMITS)
        self.assertIn("Інвертор відключився від мережі", cut_off)
        self.assertNotIn("Споживання з мережі", cut_off)
        idle = bot.status_message(230.0, "off", 80.0, grid_power=0.0, **LIMITS)  # relay unknown: no guess
        self.assertNotIn("Інвертор відключився від мережі", idle)
        self.assertIn("Споживання з мережі: 0 Вт", idle)

    def test_load_line_with_ac_and_battery_current(self):
        text = bot.status_message(223.0, "on", 100.0, load=3405.0, load_amps=64.2)
        self.assertIn(
            "🏠 Навантаження на резервний вихід інвертора: 3405 Вт (≈15 А), з батареї було б ≈64 А\n", text
        )
        self.assertIn("3405 Вт (≈15 А)\n", bot.status_message(223.0, "on", 100.0, load=3405.0))  # DC unknown
        outage = bot.status_message(0.0, "off", 80.0, load=1930.0, load_amps=38.3)
        self.assertIn("1930 Вт (≈8 А), з батареї ≈38 А\n", outage)  # the inverter's own 230 V
        cut_off = bot.status_message(240.0, "off", 80.0, load=1930.0, load_amps=38.3, relay="Break")
        self.assertIn("1930 Вт (≈8 А), з батареї ≈38 А\n", cut_off)

    def test_cooldown_line_only_while_in_range(self):
        # Right after a dip the saved wait lags behind this reading.
        countdown = "Напруга в нормі"
        self.assertNotIn(countdown, bot.status_message(196.0, "off", 80.0, wait_seconds=290, **LIMITS))
        self.assertNotIn(countdown, bot.status_message(240.0, "off", 80.0, wait_seconds=290, relay="Break"))
        self.assertIn(countdown, bot.status_message(240.0, "off", 80.0, wait_seconds=290, relay="Pull-in"))

    def test_the_screenshot_of_2026_11_07(self):
        text = bot.status_message(191.0, "off", 41.0, **{**LIMITS, "on_at": 220.0}, cooldown_minutes=10)
        self.assertIn("📉 Світло є, але напруга занизька для бойлера: 191 В\n", text)
        self.assertIn(
            "⏳ Бойлер увімкнеться сам, коли напруга підніметься до 220 В і протримається 10 хв", text
        )
        self.assertNotIn("205", text)

    def test_why_an_off_boiler_stays_off(self):
        def text(voltage, plug="off", **kwargs):
            return bot.status_message(voltage, plug, 80.0, cooldown_minutes=10, **LIMITS, **kwargs)

        self.assertIn(
            "⏳ Бойлер увімкнеться сам, коли напруга підніметься до 210 В і протримається 10 хв", text(209.0)
        )
        self.assertIn("підніметься до 210 В", text(196.0))
        self.assertIn("⏳ Бойлер увімкнеться сам, коли напруга опуститься до 255 В", text(258.0))
        self.assertIn("опуститься до 255 В", text(268.0))
        for quiet in (
            text(230.0),  # in range: nothing to wait for (or the cooldown line says it)
            text(209.0, plug="on"),
            text(209.0, manual_off=True),
            text(0.0),  # an outage
            text(240.0, relay="Break"),  # off grid: its own line says why
            text(None),
        ):
            self.assertNotIn("Бойлер увімкнеться сам", quiet)
        # Thresholds unknown (a config error): no guessed numbers, no "low".
        unknown = bot.status_message(196.0, "off", 80.0, cooldown_minutes=10)
        self.assertIn("💡 Світло є (мережа 196 В)", unknown)
        self.assertNotIn("Бойлер увімкнеться сам", unknown)

    def test_durations(self):
        def text(**kwargs):
            return bot.status_message(216.0, "on", 77.0, battery=-1031.0, power=1433.0, **kwargs)

        full = text(
            durations={
                "grid": (190 * 60, True),
                "battery": (45 * 60, True),
                "boiler": (190 * 60, True),
                "heated": 85 * 60,
            }
        )
        self.assertIn("💡 Світло є 3 год 10 хв (мережа 216 В)", full)
        self.assertIn("🔥 Бойлер увімкнений 3 год 10 хв, з них нагрівав воду 1 год 25 хв", full)
        self.assertIn("🔋 Батарея 77%, заряджається 45 хв: 1031 Вт", full)
        days = text(
            durations={"grid": (50 * 3600, True), "boiler": (50 * 3600, True), "heated": 26 * 3600 + 40 * 60}
        )
        self.assertIn("💡 Світло є 2 дні 2 год (мережа 216 В)", days)
        self.assertIn("🔥 Бойлер увімкнений 2 дні 2 год, з них нагрівав воду 1 день 2 год", days)
        unsure = text(durations={"grid": (3600, False), "boiler": (600, True), "heated": 10})
        self.assertIn("💡 Світло є понад 1 год (мережа 216 В)", unsure)
        self.assertIn("🔥 Бойлер увімкнений 10 хв, воду ще не нагрівав", unsure)
        plain = text()
        self.assertIn("💡 Світло є (мережа 216 В)", plain)
        self.assertIn("🔥 Бойлер увімкнений\n", plain)
        self.assertIn("заряджається: 1031 Вт", plain)
        low = bot.status_message(191.0, "off", 41.0, durations={"grid": (7200, True)}, **LIMITS)
        self.assertIn("📉 Світло є 2 год, але напруга занизька для бойлера: 191 В", low)

    def test_cooldown_line(self):
        text = bot.status_message(230.0, "off", 80.0, wait_seconds=290)
        self.assertIn("бойлер увімкнеться за ~5 хв", text)
        done = bot.status_message(230.0, "off", 80.0, wait_seconds=0)  # over, switch-on next run
        self.assertIn("⏳ Напруга стабільна: бойлер увімкнеться протягом хвилини", done)
        self.assertNotIn("⏳", bot.status_message(230.0, "off", 80.0, wait_seconds=None))
        self.assertNotIn("⏳", bot.status_message(230.0, "on", 80.0, wait_seconds=0))
        self.assertNotIn("⏳", bot.status_message(230.0, "off", 80.0, manual_off=True, wait_seconds=290))


if __name__ == "__main__":
    unittest.main()
