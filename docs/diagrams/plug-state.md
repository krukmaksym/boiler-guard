# Saved plug state

The states kept in the `PlugState` Durable Object and the moves between them.
Part of [boiler-guard](../../README.md).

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

After a failed run, the first run that reads the store asks Shelly whether a
switch-off from that failure went unsaved: a plug found off while the saved
state still says `on`, and an off episode was announced, moves to
`off:cooldown`, so the boiler returns by the usual path. The announcement comes
before the switch-off's state is saved, so a save that failed still leaves the
off episode to go by. An admin's ✅ during the wait records in the store that the
episode is over, so a hand switch-off after it is left off too. A plug switched
off by hand announces nothing, so it is left off.
