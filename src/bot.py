"""Telegram commands and boiler control buttons. Pure: no I/O.

Updates arrive by webhook (answered within seconds) or, without a webhook secret,
by polling getUpdates on each cron run (answered within a minute); see entry.py.
Only messages from the configured chat are handled.
/status, /help and the keyboard under the input field are read-only for everyone
in the chat; the boiler on/off buttons work only for Telegram user IDs listed in
TELEGRAM_ADMIN_IDS.
"""

import logic

STATUS = "/status"
BOILER = "/boiler"
HELP_COMMANDS = frozenset({"/start", "/help"})

# Buttons are refused once their panel is older than this, so a tap that sat in
# Telegram's queue (or an old panel scrolled up in the chat) can't act later, and
# nobody acts on the panel's status text once it is out of date.
PANEL_TTL_SECONDS = 3 * 60  # polling: a cron run sees a press up to a minute later
PANEL_TTL_LIVE_SECONDS = 60  # webhook: presses arrive within seconds
POLL_DELAY_SECONDS = 60  # polling: how late a cron run may see a press
ACTIONS = {"boiler:on": "on", "boiler:off": "off"}  # callback_data -> action
HEATING_WATTS = 20  # above this the boiler's heater is on; below it the thermostat is idle
BATTERY_IDLE_WATTS = logic.BATTERY_IDLE_WATTS
BATTERY_FULL_PERCENT = logic.BATTERY_FULL_PERCENT

# Persistent keyboard under the input field (posted by scripts/telegram_menu.py).
# A press posts the button's text as the user's own message. The bot needs group
# privacy mode off (@BotFather /setprivacy) to receive it: with privacy on, only the
# first press after the keyboard is posted gets through. The texts only ask for
# information; the panel's own on/off buttons still expire and check admins.
KEYBOARD_STATUS = "📊 Покажи поточний статус"
KEYBOARD_BOILER = "🎛 Покажи панель керування"
KEYBOARD_COMMANDS = {KEYBOARD_STATUS: STATUS, KEYBOARD_BOILER: BOILER}

HELP_MESSAGE = (
    "👋 Я стежу за світлом і бойлером: вимикаю бойлер, коли зникає світло, "
    "і вмикаю, коли воно повертається.\n"
    "Кнопки під полем вводу або команди:\n"
    "📊 /status — поточний стан.\n"
    "🎛 /boiler — керування бойлером (лише для адміністратора)."
)

MENU_MESSAGE = (
    "🤖 Вартовий світла і бойлера\n"
    "Кнопки під полем вводу:\n"
    "📊 Покажи поточний статус — світло, бойлер, потужність, батарея.\n"
    "🎛 Покажи панель керування — увімкнути або вимкнути бойлер (лише адміністратор)."
)
REPLY_KEYBOARD = {
    "keyboard": [[{"text": KEYBOARD_STATUS}, {"text": KEYBOARD_BOILER}]],
    "is_persistent": True,  # stays under the input field instead of collapsing after a press
    "resize_keyboard": True,
}

# Shown in Telegram's command menu (setMyCommands).
COMMANDS = [
    {"command": "status", "description": "Поточний стан світла і бойлера"},
    {"command": "boiler", "description": "Керування бойлером (адміністратор)"},
]

PANEL_KEYBOARD = {
    "inline_keyboard": [
        [
            {"text": "🔌 Увімкнути", "callback_data": "boiler:on"},
            {"text": "⛔ Вимкнути", "callback_data": "boiler:off"},
        ]
    ]
}

HOLD_NOTE = "Він не увімкнеться сам, навіть коли є світло, доки адміністратор не натисне «Увімкнути»."
AUTO_NOTE = "Ним знову керує автоматичний захист."
AUTO_WAIT_MESSAGE = (
    "🔌 Автоматичний режим відновлено. Зараз світла немає (або немає свіжих даних від "
    "інвертора), тому бойлер не вмикається від батареї. Він увімкнеться сам, коли буде світло."
)
AUTO_WAIT_CONFIG_MESSAGE = (
    "🔌 Автоматичний режим відновлено. Світло є, але бойлер поки не вмикається: "
    "помилка в налаштуваннях порогів напруги. Подробиці — в журналі Worker."
)
AUTO_WAIT_OFF_GRID_MESSAGE = (
    "🔌 Автоматичний режим відновлено. Зараз інвертор відключений від мережі і живить дім "
    "від батареї, тому бойлер не вмикається. Він увімкнеться сам, коли інвертор знову "
    "підключиться до мережі."
)


def auto_wait_voltage_message(voltage, on_at=None, high_on=None, cooldown_minutes=0):
    """Grid is present, but its voltage keeps the boiler off: below ON_VOLTAGE (too low,
    or not yet back up after a low-voltage switch-off) or above HIGH_ON_VOLTAGE. Names
    the exact threshold, since e.g. 209 V is not "out of range", just not high enough.
    Thresholds unknown (a config error): names none, rather than guess."""
    if on_at is None or high_on is None:
        return AUTO_WAIT_CONFIG_MESSAGE
    if voltage > high_on:
        reason = f"напруга ({voltage:.0f} В) вища за поріг увімкнення бойлера ({high_on:.0f} В)"
    else:
        reason = f"напруга ({voltage:.0f} В) нижча за поріг увімкнення бойлера ({on_at:.0f} В)"
    until = switch_on_when(voltage, on_at, high_on, cooldown_minutes)
    return f"🔌 Автоматичний режим відновлено. Світло є, але {reason}. Він увімкнеться сам, {until}."


def switch_on_when(voltage, on_at=None, high_on=None, cooldown_minutes=0):
    """'коли напруга підніметься до 210 В і протримається 10 хв' (or 'опуститься до'),
    or None when the voltage is already within [on_at, high_on] or they're unknown."""
    if on_at is None or high_on is None:
        return None
    wait = f" і протримається {cooldown_minutes} хв" if cooldown_minutes else ""
    if voltage > high_on:
        return f"коли напруга опуститься до {high_on:.0f} В{wait}"
    if voltage < on_at:
        return f"коли напруга підніметься до {on_at:.0f} В{wait}"
    return None


PROD_HOLD_MESSAGE = (  # test Worker only
    "⛔ Бойлер вимкнено вручну в робочому боті, тому тестовий бот його не вмикає. "
    "Увімкніть його через робочий бот."
)
CONTROL_FAILED_MESSAGE = (
    "❌ Не вдалося змінити стан бойлера: розетка Shelly не відповідає. Спробуйте ще раз пізніше."
)
CONFIG_FAILED_MESSAGE = (
    "❌ Не вдалося змінити стан бойлера: помилка в налаштуваннях boiler-guard. Подробиці — в журналі Worker."
)
STATE_FAILED_MESSAGE = (
    "❌ Не вдалося зберегти стан бойлера, тому автоматика може не врахувати це натискання "
    "(наприклад, знову увімкнути бойлер). Подробиці — в журналі Worker."
)
# Toasts for answerCallbackQuery (webhook mode only; Telegram allows up to 200 chars).
NOT_ADMIN_TOAST = "🔒 Керувати бойлером може лише адміністратор"
STALE_TOAST = "⌛️ Ця панель застаріла, відкрийте нову"
STALE_PANEL_MESSAGE = (
    f"⌛️ Ця панель застаріла. Натисніть «{KEYBOARD_BOILER}» під полем вводу, щоб отримати нову."
)


def command_of(text):
    """'/status@some_bot extra' -> '/status'; a keyboard button's text -> its command;
    None for anything else."""
    if not isinstance(text, str):
        return None
    if text.strip() in KEYBOARD_COMMANDS:
        return KEYBOARD_COMMANDS[text.strip()]
    if not text.startswith("/"):
        return None
    return text.split()[0].partition("@")[0].lower()


def admin_ids(value):
    """'123, 456' -> {'123', '456'}. Anything that isn't a numeric ID is dropped."""
    if not isinstance(value, str):
        return frozenset()
    return frozenset(part.strip() for part in value.split(",") if part.strip().isdigit())


def _in_chat(message, chat_id):
    return isinstance(message, dict) and str((message.get("chat") or {}).get("id")) == str(chat_id)


def requests(updates, chat_id):
    """(command, message_id, user_id) for supported commands from the allowed chat only."""
    found = []
    for update in updates or []:
        message = update.get("message") if isinstance(update, dict) else None
        if not _in_chat(message, chat_id):
            continue  # strangers messaging the bot are ignored
        command = command_of(message.get("text"))
        if command in (STATUS, BOILER) or command in HELP_COMMANDS:
            found.append((command, message.get("message_id"), (message.get("from") or {}).get("id")))
    return found


def taps(updates, chat_id):
    """Button presses on panels in the allowed chat, oldest first."""
    found = []
    for update in updates or []:
        query = update.get("callback_query") if isinstance(update, dict) else None
        if not isinstance(query, dict) or not _in_chat(query.get("message"), chat_id):
            continue
        action = ACTIONS.get(query.get("data"))
        if action is None:
            continue
        found.append(
            {
                "id": query.get("id"),
                "user": (query.get("from") or {}).get("id"),
                "action": action,
                "panel": query["message"].get("message_id"),
                "panel_date": query["message"].get("date"),
            }
        )
    return found


def tap_verdict(tap, admins, now, ttl=PANEL_TTL_SECONDS):
    """'ok', 'not_admin' or 'stale' (panel older than ttl seconds). Admin is checked
    by Telegram user ID, which Telegram authenticates, not by chat membership."""
    if str(tap.get("user")) not in admins:
        return "not_admin"
    date = tap.get("panel_date")
    if not isinstance(date, int) or isinstance(date, bool) or now - date > ttl:
        return "stale"
    return "ok"


def next_offset(updates, current):
    """getUpdates offset that confirms everything received (Telegram drops them)."""
    ids = [
        u["update_id"] for u in updates or [] if isinstance(u, dict) and isinstance(u.get("update_id"), int)
    ]
    return max(ids) + 1 if ids else current


def replies(found):
    """At most one reply per kind per run, each answering the latest ask:
    {kind: {"reply_to", "user"}}."""
    latest = {}
    for command, message_id, user_id in found:
        kind = {STATUS: "status", BOILER: "boiler"}.get(command, "help")
        latest[kind] = {"reply_to": message_id, "user": user_id}
    return latest


def control_message(action, target, switched, voltage=None, off_grid=False, limits=None):
    """Reply to a button press. Says whether the plug was actually switched or was
    already in that state, so the admin isn't told "switched on" for a no-op. When "on"
    is refused, says why: voltage (this run's reading) shows whether grid is present,
    off_grid that the inverter has disconnected itself from it. limits: on_at, high_on
    and cooldown_minutes for auto_wait_voltage_message."""
    if action == "off":
        head = "⛔ Бойлер вимкнено вручну." if switched else "⛔ Бойлер вже вимкнено."
        return f"{head} {HOLD_NOTE}"
    if target != "on":
        if logic.grid_condition(voltage) in (None, "lost"):
            return AUTO_WAIT_MESSAGE
        if off_grid:
            return AUTO_WAIT_OFF_GRID_MESSAGE
        return auto_wait_voltage_message(voltage, **(limits or {}))
    if switched:
        return f"🔌 Бойлер увімкнено. {AUTO_NOTE}"
    return "🔌 Бойлер вже увімкнено. Ним керує автоматичний захист."


def not_admin_message(user_id, configured):
    if not configured:
        return f"🔒 Керування бойлером не налаштоване. Ваш Telegram ID: {user_id}"
    return f"🔒 Керувати бойлером може лише адміністратор. Ваш Telegram ID: {user_id}"


OUTPUT_VOLTS = 230.0  # the inverter's own output voltage off grid


def power_line(watts):
    if watts >= HEATING_WATTS:
        return f"⚡️ Потужність: {watts:.0f} Вт (гріє воду)"
    return f"⚡️ Потужність: {watts:.0f} Вт (вода нагріта)"


def grid_power_line(watts, voltage, amps=None):
    """'🔌 Споживання з мережі: 2400 Вт (≈10 А)', the inverter's whole draw: the house and
    the battery's charging. With no solar panels it never feeds the grid, so the sign
    is ignored: whichever way Deye signs it, the value is drawn from the grid. amps:
    Deye's measured grid current, when it agrees with the power over the grid voltage
    (logic.current_matches); else that computed current."""
    watts = abs(watts)
    line = f"🔌 Споживання з мережі: {watts:.0f} Вт"
    computed = watts / voltage if voltage else None
    if logic.current_matches(amps, computed):
        line += f" (≈{abs(amps):.0f} А)"
    elif computed is not None:
        line += f" (≈{computed:.0f} А)"
    return line


def for_text(duration):
    """ " 3 год 10 хв" / " понад 3 год" for a (seconds, exact) duration, "" when unknown.
    "понад" when the state already held before the bot started watching it."""
    if not duration:
        return ""
    seconds, exact = duration
    return f" {logic.duration_text(seconds)}" if exact else f" понад {logic.duration_text(seconds)}"


def battery_line(soc, watts, duration=None, full_seconds=None, empty_seconds=None, empty_percent=None):
    """'🔋 Батарея 80%, заряджається: 1200 Вт, до 100% ≈ 1 год 40 хв'; either part may be
    unknown (None). A full battery isn't "charging": the inverter only tops it up (Deye's
    app shows "Static"). duration: (seconds, exact) of charging or discharging, if known;
    while charging it's shown only when the time to 100% (full_seconds) isn't. While
    discharging, empty_seconds: the time to empty_percent (a whole percent)."""
    parts = [f"🔋 Батарея {soc:.0f}%" if soc is not None else "🔋 Батарея"]
    state = logic.battery_state(soc, watts)
    since = for_text(duration)
    if state == "full":
        parts.append("повністю заряджена")
    elif state == "charging" and full_seconds is not None:
        parts.append(f"заряджається: {-watts:.0f} Вт, до 100% ≈ {logic.duration_text(full_seconds)}")
    elif state == "charging":
        parts.append(f"заряджається{since}: {-watts:.0f} Вт")
    elif state == "discharging" and empty_seconds is not None and empty_percent is not None:
        left = logic.duration_text(empty_seconds)
        parts.append(f"розряджається{since}: {watts:.0f} Вт, до {empty_percent}% ≈ {left}")
    elif state == "discharging":
        parts.append(f"розряджається{since}: {watts:.0f} Вт")
    elif state == "idle":
        parts.append("не заряджається і не розряджається")
    return ", ".join(parts) if soc is not None else " ".join(parts)


def status_message(
    voltage,
    plug,
    soc,
    off_below=None,
    manual_off=False,
    power=None,
    load=None,
    high_off=None,
    wait_seconds=None,
    battery=None,
    relay=None,
    load_amps=None,
    on_at=None,
    high_on=None,
    cooldown_minutes=0,
    durations=None,
    grid_power=None,
    full_seconds=None,
    grid_current=None,
    empty_seconds=None,
    empty_percent=None,
    no_data_reason=None,
    guard_has_data=None,
):
    """wait_seconds: how long the voltage must still stay in range before the boiler
    switches back on after a switch-off (None: not waiting; 0: the wait is over). battery:
    battery power in W, Deye's sign (negative while charging). relay: the inverter's
    grid relay status text from Deye ("Pull-in" while connected), or None. load_amps:
    the DC battery current the backup load needs on battery alone, shown after the load
    and its AC current ("було б" while on grid).
    on_at, high_on, cooldown_minutes: when an off boiler switches back on, named while
    the voltage (grid present, inverter on grid) is outside that window. durations: how
    long things have been as they are, {"grid"|"battery"|"boiler": (seconds, exact),
    "heated": seconds the boiler has heated since it was switched on}. grid_power: W the
    inverter draws from the grid (the house and the battery's charging), either sign. grid_current:
    Deye's measured grid current (A), shown with it.
    full_seconds: time until the battery is full at its charging power; empty_seconds:
    until it falls to empty_percent (the inverter's shutdown charge) at its discharging
    power. no_data_reason: why Deye gave no voltage, shown when there is none.
    guard_has_data: without a voltage, whether the every-minute check still gets data
    from Deye (True: only this reply's own read failed, so protection works; None:
    unknown or not asked, so it's taken as down)."""
    durations = durations or {}
    grid_for = for_text(durations.get("grid"))
    lines = ["📊 Поточний стан"]
    # Thresholds unknown (a config error): only "lost" or present, no guessed limits.
    off_below = off_below if off_below is not None else float("-inf")
    high_off = high_off if high_off is not None else float("inf")
    condition = logic.grid_condition(voltage, off_below, high_off)
    if condition is None:
        reason = f": {no_data_reason}" if voltage is None and no_data_reason else ""
        if voltage is None and guard_has_data:
            lines.append(f"❔ Для цієї відповіді не вдалося отримати дані від інвертора Deye{reason}")
        else:
            lines.append(f"❔ Немає свіжих даних від інвертора Deye{reason}")
    elif condition == "lost":
        lines.append(f"⚡️ Світла немає{grid_for} (мережа {voltage:.0f} В)")
    elif condition == "low":
        # No threshold here: the boiler switches *off* below OFF_VOLTAGE, but back on
        # only at ON_VOLTAGE, which the ⏳ line below names; showing both read as a
        # contradiction ("поріг 205 В" next to "підніметься до 220 В").
        lines.append(f"📉 Світло є{grid_for}, але напруга занизька для бойлера: {voltage:.0f} В")
    elif condition == "high":
        lines.append(f"📈 Світло є{grid_for}, але напруга зависока для бойлера: {voltage:.0f} В")
    else:
        lines.append(f"💡 Світло є{grid_for} (мережа {voltage:.0f} В)")
    disconnected = logic.relay_open(relay)
    on_battery = logic.off_grid(voltage, relay, high_off)
    if condition not in (None, "lost") and on_battery:
        lines.append("⚠️ Інвертор відключився від мережі й живить дім від батареї")
    if plug == "on":
        line = f"🔥 Бойлер увімкнений{for_text(durations.get('boiler'))}"
        heated = durations.get("heated")
        if heated is not None:
            line += (
                f", з них нагрівав воду {logic.duration_text(heated)}"
                if heated >= 30
                else ", воду ще не нагрівав"
            )
        lines.append(line)
        if power is not None:
            lines.append(power_line(power))
    elif plug == "off":
        lines.append("💤 Бойлер вимкнений")
    else:
        lines.append("❔ Стан бойлера невідомий (розетка Shelly не відповідає)")
    if manual_off:
        lines.append("✋ Ручний режим: бойлер вимкнено адміністратором")
    elif wait_seconds is not None and plug != "on" and condition == "ok" and not disconnected:
        # Only while this reading is in range: right after a dip the saved wait lags behind.
        if wait_seconds <= 0:  # the wait is over; the next cron run (≤ 1 min) switches on
            lines.append("⏳ Напруга стабільна: бойлер увімкнеться протягом хвилини")
        else:
            minutes = max(round(wait_seconds / 60), 1)
            lines.append(f"⏳ Напруга в нормі: бойлер увімкнеться за ~{minutes} хв, якщо вона протримається")
    elif plug == "off" and condition not in (None, "lost") and not disconnected:
        # E.g. 209 V after a low-voltage switch-off: "Світло є", yet the boiler stays off.
        until = switch_on_when(voltage, on_at, high_on, cooldown_minutes)
        if until:
            lines.append(f"⏳ Бойлер увімкнеться сам, {until}")
    if soc is not None or battery is not None:
        lines.append(
            battery_line(soc, battery, durations.get("battery"), full_seconds, empty_seconds, empty_percent)
        )
    if grid_power is not None and condition not in (None, "lost") and not on_battery:
        lines.append(grid_power_line(grid_power, voltage, grid_current))
    if load is not None:
        # AC through the output: the grid's voltage passes through while on grid; off
        # grid the inverter makes its own ~230 V.
        ac_volts = voltage if voltage and not on_battery else OUTPUT_VOLTS
        line = (
            f"🏠 Навантаження на резервний вихід інвертора: {load:.0f} Вт (≈{max(load, 0) / ac_volts:.0f} А)"
        )
        if load_amps is not None:
            line += (
                f", з батареї ≈{load_amps:.0f} А" if on_battery else f", з батареї було б ≈{load_amps:.0f} А"
            )
        lines.append(line)
    if voltage is None and guard_has_data:
        lines.append("🛡 Автоматичний захист працює: щохвилинна перевірка отримує дані від Deye")
    elif voltage is None:
        lines.append("⚠️ Автоматичний захист тимчасово не працює")
    else:
        lines.append("🛡 Автоматичний захист працює")
    return "\n".join(lines)


def panel_message(status_text, ttl_seconds=PANEL_TTL_SECONDS):
    """ttl_seconds: how long tap_verdict accepts this panel's buttons."""
    return f"{status_text}\n\nКнопки діють {max(ttl_seconds // 60, 1)} хв."
