# 1TamilMV Recently Added Auto-Bot

Standalone Telegram watcher + downloader/uploader bot that scrapes `1TamilMV`'s **Recently Added** posts, downloads every release cleanly (`360p -> 480p -> 720p -> 1080p`), prioritizes newly added releases ahead of older backfill items, cleans `[ AF ]` filenames/captions, and avoids duplicates via a pinned Telegram state message in `LOG_CHANNEL_ID`.

## Deploy on Koyeb / Render / Heroku / VPS

1. Push the contents of this folder to a **new GitHub repository**.
2. Create a Koyeb/Docker service from that repo (uses included `Dockerfile` & port `8000`).
3. Set environment variables (see `.env.example`):
   - `API_ID`, `API_HASH`, `BOT_TOKEN`
   - `FILE_CHANNEL_ID` (target channel where movies will be uploaded)
   - `LOG_CHANNEL_ID` (live multi-task progress board + pinned state backup)
   - `REAL_DEBRID_API` *(strongly recommended on Koyeb/cloud hosts so 1TamilMV magnets convert to fast direct HTTP downloads)*
   - Optional `EXTRA_BOT_TOKENS`, `ALLOW_2GB_PLUS_UPLOAD=on` + `PREMIUM_SESSION_STRING`

## Bot Commands
- `/status` — Show watcher status, worker pools, queue & 2GB+ mode
- `/tasks` — Show current live progress & queued items
- `/scan` — Trigger an immediate Recently Added check
- `/add <1tamilmv topic url>` — Manually add a topic to priority queue
- `/2gb on|off` — Toggle 2GB+ Premium upload limit
- `/pause` / `/resume` — Pause or resume queue workers
