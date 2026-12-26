# Components

How the Worker, its storage and the three external services fit together.
Part of [boiler-guard](../../README.md).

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
        DO[("PlugState Durable Object<br/>desired state, admin hold,<br/>cooldown wait, last ✅ time,<br/>/status durations, no-data mark")]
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
    entry -->|v2 API: status, switch| Shelly[("Shelly Cloud")]
    entry -->|alerts, replies, getUpdates| Telegram[("Telegram Bot API")]
```
