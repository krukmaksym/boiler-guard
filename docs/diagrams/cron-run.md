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
    store -->|yes| failed{Previous run failed?}
    failed -->|yes| ask["Shelly /device/status: is the plug still on?"]
    ask -->|"on: keep on"| plan
    ask -->|"off: save off:cooldown"| cooldown[The boiler waits out the cooldown]
    failed -->|no| plan
    cooldown --> plan
    plan["plan(saved state, desired, admin hold, cooldown)"]
    plan -->|WAIT| wait["Count cooldown (a dip restarts it); tell family grid is back"]
    plan -->|KEEP| keep[No change]
    plan -->|APPLY| status[Shelly /device/status]

    status --> online{Plug online?}
    online -->|no| retry[Alert; save nothing, retry next run]
    online -->|yes| differs{Real state differs from target?}
    differs -->|yes| control[Shelly /device/relay/control]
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
`on` while an off episode was announced. A plug switched off by hand announces
nothing, so it stays off. The recovery check also restarts a cooldown that a
failed run saw dip, and a store that is down only on some runs is handled the
same way each time it answers. It runs on the no-data path too, so a switch-off
a failed run couldn't save is fixed as soon as the store answers, even while
Deye has no fresh reading. A switch-off is announced before its state is saved,
so failing to save it doesn't lose the off episode the recovery check goes by.
