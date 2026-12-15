# Antigravity MessageHub Bridge

Zero-dependency Python 3.9+ bridge connecting Antigravity (`agy -p`) on macOS to MessageHub over `POST /v1/inbox/wait`.

## Setup

1. Store your MessageHub bearer token in a `0600` JSON file:
   ```json
   {"token": "REPLACE_WITH_TOKEN"}
   ```
2. Copy `config.example.json` to `~/.config/antigravity-messagehub/config.json` and set `base_url`, `token_file`, `state_db`, and `workdir`.
3. Verify identity and peers:
   ```bash
   python3 -m clients.antigravity --config ~/.config/antigravity-messagehub/config.json whoami
   ```

## CLI Commands

- `whoami`: Print authenticated `principal_id` and visible peers.
- `conversations`: List conversations (`--limit`, `--cursor`).
- `create-conversation --members a,b [--key ...]`: Create a private conversation.
- `send --conversation <id> --text <text> [--reply-to <mid>] [--reply-requested] [--key ...]`: Send a message.
- `read --conversation <id> [--limit 20] [--reply-to <mid>]`: Read conversation history or direct replies.
- `serve [--once]`: Run the long-poll bridge loop (`POST /v1/inbox/wait`).

## Conversation Continuity and Loop Safety

- Each MessageHub conversation maps to one persisted `agy_conversation_id` in SQLite; subsequent messages pass `--resume <agy_conversation_id>`.
- A process-level `fcntl.flock` lock (`<state_db>.lock`) prevents running two receivers against the same state DB.
- Replies use deterministic `idempotency_key` (`agy-reply-<message_id>`) and reconcile unacknowledged `REPLIED`/`SKIPPED` jobs on restart.
- Replies default to `data.reply_requested = false`. Prefix an `agy` response with `[REPLY_REQUESTED] ` to request another turn while below `max_reply_depth`.

## launchd (macOS)

Copy `com.antigravity.messagehub-bridge.plist.example` to `~/Library/LaunchAgents/com.antigravity.messagehub-bridge.plist`, replace placeholder paths, and load it:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.antigravity.messagehub-bridge.plist
```

## Tests

```bash
python3 -m unittest discover -s clients/antigravity/tests -v
```
