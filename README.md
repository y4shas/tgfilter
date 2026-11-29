# Telegram Job Opportunity Watcher

Listens to a Telegram group chat, uses Gemini to detect and summarize job/internship/opportunity
posts (including details buried in attached PDFs/images/docx files), and posts rich embed
notifications through a Discord bot. Opportunity messages include Follow and Applied buttons;
company follow-ups are delivered only to followers.
Non-opportunity messages are silently ignored. Optionally, it cross-references a Notion database
of members and @mentions anyone it fuzzy-matches in the message/attachments.

## How it works

1. `main.py` opens a Telethon client and listens for `NewMessage` events in `TELEGRAM_GROUP_ID`.
2. As each message arrives, any attachment is downloaded and immediately converted into Gemini
   content: PDFs/images are uploaded to Gemini's Files API (handles persist ~48h), `.docx` is
   parsed locally with `python-docx`, plain text files are read directly. The local file is then
   deleted -- only the extracted/uploaded content (and, for docx/plain text, a local copy of the
   raw text) is kept in memory.
3. The message (text + extracted content) is added to an in-memory **batch buffer** instead of
   being analyzed right away.
4. The buffer is flushed to Gemini in a single request whenever either:
   - it reaches `BATCH_SIZE` messages, or
   - `BATCH_INTERVAL_SECONDS` has passed since the last flush (so a lone message during a quiet
     period doesn't sit around unanalyzed).
   One Gemini call analyzes the whole batch at once and returns a JSON array with one result per
   message (matched back up by message id), each with `is_opportunity` and `is_follow_up` plus title,
   org, summary, requirements, survey/application link, other links, due date, stipend, location, and
   a transcription of any image/PDF attachment text (`attachment_text`).
5. For each message classified as an opportunity, if a Notion mention directory is configured
   (see below), its text + local attachment text + `attachment_text` is fuzzy-matched (via
   `rapidfuzz`) against every field of every row in your Notion database. Any matched member gets
   `<@discord_id>`-mentioned in the notification.
6. New opportunities are posted using the original embed layout with Follow and Applied buttons.
   Recruitment follow-ups use the same embed layout and are sent only when the company has
   followers; those followers are mentioned and the message includes an Unfollow button.
   Classified opportunities are sent only when the message, extracted text, or Gemini links contain
   a URL matching the application-link pattern in `main.py`.
7. On shutdown (Ctrl+C), whatever's left in the buffer is flushed before exiting.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

- **TELEGRAM_API_ID / TELEGRAM_API_HASH** — from https://my.telegram.org/apps
- **TELEGRAM_GROUP_ID** — run `python get_group_id.py` after setting the API id/hash, log in with
  your phone number when prompted, and copy the ID of the target group from the printed list
  (supergroup IDs look like `-1001234567890`).
- **GEMINI_API_KEY** — from https://aistudio.google.com/apikey
- **GEMINI_MODELS** — optional JSON array of model IDs in priority order, for example
  `GEMINI_MODELS=["model-1","model-2"]`. A 503 advances to the next model; if all return 503,
  the bot waits and retries from the first model. If unset, `GEMINI_MODEL` is used.
- **GEMINI_RPM** — maximum Gemini API request starts per minute; defaults to `15` and applies to
  live processing and backfill, including file uploads and classification calls.
- **DISCORD_BOT_TOKEN** — create a bot in the Discord Developer Portal and copy its token.
- **DISCORD_CHANNEL_ID** — enable Developer Mode in Discord, then copy the target channel ID.

Invite the bot to your server with permission to view the target channel, send messages, embed links,
and use message components. The bot needs no privileged gateway intents.
Follow state is stored in SQLite at `FOLLOWER_DB_PATH` (defaults to `follower_state.sqlite3`); keep
that file persistent across restarts.

On an opportunity, **Follow** subscribes the clicker to follow-ups for that company and returns a
private **Unfollow** button. **Applied** also subscribes the clicker, edits the original message to
list who applied, and returns a private undo button that removes the application and company follow.
These private controls expire after 15 minutes. Follow-ups with no clear match to a followed company
are silently skipped.

### Optional: @mention people from a Notion database

If you want the bot to `@mention` group members it recognizes in a message (or one of its
attachments), point it at a Notion database:

1. Create an internal integration at https://www.notion.so/my-integrations and copy its secret
   into `NOTION_API_KEY`.
2. Open your database (e.g. the "Telegram Mention DB" with Name / USN / Email / Phone / Discord ID
   columns), click **`...`** → **Connections** → add your integration.
3. Copy the database ID out of its URL — `notion.so/<workspace>/<DATABASE_ID>?v=...` — into
   `NOTION_DATABASE_ID`.
4. Make sure one column's name contains "discord" (e.g. "Discord ID") holding each member's
   numeric Discord user ID — that's the only column name the code looks for specifically.

Every other column (Name, USN, Email, Phone, or anything you add later) is read generically and
used as a fuzzy-match candidate automatically — nothing is hardcoded to specific field names, so
adding new columns in Notion just works without touching the code. Leave `NOTION_API_KEY` /
`NOTION_DATABASE_ID` blank to disable the feature entirely.

## Run

```bash
python main.py
```

To run the Docker image using settings from `.env`:

```bash
bash run.sh             # run the latest local image
bash run.sh build       # build a new image, then run it
bash run.sh build purge # build, remove older tagged builds, then run latest
bash run.sh purge       # remove older tagged builds, then run latest
bash run.sh foreground  # run attached for the initial Telegram login
```

The script runs detached by default and prints the container name for `docker logs -f`.
Use `foreground` for the initial Telegram login if no session exists yet. The Telegram session is
kept in a Docker volume across container runs. Follower state is stored in a separate persistent
Docker volume named `tg-state`. The
script passes `.env` to the container at runtime, so changes to environment settings take effect on
the next run. `.env` files are excluded from the Docker build context.

On first run Telethon will prompt for your phone number + login code (and 2FA password if set)
to create a local session file (`job_opportunities_session.session`). Subsequent runs reuse it
— keep that file private, it's an authenticated login.

### Test the pipeline against existing messages

Instead of waiting for live traffic, you can pull the last N messages already in the group,
buffer them, and flush them as one batch right away:

```bash
python main.py --test-backfill              # last 10 messages
python main.py --test-backfill --limit 25    # last 25 messages
```

This exercises the full pipeline (attachment download → Gemini batch analysis → Discord
notifications for anything classified as an opportunity) without starting the live Telegram listener.
Backfill spaces Gemini requests according to `GEMINI_RPM`. After backfill, the Discord bot stays
online so you can click Follow and Applied; press Ctrl+C to stop.

## Notes / things to tune

- **Detection accuracy**: the classification prompt lives in `gemini_analyzer.py::SYSTEM_PROMPT`.
  Tighten or loosen the "what counts as an opportunity" rules there if you get false
  positives/negatives.
- **File types**: PDFs and images are sent to Gemini natively. `.docx` is parsed via `python-docx`.
  Other file types (e.g. `.xlsx`, `.pptx`) currently aren't parsed for content — add a branch in
  `file_extractor.py` / `gemini_analyzer.py::_build_file_parts` if your group shares those.
  Google Form links (forms.gle etc.) are detected from the message/file text itself, not by
  visiting the link — Gemini isn't browsing the actual form.
  is
- **Due dates**: Gemini resolves relative wording such as "today" against the Telegram source
  message timestamp in Asia/Kolkata and preserves explicit deadline times. Date-only deadlines are
  treated as end of day in Asia/Kolkata. Resolved deadlines display in Discord's local time with
  a relative countdown.
- **Batching**: tune `BATCH_SIZE` and `BATCH_INTERVAL_SECONDS` in `.env` to trade off latency vs.
  Gemini call volume. Small group / want near-instant notifications: `BATCH_SIZE=1`. High-traffic
  group: raise `BATCH_SIZE` and/or `BATCH_INTERVAL_SECONDS` to batch more messages per call.
- **Mentions**: matching is done with `rapidfuzz.fuzz.partial_ratio` against every text-like
  column value in your Notion database (`fuzzy_matcher.py`). Raise `MENTION_FUZZY_THRESHOLD`
  (closer to 100) if you get false-positive mentions, or lower it if real matches are being
  missed. The directory is cached for `NOTION_CACHE_TTL_SECONDS` so adding a new row in Notion
  can take up to that long to show up. Image/PDF attachment content is only searchable because
  Gemini transcribes it into `attachment_text` during the same batch call -- docx/plain-text
  attachments are matched from the locally-extracted copy instead.
