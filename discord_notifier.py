import logging
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time as time_of_day, timedelta, timezone

import discord

from config import DISCORD_BOT_TOKEN, DISCORD_CHANNEL_ID, FOLLOWER_DB_PATH

logger = logging.getLogger(__name__)

MAX_FIELD_LEN = 1024
MAX_DESC_LEN = 4096
DEADLINE_TIMEZONE = timezone(timedelta(hours=5, minutes=30))

def _clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _limit(value, limit=1900):
    value = _clean(value)
    return value if len(value) <= limit else value[: limit - 3] + "..."


def _truncate(value, limit):
    value = str(value or "")
    return value if len(value) <= limit else value[: limit - 3] + "..."


def _deadline_value(analysis):
    due_datetime = str(analysis.get("due_datetime") or "").strip()
    due_date = str(analysis.get("due_date") or "").strip()
    parsed = None
    if due_datetime:
        try:
            if len(due_datetime) == 10:
                parsed_date = date.fromisoformat(due_datetime)
                parsed = datetime.combine(parsed_date, time_of_day(23, 59, 59), DEADLINE_TIMEZONE)
            else:
                parsed = datetime.fromisoformat(due_datetime.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=DEADLINE_TIMEZONE)
        except ValueError:
            parsed = None
    if parsed is None and due_date:
        try:
            parsed_date = date.fromisoformat(due_date)
            parsed = datetime.combine(parsed_date, time_of_day(23, 59, 59), DEADLINE_TIMEZONE)
        except ValueError:
            pass
    if parsed is not None:
        timestamp = int(parsed.timestamp())
        return f"<t:{timestamp}:F> · <t:{timestamp}:R>"
    return due_date or "Not specified"


def build_embed(analysis, source_link=None, posted_at=None, mentions=None, followers=None):
    """Build the same rich embed layout used by the original Discord webhook."""
    mentions = mentions or []
    followers = followers or []
    fields = []
    color = 0x2ECC71

    if analysis.get("organization"):
        fields.append(("Organization", _truncate(analysis["organization"], MAX_FIELD_LEN), True))
    if analysis.get("location"):
        fields.append(("Location", _truncate(analysis["location"], MAX_FIELD_LEN), True))
    if analysis.get("stipend_or_pay"):
        fields.append(("Stipend / Pay", _truncate(analysis["stipend_or_pay"], MAX_FIELD_LEN), True))

    fields.append(("⏰ Due Date", _truncate(_deadline_value(analysis), MAX_FIELD_LEN), True))
    requirements = analysis.get("requirements") or []
    if requirements:
        req_text = "\n".join(f"• {req}" for req in requirements)
        fields.append(("Requirements", _truncate(req_text, MAX_FIELD_LEN), False))
    if analysis.get("survey_link"):
        color = 0x3498DB
        fields.append(("📝 Apply Here", _truncate(analysis["survey_link"], MAX_FIELD_LEN), False))
    other_links = analysis.get("other_links") or []
    if other_links:
        fields.append(("Other Links", _truncate("\n".join(other_links), MAX_FIELD_LEN), False))
    if mentions:
        color = 0xE67E22
        names = ", ".join(
            name for member in mentions if (name := _clean(member.get("name")))
        )
        fields.append(("🔔 Mentioned", _truncate(names, MAX_FIELD_LEN), False))
    follower_tags = ", ".join(
        f"<@{user_id}>"
        for follower in followers
        if (user_id := str(follower.get("user_id", ""))).isdigit()
    )
    if follower_tags:
        fields.append(("Followers", _truncate(follower_tags, MAX_FIELD_LEN), False))
    if source_link:
        fields.append(("Source Message", _truncate(source_link, MAX_FIELD_LEN), False))

    embed = discord.Embed(
        title=_truncate(analysis.get("title") or "New Opportunity", 256),
        description=_truncate(analysis.get("summary", ""), MAX_DESC_LEN) or None,
        color=color,
        timestamp=posted_at or datetime.now(timezone.utc),
    )
    for name, value, inline in fields:
        embed.add_field(name=name, value=value or "\u200b", inline=inline)
    embed.set_footer(text=f"Confidence: {round((analysis.get('confidence') or 0) * 100)}%")
    return embed


def _mention_payload(mentions):
    ids = list(dict.fromkeys(
        int(member["discord_id"])
        for member in (mentions or [])
        if str(member.get("discord_id", "")).isdigit()
    ))
    content = " ".join(f"<@{user_id}>" for user_id in ids) or None
    allowed_mentions = discord.AllowedMentions(
        users=[discord.Object(id=user_id) for user_id in ids],
        roles=False,
        everyone=False,
    )
    return content, allowed_mentions, ids


class OpportunityStore:
    """Small persistent store for company followers and Discord message references."""

    def __init__(self, path=FOLLOWER_DB_PATH):
        self.path = path
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS companies (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    normalized_name TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS opportunities (
                    id INTEGER PRIMARY KEY,
                    telegram_message_id TEXT NOT NULL,
                    company_id INTEGER NOT NULL REFERENCES companies(id),
                    channel_id TEXT NOT NULL,
                    discord_message_id TEXT,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS followers (
                    company_id INTEGER NOT NULL REFERENCES companies(id),
                    user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    PRIMARY KEY (company_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS applications (
                    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
                    user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    PRIMARY KEY (opportunity_id, user_id)
                );
                """
            )

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _company_name(name):
        name = _clean(name) or "Unknown organization"
        normalized = re.sub(r"[^a-z0-9]+", "", name.casefold())
        return name, normalized or "unknown"

    def create_opportunity(self, telegram_message_id, organization, channel_id, content):
        name, normalized = self._company_name(organization)
        with self._connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO companies(name, normalized_name) VALUES (?, ?)",
                (name, normalized),
            )
            company_id = db.execute(
                "SELECT id FROM companies WHERE normalized_name = ?", (normalized,)
            ).fetchone()["id"]
            cursor = db.execute(
                """INSERT INTO opportunities
                   (telegram_message_id, company_id, channel_id, content, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (str(telegram_message_id), company_id, str(channel_id), content, datetime.now(timezone.utc).isoformat()),
            )
            return cursor.lastrowid

    def set_discord_message(self, opportunity_id, message_id):
        with self._connect() as db:
            db.execute("UPDATE opportunities SET discord_message_id = ? WHERE id = ?", (str(message_id), opportunity_id))

    def get_opportunity(self, opportunity_id):
        with self._connect() as db:
            row = db.execute(
                """SELECT o.*, c.name AS company_name FROM opportunities o
                   JOIN companies c ON c.id = o.company_id WHERE o.id = ?""",
                (opportunity_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_opportunity_ids(self):
        with self._connect() as db:
            rows = db.execute("SELECT id FROM opportunities WHERE discord_message_id IS NOT NULL").fetchall()
            return [row["id"] for row in rows]

    def list_company_ids(self):
        with self._connect() as db:
            rows = db.execute("SELECT id FROM companies").fetchall()
            return [row["id"] for row in rows]

    def add_follower(self, company_id, user_id, display_name):
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO followers(company_id, user_id, display_name) VALUES (?, ?, ?)",
                (company_id, str(user_id), display_name),
            )

    def remove_follower(self, company_id, user_id):
        with self._connect() as db:
            db.execute("DELETE FROM followers WHERE company_id = ? AND user_id = ?", (company_id, str(user_id)))

    def get_followers(self, company_id):
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT user_id, display_name FROM followers WHERE company_id = ? ORDER BY display_name",
                (company_id,),
            ).fetchall()]

    def get_followed_companies(self):
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT c.id, c.name, c.normalized_name FROM companies c
                   WHERE EXISTS (SELECT 1 FROM followers f WHERE f.company_id = c.id)"""
            ).fetchall()]

    def add_application(self, opportunity_id, user_id, display_name):
        with self._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO applications(opportunity_id, user_id, display_name) VALUES (?, ?, ?)",
                (opportunity_id, str(user_id), display_name),
            )
            db.execute(
                """INSERT OR REPLACE INTO followers(company_id, user_id, display_name)
                   SELECT company_id, ?, ? FROM opportunities WHERE id = ?""",
                (str(user_id), display_name, opportunity_id),
            )

    def get_applications(self, opportunity_id):
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT user_id, display_name FROM applications WHERE opportunity_id = ? ORDER BY display_name",
                (opportunity_id,),
            ).fetchall()]

    def remove_application_and_follower(self, opportunity_id, user_id):
        with self._connect() as db:
            row = db.execute(
                "SELECT company_id FROM opportunities WHERE id = ?", (opportunity_id,)
            ).fetchone()
            if not row:
                return None
            company_id = row["company_id"]
            db.execute(
                "DELETE FROM applications WHERE opportunity_id = ? AND user_id = ?",
                (opportunity_id, str(user_id)),
            )
            db.execute(
                "DELETE FROM followers WHERE company_id = ? AND user_id = ?",
                (company_id, str(user_id)),
            )
            return company_id


class OpportunityView(discord.ui.View):
    def __init__(self, bot, opportunity_id, include_legacy_unfollow=False):
        super().__init__(timeout=None)
        self.bot = bot
        self.opportunity_id = opportunity_id
        follow = discord.ui.Button(label="Follow", style=discord.ButtonStyle.primary, custom_id=f"opp:follow:{opportunity_id}")
        follow.callback = self.follow
        applied = discord.ui.Button(label="Applied", style=discord.ButtonStyle.success, custom_id=f"opp:applied:{opportunity_id}")
        applied.callback = self.applied
        self.add_item(follow)
        self.add_item(applied)
        if include_legacy_unfollow:
            unfollow = discord.ui.Button(label="Unfollow", style=discord.ButtonStyle.secondary, custom_id=f"opp:unfollow:{opportunity_id}")
            unfollow.callback = self.unfollow
            self.add_item(unfollow)

    async def follow(self, interaction):
        opportunity = self.bot.store.get_opportunity(self.opportunity_id)
        if not opportunity:
            await interaction.response.send_message("This opportunity is no longer available.", ephemeral=True)
            return
        self.bot.store.add_follower(opportunity["company_id"], interaction.user.id, interaction.user.display_name)
        await interaction.response.send_message(
            f"You’re following updates from **{opportunity['company_name']}**.",
            ephemeral=True,
            view=CompanyUnfollowView(
                self.bot, opportunity["company_id"], opportunity["company_name"], interaction.user.id
            ),
        )

    async def unfollow(self, interaction):
        opportunity = self.bot.store.get_opportunity(self.opportunity_id)
        if not opportunity:
            await interaction.response.send_message("This opportunity is no longer available.", ephemeral=True)
            return
        self.bot.store.remove_follower(opportunity["company_id"], interaction.user.id)
        await interaction.response.send_message(
            f"You’re no longer following updates from **{opportunity['company_name']}**.",
            ephemeral=True,
        )

    async def applied(self, interaction):
        opportunity = self.bot.store.get_opportunity(self.opportunity_id)
        if not opportunity:
            await interaction.response.send_message("This opportunity is no longer available.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.bot.store.add_application(self.opportunity_id, interaction.user.id, interaction.user.display_name)
        try:
            await self.bot.refresh_applied_message(self.opportunity_id, interaction.message)
        except discord.HTTPException:
            logger.exception("Could not edit opportunity message %s", self.opportunity_id)
        await interaction.followup.send(
            f"Marked as applied and subscribed to company follow-ups from {opportunity['company_name']}.",
            ephemeral=True,
            view=ApplicationUndoView(self.bot, self.opportunity_id, interaction.user.id),
        )


class CompanyUnfollowView(discord.ui.View):
    def __init__(self, bot, company_id, company_name, user_id):
        super().__init__(timeout=15 * 60)
        self.bot = bot
        self.company_id = company_id
        self.company_name = company_name
        self.user_id = int(user_id)
        button = discord.ui.Button(
            label="Unfollow",
            style=discord.ButtonStyle.secondary,
            custom_id=f"private:unfollow:{company_id}:{user_id}",
        )
        button.callback = self.unfollow
        self.add_item(button)

    async def unfollow(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This control belongs to another user.", ephemeral=True)
            return
        self.bot.store.remove_follower(self.company_id, interaction.user.id)
        await interaction.response.edit_message(
            content=f"You’re no longer following updates from **{self.company_name}**.",
            view=None,
        )


class ApplicationUndoView(discord.ui.View):
    def __init__(self, bot, opportunity_id, user_id):
        super().__init__(timeout=15 * 60)
        self.bot = bot
        self.opportunity_id = opportunity_id
        self.user_id = int(user_id)
        button = discord.ui.Button(
            label="Didn't apply? Undo",
            style=discord.ButtonStyle.secondary,
            custom_id=f"private:undo-application:{opportunity_id}:{user_id}",
        )
        button.callback = self.undo
        self.add_item(button)

    async def undo(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This control belongs to another user.", ephemeral=True)
            return
        await interaction.response.defer()
        company_id = self.bot.store.remove_application_and_follower(
            self.opportunity_id, interaction.user.id
        )
        opportunity = self.bot.store.get_opportunity(self.opportunity_id)
        if company_id is None or not opportunity:
            await interaction.edit_original_response(content="This opportunity is no longer available.", view=None)
            return
        try:
            await self.bot.refresh_applied_message(self.opportunity_id)
        except discord.HTTPException:
            logger.exception("Could not refresh applied status for opportunity %s", self.opportunity_id)
        await interaction.edit_original_response(
            content=f"Unmarked and unfollowed from **{opportunity['company_name']}**.",
            view=None,
        )


class FollowupView(discord.ui.View):
    def __init__(self, bot, company_id):
        super().__init__(timeout=None)
        self.bot = bot
        self.company_id = company_id
        button = discord.ui.Button(label="Unfollow", style=discord.ButtonStyle.secondary, custom_id=f"company:unfollow:{company_id}")
        button.callback = self.unfollow
        self.add_item(button)

    async def unfollow(self, interaction):
        self.bot.store.remove_follower(self.company_id, interaction.user.id)
        await interaction.response.send_message("You’re no longer following this company.", ephemeral=True)


class DiscordNotifier(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.store = OpportunityStore()
        self._views_registered = False

    async def on_ready(self):
        if not self._views_registered:
            for opportunity_id in self.store.list_opportunity_ids():
                self.add_view(OpportunityView(self, opportunity_id, include_legacy_unfollow=True))
            for company_id in self.store.list_company_ids():
                self.add_view(FollowupView(self, company_id))
            self._views_registered = True
        logger.info("Discord bot ready as %s", self.user)

    async def _channel(self):
        channel = self.get_channel(DISCORD_CHANNEL_ID)
        if channel is None:
            channel = await self.fetch_channel(DISCORD_CHANNEL_ID)
        return channel

    async def refresh_applied_message(self, opportunity_id, message=None):
        opportunity = self.store.get_opportunity(opportunity_id)
        if not opportunity:
            return
        if message is None:
            channel_id = int(opportunity["channel_id"])
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
            message = await channel.fetch_message(int(opportunity["discord_message_id"]))

        applicants = self.store.get_applications(opportunity_id)
        tags = ", ".join(f"<@{row['user_id']}>" for row in applicants)
        if message.embeds:
            embed = message.embeds[0].copy()
            applied_index = next(
                (index for index, field in enumerate(embed.fields) if field.name == "Applied"),
                None,
            )
            if applicants and applied_index is None:
                embed.add_field(name="Applied", value=_truncate(tags, MAX_FIELD_LEN), inline=False)
            elif applicants:
                embed.set_field_at(
                    applied_index,
                    name="Applied",
                    value=_truncate(tags, MAX_FIELD_LEN),
                    inline=False,
                )
            elif applied_index is not None:
                embed.remove_field(applied_index)
            await message.edit(embed=embed)
        else:
            content = opportunity["content"] or "Opportunity"
            if applicants:
                content = f"{content}\n\n**Applied:** {tags}"
            await message.edit(content=_limit(content))

    async def send_opportunity(self, analysis, telegram_message_id, source_link=None, posted_at=None, mentions=None):
        embed = build_embed(analysis, source_link=source_link, posted_at=posted_at, mentions=mentions)
        opportunity_id = self.store.create_opportunity(
            telegram_message_id,
            analysis.get("organization") or f"Opportunity {telegram_message_id}",
            DISCORD_CHANNEL_ID,
            analysis.get("title") or "New Opportunity",
        )
        content, allowed_mentions, _user_ids = _mention_payload(mentions)
        message = await (await self._channel()).send(
            content,
            embed=embed,
            view=OpportunityView(self, opportunity_id),
            allowed_mentions=allowed_mentions,
        )
        self.store.set_discord_message(opportunity_id, message.id)
        return message

    async def send_mention_notification(self, analysis, source_link=None, posted_at=None, mentions=None):
        embed = build_embed(analysis, source_link=source_link, posted_at=posted_at, mentions=mentions)
        content, allowed_mentions, _user_ids = _mention_payload(mentions)
        return await (await self._channel()).send(
            content,
            embed=embed,
            allowed_mentions=allowed_mentions,
        )

    async def send_followup(self, analysis, company, source_link=None, posted_at=None, mentions=None):
        followers = self.store.get_followers(company["id"])
        recipients = {}
        for row in followers:
            user_id = str(row.get("user_id", ""))
            if user_id:
                recipients[user_id] = {"name": row.get("display_name", ""), "discord_id": user_id}
        for member in mentions or []:
            user_id = str(member.get("discord_id", ""))
            if user_id:
                recipients[user_id] = {"name": member.get("name", ""), "discord_id": user_id}
        if not recipients:
            return None
        followup_analysis = dict(analysis)
        followup_analysis["title"] = f"Follow-up: {_clean(analysis.get('title')) or company['name']}"
        recipients = list(recipients.values())
        embed = build_embed(
            followup_analysis,
            source_link=source_link,
            posted_at=posted_at,
            mentions=mentions,
            followers=followers,
        )
        content, allowed_mentions, _user_ids = _mention_payload(recipients)
        return await (await self._channel()).send(
            content,
            embed=embed,
            view=FollowupView(self, company["id"]),
            allowed_mentions=allowed_mentions,
        )


def match_followed_company(store, organization):
    """Match Gemini's follow-up organization to one followed company, conservatively."""
    from rapidfuzz import fuzz

    _name, normalized = OpportunityStore._company_name(organization)
    if normalized == "unknown":
        return None
    companies = store.get_followed_companies()
    exact = [company for company in companies if company["normalized_name"] == normalized]
    if len(exact) == 1:
        return exact[0]
    ranked = sorted(
        ((fuzz.WRatio(normalized, company["normalized_name"]), company) for company in companies),
        key=lambda item: item[0], reverse=True,
    )
    if ranked and ranked[0][0] >= 90 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= 5):
        return ranked[0][1]
    return None
