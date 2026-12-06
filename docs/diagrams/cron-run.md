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
