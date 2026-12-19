# One cron run

What a single one-minute run does, from the Deye poll to the Telegram alerts.
Part of [boiler-guard](../../README.md).

```mermaid
flowchart TD
    start([Cron run]) --> expired{EXPIRES_AT passed?}
    expired -->|yes| idle([Do nothing])
    expired -->|no| read[Read Deye: grid voltage, relay, upload time]
    read --> fresh{Fresh, trusted reading?}

    fresh -->|no| blind{"No data for BLIND_OFF_SECONDS?"}
    blind -->|yes| failsafe["Fail-safe: switch plug off (saved state or not)"]
    blind -->|no| leave[Leave plug as is]

    fresh -->|yes| desired["desired_state(): hysteresis + grid relay"]
    desired --> store{PlugState readable?}
    store -->|no| clear{Reading clearly off?}
    clear -->|yes| precaution["Switch off as a precaution; tell the family once"]
    clear -->|no| storeRetry[Alert; switch nothing, retry next run]
    store -->|yes| failed{"Previous run failed, saved on, outage announced, no ✅ since?"}
    failed -->|yes| ask["Shelly /v2/devices/api/get: is the plug still on?"]
    ask -->|"on: keep on"| plan
    ask -->|"off: save off:cooldown"| cooldown[The boiler waits out the cooldown]
    ask -->|"offline / ✅ record unreadable"| clear
    failed -->|no| plan
    cooldown --> plan
    plan["plan(saved state, desired, admin hold, cooldown)"]
    plan -->|WAIT| wait["Count cooldown (a dip restarts it); tell family grid is back"]
    plan -->|KEEP| keep[No change]
    plan -->|APPLY| status[Shelly /v2/devices/api/get]

    status --> online{Plug online?}
    online -->|no| retry[Alert; save nothing, retry next run]
    online -->|yes| differs{Real state differs from target?}
    differs -->|yes| control[Shelly v2 set/switch]
    differs -->|no| desiredOff{Desired state off?}
    control --> desiredOff
    desiredOff -->|yes| alert[Queue switch-off alert]
    alert --> saveOff[Save off:cooldown]
    saveOff --> send
    desiredOff -->|no| saveOn[Save on, or on:held when held off]
    saveOn --> onAlert["Queue the change alert (none on resume or the first run)"]

    leave --> hold["Within 3 min of admin's off: make sure plug is off"]
    wait --> hold
    keep --> hold

    failsafe --> send
    precaution --> send
    storeRetry --> send
    hold --> send
    retry --> send
    onAlert --> send[Send queued Telegram alerts]
    send --> mode{Webhook mode?}
    mode -->|no| poll[getUpdates; answer commands and buttons]
    mode -->|yes| check[Hourly getWebhookInfo check]
```

Shelly is asked about a previous failure only when the saved state still says
`on` while an off episode was announced, and no admin ✅ has ended that episode
since (the ✅ time is kept in the Durable Object). A plug switched off by hand
announces nothing, so it stays off. If Shelly is offline, or the ✅ time can't be
read, the recovery fails and the run falls back to the same safe-off handling as
an unreadable store: a clear off reading still switches the boiler off as a
precaution, otherwise nothing switches and the next run checks again. A store
that is down only on some runs is handled the same way each time it answers.

The check runs on the no-data path too, so a switch-off a failed run couldn't
save is fixed as soon as the store answers, even while Deye has no fresh
reading; the fail-safe still runs before a failed check fails the run. A
switch-off is announced before its state is saved, so failing to save it doesn't
lose the off episode the check goes by.

A cooldown starts again after a dip, including one a failed run saw: the dip is
noted before anything in the run can fail. A failed run with the voltage in
range all along doesn't restart it; its minutes just aren't counted.
