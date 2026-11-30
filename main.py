import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timezone

from telethon import TelegramClient, events

from config import (
    TELEGRAM_API_ID,
    TELEGRAM_API_HASH,
    TELEGRAM_GROUP_ID,
    TELEGRAM_SESSION_NAME,
    TELEGRAM_SESSION_DIR,
    DOWNLOAD_DIR,
    BATCH_SIZE,
    BATCH_INTERVAL_SECONDS,
    MENTIONS_ENABLED,
    MENTION_FUZZY_THRESHOLD,
    NOTIFICATION_MODE,
    DISCORD_BOT_TOKEN,
    validate_config,
)
from gemini_analyzer import analyze_batch, build_attachment_parts, DEFAULT_RESULT
from discord_notifier import DiscordNotifier, match_followed_company

if MENTIONS_ENABLED:
    from notion_directory import get_directory
    from fuzzy_matcher import find_mentions

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("job_watcher")

os.makedirs(TELEGRAM_SESSION_DIR, exist_ok=True)
session_path = os.path.join(TELEGRAM_SESSION_DIR, TELEGRAM_SESSION_NAME)
client = TelegramClient(session_path, TELEGRAM_API_ID, TELEGRAM_API_HASH)
discord_bot = DiscordNotifier()

# Buffer of messages awaiting the next Gemini batch call.
# Each entry: {"id", "chat_id", "text", "parts", "local_text", "posted_at"}
pending = []
pending_lock = asyncio.Lock()
flush_now = asyncio.Event()

_FORM_LINK_RE = re.compile(
    r"(?:forms\.gle|docs\.google\.com/forms|forms\.office\.com|"
    r"typeform\.com|tally\.so|jotform\.com|surveymonkey\.com|"
    r"airtable\.com/[^\s]*forms?|/forms?/|/apply(?:/|\?|$)|/application(?:/|\?|$))",
    re.IGNORECASE,
)


def has_form_link(text):
    """Check text for common online form links or application form URLs."""
    return bool(text and _FORM_LINK_RE.search(text))


async def download_attachments(message):
    """Download any media on the message. Returns list of {"path", "filename"}."""
    attachments = []
    if message.media:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        try:
            path = await message.download_media(file=DOWNLOAD_DIR)
            if path:
                attachments.append({"path": path, "filename": os.path.basename(path)})
        except Exception as e:
            logger.error(f"Failed to download media for message {message.id}: {e}")
    return attachments


def build_source_link(chat_id, message_id):
    """Build a t.me deep link back to the original message (works for supergroups)."""
    cid = str(chat_id)
    cid = cid[4:] if cid.startswith("-100") else cid.lstrip("-")
    return f"https://t.me/c/{cid}/{message_id}"


def is_service_message(message) -> bool:
    """True for Telegram service messages (user joined/left, pinned message, group photo
    changed, etc.) rather than an actual chat message from a member."""
    return getattr(message, "action", None) is not None


async def build_entry_from_message(message, chat_id):
    """Download/extract any attachment and build the buffer entry for one Telegram message.
    Shared by the live handler and the backfill test path."""
    text = message.message or ""

    attachments = await download_attachments(message)
    try:
        parts, local_text = await asyncio.to_thread(build_attachment_parts, attachments)
    finally:
        for att in attachments:
            try:
                os.remove(att["path"])
            except OSError:
                pass

    return {
        "id": str(message.id),
        "chat_id": chat_id,
        "text": text,
        "parts": parts,
        "local_text": local_text,
        "posted_at": message.date or datetime.now(timezone.utc),
    }


@client.on(events.NewMessage(chats=TELEGRAM_GROUP_ID))
async def handle_new_message(event):
    """On arrival: download + extract/upload any attachment right away (so local files don't
    need to stick around until batch flush time), then buffer the message for the next batch."""
    message = event.message

    if is_service_message(message):
        logger.debug(f"Ignoring service message {message.id} (join/leave/pin/etc.).")
        return

    entry = await build_entry_from_message(message, event.chat_id)

    async with pending_lock:
        pending.append(entry)
        size = len(pending)

    logger.info(f"Buffered message {entry['id']} ({size}/{BATCH_SIZE} in current batch).")
    if size >= BATCH_SIZE:
        flush_now.set()


async def flush_batch():
    """Send everything currently buffered to Gemini in one call, then notify Discord for
    each message that came back classified as an opportunity."""
    async with pending_lock:
        if not pending:
            return
        batch = pending.copy()
        pending.clear()

    logger.info(f"Flushing batch of {len(batch)} message(s) to Gemini...")
    results = await asyncio.to_thread(analyze_batch, batch)

    directory = []
    if MENTIONS_ENABLED:
        directory = await asyncio.to_thread(get_directory)

    for item in batch:
        analysis = results.get(item["id"], DEFAULT_RESULT)
        search_text = "\n".join(
            filter(None, [item["text"], item.get("local_text", ""), analysis.get("attachment_text", "")])
        )
        mentions = []
        if MENTIONS_ENABLED and directory:
            mentions = await asyncio.to_thread(find_mentions, search_text, directory, MENTION_FUZZY_THRESHOLD)
            if mentions:
                logger.info(f"Message {item['id']} mentions: {[m['name'] for m in mentions]}")

        if analysis.get("is_follow_up"):
            company = await asyncio.to_thread(
                match_followed_company, discord_bot.store, analysis.get("organization")
            )
            if not company:
                logger.info(
                    "Follow-up for %r skipped (no unambiguous followed company match).",
                    analysis.get("organization"),
                )
                if mentions:
                    mention_analysis = dict(analysis)
                    mention_analysis["title"] = "Mentioned in follow-up"
                    try:
                        await discord_bot.send_mention_notification(
                            mention_analysis,
                            source_link=build_source_link(item["chat_id"], item["id"]),
                            posted_at=item["posted_at"],
                            mentions=mentions,
                        )
                        logger.info(f"Follow-up mention notification sent for message {item['id']}.")
                    except Exception:
                        logger.exception("Discord follow-up mention send failed for message %s", item["id"])
                continue
            source_link = build_source_link(item["chat_id"], item["id"])
            try:
                sent = await discord_bot.send_followup(
                    analysis,
                    company,
                    source_link=source_link,
                    posted_at=item["posted_at"],
                    mentions=mentions,
                )
                if sent:
                    logger.info("Follow-up sent for %s to followers and mentioned members.", company["name"])
                else:
                    logger.info("Follow-up for %s skipped (no followers or recognized mentions).", company["name"])
            except Exception:
                logger.exception("Discord follow-up send failed for %s", company["name"])
            continue

        application_link_text = "\n".join(filter(None, [
            search_text,
            analysis.get("survey_link", ""),
            "\n".join(analysis.get("other_links") or []),
        ]))
        form_link = has_form_link(application_link_text)

        if analysis.get("is_opportunity") and not form_link:
            logger.info(
                "Opportunity %s skipped (no URL matched the application-link requirement).",
                item["id"],
            )
            continue

        if NOTIFICATION_MODE == "strict":
            if not mentions and not form_link:
                logger.info(f"Message {item['id']} skipped (strict mode: no mention or form link).")
                continue
            if not analysis.get("is_opportunity") and mentions:
                analysis["title"] = "Mentioned in message"
        elif not analysis.get("is_opportunity") and not mentions:
            logger.info(f"Message {item['id']} skipped (not an opportunity). no mentions found.")
            continue
        elif not analysis.get("is_opportunity") and mentions:
            logger.info(f"Message {item['id']} not skipped (not an opportunity) but mentions found.")
            analysis["title"] = "Mentioned in message"
            # analysis["color"] = 0xE67E22  # orange for mentions-only
        else:
            logger.info(f"Message {item['id']} classified as opportunity: {analysis.get('title')!r}")

        source_link = build_source_link(item["chat_id"], item["id"])
        try:
            if analysis.get("is_opportunity"):
                await discord_bot.send_opportunity(
                    analysis, item["id"], source_link=source_link, posted_at=item["posted_at"], mentions=mentions
                )
            else:
                await discord_bot.send_mention_notification(
                    analysis, source_link=source_link, posted_at=item["posted_at"], mentions=mentions
                )
            logger.info(f"Discord notification sent for message {item['id']}.")
        except Exception:
            logger.error(f"Discord notification FAILED for message {item['id']}.")
            logger.exception("Discord send failed")


async def backfill_test(limit=10):
    """One-off test path: fetch the last `limit` messages already in the group, buffer them,
    and immediately flush as a single batch -- lets you sanity-check the Gemini + Discord
    pipeline without waiting for live traffic."""
    logger.info(f"Backfill test: fetching last {limit} message(s) from group {TELEGRAM_GROUP_ID}...")

    messages = await client.get_messages(TELEGRAM_GROUP_ID, limit=limit)
    messages = list(reversed(messages))  # oldest first, for readable logs

    for message in messages:
        if is_service_message(message):
            logger.info(f"Skipping service message {message.id} (join/leave/pin/etc.).")
            continue
        entry = await build_entry_from_message(message, TELEGRAM_GROUP_ID)
        async with pending_lock:
            pending.append(entry)
        logger.info(f"Backfilled message {entry['id']} into batch buffer.")

    await flush_batch()
    logger.info("Backfill test complete.")


async def batch_flusher():
    """Background loop: flush as soon as the batch fills up (flush_now gets set), or every
    BATCH_INTERVAL_SECONDS if it doesn't, so a lone message during a quiet period still gets
    analyzed in reasonable time."""
    while True:
        try:
            await asyncio.wait_for(flush_now.wait(), timeout=BATCH_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
        flush_now.clear()
        await flush_batch()


async def main():
    validate_config()
    await client.start()
    discord_task = asyncio.create_task(discord_bot.start(DISCORD_BOT_TOKEN))
    ready_task = asyncio.create_task(discord_bot.wait_until_ready())
    try:
        done, _pending_tasks = await asyncio.wait(
            {discord_task, ready_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if discord_task in done:
            await discord_task
            raise RuntimeError("Discord bot stopped before becoming ready")
        await ready_task

        if "--test-backfill" in sys.argv:
            limit = 10
            if "--limit" in sys.argv:
                limit = int(sys.argv[sys.argv.index("--limit") + 1])
            await backfill_test(limit=limit)
            await client.disconnect()
            logger.info("Backfill complete. Discord bot remains online for button testing; press Ctrl+C to stop.")
            await discord_task
            return

        logger.info(
            f"Listening for messages in group {TELEGRAM_GROUP_ID} "
            f"(batch size={BATCH_SIZE}, max wait={BATCH_INTERVAL_SECONDS}s, "
            f"mentions={'enabled' if MENTIONS_ENABLED else 'disabled'}, mode={NOTIFICATION_MODE})..."
        )
        asyncio.create_task(batch_flusher())
        await client.run_until_disconnected()
    finally:
        if not ready_task.done():
            ready_task.cancel()
        await asyncio.gather(ready_task, return_exceptions=True)
        if client.is_connected():
            await client.disconnect()
        await flush_batch()
        await discord_bot.close()
        await discord_task


if __name__ == "__main__":
    asyncio.run(main())
