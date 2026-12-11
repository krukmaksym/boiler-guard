import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import notify

T0 = 1_800_000_000
TOKEN = "123456789:" + "A" * 35


class TelegramUrlTest(unittest.TestCase):
    def test_valid_token(self):
        self.assertEqual(notify.telegram_send_url(TOKEN), f"https://api.telegram.org/bot{TOKEN}/sendMessage")

    def test_method_allowlist(self):
        self.assertTrue(notify.telegram_api_url(TOKEN, "getUpdates").endswith("/getUpdates"))
        self.assertTrue(notify.telegram_api_url(TOKEN, "answerCallbackQuery"))  # webhook mode
        self.assertTrue(notify.telegram_api_url(TOKEN, "getWebhookInfo"))  # read-only check
        # The Worker can never (re)configure its own webhook; only the setup script can.
        for method in ("deleteMessage", "setWebhook", "deleteWebhook", "sendMessage/../x"):
            with self.assertRaises(notify.NotifyError):
                notify.telegram_api_url(TOKEN, method)

    def test_setup_allowlist_is_separate(self):
        for method in ("setWebhook", "deleteWebhook", "getWebhookInfo"):
            self.assertTrue(notify.telegram_api_url(TOKEN, method, allowed=notify.SETUP_METHODS))
        for method in ("sendMessage", "getUpdates"):
            with self.assertRaises(notify.NotifyError):
                notify.telegram_api_url(TOKEN, method, allowed=notify.SETUP_METHODS)

    def test_rejects_odd_tokens(self):
        for bad in (None, "", "abc", "123:short", f"{TOKEN}/../../x", "evil.com/bot1:" + "A" * 35):
            with self.assertRaises(notify.NotifyError):
                notify.telegram_send_url(bad)


class BlindTest(unittest.TestCase):
    def test_notifies_once_after_5_minutes_then_recovers(self):
        state = {}
        self.assertIsNone(notify.on_voltage(state, None, T0))
        self.assertIsNone(notify.on_voltage(state, None, T0 + 4 * 60))
        msg = notify.on_voltage(state, None, T0 + 5 * 60, "stale")
        self.assertIn("5 хвилин", msg)
        self.assertIn("не оновлюються", msg)
        self.assertIsNone(notify.on_voltage(state, None, T0 + 30 * 60))  # no repeat
        recovered = notify.on_voltage(state, 226.4, T0 + 32 * 60)
        self.assertIn("знову надходять", recovered)
        self.assertIn("226 В", recovered)
        self.assertIn("не було 32 хв", recovered)
        self.assertEqual(state, {})

    def test_unknown_reason_is_left_out(self):
        self.assertIn("Deye. Автоматичне", notify.blind_message(None))
        self.assertIn("Deye. Автоматичне", notify.blind_message("whatever"))
        self.assertIn("офлайн", notify.blind_message("offline"))

    def test_stale_names_both_causes_and_the_data_age(self):
        state = {}
        notify.on_voltage(state, None, T0, "stale", data_age=290)
        msg = notify.on_voltage(state, None, T0 + 5 * 60, "stale", data_age=290)
        self.assertIn("Deye Cloud запізнюється", msg)
        self.assertIn("останні дані — 5 хв тому", msg)
        self.assertNotIn("тому", notify.blind_message("stale"))  # age unknown: left out
        self.assertNotIn("тому", notify.blind_message("offline", data_age=290))  # only for stale

    def test_api_limits_have_their_own_reason(self):
        self.assertIn("ліміт API", notify.blind_message("limit"))

    def test_clock_and_missing_time_are_not_blamed_on_the_logger(self):
        self.assertIn("збій годинника", notify.blind_message("clock"))
        self.assertIn("час останніх даних", notify.blind_message("no_time"))
        self.assertNotIn("інтернету", notify.blind_message("clock"))

    def test_short_glitch_is_silent(self):
        state = {}
        notify.on_voltage(state, None, T0)
        self.assertIsNone(notify.on_voltage(state, 230.0, T0 + 120))
        self.assertEqual(state, {})

    def test_return_is_told_after_a_status_reply_said_no_data(self):
        """Only the reply's own read failed: the cron had no gap, yet the family saw
        "no data" and hears when it's back. No gap is named: the guard never had one."""
        recovered = notify.on_voltage({}, 230.0, T0 + 60, watched=T0)
        self.assertEqual(
            recovered, "✅ Дані від інвертора Deye знову надходять (мережа 230 В). Захист бойлера працює."
        )

    def test_a_short_cron_gap_with_a_status_reply_counts_from_the_earlier(self):
        state = {}
        notify.on_voltage(state, None, T0)  # under 5 min: no alert of its own
        recovered = notify.on_voltage(state, 230.0, T0 + 3 * 60, watched=T0 + 2 * 60)
        self.assertIn("не було 3 хв", recovered)
        self.assertEqual(state, {})

    def test_no_protection_claim_while_the_runs_fail(self):
        """The previous run failed ("error"): data is back, but protection isn't said
        to work; on_success says so once a run gets through."""
        error = {"sig": "ApiError", "at": T0}
        for state, gap_named in (({"error": error}, False), ({"error": error, "blind_since": T0}, True)):
            recovered = notify.on_voltage(state, 230.0, T0 + 120, watched=T0 + 60)
            self.assertIn("знову надходять", recovered)
            self.assertNotIn("Захист бойлера працює", recovered)
            self.assertEqual("Їх не було" in recovered, gap_named)
            self.assertIn("error", state)  # left for on_success

    def test_status_watch_and_blind_alert_give_one_message(self):
        state = {}
        notify.on_voltage(state, None, T0)
        notify.on_voltage(state, None, T0 + 5 * 60)  # the blind alert
        recovered = notify.on_voltage(state, 230.0, T0 + 20 * 60, watched=T0 + 10 * 60)
        self.assertIn("не було 20 хв", recovered)


class SwitchTest(unittest.TestCase):
    def test_grid_lost_and_back(self):
        state = {}
        off = notify.on_switched(state, "on", "off", 0.0, switched=True)
        self.assertIn("Зникло світло", off)
        self.assertIn("вимкнено", off)
        on = notify.on_switched(state, "off", "on", 226.0, switched=True)
        self.assertIn("Світло повернулося", on)
        self.assertIn("увімкнено", on)

    def test_outage_length_on_return(self):
        state = {}
        notify.on_switched(state, "on", "off", 0.0, switched=True, now=T0)
        on = notify.on_switched(state, "off", "on", 226.0, switched=True, now=T0 + 2 * 3600 + 5 * 60)
        self.assertIn("Світла не було 2 год 5 хв.", on)
        self.assertEqual(state, {})

    def test_low_voltage_length_on_return(self):
        state = {}
        notify.on_switched(state, "on", "off", 204.2, switched=True, now=T0)
        on = notify.on_switched(state, "off", "on", 212.0, switched=True, now=T0 + 40 * 60)
        self.assertIn("Низька напруга трималася 40 хв.", on)

    def test_back_but_low_counts_the_outage_to_its_end_but_starts_low_now(self):
        # The grid came back while the store was down (outage_end), then sagged: the
        # outage is counted only to outage_end, while the low-voltage episode starts
        # with this reading, not back when the grid first returned.
        state = {"off_since": T0}
        message = notify.on_back_but_low(state, 206.0, T0 + 60 * 60, outage_end=T0 + 10 * 60)
        self.assertIn("Світла не було 10 хв.", message)
        self.assertEqual(state["off_since"], T0 + 60 * 60)

    def test_high_voltage_off_and_back(self):
        state = {}
        off = notify.on_switched(state, "on", "off", 268.4, switched=True, now=T0, cooldown_minutes=10)
        self.assertIn("Висока напруга в мережі: 268.4 В, вища за 265 В, тож бойлер вимкнено.", off)
        self.assertIn("Бойлер увімкнеться, коли напруга опуститься до 255 В і протримається 10 хв", off)
        on = notify.on_switched(state, "off", "on", 240.0, switched=True, now=T0 + 30 * 60)
        self.assertIn("Висока напруга трималася 30 хв.", on)
        self.assertEqual(state, {})

    def test_inverter_disconnected_and_back(self):
        state = {}
        off = notify.on_switched(
            state, "on", "off", 241.3, switched=True, now=T0, cooldown_minutes=10, disconnected=True
        )
        self.assertIn("Інвертор відключився від мережі (мережа 241.3 В)", off)
        self.assertIn("знову підключиться до мережі і протримається 10 хв", off)
        on = notify.on_switched(
            state, "off", "on", 240.0, switched=True, now=T0 + 15 * 60, back_since=T0 + 5 * 60
        )
        self.assertIn("Інвертор знову підключився до мережі (240.0 В). Відключення тривало 5 хв.", on)
        self.assertEqual(state, {})

    def test_high_voltage_with_the_relay_still_closed(self):
        on_grid = notify.on_switched({}, "on", "off", 268.0, switched=True, disconnected=False)
        self.assertIn("Висока напруга", on_grid)
        self.assertNotIn("Інвертор", on_grid)
        unknown = notify.on_switched({}, "on", "off", 268.0, switched=True)
        self.assertIn("Інвертор відключається від мережі", unknown)

    def test_disconnected_during_an_outage_is_an_outage(self):
        off = notify.on_switched({}, "on", "off", 0.0, switched=True, disconnected=True)
        self.assertIn("Зникло світло", off)

    def test_low_voltage_names_the_cooldown(self):
        off = notify.on_switched({}, "on", "off", 190.0, switched=True, cooldown_minutes=10)
        self.assertIn("підніметься до 210 В і протримається 10 хв", off)

    def test_no_length_when_switch_off_time_unknown(self):
        # e.g. the switch-off happened before this was deployed
        on = notify.on_switched({}, "off", "on", 226.0, switched=True, now=T0)
        self.assertEqual(on, "✅ Світло повернулося (мережа 226 В). Бойлер знову увімкнено.")

    def test_duration_text(self):
        self.assertEqual(notify.duration_text(10), "1 хв")
        self.assertEqual(notify.duration_text(59 * 60), "59 хв")
        self.assertEqual(notify.duration_text(3600), "1 год")
        self.assertEqual(notify.duration_text(3600 + 29 * 60 + 40), "1 год 30 хв")

    def test_duration_text_days(self):
        # From 24 h on: whole days and hours; minutes no longer matter.
        h = 3600
        self.assertEqual(notify.duration_text(23 * h + 59 * 60), "23 год 59 хв")
        self.assertEqual(notify.duration_text(24 * h), "1 день")
        self.assertEqual(notify.duration_text(26 * h + 40 * 60), "1 день 2 год")
        self.assertEqual(notify.duration_text(48 * h), "2 дні")
        self.assertEqual(notify.duration_text(4 * 24 * h + 5 * h), "4 дні 5 год")
        self.assertEqual(notify.duration_text(5 * 24 * h), "5 днів")
        self.assertEqual(notify.duration_text(11 * 24 * h), "11 днів")
        self.assertEqual(notify.duration_text(21 * 24 * h), "21 день")
        self.assertEqual(notify.duration_text(22 * 24 * h), "22 дні")

    def test_grid_back_while_held_off(self):
        msg = notify.on_switched({}, "off", "on", 226.0, switched=False, held=True)
        self.assertIn("Світло повернулося", msg)
        self.assertIn("лишається вимкненим", msg)

    def test_already_in_state_wording(self):
        self.assertIn("уже був вимкнений", notify.on_switched({}, "on", "off", 0.0, switched=False))

    def test_first_run_is_silent(self):
        self.assertIsNone(notify.on_switched({}, None, "on", 230.0, switched=False))

    def test_low_voltage_off_and_restored(self):
        state = {}
        off = notify.on_switched(state, "on", "off", 204.2, switched=True, off_below=205.0, on_at=210.0)
        self.assertIn("Низька напруга", off)
        self.assertIn("204.2 В", off)
        self.assertIn("204.2 В, нижча за 205 В, тож бойлер вимкнено.", off)
        self.assertIn("Він увімкнеться, коли напруга підніметься до 210 В", off)
        self.assertNotIn("поріг", off)
        self.assertNotIn("Зникло світло", off)
        on = notify.on_switched(state, "off", "on", 213.4, switched=True)
        self.assertIn("Напруга в мережі відновилася", on)
        self.assertIn("увімкнено", on)
        self.assertEqual(state, {})

    def test_low_voltage_already_off_and_held(self):
        state = {}
        self.assertIn("уже був вимкнений", notify.on_switched(state, "on", "off", 204.6, switched=False))
        held = notify.on_switched(state, "off", "on", 211.0, switched=False, held=True)
        self.assertIn("відновилася", held)
        self.assertIn("лишається вимкненим", held)

    def test_outage_clears_low_voltage_flag(self):
        state = {}
        notify.on_switched(state, None, "off", 204.0, switched=True)  # first run: silent, flag kept
        self.assertTrue(state["low_voltage"])
        notify.on_switched(state, "on", "off", 0.0, switched=True)
        self.assertIn("Світло повернулося", notify.on_switched(state, "off", "on", 226.0, switched=True))

    def test_switch_failed_once_per_state_and_cleared_by_success(self):
        state = {}
        self.assertIn("вимкніть бойлер вручну", notify.on_switch_failed(state, "off"))
        self.assertIsNone(notify.on_switch_failed(state, "off"))
        notify.on_switched(state, "on", "off", 0.0, switched=True)
        self.assertNotIn("switch_failed", state)
        self.assertIsNotNone(notify.on_switch_failed(state, "off"))


class UnsentTest(unittest.TestCase):
    def test_kept_alerts_come_back_oldest_first_and_leave_the_state(self):
        state = {}
        notify.keep_unsent(state, [{"text": "a", "at": T0}, {"text": "b", "at": T0 + 60}])
        self.assertEqual([m["text"] for m in notify.take_unsent(state, T0 + 120)], ["a", "b"])
        self.assertEqual(state, {})

    def test_old_and_malformed_ones_are_dropped(self):
        day = notify.UNSENT_MAX_AGE_SECONDS
        items = [{"text": "old", "at": T0 - day - 1}, {"text": "ok", "at": T0}, "junk", {"at": T0}]
        state = {"unsent": items}
        self.assertEqual(notify.take_unsent(state, T0), [{"text": "ok", "at": T0}])
        self.assertEqual(notify.take_unsent({"unsent": "junk"}, T0), [])

    def test_only_the_newest_are_kept(self):
        state = {}
        notify.keep_unsent(state, [{"text": str(n), "at": T0} for n in range(notify.UNSENT_MAX + 5)])
        self.assertEqual(len(state["unsent"]), notify.UNSENT_MAX)
        self.assertEqual(state["unsent"][-1]["text"], str(notify.UNSENT_MAX + 4))

    def test_a_prompt_alert_is_sent_as_is(self):
        self.assertEqual(notify.late_text({"text": "x", "at": T0}, T0 + 60), "x")
        self.assertIn("затрималося на 2 год", notify.late_text({"text": "x", "at": T0}, T0 + 7200))


class ErrorTest(unittest.TestCase):
    def test_dedup_hourly_and_recovery(self):
        state = {}
        self.assertIn("Помилка", notify.on_error(state, "ApiError:x", "x", T0))
        self.assertIsNone(notify.on_error(state, "ApiError:x", "x", T0 + 60))
        self.assertIsNotNone(notify.on_error(state, "ApiError:y", "y", T0 + 120))  # new error
        self.assertIsNotNone(notify.on_error(state, "ApiError:y", "y", T0 + 120 + 3600))
        self.assertEqual(notify.on_success(state), notify.RECOVERED_MESSAGE)
        self.assertIsNone(notify.on_success(state))


class ResumedTest(unittest.TestCase):
    def test_a_resume_closes_the_off_episode(self):
        # After the admin's ✅ the boiler is on: no outage is still being told.
        state = {"switch_failed": "on", "off_since": T0}
        notify.on_resumed(state)
        self.assertEqual(state, {})


class WebhookSecretTest(unittest.TestCase):
    def test_problem_told_once_until_fixed(self):
        state = {}
        conflict = notify.WEBHOOK_PROBLEM_MESSAGES["conflict"]
        self.assertIsNone(notify.on_webhook_problem(state, None))
        self.assertEqual(notify.on_webhook_problem(state, "conflict"), conflict)
        self.assertIsNone(notify.on_webhook_problem(state, "conflict"))
        missing = notify.on_webhook_problem(state, "missing")  # a different problem is told too
        self.assertEqual(missing, notify.WEBHOOK_PROBLEM_MESSAGES["missing"])
        self.assertIsNone(notify.on_webhook_problem(state, None))
        self.assertEqual(state, {})
        self.assertEqual(notify.on_webhook_problem(state, "conflict"), conflict)  # broken again

    def test_failing_needs_two_checks_in_a_row(self):
        state = {}
        self.assertIsNone(notify.on_webhook_problem(state, "failing"))  # maybe a single retry
        self.assertIsNone(notify.on_webhook_problem(state, None))  # it was: delivered fine since
        self.assertEqual(state, {})
        self.assertIsNone(notify.on_webhook_problem(state, "failing"))
        failing = notify.WEBHOOK_PROBLEM_MESSAGES["failing"]
        self.assertEqual(notify.on_webhook_problem(state, "failing"), failing)
        self.assertIsNone(notify.on_webhook_problem(state, "failing"))  # told once

    def test_conflict_detection(self):
        refused = {
            "ok": False,
            "error_code": 409,
            "description": "Conflict: can't use getUpdates method while webhook is active",
        }
        self.assertTrue(notify.is_polling_conflict(refused))
        other_poller = {
            "ok": False,
            "error_code": 409,
            "description": "Conflict: terminated by other getUpdates",
        }
        self.assertTrue(notify.is_polling_conflict(other_poller))  # updates go elsewhere too
        self.assertFalse(notify.is_polling_conflict({"ok": False, "error_code": 502}))
        self.assertFalse(notify.is_polling_conflict(None))

    def test_webhook_problem_from_info(self):
        path, now = "/telegram/abc", T0
        url = "https://x.workers.dev" + path
        self.assertIsNone(notify.webhook_problem({"url": url, "pending_update_count": 0}, path, now))
        self.assertEqual(notify.webhook_problem({"url": ""}, path, now), "missing")
        self.assertEqual(notify.webhook_problem(None, path, now), "missing")
        self.assertEqual(notify.webhook_problem({"url": "https://x.workers.dev/other"}, path, now), "missing")
        failing = {"url": url, "last_error_date": now - 120, "pending_update_count": 7}
        self.assertEqual(notify.webhook_problem(failing, path, now), "failing")
        recovered = dict(failing, pending_update_count=0)  # old error, nothing piling up
        self.assertIsNone(notify.webhook_problem(recovered, path, now))
        long_ago = dict(failing, last_error_date=now - 2 * 3600)
        self.assertIsNone(notify.webhook_problem(long_ago, path, now))


if __name__ == "__main__":
    unittest.main()
