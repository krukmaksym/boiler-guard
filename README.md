# boiler-guard

A Cloudflare Python Worker that switches a Shelly smart plug (here: a bathroom
boiler) **off when a Deye hybrid inverter loses grid**, and back on when grid
returns, so the boiler never drains the battery during an outage.

It runs on a one-minute cron trigger and uses only the Python standard library plus
Cloudflare's Workers SDK. Its only HTTP endpoint is the optional Telegram webhook;
without it every request gets a 404.

## Diagrams

### Components

```mermaid
flowchart LR
    cron([Cron trigger, every minute]) --> scheduled
    tgpush([Telegram webhook POST]) --> fetch

    subgraph worker["Cloudflare Worker"]
        subgraph entry["entry.py: Default"]
            scheduled["scheduled()"]
            fetch["fetch()"]
        end
        logic["logic.py<br/>parse readings, hysteresis,<br/>plan, cooldown"]
        notify["notify.py<br/>alert texts, dedup"]
        bot["bot.py<br/>/status, /boiler, /help"]
        webhook["webhook.py<br/>request checks"]
        DO[("PlugState Durable Object<br/>desired state, admin hold,<br/>cooldown wait")]
        KV[("STATE KV<br/>Deye token, alert state,<br/>Telegram offset")]
    end

    scheduled --> logic
    scheduled --> notify
    scheduled --> bot
    fetch --> webhook
    fetch --> bot
    bot --> logic
    notify --> logic
    entry <--> DO
    entry <--> KV

    entry -->|grid voltage, relay, battery| Deye[("Deye Cloud")]
    entry -->|status, relay control| Shelly[("Shelly Cloud")]
    entry -->|alerts, replies, getUpdates| Telegram[("Telegram Bot API")]
```

### One cron run

```mermaid
flowchart TD
    start([Cron run]) --> expired{EXPIRES_AT passed?}
    expired -->|yes| idle([Do nothing])
    expired -->|no| read[Read Deye: grid voltage, relay, upload time]
    read --> fresh{Fresh, trusted reading?}

    fresh -->|no| blind{"No data for BLIND_OFF_SECONDS?"}
    blind -->|yes| failsafe[Fail-safe: switch plug off]
    blind -->|no| leave[Leave plug as is]

    fresh -->|yes| desired["desired_state(): hysteresis + grid relay"]
    desired --> plan["plan(saved state, desired, admin hold, cooldown)"]
    plan -->|WAIT| wait[Count cooldown; tell family grid is back]
    plan -->|KEEP| keep[No change]
    plan -->|APPLY| status[Shelly /device/status]

    status --> online{Plug online?}
    online -->|no| retry[Alert; save nothing, retry next run]
    online -->|yes| differs{Real state differs from target?}
    differs -->|yes| control[Shelly /device/relay/control]
    differs -->|no| save
    control --> save[Save desired state in PlugState]
    save --> alert[Queue grid alert]

    leave --> hold["Within 3 min of admin's off: make sure plug is off"]
    wait --> hold
    keep --> hold

    failsafe --> send
    hold --> send
    retry --> send
    alert --> send[Send queued Telegram alerts]
    send --> mode{Webhook mode?}
    mode -->|no| poll[getUpdates; answer commands and buttons]
    mode -->|yes| check[Hourly getWebhookInfo check]
```

### Saved plug state

```mermaid
stateDiagram-v2
    state "on" as ON
    state "off:cooldown" as OFF
    state "on:held" as HELD

    [*] --> ON: first run after deploy, voltage in range
    [*] --> OFF: first run after deploy, voltage out of range
    ON --> OFF: grid lost, voltage out of range or no data too long → switch off
    OFF --> OFF: grid back, waiting VOLTAGE_COOLDOWN_SECONDS (any dip restarts the wait)
    OFF --> ON: wait over → switch on (admin ✅ skips the wait)
    OFF --> HELD: wait over, but admin holds boiler off
    ON --> HELD: admin ⛔
    HELD --> ON: admin ends hold (the wait is already over)
    HELD --> OFF: grid lost or voltage out of range

    note right of OFF
        Boiler is off. Grid coming back never
        switches it on directly: the voltage must
        stay in range for the whole wait first.
    end note
```

## How it works

Every minute:

1. Poll Deye Cloud `/v1.0/device/latest` and read `GridVoltageL1L2`.
   - If Deye is unreachable, the inverter is offline, or the reading is older
     than `MAX_DATA_AGE_SECONDS` (420 s: the logger normally uploads about every 70 s,
     but Deye Cloud has served readings 4–5 minutes old for hours), do nothing. The plug
     keeps its current state.
   - If Deye refuses for a rate or quota limit (HTTP 429, or codes `1001001`, `2101002`,
     `2101045`, `2101010`), data calls pause for 2 minutes, then 4 after another refusal
     in a row; any other answer from Deye resets that count. Every run that could send the
     5-minute "no data" alert or switch off after `BLIND_OFF_SECONDS` asks Deye anyway (a
     login paused for a limit too), even when the cron skipped a run, so neither fires
     while Deye has already recovered.
   - Fail-safe: once that has lasted `BLIND_OFF_SECONDS` (900 s; `0` turns this off),
     a boiler that is on is switched off, since the grid may have gone together with the
     data. It switches back on by the usual path: a reading in range, then the cooldown.
     If Shelly can't be reached either, this is retried every minute.
   - Only the grid key is used: `LoadVoltage*`/`ACVoltage*` are the inverter's own
     output and stay at ~230 V on battery.
2. Compute the desired plug state with hysteresis on both sides:
   - `ON_VOLTAGE` (210 V) to `HIGH_ON_VOLTAGE` (255 V) → on. The gap down to
     `OFF_VOLTAGE` should be larger than the drop the boiler's own up to 1.8 kW causes on a
     weak grid (11–13 V here); smaller, and the boiler can pull the voltage under
     `OFF_VOLTAGE` right after switching on. The 10 V gap here is a deliberate
     trade-off (see `wrangler.toml`): on a 210–213 V grid the boiler may switch off
     again, and the cooldown keeps such retries 5+ minutes apart.
   - `< OFF_VOLTAGE` (200 V) or `> HIGH_OFF_VOLTAGE` (265 V) → off. Grid can be present
     while the inverter has opened its grid relay because the voltage is out of its
     range and runs the house from the battery. Set `HIGH_OFF_VOLTAGE` to the
     inverter's "Grid V High (Normal)" and `HIGH_ON_VOLTAGE` to "Grid V High
     (Reconnect)"; keep `OFF_VOLTAGE`/`ON_VOLTAGE` at or above its low limits.
   - in between → keep the previous desired state
   - all four thresholds must be set in `wrangler.toml` (`[vars]`, and again in each
     environment, which doesn't inherit them): the code has no fallback, so a missing
     one fails the run with an error alert instead of switching at some other voltage.
   - `GridRelayStatus` (`GRID_RELAY_KEY`) `Break` → off, whatever the voltage: the
     inverter has disconnected itself from the grid (`Pull-in` while connected). Without
     that key, or with any other value, the voltage limits above stand in for it.
   - after any switch-off, the boiler switches back on only once the voltage has
     stayed in the "on" range for `VOLTAGE_COOLDOWN_SECONDS` (300 s); any dip restarts
     the wait. This covers outages too, since a short outage and reconnect flaps the
     boiler the same way. The wait adds up the time the inverter's in-range uploads
     cover, not the Worker's clock: each gap between two uploads counts at most 90 s
     (about one upload interval), so when Deye skips uploads the wait gets longer
     instead of trusting minutes nobody saw. A gap longer than `MAX_DATA_AGE_SECONDS`
     starts the wait again, and an upload time that jumps far ahead of the last trusted
     one is held until the next upload confirms it (one stamped over 90 s ahead of the
     Worker's clock never does), so glitched (or re-served old) records can't move the
     wait.
3. If the desired state is unchanged since the last run, stop. No Shelly call
   (except for 3 minutes after an admin's manual off, see
   [`/boiler`](#controlling-the-boiler-boiler-admin-only)).
4. Otherwise poll Shelly Cloud `/device/status`, and send `/device/relay/control`
   only if the plug's real state differs. If grid returns while an admin holds the
   boiler off, it stays off. Then save the new desired state (in the `PlugState`
   Durable Object, see below).
   If Shelly is offline, nothing is saved, so the next run retries.

The Deye bearer token is cached in KV and refreshed automatically when it
expires or is rejected. A KV outage doesn't stop the guard: the token is then kept in
the Worker's memory, and notification state is neither read nor overwritten.

## Security

- **Use a read-only Deye user.** Create a dedicated Deye Cloud user with view-only
  access to your station, and create the developer app under that user. Deye then
  refuses settings changes for these credentials (`auth no operation permission`).
- **Deye is read-only in code too**: every Deye call goes through `logic.deye_url`,
  which allows only `/v1.0/account/token` and `/v1.0/device/latest` on
  `https://*.deyecloud.com` (or `http://localhost` / `127.0.0.1` for the local mock,
  which a deployed Worker can't reach). All 18 endpoints in Deye's API that change settings,
  stations or accounts (`/order/*`, `/strategy/*`, logger and station management)
  are refused before any request is made, with a test for each.
- Credentials are **Worker Secrets** (encrypted, write-only, scoped to this Worker).
  The plug state (the `on`/`off` desired state, the admin's manual-off flags and the
  switch-on cooldown) lives in the `PlugState` Durable Object (binding `PLUG`), which
  is strongly consistent: KV can serve a value up to ~60 s old elsewhere, which could
  end the cooldown early or miss a hold. Its first call copies those values from KV
  once, and every change is still mirrored to KV (never read for these keys), so
  rolling back to an older version starts from the current state. Each write of the
  desired state or the admin's hold is read back: if the store loses values, the run
  fails with the usual error alert (and a ⛔ press says the hold wasn't saved) instead
  of the cooldown and the hold silently not working.
  KV (`STATE`) holds only the derived Deye token, the Deye login and rate-limit
  back-offs, notification dedup state and Telegram bookkeeping (update offset, webhook
  replay guard, cooldowns).
- The only HTTP surface is the optional Telegram webhook (see below). Without
  `TELEGRAM_WEBHOOK_SECRET` every request gets a 404; preview URLs are off.
- The Shelly auth key is sent in a POST body (never a URL) and only to `*.shelly.cloud`.
  Ideally use a Shelly account that holds only this plug: the key can't be scoped.
- Outbound requests time out after 15 s and never follow redirects.
- A failed Deye login backs off for 15 minutes (no account lockout from retry loops),
  and so does a fresh token that Deye refuses right away. A login Deye refuses for a
  rate or quota limit waits 4 minutes instead, under the "no data" alert and the
  fail-safe, and the alerts name the limit. Deye's own outages don't pause logins:
  HTTP 5xx and its server-fault codes `3201001`/`3501004` (sent as HTTP 200) are retried
  on the next run, so a Deye hiccup at token refresh doesn't blind the guard for 15 minutes.
- Secrets are never logged. `.prod.vars`, `.dev.vars` and `.wrangler/` are git-ignored,
  and a pre-commit hook refuses commits containing secret files or real secret values.
- wrangler is pinned in `package-lock.json` and installed only by `npm ci`; scripts
  call it with `npx --no-install`. `pywrangler` calls `npx --yes wrangler`, which would
  download the latest wrangler if none is installed, so `scripts/deploy.sh` and
  `scripts/test-env.sh` refuse to run until `npm ci` has installed the pinned one
  (`scripts/check-wrangler.sh`). Run `npm ci` before any `pywrangler` command.

## Setup

Requirements: Node.js, Python 3.12+, a Cloudflare account, a Deye Cloud developer
app, and a Shelly plug on Shelly Cloud.

```bash
npm ci                                                  # pinned wrangler
python3 -m venv .venv && .venv/bin/pip install "pip==26.2.1" && .venv/bin/pip install --group dev
git config core.hooksPath scripts/hooks                 # secret-blocking pre-commit hook
cp .prod.vars.example .prod.vars                        # then fill it in
```

`SHA_256_PASSWORD` is the SHA-256 hex digest of the Deye user's password, as the
Deye API expects.

## Deploy

```bash
npx --no-install wrangler login
npx --no-install wrangler kv namespace create STATE     # put the id in wrangler.toml
scripts/deploy.sh .prod.vars                            # code + secrets as one version
npx --no-install wrangler tail boiler-guard             # watch the minute-by-minute logs
```

Each run's log line includes the reading's age (`data 75s old`), so the Workers
Observability logs show how late Deye's data runs: the record to set
`MAX_DATA_AGE_SECONDS` from.

To change only secrets later: `scripts/upload-secrets.sh .prod.vars` (also seeds
`BEARER_TOKEN` into KV if set).

Settings that aren't secret (Deye API host, thresholds, voltage and backup-load keys, data age, Shelly channel)
are in `[vars]` in `wrangler.toml`.

### CI/CD

`.github/workflows/ci.yml` runs on every pull request and every push to `main`:

| Job | Checks |
|---|---|
| Lint | `ruff check`, `ruff format --check`, `shellcheck`, `actionlint` |
| Unit tests | `unittest` on Python 3.12 and 3.13 |
| Secret scan | `scripts/hooks/pre-commit --all` over every tracked file |
| Build | `npm audit --audit-level=high`, `pywrangler deploy --dry-run` |
| Deploy | only on push to `main`, only after all of the above pass |

The deploy job ships code and `[vars]` only. Worker Secrets are set once from your
machine (`scripts/deploy.sh` / `scripts/upload-secrets.sh`) and are never touched by
deploys, so GitHub holds no Deye or Shelly credentials, just a Cloudflare API token.

One-time setup, in a GitHub environment named `production`:

- Secret `CLOUDFLARE_API_TOKEN`: a Cloudflare API token scoped to your account with
  **Workers Scripts: Edit**.
- Variable `CLOUDFLARE_ACCOUNT_ID`: your Cloudflare account ID.
- **Deployment branches and tags → Selected branches → `main` only.** Without this
  rule, a workflow pushed on any other branch can name the `production` environment
  and read the token.

Steps that download or deploy (pip, npm, `pywrangler`) run through `scripts/retry.sh`,
which retries a failed command 3 times (15 s, 30 s, 60 s apart), so a short outage
upstream doesn't fail the run. Lint, tests and the secret scan are offline and aren't retried.

Actions are pinned to commit SHAs; Dependabot proposes updates as PRs.

### Telegram notifications (optional)

The Worker can message a Telegram chat (texts are in Ukrainian) when:

- grid is lost and the boiler is switched off; as soon as it's back (saying how long
  the outage lasted and that the boiler follows after the cooldown), and again when the
  boiler is back on. If the grid is back but its voltage is still too low (or too high)
  for the boiler, that is said at once, and the outage is counted only up to then. If
  the grid goes away again during the cooldown, that is said once; a voltage dip only
  restarts the wait, silently;
- grid voltage drops below `OFF_VOLTAGE` (e.g. 204.2 V) or rises above
  `HIGH_OFF_VOLTAGE` and the boiler is switched off, and when it switches back on after
  the cooldown, with how long it lasted (below 100 V counts as an outage, not low voltage);
- the inverter disconnects itself from the grid (`GridRelayStatus` = `Break`) while grid
  is present, and when it has reconnected and the boiler is back on after the cooldown;
- Deye has given no trustworthy data for 5 minutes (protection paused), with the likely
  cause (Deye unreachable, an API rate or quota limit, inverter offline, stale upload with
  how old the last data is, no upload time or one in the future, ...) and how soon the boiler
  will be switched off as a precaution; when it is (after `BLIND_OFF_SECONDS`); and on
  recovery with how long the gap lasted. Every such run also logs the exact cause, e.g.
  `no trustworthy grid reading (last upload 4 min ago)`;
- the plug can't be switched because Shelly is unreachable;
- a run fails with an error (repeated at most hourly), and when it works again;
- Telegram updates can't reach the Worker, so the bot can't answer commands or
  buttons (see [Bot not answering](#bot-not-answering) below).

Each event is sent once, not every minute. Messages go out only after the plug logic
has run, with a 10 s timeout; a Telegram failure is logged and never affects the
boiler. A message Telegram didn't take is kept (up to 20, for a day) and sent by the
next run that gets through, in order, marked with how late it is. Only `https://api.telegram.org` is contacted, through an allowlist of Bot API
methods.

Setup:

1. Create a bot with [@BotFather](https://t.me/BotFather) and add it to your chat
   (in a group, send `/start@<botname>` there once).
2. Put `TELEGRAM_BOT_TOKEN` in `.prod.vars`, then find the chat ID:
   `python3 -I scripts/telegram_chat_id.py` and add `TELEGRAM_CHAT_ID` too.
3. Upload: `scripts/upload-secrets.sh .prod.vars`.

For local tests, `--var NOTIFY_PREFIX:"🧪 ТЕСТ: "` marks messages as tests.

#### Asking the bot: `/status`

Send `/status` in the chat and the bot replies within a minute (within seconds in
[webhook mode](#instant-replies-telegram-webhook-optional)) with
grid voltage, the boiler's real on/off state, its live power draw, battery charge,
the power drawn from the grid (`GRID_POWER_KEY`, default `TotalGridPower`: the house plus
the battery's charging, with the grid current `GRID_CURRENT_KEY`, default `GridCurrentL1L2`,
or else the power over the grid voltage; shown while grid is present),
the load on the inverter's backup output (`BACKUP_LOAD_KEY`, default `UPSLoadPower`) with
its AC current (load / grid voltage on grid, / 230 V off grid; compare it with the
inverter's passthrough limit) and the DC battery current it needs on battery alone
(load / `BatteryVoltage`, plus ~5% inverter losses; "було б" while on grid; compare it
with the inverter's "Max A Discharge" setting),
whether the battery is charging or discharging and at what power (`BATTERY_POWER_KEY`,
default `BatteryPower`, negative while charging), while charging roughly how long until 100%
at the current rate (the missing Ah of Deye's `BATTERY_CAPACITY_KEY`, default
`BatteryRatedCapacity`, over the charging current `BATTERY_CURRENT_KEY`, default
`BatteryCurrent`; without the capacity the line shows how long it has been charging),
while discharging off grid likewise how long until `BATTERY_EMPTY_PERCENT` (default 10,
a whole percent: the inverter's "Shutdown" charge; on grid Deye stops at its higher
"Low Batt", so no estimate is shown there) and whether protection is active. When grid is present but its voltage is out of
range, or the inverter has disconnected itself from the grid, it says so, and
during the voltage cooldown it says roughly when the boiler will switch back on.
Without fresh Deye data it says why, with the same causes as the alerts.
It also says for how long things have been as they are: the grid present or absent,
the battery charging or discharging, and the boiler switched on, with how long it has
actually heated water since (the plug's energy counter divided by its heating power:
Shelly's live reading, or `BOILER_WATTS` at 230 V scaled by the grid voltage squared
when it isn't heating right now). The battery's time counts from its last change of
direction (charging ↔ discharging), so the taper near full doesn't restart it; a
change first seen after a gap in Deye's data shows no duration. These times live in the `PlugState`
Durable Object. A duration appears once the bot has seen that state begin (a change
it observed, or a switch it made); before that, e.g. right after a deploy, the line
shows no duration rather than a misleading "понад 3 хв". `/start` or `/help` explain what it does.

The power line tells whether the boiler is actually heating: from 20 W up it reads
"гріє воду", below it "вода нагріта" (the plug is on but the boiler's thermostat is
idle).

#### Keyboard under the input field (no command text in the chat)

In a group, commands show up as `/status@your_bot`. Instead, post a persistent
keyboard once; it stays under the input field for everyone in the chat:

```bash
python3 -I scripts/telegram_menu.py
```

- **📊 Покажи поточний статус**: status, for everyone in the chat.
- **🎛 Покажи панель керування**: the control panel, for admins only.

A press posts the button's text as the user's own message, and the bot answers it as
a reply. **The bot needs group privacy mode off** (@BotFather → `/setprivacy` →
Disable, then remove and re-add the bot to the group): with privacy on, Telegram
delivers only the first press after the keyboard is posted. With privacy off the bot
receives every message in the chat; the Worker acts only on commands and the exact
button texts, and stores or logs nothing else. The texts only ask for information;
the panel's on/off buttons keep their admin check and expiry. Run the
script again only if the keyboard changes or someone hides it.

By default each run fetches new messages with `getUpdates`; in
[webhook mode](#instant-replies-telegram-webhook-optional) Telegram pushes them. Only the configured `TELEGRAM_CHAT_ID` is answered (anyone
else messaging the bot is ignored), and `/status` can't change anything. Shelly is
polled for the reply only when someone asks.

#### Controlling the boiler: `/boiler` (admin only)

`/boiler` replies with the current state and two buttons:

- **⛔ Вимкнути**: switches the boiler off and *holds* it off. Even when grid returns
  it stays off (the grid message says so) until the admin presses Увімкнути.
- **🔌 Увімкнути**: returns to automatic control. With grid present the boiler is
  switched on right away. On battery, or without fresh Deye data, it is **never**
  switched on from the bot; it comes on by itself on the next run with fresh data
  showing grid.

Each press is applied on the next run (within a minute; right away in webhook mode)
and confirmed in the chat.
Guards:

- Only Telegram user IDs in the `TELEGRAM_ADMIN_IDS` secret (comma-separated) can
  press the buttons. Telegram authenticates user IDs, so a leaked bot token can't
  impersonate the admin. Anyone else sending `/boiler` gets a reply with their own
  Telegram ID, which is also how you find yours. A non-admin pressing a panel button
  gets the same reply when polling, and a short pop-up in webhook mode.
- When polling, presses aren't acknowledged with `answerCallbackQuery`: Telegram accepts that only
  within seconds, and a cron run sees the press up to a minute later. The button's
  spinner stops by itself, and the confirmation arrives as a chat message.
- Buttons expire 3 minutes after the panel was sent (1 minute in webhook mode), so
  a press stuck in Telegram's queue or an old panel in the chat history can't act
  later, and nobody acts on an out-of-date status.
- Updates are confirmed before they're handled, so a failing run never replays a press.
- A manual off can't be lost to a race with the cron: right before switching on, the
  cron re-reads the mode, and for 3 minutes after ⛔ it checks the plug really stayed
  off (and switches it off again if not). Outside that window the cron still touches
  Shelly only when grid changes.
- The manual mode is saved only after the plug is confirmed in the right state; if
  Shelly doesn't answer, nothing changes and the chat is told.
- Deye stays read-only: the buttons only drive the Shelly plug.

Setup: send `/boiler` in the chat, put the ID from the reply into `.prod.vars` as
`TELEGRAM_ADMIN_IDS`, and run `scripts/upload-secrets.sh .prod.vars`.

Register the command menu once: `python3 -I scripts/telegram_commands.py`.
The keyboard above is the friendlier alternative to typing commands.

#### Instant replies: Telegram webhook (optional)

By default the bot polls Telegram on each cron run, so replies take up to a minute.
In webhook mode Telegram POSTs every message and button press to the Worker, which
answers within a few seconds: status is read from Deye and Shelly on demand, and
button presses are acknowledged (the spinner stops; refusals show as a toast).

Every request must pass all of these before the Worker reads its body, or it gets
the same plain 404 (`src/webhook.py`):

- the `X-Telegram-Bot-Api-Secret-Token` header equals `TELEGRAM_WEBHOOK_SECRET`
  (32+ random characters, compared in constant time);
- the path, `/telegram/<hash of the secret>`, which nobody can guess without it;
- `POST` with a JSON body of at most 64 KB;
- the client IP is in Telegram's webhook ranges (`149.154.160.0/20`, `91.108.4.0/22`).
  Setting the var `TELEGRAM_IP_CHECK` to `off` skips only this check; keep it on
  unless Telegram changes its ranges.

After that, the same chat and admin checks as in polling mode apply. Status and
the panel are each answered at most once per 10 s (they read Deye and Shelly), Telegram delivers one update at a time
(`max_connections=1`), an update is never handled twice (`update_id` is
remembered for a day: Telegram restarts its ids at random after a quiet week), and the Worker always answers 200 so Telegram doesn't retry an action.
The Worker can't change its own webhook: `setWebhook` and `deleteWebhook` are only
in the setup script's allowlist. The Worker's own allowlist is `sendMessage`,
`getUpdates`, `setMyCommands`, `answerCallbackQuery` and the read-only
`getWebhookInfo` (`notify.TELEGRAM_METHODS`).

Switch on (order matters):

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # put it in .prod.vars as TELEGRAM_WEBHOOK_SECRET
scripts/upload-secrets.sh .prod.vars                            # the Worker stops polling
python3 -I scripts/telegram_webhook.py set https://boiler-guard.<subdomain>.workers.dev
python3 -I scripts/telegram_webhook.py info                     # host, pending updates, last error
```

Switch back: `python3 -I scripts/telegram_webhook.py delete`, then remove the secret
from the Worker (`npx --no-install wrangler secret delete TELEGRAM_WEBHOOK_SECRET`)
and from `.prod.vars`.

#### Bot not answering

The Worker tells the chat once (and again only after it recovered) when Telegram
updates can't reach it. Boiler protection keeps working either way.

| Warning starts with | Why | Fix |
|---|---|---|
| "Telegram не дає Worker отримувати оновлення" | Polling, but Telegram refuses `getUpdates` (HTTP 409): a webhook is set while the Worker has no valid `TELEGRAM_WEBHOOK_SECRET`, or another program polls the same bot (e.g. a local `pywrangler dev` with production credentials). | Upload a valid secret, or `telegram_webhook.py delete`; stop the other poller. |
| "Worker чекає оновлень через webhook" | Webhook mode, but Telegram's webhook isn't set to this Worker's path (checked hourly with `getWebhookInfo`). | `telegram_webhook.py set https://boiler-guard.<subdomain>.workers.dev` |
| "Telegram не може доставити оновлення на webhook" | Webhook mode, and on two hourly checks in a row Telegram reported recent delivery errors with updates piling up (e.g. every request gets a 404). | `telegram_webhook.py info` shows the last error; check the secret and the IP ranges above. |

### Test environment: boiler-guard-test

A second Worker, wired to a test bot and a test group, for verifying a change in
the real runtime before it reaches the family chat. It exists only while you test:

```bash
cp .test.vars.example .test.vars      # test bot, test group, own webhook secret; same Deye/Shelly
scripts/test-env.sh up 2              # deploy this checkout for 2 h, point the test bot at it
scripts/test-env.sh status
scripts/test-env.sh down              # remove the webhook and delete the Worker
```

- `up` stamps `EXPIRES_AT`; after it the Worker does nothing at all (no cron work,
  404 to every request), even if `down` is forgotten. The test environment refuses
  to run without an expiry.
- `down` deletes the Worker, so nothing is left to run or answer. Its KV namespace
  stays for next time.
- `test-env.sh` refuses to run if `.test.vars` shares the bot token, chat or webhook
  secret with `.prod.vars`, so it can never take over the production bot.
- It reads the real inverter and switches the **real plug**, like production. It
  reads production's plug state (Durable Object binding `PROD_PLUG`, never written)
  so it never switches on a boiler the production admin holds off with ⛔. Deploy
  production with this version first: the binding needs production's `PlugState`.
- CI never deploys it; it's deployed from your checkout.

### Alerts

Cloudflare custom alerts (beta) can watch the Workers events dataset: alert when
`outcome` is not `ok` for script `boiler-guard`. That covers exceptions and
CPU-limit kills. A log-based alert can't detect the cron not running at all.

## Run locally

Hits the real Deye and Shelly APIs; KV and the Durable Object are simulated locally. `.dev.vars` is
generated from `.test.vars` (test bot and test group), never from `.prod.vars`, so a
local run can't post to the family chat or race production for Telegram updates.
It leaves out `TELEGRAM_WEBHOOK_SECRET`: Telegram can't reach a local Worker, so it
polls. Local runs are where the fake Deye works (outages, low voltage, data gaps);
use `boiler-guard-test` for anything that needs the webhook.

```bash
python3 -I scripts/parse_env.py .test.vars dev-vars .dev.vars
PATH="$PWD/.venv/bin:$PATH" .venv/bin/pywrangler dev --test-scheduled
```

Then trigger one cron run from another terminal:

```bash
curl -X POST "http://localhost:8787/cdn-cgi/local/explorer/api/local/scheduled?worker=boiler-guard" -H 'Content-Type: application/json' -d '{"cron":"* * * * *"}'
```

### Simulate a grid outage

Fakes Deye locally while Shelly stays real, so **the plug really switches**.

```bash
python3 -I scripts/mock_deye.py   # local Deye mock on :8790
PATH="$PWD/.venv/bin:$PATH" .venv/bin/pywrangler dev --var DEYE_BASE_URL:http://localhost:8790
curl "http://localhost:8790/set?v=0"     # grid lost, then trigger a cron run
curl "http://localhost:8790/set?v=230"   # grid back, then trigger a cron run
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Limitations

- Cloud-dependent: if your internet goes down together with the grid, the Worker
  can't reach Shelly.
- Switching isn't instant: the logger uploads about every 70 s and the Worker runs once a
  minute, so a grid change usually takes 1–3 minutes to act on. When Deye Cloud serves
  delayed data (4–5 minutes old on 2026-12-05) it takes longer, and readings up to
  `MAX_DATA_AGE_SECONDS` (7 minutes) old are still used.

## License

[MIT](LICENSE)
