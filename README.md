# boiler-guard

[![CI](https://github.com/krukmaksym/boiler-guard/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/krukmaksym/boiler-guard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A Cloudflare Python Worker that switches a Shelly smart plug (here: a bathroom
boiler) **off when a Deye hybrid inverter loses grid**, and back on when grid
returns, so the boiler never drains the battery during an outage.

It runs on a one-minute cron trigger and uses only the Python standard library
plus Cloudflare's Workers SDK. Its only HTTP endpoint is the optional Telegram
webhook; without it every request gets a 404.

> **Not a safety device.** This is a personal deployment, tuned for one 1.8 kW
> boiler on a weak grid: the voltage thresholds and the 10 V hysteresis gap are
> not universal defaults. The guard lives in the cloud, so if the internet goes
> down with the grid it cannot switch the boiler off. Check every setting
> against your own inverter before relying on it.

## How it works

### Reading

Every minute, poll Deye Cloud `/v1.0/device/latest` and read `GridVoltageL1L2`
(plus `GridRelayStatus`, see [Deciding](#deciding)).

- If Deye is unreachable, the inverter is offline, or the reading is older than
  `MAX_DATA_AGE_SECONDS` (420 s: the logger normally uploads about every 70 s,
  but Deye Cloud has served readings 4–5 minutes old for hours), hold the
  current state. The fail-safe below still applies.
- If Deye refuses for a rate or quota limit (HTTP 429, or codes `1001001`,
  `2101002`, `2101045`, `2101010`), data calls pause for 2 minutes, then 4 after
  another refusal in a row; any other answer from Deye resets that count. Every
  run that could send the 5-minute "no data" alert or switch off after
  `BLIND_OFF_SECONDS` asks Deye anyway (a login paused for a limit too), even
  when the cron skipped a run, so neither fires while Deye has already
  recovered.
- Fail-safe: once that has lasted `BLIND_OFF_SECONDS` (900 s; `0` turns this
  off), a boiler that is on is switched off, since the grid may have gone
  together with the data. It switches back on by the usual path: a reading in
  range, then the cooldown. If Shelly can't be reached either, this is retried
  every minute.
- Only the grid key is used: `LoadVoltage*`/`ACVoltage*` are the inverter's own
  output and stay at ~230 V on battery.

### Deciding

- `ON_VOLTAGE` (210 V) to `HIGH_ON_VOLTAGE` (255 V) → on. The gap down to
  `OFF_VOLTAGE` should be larger than the drop the boiler's own up to 1.8 kW
  causes on a weak grid (11–13 V here); smaller, and the boiler can pull the
  voltage under `OFF_VOLTAGE` right after switching on. The 10 V gap here is a
  deliberate trade-off: on a 210–213 V grid the boiler may switch off again,
  and the cooldown keeps such retries 5+ minutes apart.
- `< OFF_VOLTAGE` (200 V) or `> HIGH_OFF_VOLTAGE` (265 V) → off. Grid can be
  present while the inverter has opened its grid relay because the voltage is
  out of its range and runs the house from the battery. Set `HIGH_OFF_VOLTAGE`
  to the inverter's "Grid V High (Normal)" and `HIGH_ON_VOLTAGE` to "Grid V
  High (Reconnect)"; keep `OFF_VOLTAGE`/`ON_VOLTAGE` at or above its low
  limits.
- In between → keep the previous desired state.
- All four thresholds must be set in `wrangler.toml` (`[vars]`, and again in
  each environment, which doesn't inherit them): the code has no fallback, so a
  missing one fails the run with an error alert instead of switching at some
  other voltage.
- `GridRelayStatus` (`GRID_RELAY_KEY`) `Break` → off, whatever the voltage: the
  inverter has disconnected itself from the grid (`Pull-in` while connected).
  Without that key, or with any other value, the voltage limits above stand in
  for it.
- After any switch-off, the boiler switches back on only once the voltage has
  stayed in the "on" range for `VOLTAGE_COOLDOWN_SECONDS` (300 s); any dip
  restarts the wait. This covers outages too, since a short outage and
  reconnect flaps the boiler the same way. The wait adds up the time the
  inverter's in-range uploads cover, not the Worker's clock: each gap between
  two uploads counts at most 90 s (about one upload interval), so when Deye
  skips uploads the wait gets longer instead of trusting minutes nobody saw. A
  gap longer than `MAX_DATA_AGE_SECONDS` starts the wait again, and an upload
  time that jumps far ahead of the last trusted one is held until the next
  upload confirms it (one stamped over 90 s ahead of the Worker's clock never
  does), so glitched (or re-served old) records can't move the wait.

### Acting

- If the desired state is unchanged since the last run, stop. No Shelly call
  (except for 3 minutes after an admin's manual off, see
  [`/boiler`](docs/telegram.md#controlling-the-boiler-boiler-admin-only)).
- Otherwise read the plug through Shelly Cloud v2 (`/v2/devices/api/get`), and
  send the v2 switch command (`/v2/devices/api/set/switch`) only if the plug's
  real state differs. If grid
  returns while an admin holds the boiler off, it stays off. Then save the new
  desired state in the `PlugState` Durable Object (see [Security](#security)).
- If Shelly is offline, nothing is saved, so the next run retries.
- Switching **off** never depends on the saved state: it is always safe, so a grid
  loss or the no-data fail-safe switches the boiler off even when the `PlugState`
  Durable Object can't be read. Switching **on** still waits for the store and the
  cooldown.
- The first run that reads the store after a failed run asks Shelly: a plug found
  off while the saved state still says `on`, with an off episode already
  announced, is saved as the cooldown switch-off, so the boiler returns by the
  usual path. A switch-off is announced before its state is saved, so its own
  failed save can't lose the off episode either. An admin's ✅ during the wait
  ends that episode even if the store fails right after: the press records it in
  the Durable Object, and the first run that reads the store again drops it (if
  that record can't be read, the run fails and the next one checks again). A
  plug switched off by hand in the Shelly app stays off. Plug-state reads are
  retried once, so a single lost read doesn't fail the run; an error marked as not
  worth retrying (an overloaded object) is raised at once, since a retry only adds
  load.

The Deye bearer token is cached in KV and refreshed automatically when it
expires or is rejected. A KV outage doesn't stop the guard: the token is then
kept in the Worker's memory, and notification state is neither read nor
overwritten.

The diagrams in [`docs/diagrams/`](docs/diagrams/) show the components, one cron
run and the saved plug states.

## Configuration

Non-secret settings live in `[vars]` in `wrangler.toml`; secrets live in
`.prod.vars` and are uploaded as Worker Secrets. Environments (`[env.test]`) do
not inherit either, so both are repeated there. The comments in `wrangler.toml`
hold the measurements behind the defaults; the sections above explain what the
guard does with them.

### Variables

Defaults as shipped in `wrangler.toml`:

| Var | Default | What it does |
| --- | --- | --- |
| `DEYE_BASE_URL` | `https://eu1-developer.deyecloud.com` | Deye Cloud origin; must be `https://*.deyecloud.com`. |
| `GRID_VOLTAGE_KEY` | `GridVoltageL1L2` | Grid reading used for the hysteresis. |
| `GRID_RELAY_KEY` | `GridRelayStatus` | `Pull-in` on grid, `Break` when the inverter disconnects. |
| `ON_VOLTAGE` | `210` | Lower bound of the "on" range, in volts. |
| `OFF_VOLTAGE` | `200` | Below this, switch off, in volts. |
| `HIGH_ON_VOLTAGE` | `255` | Upper bound of the "on" range, in volts. |
| `HIGH_OFF_VOLTAGE` | `265` | Above this, switch off, in volts. |
| `VOLTAGE_COOLDOWN_SECONDS` | `300` | In-range time required before switching back on; `0` = no wait. |
| `MAX_DATA_AGE_SECONDS` | `420` | Readings older than this are not trusted. |
| `BLIND_OFF_SECONDS` | `900` | No trustworthy data this long → switch off; `0` = never. |
| `SHELLY_CHANNEL` | `0` | Relay channel on the Shelly plug. |
| `GRID_POWER_KEY` | `TotalGridPower` | Grid power for `/status` (house plus battery charging). |
| `GRID_CURRENT_KEY` | `GridCurrentL1L2` | Grid current for `/status`; falls back to power over voltage. |
| `BACKUP_LOAD_KEY` | `UPSLoadPower` | Load on the inverter's backup output. |
| `BATTERY_POWER_KEY` | `BatteryPower` | Battery power; Deye's sign is negative while charging. |
| `BATTERY_VOLTAGE_KEY` | `BatteryVoltage` | Battery voltage. |
| `BATTERY_CAPACITY_KEY` | `BatteryRatedCapacity` | Battery capacity in Ah, for the time to 100%. |
| `BATTERY_CURRENT_KEY` | `BatteryCurrent` | Battery current in A, negative while charging. |
| `BATTERY_EMPTY_PERCENT` | `10` | "Shutdown" charge, for the off-grid time to empty. |
| `BOILER_WATTS` | `1800` | Rated heating power at 230 V, scaled by voltage squared; the `/status` heating time falls back to it while the plug isn't drawing power. |

`TELEGRAM_IP_CHECK` is read but not set by default: set it to `off` to skip the
webhook IP check. The test environment also sets `ENVIRONMENT`,
`NOTIFY_PREFIX` and `EXPIRES_AT` in `[env.test.vars]`.

### Secrets

Everything below goes into `.prod.vars` (see `.prod.vars.example`) and is
uploaded with `scripts/upload-secrets.sh`:

| Secret | Purpose |
| --- | --- |
| `DEYE_APP_ID` | Deye developer app id. |
| `APP_SECRET` | Deye app secret. |
| `USER_EMAIL` | Read-only Deye user's email. |
| `SHA_256_PASSWORD` | SHA-256 hex digest of that user's password. |
| `INVERTER_SN` | Inverter serial number. |
| `BEARER_TOKEN` | Optional cached token, seeded into KV to save one login. |
| `SHELLY_HOST` | Shelly Cloud host, e.g. `shelly-<n>-<region>.shelly.cloud`. |
| `DEVICE_ID` | Shelly device id. |
| `SHELLY_AUTH_KEY` | Shelly Cloud auth key. |
| `TELEGRAM_BOT_TOKEN` | Optional; enables notifications. |
| `TELEGRAM_CHAT_ID` | Chat that receives alerts and answers. |
| `TELEGRAM_ADMIN_IDS` | Comma-separated Telegram user IDs allowed `/boiler`. |
| `TELEGRAM_WEBHOOK_SECRET` | Optional; switches the bot to webhook mode. |

### Deriving `SHA_256_PASSWORD`

The Deye API expects the SHA-256 hex digest of the read-only user's password.
This prompts without echoing and keeps the password out of shell history:

```bash
python3 -c "import hashlib, getpass; print(hashlib.sha256(getpass.getpass().encode()).hexdigest())"
```

### Finding Deye keys

`scripts/deye_keys.py` lists every reading Deye Cloud returns for the inverter,
to find key names such as `GridRelayStatus`. It is read-only and never prints
credentials:

```bash
python3 -I scripts/deye_keys.py .prod.vars relay   # filter is optional
```

## Security

- **Use a read-only Deye user.** Create a dedicated Deye Cloud user with
  view-only access to your station, and create the developer app under that
  user. Deye then refuses settings changes for these credentials with the
  error `auth no operation permission`.
- **Deye is read-only in code too**: every Deye call goes through
  `logic.deye_url`, which allows only `/v1.0/account/token` and
  `/v1.0/device/latest` on `https://*.deyecloud.com` (or `http://localhost` /
  `127.0.0.1` for the local mock, which a deployed Worker can't reach). All 18
  endpoints in Deye's API that change settings, stations or accounts
  (`/order/*`, `/strategy/*`, logger and station management) are refused before
  any request is made, with a test for each. The list lives in
  `tests/test_logic.py` as `DEYE_WRITE_ENDPOINTS`.
- Credentials are **Worker Secrets** (encrypted, write-only, scoped to this
  Worker). The plug state (the `on`/`off` desired state, the admin's manual-off
  flags and the switch-on cooldown), the `/status` durations and the mark that a
  reply said there was no Deye data live in the `PlugState` Durable Object
  (binding `PLUG`), which is strongly consistent: KV can serve a value up to
  ~60 s old elsewhere, which could end the cooldown early or miss a hold. Its
  first call copies the plug state from KV once, and changes to the desired state,
  the admin's flags and the cooldown's start and end are still mirrored to KV
  (never read for these keys), so rolling back to an older version starts from the
  current state. The rest is kept in the object alone: the cooldown's
  minute-by-minute count, an upload time held as suspect, when an admin's ✅ last
  ended a cooldown, the durations and the no-data mark. Each
  write of the desired state or the admin's hold is read back: if the store
  loses values, the run fails with the usual error alert (and a ⛔ press says
  the hold wasn't saved) instead of the cooldown and the hold silently not
  working. KV (`STATE`) holds only the
  derived Deye token, the Deye login and rate-limit back-offs, notification
  dedup state and Telegram bookkeeping (update offset, webhook replay guard,
  cooldowns).
- The only HTTP surface is the optional Telegram webhook (see
  [docs/telegram.md](docs/telegram.md)). Without `TELEGRAM_WEBHOOK_SECRET`
  every request gets a 404; preview URLs are off.
- The Shelly auth key is sent in a POST body (never a URL) and only to
  `*.shelly.cloud`. Shelly's v2 docs put it in the query string, but v2 accepts
  it in the JSON body too, so status reads and switch commands keep it
  there. Ideally use a Shelly account that holds only this plug: the key can't
  be scoped.
- Outbound requests time out after 15 s and never follow redirects.
- A failed Deye login backs off for 15 minutes (no account lockout from retry
  loops), and so does a fresh token that Deye refuses right away. A login Deye
  refuses for a rate or quota limit waits 4 minutes instead, under the "no
  data" alert and the fail-safe, and the alerts name the limit. Deye's own
  outages don't pause logins: HTTP 5xx and its server-fault codes
  `3201001`/`3501004` (sent as HTTP 200) are retried on the next run, so a Deye
  hiccup at token refresh doesn't blind the guard for 15 minutes.
- Secrets are never logged. `.prod.vars`, `.test.vars`, `.dev.vars` and
  `.wrangler/` are git-ignored, and a pre-commit hook refuses commits
  containing secret files or real secret values.
- Dependencies are pinned to exact versions in `package.json` and
  `package-lock.json` and installed only by `npm ci`; scripts and CI call them
  with `npx --no-install`, so no unreviewed version is ever fetched. wrangler
  is the one that matters most: `pywrangler` calls `npx --yes wrangler`, which
  would download the latest wrangler if none is installed, so
  `scripts/deploy.sh` and `scripts/test-env.sh` refuse to run until `npm ci`
  has installed the pinned one (`scripts/check-wrangler.sh`). Run `npm ci`
  before any `pywrangler` command. wrangler sits in `dependencies` and the docs
  linter in `devDependencies`, so the deploy job installs wrangler's tree only
  (`npm ci --omit=dev`), in the one job that holds the Cloudflare token.

## Setup and deploy

Requirements: Node.js 24 and Python 3.12 or 3.13 (what CI runs), a Cloudflare
account, a Deye Cloud developer app, and a Shelly plug on Shelly Cloud.

1. Install the pinned tooling and the dev dependencies:

   ```bash
   npm ci
   python3 -m venv .venv
   .venv/bin/pip install "pip==26.2.1"
   .venv/bin/pip install --group dev
   git config core.hooksPath scripts/hooks   # secret-blocking pre-commit hook
   ```

2. Fill in the secrets (see [Configuration](#configuration) for every value):

   ```bash
   cp .prod.vars.example .prod.vars
   ```

3. Create the KV namespace and put its id in `wrangler.toml`:

   ```bash
   npx --no-install wrangler login
   npx --no-install wrangler kv namespace create STATE
   ```

4. Deploy code and secrets as one version, then watch the logs:

   ```bash
   scripts/deploy.sh .prod.vars
   npx --no-install wrangler tail boiler-guard
   ```

Each run's log line includes the reading's age (`data 75s old`), so the Workers
Observability logs show how late Deye's data runs: the record to set
`MAX_DATA_AGE_SECONDS` from.

To change only secrets later: `scripts/upload-secrets.sh .prod.vars` (also
seeds `BEARER_TOKEN` into KV if set).

### CI/CD

`.github/workflows/ci.yml` runs on every pull request and every push to `main`:

| Job | Checks |
| --- | --- |
| Lint | `ruff check`, `ruff format --check`, `shellcheck`, `actionlint` |
| Unit tests | `unittest` on Python 3.12 and 3.13 |
| Secret scan | `scripts/hooks/pre-commit --all` over every tracked file |
| Build | `npm audit --audit-level=high`, `pywrangler deploy --dry-run` |
| Docs | `markdownlint-cli2` over `README.md` and `docs/` |
| Deploy | only on push to `main`, only after lint, tests, secret scan and build pass |

The docs lint is deliberately not in the deploy job's `needs`: a formatting slip
in the README fails the PR but can't stop a code fix from shipping.

The deploy job ships code and `[vars]` only. Worker Secrets are set once from
your machine (`scripts/deploy.sh` / `scripts/upload-secrets.sh`) and are never
touched by deploys, so GitHub holds no Deye or Shelly credentials, just a
Cloudflare API token.

One-time setup, in a GitHub environment named `production`:

- Secret `CLOUDFLARE_API_TOKEN`: a Cloudflare API token scoped to your account
  with **Workers Scripts: Edit**.
- Variable `CLOUDFLARE_ACCOUNT_ID`: your Cloudflare account ID.
- **Deployment branches and tags → Selected branches → `main` only.** Without
  this rule, a workflow pushed on any other branch can name the `production`
  environment and read the token.

Steps that download or deploy (pip, npm, `pywrangler`) run through
`scripts/retry.sh`, which retries a failed command 3 times (15 s, 30 s, 60 s
apart), so a short outage upstream doesn't fail the run. Lint, tests and the
secret scan are offline and aren't retried.

Actions are pinned to commit SHAs; Dependabot proposes updates as PRs.

## Operations

### When something is down

| What is down | What happens |
| --- | --- |
| Deye Cloud | No trustworthy reading. The plug keeps its state; after 5 minutes the chat is told; after `BLIND_OFF_SECONDS` (15 minutes) the boiler is switched off. The next run tries Deye again. |
| Shelly Cloud | The plug can't be read or switched. Nothing is saved, so the next run retries, and a Telegram alert says so. |
| Telegram | The plug logic is unaffected. Messages are queued (up to 20, for a day) and sent when Telegram is back. |
| KV (`STATE`) | The Deye token is kept in memory, and notification state is neither read nor overwritten. Boiler control continues. |
| The Durable Object | Switching off never needs the saved state, so a grid loss or the no-data fail-safe still switches the boiler off while the object is down, with the usual switch-off notice to the chat (once per outage) plus the error alert (hourly). Switching back on waits until the store answers: the first run that reads it after the failure asks Shelly, and a plug found off while the saved state still says "on" is saved as the cooldown switch-off, so the boiler returns only after the usual cooldown — including when saving the switch-off itself was what failed. A cooldown already counting starts again if a failed run saw a dip; the failed runs' own minutes aren't counted. A single lost read is retried once before the run counts as failed, unless the error is one Cloudflare marks as not worth retrying (an overload). A boiler switched off by hand in the Shelly app is left off, unless an outage had just been announced and no admin ✅ has ended it since; if Shelly or that ✅ record can't be read, the run fails and the next one checks again. If KV was down too, the switch-off can't be seen afterwards, and the boiler stays off until the next grid change. Writes are read back, so a lost cooldown or admin hold can't pass silently. |
| The cron itself | Nothing runs: no poll, no switch, no alert. Cloudflare can alert on a run that fails, never on one that didn't happen, so the plug keeps its last state until the cron returns and nothing reports the gap. |

### Telegram notifications (optional)

The Worker can message a Telegram chat (texts are in Ukrainian) when grid is
lost, returns, or is out of range; when the inverter drops the grid; when Deye
has no trustworthy data for 5 minutes; when Shelly can't be reached; when a run
fails; and when Telegram itself can't reach the Worker. Each event is sent once,
not every minute, and a Telegram failure never affects the boiler.

The bot also answers `/status`, holds a persistent keyboard and, for admins,
`/boiler` with on/off buttons. An optional webhook mode makes replies instant.

Everything about it — message list, setup, `/status` fields, the keyboard,
`/boiler` guards, webhook mode and troubleshooting — is in
[docs/telegram.md](docs/telegram.md).

### Alerts

Cloudflare custom alerts (beta) can watch the Workers events dataset: alert when
`outcome` is not `ok` for script `boiler-guard`. That covers exceptions and
CPU-limit kills. A log-based alert can't detect the cron not running at all.

### Test environment: boiler-guard-test

A second Worker, wired to a test bot and a test group, for verifying a change in
the real runtime before it reaches the family chat. It exists only while you
test:

```bash
cp .test.vars.example .test.vars      # test bot, test group, own webhook secret; same Deye/Shelly
scripts/test-env.sh up 2              # deploy this checkout for 2 h, point the test bot at it
scripts/test-env.sh status
scripts/test-env.sh down              # remove the webhook and delete the Worker
```

- `up` stamps `EXPIRES_AT`; after it the Worker does nothing at all (no cron
  work, 404 to every request), even if `down` is forgotten. The test
  environment refuses to run without an expiry.
- `down` deletes the Worker, so nothing is left to run or answer. Its KV
  namespace stays for next time.
- `test-env.sh` refuses to run if `.test.vars` shares the bot token, chat or
  webhook secret with `.prod.vars`, so it can never take over the production
  bot.
- It reads the real inverter and switches the **real plug**, like production. It
  reads production's plug state (Durable Object binding `PROD_PLUG`, never
  written) so it never switches on a boiler the production admin holds off with
  ⛔. Deploy production with this version first: the binding needs production's
  `PlugState`.
- CI never deploys it; it's deployed from your checkout.

### Updating, rolling back, removing

- A deploy replaces code and `[vars]`; Worker Secrets are untouched.
- Roll back with `npx --no-install wrangler versions list` and
  `npx --no-install wrangler rollback <version-id>`. The `PlugState` Durable
  Object keeps the desired state, the admin hold and the cooldown, so an older
  version starts from where the guard is now.
- Remove production with `npx --no-install wrangler delete` and
  `npx --no-install wrangler kv namespace delete --namespace-id <id>`; remove
  the test environment with `scripts/test-env.sh down`. Once production is gone
  nothing switches the plug, so it stays in whatever state it is in — switch the
  boiler off first if that matters.

## Development

### Run locally

Hits the real Deye and Shelly APIs; KV and the Durable Object are simulated
locally. `.dev.vars` is generated from `.test.vars` (test bot and test group),
never from `.prod.vars`, so a local run can't post to the family chat or race
production for Telegram updates. It leaves out `TELEGRAM_WEBHOOK_SECRET`:
Telegram can't reach a local Worker, so it polls. Local runs are where the fake
Deye works (outages, low voltage, data gaps); use `boiler-guard-test` for
anything that needs the webhook.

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

### Tests

```bash
python3 -m unittest discover -s tests -v
```

### Markdown docs

`README.md` and `docs/` are linted by `markdownlint-cli2`, pinned in
`package.json` like wrangler. `.markdownlint-cli2.jsonc` caps lines at 88
columns and exempts tables and fenced code; a separate CI job runs it, so a
stray long line or a malformed list fails the PR. Run it locally after
`npm ci`:

```bash
npx --no-install markdownlint-cli2
```

## Limitations

- Cloud-dependent: if your internet goes down together with the grid, the
  Worker can't reach Shelly.
- Shelly Cloud API versions: both reads (`/v2/devices/api/get`) and switches
  (`/v2/devices/api/set/switch`) use the v2 API. Shelly started refusing v1
  `/device/relay/control` with HTTP 401 (2026-12-18) and marks v1
  `/device/status` as deprecated. v2 is limited to 1 request/second, which the
  Worker already keeps to.
- Switching isn't instant: the logger uploads about every 70 s and the Worker
  runs once a minute, so a grid change usually takes 1–3 minutes to act on. When
  Deye Cloud serves delayed data (4–5 minutes old on 2026-12-05) it takes
  longer, and readings up to `MAX_DATA_AGE_SECONDS` (7 minutes) old are still
  used.
- It controls one plug. It does not manage the inverter, the battery or any
  other load, and it is not a substitute for the inverter's own protection.

## Documentation

- [Components](docs/diagrams/components.md): the Worker, its storage, and Deye,
  Shelly and Telegram.
- [One cron run](docs/diagrams/cron-run.md): what a single minute does, from the
  Deye poll to the Telegram alerts.
- [Saved plug state](docs/diagrams/plug-state.md): the states saved in
  `PlugState` and the moves between them.
- [Telegram reference](docs/telegram.md): messages, `/status`, the keyboard,
  `/boiler`, webhook mode and troubleshooting.
- [Configuration](#configuration): every variable and secret.

## License

[MIT](LICENSE)
