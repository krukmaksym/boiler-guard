# Telegram notifications

Optional. The Worker can message a Telegram chat (texts are in Ukrainian) to
report grid changes, protection state and failures. Part of
[boiler-guard](../README.md).

## What it sends

- grid is lost and the boiler is switched off; as soon as it's back (saying how
  long the outage lasted and that the boiler follows after the cooldown), and
  again when the boiler is back on. If the grid is back but its voltage is still
  too low (or too high) for the boiler, that is said at once, and the outage is
  counted only up to then. If the grid goes away again during the cooldown, that
  is said once; a voltage dip only restarts the wait, silently;
- grid voltage drops below `OFF_VOLTAGE` (e.g. 204.2 V) or rises above
  `HIGH_OFF_VOLTAGE` and the boiler is switched off, and when it switches back
  on after the cooldown, with how long it lasted (below 100 V counts as an
  outage, not low voltage);
- the inverter disconnects itself from the grid (`GridRelayStatus` = `Break`)
  while grid is present, and when it has reconnected and the boiler is back on
  after the cooldown;
- Deye has given no trustworthy data for 5 minutes (protection paused), with the
  likely cause (Deye unreachable, an API rate or quota limit, inverter offline,
  stale upload with how old the last data is, no upload time or one in the
  future, ...) and how soon the boiler will be switched off as a precaution;
  when it is (after `BLIND_OFF_SECONDS`); and on recovery with how long the gap
  lasted. Every such run also logs the exact cause, e.g.
  `no trustworthy grid reading (last upload 4 min ago)`;
- Deye data is back after a `/status` or `/boiler` reply said there was none, even
  if the gap was too short for the 5-minute alert;
- the plug can't be switched because Shelly is unreachable;
- a run fails with an error (repeated at most hourly), and when it works again;
- Telegram updates can't reach the Worker, so the bot can't answer commands or
  buttons (see [Bot not answering](#bot-not-answering) below).

Switching off never waits for the saved state, so a grid loss or the no-data
fail-safe still switches the boiler off while the `PlugState` Durable Object is
down. The usual switch-off message is sent once per outage, alongside the hourly
error alert, and the switch-on follows after the store answers and the cooldown
passes.

Each event is sent once, not every minute. Messages go out only after the plug
logic has run, with a 10 s timeout; a Telegram failure is logged and never
affects the boiler. A message Telegram didn't take is kept (up to 20, for a day)
and sent by the next run that gets through, in order, marked with how late it
is. Only `https://api.telegram.org` is contacted, through an allowlist of Bot
API methods.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) and add it to your chat
   (in a group, send `/start@<botname>` there once).
2. Put `TELEGRAM_BOT_TOKEN` in `.prod.vars`, then find the chat ID:
   `python3 -I scripts/telegram_chat_id.py` and add `TELEGRAM_CHAT_ID` too.
3. Upload: `scripts/upload-secrets.sh .prod.vars`.

For local tests, `--var NOTIFY_PREFIX:"🧪 ТЕСТ: "` marks messages as tests.

## Asking the bot: `/status`

Send `/status` in the chat and the bot replies within a minute (within seconds
in [webhook mode](#instant-replies-telegram-webhook-optional)) with:

- grid voltage, the boiler's real on/off state, its live power draw, and
  battery charge;
- the power drawn from the grid (`GRID_POWER_KEY`, default `TotalGridPower`: the
  house plus the battery's charging, with the grid current `GRID_CURRENT_KEY`,
  default `GridCurrentL1L2`, or else the power over the grid voltage; shown
  while grid is present);
- the load on the inverter's backup output (`BACKUP_LOAD_KEY`, default
  `UPSLoadPower`) with its AC current (load / grid voltage on grid, / 230 V off
  grid; compare it with the inverter's passthrough limit) and the DC battery
  current it needs on battery alone (load / `BatteryVoltage`, plus ~5% inverter
  losses; "було б" while on grid; compare it with the inverter's "Max A
  Discharge" setting);
- whether the battery is charging or discharging and at what power
  (`BATTERY_POWER_KEY`, default `BatteryPower`, negative while charging), while
  charging roughly how long until 100% at the current rate (the missing Ah of
  Deye's `BATTERY_CAPACITY_KEY`, default `BatteryRatedCapacity`, over the
  charging current `BATTERY_CURRENT_KEY`, default `BatteryCurrent`; without the
  capacity the line shows how long it has been charging), while discharging off
  grid likewise how long until `BATTERY_EMPTY_PERCENT` (default 10, a whole
  percent: the inverter's "Shutdown" charge; on grid Deye stops at its higher
  "Low Batt", so no estimate is shown there);
- whether protection is active. If only this reply's own Deye read failed while the
  every-minute check still gets data, the reply says so and protection is shown as
  working; it is shown as down when that check has no data either, when its runs
  are failing, or when its state can't be read;
- when grid is present but its voltage is out of range, or the inverter has
  disconnected itself from the grid, that it is so;
- during the voltage cooldown, roughly when the boiler will switch back on;
- without fresh Deye data, why, with the same causes as the alerts;
- for how long things have been as they are: the grid present or absent, the
  battery charging or discharging, and the boiler switched on, with how long it
  has actually heated water since (the plug's energy counter divided by its
  heating power: Shelly's live reading, or `BOILER_WATTS` at 230 V scaled by the
  grid voltage squared when it isn't heating right now).

The battery's time counts from its last change of direction (charging ↔
discharging), so the taper near full doesn't restart it; full or idle for over
10 min (`BATTERY_PAUSE_SECONDS`) ends it, so the next charge or discharge starts
afresh instead of continuing one from hours before. A change first seen after a
gap in Deye's data of up to 10 min (`TRACK_EXACT_GAP_SECONDS`: a limit pause, a
late upload) counts from when it was seen, so it starts at most that late; after
a longer gap it shows no duration, as it may have happened any time during it.
These times live in the `PlugState` Durable Object. A duration appears once the
bot has seen that state begin (a change it observed, or a switch it made);
before that, e.g. right after a deploy, the line shows no duration rather than a
misleading "понад 3 хв".
`/start` or `/help` explain what it does.

The power line tells whether the boiler is actually heating: from 20 W up it
reads "гріє воду", below it "вода нагріта" (the plug is on but the boiler's
thermostat is idle).

## Keyboard under the input field (no command text in the chat)

In a group, commands show up as `/status@your_bot`. Instead, post a persistent
keyboard once; it stays under the input field for everyone in the chat:

```bash
python3 -I scripts/telegram_menu.py
```

- **📊 Покажи поточний статус**: status, for everyone in the chat.
- **🎛 Покажи панель керування**: the control panel, for admins only.

A press posts the button's text as the user's own message, and the bot answers
it as a reply. **The bot needs group privacy mode off** (@BotFather →
`/setprivacy` → Disable, then remove and re-add the bot to the group): with
privacy on, Telegram delivers only the first press after the keyboard is posted.
With privacy off the bot receives every message in the chat; the Worker acts
only on commands and the exact button texts, and stores or logs nothing else.
The texts only ask for information; the panel's on/off buttons keep their admin
check and expiry. Run the script again only if the keyboard changes or someone
hides it.

By default each run fetches new messages with `getUpdates`; in
[webhook mode](#instant-replies-telegram-webhook-optional) Telegram pushes them.
Only the configured `TELEGRAM_CHAT_ID` is answered (anyone else messaging the
bot is ignored), and `/status` can't change anything. Shelly is polled for the
reply only when someone asks.

## Controlling the boiler: `/boiler` (admin only)

`/boiler` replies with the current state and two buttons:

- **⛔ Вимкнути**: switches the boiler off and *holds* it off. Even when grid
  returns it stays off (the grid message says so) until the admin presses
  Увімкнути.
- **🔌 Увімкнути**: returns to automatic control. With grid present and its voltage in
  range the boiler is switched on right away, skipping any cooldown. On battery,
  with the voltage out of range, or without fresh Deye data, it is **never**
  switched on from the bot; it comes on by itself once the grid is back in range
  and any cooldown has passed.

Each press is applied on the next run (within a minute; right away in webhook
mode) and confirmed in the chat.

Guards:

- Only Telegram user IDs in the `TELEGRAM_ADMIN_IDS` secret (comma-separated)
  can press the buttons. Telegram authenticates user IDs, so a leaked bot token
  can't impersonate the admin. Anyone else sending `/boiler` gets a reply with
  their own Telegram ID, which is also how you find yours. A non-admin pressing
  a panel button gets the same reply when polling, and a short pop-up in webhook
  mode.
- When polling, presses aren't acknowledged with `answerCallbackQuery`: Telegram
  accepts that only within seconds, and a cron run sees the press up to a minute
  later. The button's spinner stops by itself, and the confirmation arrives as a
  chat message.
- Buttons expire 3 minutes after the panel was sent (1 minute in webhook mode),
  so a press stuck in Telegram's queue or an old panel in the chat history can't
  act later, and nobody acts on an out-of-date status.
- Updates are confirmed before they're handled, so a failing run never replays a
  press.
- A manual off can't be lost to a race with the cron: right before switching on,
  the cron re-reads the mode, and for 3 minutes after ⛔ it checks the plug
  really stayed off (and switches it off again if not). Outside that window the
  cron still touches Shelly only when grid changes.
- The manual mode is saved only after the plug is confirmed in the right state;
  if Shelly doesn't answer, nothing changes and the chat is told.
- Deye stays read-only: the buttons only drive the Shelly plug.

Setup: send `/boiler` in the chat, put the ID from the reply into `.prod.vars`
as `TELEGRAM_ADMIN_IDS`, and run `scripts/upload-secrets.sh .prod.vars`.

Register the command menu once: `python3 -I scripts/telegram_commands.py`.
The keyboard above is the friendlier alternative to typing commands.

## Instant replies: Telegram webhook (optional)

By default the bot polls Telegram on each cron run, so replies take up to a
minute. In webhook mode Telegram POSTs every message and button press to the
Worker, which answers within a few seconds: status is read from Deye and Shelly
on demand, and button presses are acknowledged (the spinner stops; refusals show
as a toast).

Every request must pass all of these before the Worker reads its body, or it
gets the same plain 404 (`src/webhook.py`):

- the `X-Telegram-Bot-Api-Secret-Token` header equals `TELEGRAM_WEBHOOK_SECRET`
  (32+ random characters, compared in constant time);
- the path, `/telegram/<hash of the secret>`, which nobody can guess without it;
- `POST` with a JSON body of at most 64 KB;
- the client IP is in Telegram's webhook ranges (`149.154.160.0/20`,
  `91.108.4.0/22`). Setting the var `TELEGRAM_IP_CHECK` to `off` skips only this
  check; keep it on unless Telegram changes its ranges.

After that, the same chat and admin checks as in polling mode apply. Status and
the panel are each answered at most once per 10 s (they read Deye and Shelly),
Telegram delivers one update at a time (`max_connections=1`), an update is never
handled twice (`update_id` is remembered for a day: Telegram restarts its ids at
random after a quiet week), and the Worker always answers 200 so Telegram
doesn't retry an action. The Worker can't change its own webhook: `setWebhook`
and `deleteWebhook` are only in the setup script's allowlist. The Worker's own
allowlist is `sendMessage`, `getUpdates`, `setMyCommands`, `answerCallbackQuery`
and the read-only `getWebhookInfo` (`notify.TELEGRAM_METHODS`).

Switch on (order matters):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # put it in .prod.vars as TELEGRAM_WEBHOOK_SECRET
scripts/upload-secrets.sh .prod.vars                            # the Worker stops polling
python3 -I scripts/telegram_webhook.py set https://boiler-guard.<subdomain>.workers.dev
python3 -I scripts/telegram_webhook.py info                     # host, pending updates, last error
```

Switch back: `python3 -I scripts/telegram_webhook.py delete`, then remove the
secret from the Worker and from `.prod.vars`:

```bash
npx --no-install wrangler secret delete TELEGRAM_WEBHOOK_SECRET
```

## Bot not answering

The Worker tells the chat once (and again only after it recovered) when Telegram
updates can't reach it. Boiler protection keeps working either way.

| Warning starts with | Why | Fix |
| --- | --- | --- |
| "Telegram не дає Worker отримувати оновлення" | Polling, but Telegram refuses `getUpdates` (HTTP 409): a webhook is set while the Worker has no valid `TELEGRAM_WEBHOOK_SECRET`, or another program polls the same bot (e.g. a local `pywrangler dev` with production credentials). | Upload a valid secret, or `telegram_webhook.py delete`; stop the other poller. |
| "Worker чекає оновлень через webhook" | Webhook mode, but Telegram's webhook isn't set to this Worker's path (checked hourly with `getWebhookInfo`). | `telegram_webhook.py set https://boiler-guard.<subdomain>.workers.dev` |
| "Telegram не може доставити оновлення на webhook" | Webhook mode, and on two hourly checks in a row Telegram reported recent delivery errors with updates piling up (e.g. every request gets a 404). | `telegram_webhook.py info` shows the last error; check the secret and the IP ranges above. |
