# valejnik-bot

Asynchronous Telegram bot for a memes channel. Users send a picture to the bot (in private or in
any group), the bot posts it as a card with an inline poll into a moderation chat, the moderators
vote, and an approved meme is queued and published to the channel on a fixed interval.

Rewritten for Python 3.12 / aiogram 3.30 / redis-py 8.1. All state lives in Redis, so the bot
survives restarts.

## Work scheme

```
                                             +---->>>>>(publish approved meme)>>>>>----Channel with memes
                                             |                                            ^
                                          +-----+                                         |
                    Private chat ----+--->| Bot |---->>>>(send card + buttons)>>>>----Moderate group
Send image--->>>---|                 |    +-----+                                         |
                    Group chat ------+       |  ^                                          |
                                             |  +-----<<<<<<(inline votes)<<<<<<-----------+
                                             +--------<<<<<<(send response)<<<<<<----------+
```

Two entry points, one moderation card each:

* **a photo posted directly in the moderation chat** — the card is a text message with 5 options,
  sent as a reply to the photo;
* **a photo sent to the bot by a user** — the photo is re-sent into the moderation chat with an
  attribution caption and 6 options.

When one option reaches the vote threshold, the card is closed (the keyboard is edited, never
deleted), the verdict text is sent to the right chat, and — if the winning option is "approve" —
the meme is pushed onto the publishing queue in the same atomic Lua transaction.

## Quickstart (Docker)

```bash
cp .env.example .env      # step one: .env is REQUIRED, compose refuses to start without it
$EDITOR .env              # bot token, admin password, POST_CHANNEL_ID, MODERATE_CHAT_ID
docker compose up -d --build
docker compose logs -f bot
docker compose down       # teardown
```

**All four of those must be yours.** `.env.example` ships a placeholder channel (`@Valejnick`)
and a placeholder moderation chat (`-1001234567890`) so the file documents the expected shape;
a bot deployed with them left as-is cannot reach either chat, and because a submission that never
made it to moderation is deliberately not acknowledged (limitation 8 below), the symptom is
**total silence** rather than an error. Either edit both lines or delete them — with the
variables absent the code defaults apply, the bot stays quiet on purpose, and an admin can set
both at runtime with `/set_post_channel` and `/set_moderate_channel`.

`docker compose up` starts two services: `redis` (with AOF persistence on a named volume) and
`bot`. The bot container is healthy only while the publisher heartbeat (`vb:hb`) is fresh, so a
wedged worker shows up as `unhealthy` rather than as silence.

## Configuration

Everything is environment variables with the `VALEJNIK_` prefix; nested defaults use `__`. There is
no config file and no command-line argument. See `.env.example` for the full list.

"Code default" is what the program uses when the variable is absent. "`.env.example`" is what the
shipped template sets, which the Quickstart copies over it — where the two differ, the template
wins on a stock deployment.

| variable | required | code default | `.env.example` | meaning |
|---|---|---|---|---|
| `VALEJNIK_BOT_TOKEN` | **yes** | — | placeholder | BotFather token. A blank value is rejected at startup. |
| `VALEJNIK_ADMIN_PASSWORD` | **yes** | — | placeholder | Password for `/admin`. A blank value is rejected at startup. |
| `VALEJNIK_REDIS_URL` | no | `redis://localhost:6379/0` | `redis://redis:6379/0` | Redis connection URL. `compose.yaml` and `.env.example` both point it at the `redis` service; the code default is the one that matters when you run the bot outside Docker. |
| `VALEJNIK_REDIS_MAX_CONNECTIONS` | no | `32` | `32` | Connection pool size. The pool waits for a free connection rather than failing, and update concurrency is capped below this number. |
| `VALEJNIK_LOG_LEVEL` | no | `INFO` | `INFO` | Root log level. |
| `VALEJNIK_DEFAULTS__POST_CHANNEL_ID` | no | `0` | `@Valejnick` — **change it** | Channel to publish to (`@name` or numeric id). |
| `VALEJNIK_DEFAULTS__MODERATE_CHAT_ID` | no | `0` | `-1001234567890` — **change it** | Moderation chat id (numeric only). |
| `VALEJNIK_DEFAULTS__POST_INTERVAL_SEC` | no | `300` | `300` | Seconds between publications (60..86400). |
| `VALEJNIK_DEFAULTS__VOTE_THRESHOLD` | no | `2` | `2` | Votes needed to close a card (1..50). |
| `VALEJNIK_DEFAULTS__THROTTLE_SEC` | no | `60` | `60` | Per-user submission cooldown (0..86400). |
| `VALEJNIK_DEFAULTS__QUEUE_PAUSED` | no | `false` | `false` | Start with publishing paused. |
| `VALEJNIK_TICKET_TTL_OPEN_SEC` | no | `604800` | `604800` | TTL of an open moderation card. |
| `VALEJNIK_TICKET_TTL_CLOSED_SEC` | no | `86400` | `86400` | TTL of a card after the verdict. |
| `VALEJNIK_REDRAW_MIN_INTERVAL_SEC` | no | `1.0` | `1.0` | Minimum spacing between keyboard redraws per chat. |
| `VALEJNIK_QUEUE_BLOCK_SEC` | no | `5` | `5` | Blocking read timeout of the publisher loop. |
| `VALEJNIK_QUEUE_MAX_ATTEMPTS` | no | `5` | `5` | Failures before an item is dead-lettered. |
| `VALEJNIK_QUEUE_ERROR_BACKOFF_SEC` | no | `600` | `600` | Backoff after an unclassified publish error. The heartbeat is refreshed across it, so a backing-off worker still reports healthy. |
| `VALEJNIK_ADMIN_COOLDOWN_SEC` | no | `3600` | `3600` | Lockout after too many wrong passwords. |
| `VALEJNIK_ADMIN_MAX_ATTEMPTS` | no | `4` | `4` | Wrong-password attempts before the lockout. Any value works: the lockout message is chosen by the lockout itself, not by the count. |

The `VALEJNIK_DEFAULTS__*` values are **defaults only**. Anything changed through the admin panel
is stored in the Redis hash `vb:cfg` and wins over the environment on the next start. To fall back
to the environment, delete `vb:cfg`.

## Runtime admin commands

All of them are private-chat only. Authenticate first:

```
/admin            -> the bot asks for the password; send it as the next message
/exit             -> log out, clears the admin session
/settings         -> print the settings menu (the list below, generated from one registry)
```

Settings (each takes one argument):

| command | argument | effect |
|---|---|---|
| `/set_post_channel` | `@name` or numeric id | Channel the approved memes go to. Verified with `getChat` before it is stored. |
| `/set_moderate_channel` | numeric id | Chat where moderation cards are posted. Verified with `getChat`. |
| `/set_timeout` | **minutes** (1..1440) | Interval between publications. Stored in seconds. |
| `/set_threshold` | votes (1..50) | Votes needed to close a card. |
| `/set_throttle` | seconds (0..86400) | Per-user submission cooldown; `0` disables it. |

Queue control:

| command | effect |
|---|---|
| `/queue` | Queue status: pending / in-flight / dead-lettered counts and the current interval. |
| `/skip` | Drop the next meme in the queue without publishing it. |
| `/pause` | Stop publishing. Nothing is lost; approved memes keep accumulating. |
| `/resume` | Resume publishing. |

Four wrong passwords (`VALEJNIK_ADMIN_MAX_ATTEMPTS`) arm a cooldown (`VALEJNIK_ADMIN_COOLDOWN_SEC`,
default one hour) during which `/admin` refuses to start a new attempt. The counter lives in Redis
and re-sending `/admin` does not clear it — only a correct password does, or ten minutes of quiet.

## Local development

Requires [uv](https://docs.astral.sh/uv/) 0.9.11+ and Python 3.12 (pinned in `.python-version`).

```bash
uv sync --all-groups          # create .venv and install everything, including dev tools
uv run pytest                 # the test suite
uv run pytest --cov           # ...with coverage
uv run ruff check .           # lint
uv run ruff format --check .  # formatting check (drop --check to reformat)
uv run mypy                   # strict type check over src/ and tests/
uv lock --check               # the lock file is committed and must stay in sync
```

Running the bot outside Docker (it still needs a Redis):

```bash
uv run valejnik-bot           # or: uv run python -m valejnik_bot
```

The test suite uses `fakeredis[lua]` and a mocked Bot session — it needs neither a network, nor a
token, nor a real Redis.

CI (`.github/workflows/ci.yml`) runs exactly the commands above, then builds the image and
smoke-tests that `import valejnik_bot` works inside it.

## Known limitations

Read these before deploying — every one of them is a deliberate trade-off, and the first two can be
violated by a deployer.

1. **Single bot process, non-negotiable.** Never scale the `bot` service above one replica. The
   redraw coalescer and the settings snapshot are per-process, and startup recovery assumes that
   anything left in the in-flight queue is abandoned. Telegram would reject the second poller with
   `TelegramConflictError` anyway.
2. **Redis must run with `--maxmemory-policy noeviction`** (the bundled `compose.yaml` does). Under
   any eviction policy Redis is free to drop the queue and the open tickets.
3. **Publishing is at-least-once.** A crash between Telegram accepting `sendPhoto` and the queue
   acknowledging it republishes the meme on the next start. Chosen deliberately over losing memes.
4. **Tickets expire**: 7 days while open, 1 day after the verdict. Clicking a card older than that
   answers that the vote is gone. (Legacy never expired anything and leaked keys forever.)
5. **No migration from the legacy keyspace.** Start with an empty Redis. The old `queue:*` entries
   are memes the legacy queue bug had already lost track of, and `polls:*` is state that was never
   written correctly.
6. `/set_threshold` affects **new** tickets only — the threshold is snapshotted per card.
7. Changing the moderation chat does **not** migrate open tickets; they finalise in the chat they
   were opened in.
8. An unconfigured **or misconfigured** deployment is quiet, not broken: with no `moderate_chat_id`
   no chat matches, and with no `post_channel_id` the publisher refuses to claim anything, so
   approved memes simply accumulate until an admin runs `/set_post_channel`. The same silence is
   what a *wrong* `moderate_chat_id` produces — the card cannot be delivered, and confirming a
   submission that did not happen is exactly the lie this rewrite exists to remove. Check the logs
   for a `WARNING` from `moderation.service` if users report that the bot ignores them.
9. Some legacy wording quirks (a Latin `M`, a double colon, a missing space, `@None` for users
   without a username) are preserved on purpose and enshrined by a golden test.

## License

MIT — see `LICENSE`.
