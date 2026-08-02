# Deploying ShellMate on your server

Target: a Linux box where you already run Claude Code under your subscription.

## 1. Install

```bash
uv tool install /path/to/shellmate        # or: pipx install /path/to/shellmate
uv tool install 'shellmate[claude]'       # include the Claude Agent SDK extra
shellmate version
```

The Claude adapter drives the Claude Code CLI through the Agent SDK, so the
machine needs a working `claude` login (`claude login` once, interactively).
ShellMate never touches your credentials; it inherits them like any shell would.

## 2. Configure

```bash
shellmate init                            # writes ~/.config/shellmate/config.toml
```

Key settings:

- `permission_mode` — `acceptEdits` (default) lets the agent edit files but not run
  arbitrary commands unprompted; `bypassPermissions` is fully unattended and fully
  trusting. Start with `acceptEdits`; loosen deliberately, per your risk appetite.
- `max_concurrent` — how many runs may actively work at once (waiting runs don't
  hold slots).
- Budget defaults live per-run; see `shellmate task submit --help`.

## 3. Telegram (optional but recommended)

1. Create a bot with @BotFather → copy the token.
2. Message your bot once, then: `curl "https://api.telegram.org/bot<TOKEN>/getUpdates"`
   → read your numeric `chat.id`.
3. In config: set `telegram.allowed_chat_ids = [<your id>]` and the token (file or
   `SHELLMATE_TELEGRAM_TOKEN` env var in the systemd unit).

Only allowlisted chat ids are ever answered. Messages from anyone else are dropped
and logged. Commands are a closed set — chat can steer runs, never run shell.

## 4. Run as a service

See `deploy/shellmate.service` (user-level unit + `loginctl enable-linger`).
Restarts are safe by design: on stop the daemon checkpoints every in-flight run;
on start it adopts them and resumes — the same machinery that survives quota walls.

## 5. Use it

```bash
shellmate project add ~/code/resumespy --gate "pytest -q" --gate "ruff check"
shellmate task submit resumespy "Add rate limiting to the scraper module" \
    --title "Scraper rate limits"
shellmate status
shellmate run show <id>
shellmate events tail -n 50
```

Runs land on `shellmate/<run-id>` branches in your repo — review, merge, delete.

## 6. Remote access

Don't expose anything. Telegram connects outbound; the CLI works over SSH.
If you later enable the REST API (v0.2), bind it to a Tailscale interface.

## 7. A note on quotas and ToS

ShellMate resumes *your own* sessions when *your own* quota window reopens —
normal automation of a subscription you pay for. It deliberately does not
support multi-account rotation or any limit-evasion scheme, and never will.
