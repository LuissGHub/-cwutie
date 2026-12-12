import os
import sys
sys.stdout.reconfigure(line_buffering=True)
import sqlite3
import asyncio
import json
import io
import aiohttp
import re
from pathlib import Path
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
_data_dir = Path("/data") if Path("/data").exists() else Path(".")
DB_PATH = _data_dir / "bot.db"
WAITLIST_FILE = str(_data_dir / "waitlists.json")

print("DB PATH:", DB_PATH)
print("WAITLIST FILE:", WAITLIST_FILE)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = commands.Bot(command_prefix=".", intents=intents, help_command=None)

# ------------------------------------------------------------
# Constants
# ------------------------------------------------------------

CHECK = "<a:0000:1488556886918824068>"

TICKET_OWNER_DETECT_DELAY_SECONDS = 3

ALWAYS_IGNORE_TICKET_USER_IDS = {1477820178501861446, 694219914730537102}

THEMES = {
    "pink": 0xFFF5F9,
    "blue": 0xCFEFFF,
    "mint": 0xD8F5E3,
    "lavender": 0xE7D9FF,
    "white": 0xF2F2F2,
    "peach": 0xFFD9C7,
}

SETTINGS_COLUMNS = [
    "vouch_channel_id", "waitlist_role_id",
    "ticket_category_id", "ticket_name_prefix", "ticket_ignore_user_ids",
    "price_thumb_blob", "price_thumb_name", "price_image_blob", "price_image_name", "price_thumb_url", "price_image_url",
    "logo_banner_url", "logo_banner_blob", "logo_banner_name",
    "logo_banner2_url", "logo_banner2_blob", "logo_banner2_name",
    "quickleave_enabled", "quickleave_minutes", "quickleave_log_channel_id",
    "price_header", "price_line_format", "price_footer_text", "price_color",
    "pay_rbx_text", "pay_rbx_label", "pay_rbx_emoji",
    "pay_ca_text", "pay_ca_label", "pay_ca_emoji",
    "pay_pp_text", "pay_pp_label", "pay_pp_emoji",
    "price_defaults_version",
]

IMAGE_RESPONDER_COLUMNS = [
    ("color", "TEXT DEFAULT 'pink'"),
    ("thumbnail_url", "TEXT"),
    ("footer", "TEXT"),
    ("footer_icon", "TEXT"),
    ("as_embed", "INTEGER DEFAULT 1"),
    ("image_url2", "TEXT"),
    ("title", "TEXT"),
    ("image_blob", "BLOB"),
    ("image_name", "TEXT"),
]

# ------------------------------------------------------------
# Database Helpers
# ------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def db_one(sql, params=()):
    conn = get_db()
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def db_all(sql, params=()):
    conn = get_db()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def db_run(sql, params=()):
    conn = get_db()
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def init_db() -> None:
    conn = get_db()
    cur = conn.cursor()

    cur.execute("CREATE TABLE IF NOT EXISTS settings (guild_id INTEGER PRIMARY KEY)")

    for col in SETTINGS_COLUMNS:
        try:
            cur.execute(f"ALTER TABLE settings ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS autoresponders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            trigger TEXT NOT NULL,
            message TEXT NOT NULL,
            ping_roles TEXT,
            match_type TEXT DEFAULT 'exact',
            UNIQUE(guild_id, trigger)
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS image_responders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            trigger TEXT NOT NULL,
            image_url TEXT NOT NULL DEFAULT '',
            caption TEXT,
            match_type TEXT DEFAULT 'exact',
            color TEXT DEFAULT 'pink',
            thumbnail_url TEXT,
            footer TEXT,
            footer_icon TEXT,
            as_embed INTEGER DEFAULT 1,
            image_url2 TEXT,
            title TEXT,
            image_blob BLOB,
            image_name TEXT,
            UNIQUE(guild_id, trigger)
        )
        """
    )

    for col, coldef in IMAGE_RESPONDER_COLUMNS:
        try:
            cur.execute(f"ALTER TABLE image_responders ADD COLUMN {col} {coldef}")
        except sqlite3.OperationalError:
            pass

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS temp_bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            unban_time TEXT NOT NULL,
            done INTEGER DEFAULT 0
        )
        """
    )

    # used by /remind (DM template)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS redeem_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            template TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(guild_id, name)
        )
        """
    )

    conn.commit()
    conn.close()


def upsert_settings(guild_id: int, **kwargs) -> None:
    allowed = set(SETTINGS_COLUMNS)
    updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    if not updates:
        return

    conn = get_db()
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO settings (guild_id) VALUES (?)", (guild_id,))
    for key, value in updates.items():
        cur.execute(f"UPDATE settings SET {key} = ? WHERE guild_id = ?", (value, guild_id))
    conn.commit()
    conn.close()


def get_settings(guild_id: int) -> sqlite3.Row | None:
    return db_one("SELECT * FROM settings WHERE guild_id = ?", (guild_id,))


# ------------------------------------------------------------
# Theme & Utility Helpers
# ------------------------------------------------------------

def get_theme_color(name: str | None) -> int:
    if not name:
        return THEMES["pink"]
    value = name.strip().lower()
    if value in THEMES:
        return THEMES[value]
    if value.startswith("#"):
        value = value[1:]
    if len(value) == 6:
        try:
            return int(value, 16)
        except ValueError:
            pass
    return THEMES["pink"]


def build_embed(
    *,
    title: str | None = None,
    description: str | None = None,
    theme: str = "pink",
    image: str | None = None,
    thumbnail: str | None = None,
    footer: str | None = None,
    footer_icon: str | None = None,
    user_avatar_url: str | None = None,
) -> discord.Embed:
    safe_desc = description
    if not title and not safe_desc and not image:
        safe_desc = "\u200b"

    embed = discord.Embed(title=title, description=safe_desc, color=get_theme_color(theme))

    if image:
        embed.set_image(url=image)
    if user_avatar_url:
        embed.set_thumbnail(url=user_avatar_url)
    elif thumbnail:
        embed.set_thumbnail(url=thumbnail)
    if footer:
        embed.set_footer(text=footer, icon_url=footer_icon or None)

    return embed


def guild_only(interaction: discord.Interaction) -> discord.Guild:
    if interaction.guild is None:
        raise app_commands.CheckFailure("This command only works in a server.")
    return interaction.guild


USER_MENTION_RE = re.compile(r'<@!?(\d+)>')


def parse_user_list(guild: discord.Guild, raw: str) -> tuple[list[discord.Member], list[str]]:
    tokens = re.split(r'[\s,]+', raw.strip())
    found: list[discord.Member] = []
    invalid: list[str] = []
    seen: set[int] = set()
    for tok in tokens:
        if not tok:
            continue
        m = USER_MENTION_RE.match(tok)
        uid = m.group(1) if m else (tok if tok.isdigit() else None)
        if not uid:
            invalid.append(tok)
            continue
        member = guild.get_member(int(uid))
        if not member:
            invalid.append(tok)
            continue
        if member.id not in seen:
            seen.add(member.id)
            found.append(member)
    return found, invalid


CUSTOM_EMOJI_RE = re.compile(r'^<a?:\w+:\d+>$')

PLAIN_IMAGE_MAX_BYTES = 8 * 1024 * 1024


async def fetch_image_file(image_url: str) -> discord.File | None:
    try:
        async with aiohttp.ClientSession(headers={"User-Agent": "Mozilla/5.0"}) as session:
            async with session.get(image_url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    print(f"Image download failed ({resp.status}) for {image_url}")
                    return None
                content_type = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                data = await resp.read()
        if len(data) > PLAIN_IMAGE_MAX_BYTES:
            print(f"Image too large to re-upload ({len(data)} bytes): {image_url}")
            return None
        name = image_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1] or "image"
        ext_by_type = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
        real_ext = ext_by_type.get(content_type)
        if real_ext:
            name = name.rsplit(".", 1)[0] + "." + real_ext if "." in name else f"{name}.{real_ext}"
        elif "." not in name:
            name += ".png"
        return discord.File(io.BytesIO(data), filename=name)
    except Exception as e:
        print(f"Failed to download image {image_url}: {e!r}")
        return None


async def fetch_image_data(image_url: str) -> tuple[bytes, str] | None:
    f = await fetch_image_file(image_url)
    if not f:
        return None
    f.fp.seek(0)
    data = f.fp.read()
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", f.filename) or "image.png"
    return data, safe_name


def stored_image_file(blob: bytes | None, name: str | None) -> discord.File | None:
    if not blob:
        return None
    return discord.File(io.BytesIO(blob), filename=name or "image.png")


CUSTOM_EMOJI_FULL_RE = re.compile(r'^<(a)?:\w+:(\d+)>$')


def resolve_icon_url(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    m = CUSTOM_EMOJI_FULL_RE.match(value)
    if m:
        animated, emoji_id = m.groups()
        ext = "gif" if animated else "png"
        return f"https://cdn.discordapp.com/emojis/{emoji_id}.{ext}"
    return value



def build_plain_image_content(caption: str | None, image_url: str | None) -> str:
    caption = (caption or "").strip()
    image_url = (image_url or "").strip()
    if caption and image_url:
        return f"{caption}\n{image_url}"
    return caption or image_url


# ------------------------------------------------------------
# Image Responder Helpers
# ------------------------------------------------------------

async def post_image_responder(channel: discord.abc.Messageable, img) -> None:
    image_url = img["image_url"] or None
    blob = img["image_blob"]
    blob_name = img["image_name"]

    if img["as_embed"] == 0:
        if not image_url and not blob:
            if img["caption"]:
                await channel.send(img["caption"])
            return
        file = stored_image_file(blob, blob_name)
        if file is None and image_url:
            file = await fetch_image_file(image_url)
        if file:
            if img["caption"]:
                await channel.send(img["caption"])
            await channel.send(file=file)
        else:
            await channel.send(build_plain_image_content(img["caption"], image_url))
        return

    theme = img["color"] or "pink"
    file = stored_image_file(blob, blob_name)
    embed_image = f"attachment://{file.filename}" if file else image_url
    embed = build_embed(
        title=img["title"] or None,
        description=img["caption"] or None,
        theme=theme,
        image=embed_image,
        thumbnail=img["thumbnail_url"] or None,
        footer=img["footer"] or None,
        footer_icon=img["footer_icon"] or None,
    )
    if file:
        await channel.send(embed=embed, file=file)
    else:
        await channel.send(embed=embed)
    if img["image_url2"]:
        embed2 = build_embed(title=None, description=None, theme=theme, image=img["image_url2"])
        await channel.send(embed=embed2)


async def send_responder_preview(
    interaction: discord.Interaction,
    header: str,
    *,
    title: str | None,
    caption: str | None,
    image_url: str | None,
    image_url2: str | None,
    color: str | None,
    thumbnail_url: str | None,
    footer: str | None,
    footer_icon: str | None,
    as_embed: bool,
    blob: bytes | None = None,
    blob_name: str | None = None,
) -> None:
    file = stored_image_file(blob, blob_name)

    if as_embed:
        theme = color or "pink"
        embed_image = f"attachment://{file.filename}" if file else (image_url or None)
        embeds = [build_embed(title=title or None, description=caption or None, theme=theme, image=embed_image, thumbnail=thumbnail_url or None, footer=footer or None, footer_icon=footer_icon or None)]
        if image_url2:
            embeds.append(build_embed(title=None, description=None, theme=theme, image=image_url2))
        if file:
            await interaction.followup.send(header, embeds=embeds, file=file, ephemeral=True)
        else:
            await interaction.followup.send(header, embeds=embeds, ephemeral=True)
        return

    if file is None and image_url:
        file = await fetch_image_file(image_url)
    if file:
        await interaction.followup.send(f"{header}\n{caption or ''}".strip(), ephemeral=True)
        await interaction.followup.send(file=file, ephemeral=True)
    else:
        await interaction.followup.send(f"{header}\n{build_plain_image_content(caption, image_url)}".strip(), ephemeral=True)


# ------------------------------------------------------------
# Waitlist Helpers
# ------------------------------------------------------------

def load_waitlists():
    try:
        with open(WAITLIST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_waitlists(data):
    with open(WAITLIST_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def get_waitlist_key(guild_id: int):
    return str(guild_id)


def entry_id(entry) -> str:
    return entry["id"] if isinstance(entry, dict) else entry


def entry_label(entry) -> str | None:
    return entry.get("label") if isinstance(entry, dict) else None


def entry_user_id(entry) -> str | None:
    return entry.get("user_id") if isinstance(entry, dict) else None


def build_entry(cid: str, label: str | None = None, user_id: int | str | None = None):
    data: dict = {"id": cid}
    if label:
        data["label"] = label
    if user_id:
        data["user_id"] = str(user_id)
    return data if len(data) > 1 else cid


def build_waitlist_embed(guild, title, entries, color="pink"):
    lines = []
    for entry in entries:
        cid = entry_id(entry)
        label = entry_label(entry)
        channel = guild.get_channel(int(cid))
        if channel:
            # number only the channels that are shown, so a missing channel doesn't leave a gap
            line = f"{len(lines) + 1}) <#{channel.id}>"
            if label:
                line += f" {label}"
            lines.append(line)

    description = "\n".join(lines) if lines else "*No orders in the waitlist yet.*"
    return discord.Embed(title=title, description=description, color=get_theme_color(color))


async def update_waitlist_message(bot, guild_id: int):
    data = load_waitlists()
    key = get_waitlist_key(guild_id)
    if key not in data:
        return

    entry = data[key]
    guild = bot.get_guild(guild_id)
    if not guild:
        return

    channel = guild.get_channel(entry["channel_id"])
    if not channel:
        return

    try:
        message = await channel.fetch_message(entry["message_id"])
        embed = build_waitlist_embed(guild, entry["title"], entry["users"], entry.get("color", "pink"))
        await message.edit(embed=embed)
    except discord.NotFound:
        pass


async def add_waitlist_entry_for_channel(bot, guild_id: int, channel_id: int, user_id: int | None = None) -> bool:
    data = load_waitlists()
    key = get_waitlist_key(guild_id)
    if key not in data:
        return False

    cid = str(channel_id)
    entries = data[key]["users"]
    if any(entry_id(e) == cid for e in entries):
        return False

    entries.append(build_entry(cid, None, user_id))
    save_waitlists(data)
    await update_waitlist_message(bot, guild_id)
    return True


async def detect_ticket_opener_from_ping(channel: discord.TextChannel, ignore_ids: set[int]) -> discord.Member | None:
    try:
        async for msg in channel.history(limit=10, oldest_first=True):
            for user in msg.mentions:
                if user.bot or user.id in ignore_ids:
                    continue
                member = channel.guild.get_member(user.id)
                if member:
                    return member
    except discord.Forbidden:
        print(f"Missing permission to read message history for ticket channel {channel.id}")
    except Exception as e:
        print(f"Failed to read opening messages for ticket channel {channel.id}: {e}")
    return None


async def remove_waitlist_entry_by_channel(bot, guild_id: int, channel_id: int) -> bool:
    data = load_waitlists()
    key = get_waitlist_key(guild_id)
    if key not in data:
        return False

    cid = str(channel_id)
    entries = data[key]["users"]
    new_entries = [e for e in entries if entry_id(e) != cid]

    if len(new_entries) == len(entries):
        return False

    data[key]["users"] = new_entries
    save_waitlists(data)
    await update_waitlist_message(bot, guild_id)
    return True


# ------------------------------------------------------------
# Waitlist Views
# ------------------------------------------------------------

class WaitlistRemoveSelect(discord.ui.Select):
    def __init__(self, options):
        super().__init__(placeholder="Pick a channel to remove...", options=options)

    async def callback(self, interaction: discord.Interaction):
        data = load_waitlists()
        key = get_waitlist_key(interaction.guild.id)
        cid = self.values[0]
        data[key]["users"] = [e for e in data[key]["users"] if entry_id(e) != cid]
        save_waitlists(data)
        await update_waitlist_message(bot, interaction.guild.id)
        await interaction.response.edit_message(content=f"{CHECK} Removed from the waitlist.", view=None)


class WaitlistRemoveView(discord.ui.View):
    def __init__(self, guild: discord.Guild, entries: list):
        super().__init__(timeout=60)
        options = []
        for e in entries[:25]:
            cid = entry_id(e)
            label = entry_label(e)
            channel = guild.get_channel(int(cid))
            display = f"#{channel.name}" if channel else f"unknown ({cid})"
            if label:
                display += f" - {label}"
            options.append(discord.SelectOption(label=display[:100], value=cid))
        self.add_item(WaitlistRemoveSelect(options))


class WaitlistMovePickSelect(discord.ui.Select):
    def __init__(self, entries: list, guild: discord.Guild):
        self.entries = entries
        self.guild = guild
        options = []
        for i, e in enumerate(entries[:25], start=1):
            cid = entry_id(e)
            lbl = entry_label(e)
            ch = guild.get_channel(int(cid))
            ch_name = f"#{ch.name}" if ch else f"unknown ({cid})"
            suffix = f" - {lbl}" if lbl else ""
            options.append(discord.SelectOption(label=f"{i}) {ch_name}{suffix}"[:100], value=cid))
        super().__init__(placeholder="Pick an entry to move...", options=options)

    async def callback(self, interaction: discord.Interaction):
        cid = self.values[0]
        data = load_waitlists()
        key = get_waitlist_key(interaction.guild.id)
        entries = data[key]["users"]
        view = WaitlistMovePositionView(cid, entries, interaction.guild)
        ch = interaction.guild.get_channel(int(cid))
        ch_mention = ch.mention if ch else f"<#{cid}>"
        await interaction.response.edit_message(content=f"Where should {ch_mention} go?", view=view)


class WaitlistMovePickView(discord.ui.View):
    def __init__(self, entries: list, guild: discord.Guild):
        super().__init__(timeout=60)
        self.add_item(WaitlistMovePickSelect(entries, guild))


class WaitlistMovePositionSelect(discord.ui.Select):
    def __init__(self, channel_id: str, entries: list, guild: discord.Guild):
        self.channel_id = channel_id
        options = []
        for i in range(1, min(len(entries), 25) + 1):
            e = entries[i - 1]
            cid = entry_id(e)
            lbl = entry_label(e)
            ch = guild.get_channel(int(cid))
            ch_name = f"#{ch.name}" if ch else f"unknown ({cid})"
            suffix = f" - {lbl}" if lbl else ""
            options.append(discord.SelectOption(label=f"Slot {i}", description=f"Currently: {ch_name}{suffix}"[:100], value=str(i)))
        super().__init__(placeholder="Pick the new position...", options=options)

    async def callback(self, interaction: discord.Interaction):
        data = load_waitlists()
        key = get_waitlist_key(interaction.guild.id)
        entries = data[key]["users"]

        target = None
        new_entries = []
        for e in entries:
            if entry_id(e) == self.channel_id:
                target = e
            else:
                new_entries.append(e)

        if target is None:
            await interaction.response.edit_message(content="Entry not found.", view=None)
            return

        new_pos = max(0, min(int(self.values[0]) - 1, len(new_entries)))
        new_entries.insert(new_pos, target)
        data[key]["users"] = new_entries
        save_waitlists(data)
        await update_waitlist_message(bot, interaction.guild.id)
        ch = interaction.guild.get_channel(int(self.channel_id))
        ch_mention = ch.mention if ch else f"<#{self.channel_id}>"
        await interaction.response.edit_message(content=f"{CHECK} Moved {ch_mention} to slot {self.values[0]}.", view=None)


class WaitlistMovePositionView(discord.ui.View):
    def __init__(self, channel_id: str, entries: list, guild: discord.Guild):
        super().__init__(timeout=60)
        self.add_item(WaitlistMovePositionSelect(channel_id, entries, guild))


# ------------------------------------------------------------
# Quick-leave ban helpers
# ------------------------------------------------------------

DEFAULT_QUICKLEAVE_MINUTES = 60


def format_elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        m, s = divmod(seconds, 60)
        return f"{m}m {s}s" if s else f"{m}m"
    h, rem = divmod(seconds, 3600)
    m = rem // 60
    return f"{h}h {m}m" if m else f"{h}h"


def format_threshold(minutes: int) -> str:
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


def get_quickleave_minutes(settings) -> int:
    try:
        return max(1, int(settings["quickleave_minutes"]))
    except (TypeError, ValueError):
        return DEFAULT_QUICKLEAVE_MINUTES


# ------------------------------------------------------------
# Payment views (shown under /price)
# ------------------------------------------------------------

PAYMENT_DIVIDER = "✿﹒ . ๑ ︵ <:001_DNS_ggcradle:1521723847261294723> ︵ ๑ . ﹒✿"

PAYMENT_PROMPT_TEXT = (
    f"{PAYMENT_DIVIDER}\n\n"
    "*<:001_DNS_ggcwutie:1521723633175888002>select your payment method below ꒰ঌ໒꒱*\n"
    "-# *<:003_divcwutieDNS:1501274190026637362> read all embeds attached for info ʚɞ*"
)

PAYMENT_RBX_TEXT = (
    "*ʚ . ୨ **rbx** ˚ɞ  <:001_DNS_ggcradle:1521723847261294723>*\n\n"
    "*<:002_1_ggcwutieDNS:1530093242631061596> rblx plus (try in order)*\n"
    "*<:001_DNS_ggcwutie:1521723686187565078> [@cwtiemeow](https://www.roblox.com/users/719077625/profile), display cheri*\n"
    "*<:001_DNS_ggcwutie:1521723686187565078> [@sinfulzxo](https://www.roblox.com/users/2506300349/profile), display sin*\n"
    "-# *<:003_divcwutieDNS:1501274190026637362> if both accounts are maxed type **.plus** ʚɞ*\n\n"
    "*<:002_2_ggcwutieDNS:1530093266244993165> gamepass (30% tax)*\n"
    "*<:001_DNS_ggcwutie:1521723686187565078> [game here](https://www.roblox.com/games/7252525638), ping <@358403435604869121> if paying through gp*\n\n"
    f"{PAYMENT_DIVIDER}\n\n"
    "*<a:0000:1488556886918824068> please attach a screenshot once payment is completed*"
)

PAYMENT_CA_TEXT = (
    "*ʚ . ୨ **cwutie's ca** ˚ɞ  <:001_DNS_ggcradle:1521723847261294723>*\n\n"
    "*<:001_DNS_ggcwutie:1521723686187565078> [$meowhiya](https://cash.app/$meowhiya)*\n\n"
    "*<a:1white_paws:1517064987678343198> **do not** put \"ugc\" as the note ꒰ঌ໒꒱*\n"
    "*<:001_DNS_ggcwutie:1521723633175888002> put \"food\" or \"gas money\" ꒰ঌ໒꒱*\n"
    "-# *<:003_divcwutieDNS:1501274190026637362> must send with the right note ʚɞ*\n\n"
    f"{PAYMENT_DIVIDER}\n\n"
    "*<a:0000:1488556886918824068> please attach a screenshot once payment is completed*"
)

PAYMENT_PP_TEXT = (
    "*ʚ . ୨ **cwutie's pp** ˚ɞ  <:001_DNS_ggcradle:1521723847261294723>*\n\n"
    "*<:001_DNS_ggcwutie:1521723686187565078> [click here](https://paypal.me/LuisDelgadillo2000)*\n\n"
    "*<a:1white_paws:1517064987678343198> **do not** put \"ugc\" as the note ꒰ঌ໒꒱*\n"
    "*<:001_DNS_ggcwutie:1521723633175888002> put \"food\" or \"gas money\" ꒰ঌ໒꒱*\n"
    "-# *<:003_divcwutieDNS:1501274190026637362> must send with the right note ʚɞ*\n\n"
    f"{PAYMENT_DIVIDER}\n\n"
    "*<a:0000:1488556886918824068> please attach a screenshot once payment is completed*"
)


def apply_price_images(embed: discord.Embed, guild_id: int | None) -> list[discord.File]:
    # adds the saved /pricing embed images (small top-right + bottom) to an embed and returns the files to send with it
    files: list[discord.File] = []
    pset = get_settings(guild_id) if guild_id else None
    if not pset:
        return files
    thumb = stored_image_file(pset["price_thumb_blob"] or None, "thumb_" + (pset["price_thumb_name"] or "image.png"))
    bottom = stored_image_file(pset["price_image_blob"] or None, "bottom_" + (pset["price_image_name"] or "image.png"))
    if thumb:
        embed.set_thumbnail(url=f"attachment://{thumb.filename}")
        files.append(thumb)
    if bottom:
        embed.set_image(url=f"attachment://{bottom.filename}")
        files.append(bottom)
    return files


PRICE_HEADER = "***ʚ . ୨ price ˚ɞ ** <a:sparkly:1563578849994874992>*"
PRICE_BOW = "<:001DNSggcwutiebow:1575044731073724480>"

# everything on the /price embed + payment buttons that /pricing embed can change
# (an empty saved value means "use this default")
PRICE_TEXT_DEFAULTS = {
    "price_header": PRICE_HEADER,
    "price_line_format": "***{name}***\n{robux}r " + PRICE_BOW + " ${usd}",
    "price_footer_text": PAYMENT_PROMPT_TEXT,
    "price_color": "pink",
    "pay_rbx_text": PAYMENT_RBX_TEXT,
    "pay_rbx_label": "r♡bux",
    "pay_rbx_emoji": "<:001DNSggcwutierbx:1574519900100366427>",
    "pay_ca_text": PAYMENT_CA_TEXT,
    "pay_ca_label": "cαsh αpp",
    "pay_ca_emoji": "<:emoji_114:1575040759248195584>",
    "pay_pp_text": PAYMENT_PP_TEXT,
    "pay_pp_label": "pαypαℓ",
    "pay_pp_emoji": "<:001DNSggcwutiepp:1574519932505423953>",
}

PAYMENT_METHODS = ("rbx", "ca", "pp")


def price_text(settings, key: str) -> str:
    value = settings[key] if settings else None
    return value if value else PRICE_TEXT_DEFAULTS[key]


def safe_button_emoji(value: str | None):
    if not value:
        return None
    value = value.strip()
    if CUSTOM_EMOJI_RE.match(value):
        return discord.PartialEmoji.from_str(value)
    return value if len(value) <= 8 else None


class PaymentButton(discord.ui.Button):
    def __init__(self, method: str, settings=None):
        label = price_text(settings, f"pay_{method}_label")[:80]
        emoji = safe_button_emoji(price_text(settings, f"pay_{method}_emoji"))
        super().__init__(emoji=emoji, label=label, style=discord.ButtonStyle.secondary, custom_id=f"pay_{method}")
        self.method = method

    async def callback(self, interaction: discord.Interaction):
        # ack silently, then post as a normal channel message so there's no "Tap to see command" reply header
        await interaction.response.defer()
        settings = get_settings(interaction.guild_id) if interaction.guild_id else None
        text = price_text(settings, f"pay_{self.method}_text")
        color = price_text(settings, "price_color")
        for target in ("channel", "followup"):
            embed = build_embed(description=text, theme=color)
            files = apply_price_images(embed, interaction.guild_id)  # fresh files each try
            kwargs = {"embed": embed}
            if files:
                kwargs["files"] = files
            try:
                if target == "channel":
                    await interaction.channel.send(**kwargs)
                else:
                    await interaction.followup.send(**kwargs)
                return
            except discord.HTTPException:
                continue


class PaymentView(discord.ui.View):
    # persistent (timeout=None + fixed custom_ids), so the buttons keep working after a bot restart;
    # the text each button posts is read fresh when it's clicked, so edits apply to old /price messages too
    def __init__(self, settings=None):
        super().__init__(timeout=None)
        for method in PAYMENT_METHODS:
            self.add_item(PaymentButton(method, settings))


class PriceEmbedModal(discord.ui.Modal, title="Edit the /price embed"):
    header = discord.ui.TextInput(label="Top text (empty = default)", style=discord.TextStyle.paragraph, required=False, max_length=1000)
    line_format = discord.ui.TextInput(label="Each price line: {name} {robux} {usd}", style=discord.TextStyle.paragraph, required=False, max_length=300)
    footer = discord.ui.TextInput(label="Bottom text (empty = default)", style=discord.TextStyle.paragraph, required=False, max_length=2000)
    top_right = discord.ui.TextInput(label="Small top-right image URL", required=False, max_length=1000)
    bottom = discord.ui.TextInput(label="Bottom image URL", required=False, max_length=1000)

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.header.default = price_text(settings, "price_header")
        self.line_format.default = price_text(settings, "price_line_format")
        self.footer.default = price_text(settings, "price_footer_text")
        for field, key in ((self.top_right, "thumb"), (self.bottom, "image")):
            url = settings[f"price_{key}_url"] if settings else None
            has_image = bool(settings and settings[f"price_{key}_blob"])
            if url:
                field.default = url
                field.placeholder = "clear this box to remove the image"
            elif has_image:
                field.placeholder = "an image is set - leave empty to keep it, type none to remove"
            else:
                field.placeholder = "paste an image / gif link (optional)"

    async def on_submit(self, interaction: discord.Interaction):
        guild = guild_only(interaction)
        await interaction.response.defer(ephemeral=True)

        updates = dict(
            price_header=str(self.header).strip(),
            price_line_format=str(self.line_format).strip(),
            price_footer_text=str(self.footer).strip(),
        )
        warnings = []
        old = self.settings
        for field, key, name in ((self.top_right, "thumb", "top-right"), (self.bottom, "image", "bottom")):
            url = str(field).strip()
            old_url = (old[f"price_{key}_url"] if old else None) or ""
            old_blob = old[f"price_{key}_blob"] if old else None
            remove = url.lower() == "none" or (not url and old_url)
            if remove:
                updates.update({f"price_{key}_url": "", f"price_{key}_blob": b"", f"price_{key}_name": ""})
            elif not url or (url == old_url and old_blob):
                continue  # nothing new - keep the saved image
            else:
                got = await fetch_image_data(url)
                if got:
                    updates.update({f"price_{key}_url": url, f"price_{key}_blob": got[0], f"price_{key}_name": got[1]})
                else:
                    warnings.append(f"Couldn't download the {name} image - the link may be expired, private, or over 8 MB. Kept the old one.")
        upsert_settings(guild.id, **updates)

        settings = get_settings(guild.id)
        sample = [
            price_line(settings, "locket", 600, 5),
            price_line(settings, "regular upload", 1500, 14),
            price_line(settings, "total", 2100, 19),
        ]
        embed = discord.Embed(description=build_price_description(settings, sample)[:4096], color=get_theme_color(price_text(settings, "price_color")))
        files = apply_price_images(embed, guild.id)
        header = f"{CHECK} /price embed saved! Preview (sample prices):"
        if warnings:
            header += "\n" + "\n".join(warnings)
        kwargs = {"embed": embed, "view": PaymentView(settings), "ephemeral": True}
        if files:
            kwargs["files"] = files
        await interaction.followup.send(header, **kwargs)


class PaymentTextModal(discord.ui.Modal):
    button_label = discord.ui.TextInput(label="Button text (empty = default)", required=False, max_length=80)
    button_emoji = discord.ui.TextInput(label="Button emoji (empty = default)", required=False, max_length=100, placeholder="paste one emoji, e.g. <:name:123456789> or 💖")
    text = discord.ui.TextInput(label="Message the button posts (empty = default)", style=discord.TextStyle.paragraph, required=False, max_length=4000)

    def __init__(self, method: str, settings):
        names = {"rbx": "robux", "ca": "cash app", "pp": "paypal"}
        super().__init__(title=f"Edit the {names[method]} button")
        self.method = method
        self.button_label.default = price_text(settings, f"pay_{method}_label")
        self.button_emoji.default = price_text(settings, f"pay_{method}_emoji")
        self.text.default = price_text(settings, f"pay_{method}_text")

    async def on_submit(self, interaction: discord.Interaction):
        guild = guild_only(interaction)
        emoji_val = str(self.button_emoji).strip()
        if emoji_val and safe_button_emoji(emoji_val) is None:
            await interaction.response.send_message("That button emoji doesn't look like a single emoji. Paste just one (custom like `<:name:123>` or a normal one like 💖). Nothing was saved.", ephemeral=True)
            return

        m = self.method
        upsert_settings(guild.id, **{
            f"pay_{m}_label": str(self.button_label).strip(),
            f"pay_{m}_emoji": emoji_val,
            f"pay_{m}_text": str(self.text).strip(),
        })
        settings = get_settings(guild.id)
        embed = build_embed(description=price_text(settings, f"pay_{m}_text"), theme=price_text(settings, "price_color"))
        files = apply_price_images(embed, guild.id)
        kwargs = {"embed": embed, "view": PaymentView(settings), "ephemeral": True}
        if files:
            kwargs["files"] = files
        try:
            await interaction.response.send_message(f"{CHECK} Button saved! Here's what it posts (buttons below show the new look):", **kwargs)
        except discord.HTTPException:
            # most likely Discord rejected the emoji - undo it so /price keeps working
            upsert_settings(guild.id, **{f"pay_{m}_emoji": ""})
            await interaction.followup.send("Discord didn't accept that button emoji (the bot has to be in the emoji's server). I put the old emoji back; the text and label were saved.", ephemeral=True)


# ------------------------------------------------------------
# Events
# ------------------------------------------------------------

@bot.event
async def on_ready():
    init_db()
    init_price_table()
    bot.add_view(PaymentView())
    if not check_temp_bans.is_running():
        check_temp_bans.start()
    print(f"Bot user: {bot.user}")
    synced = await bot.tree.sync()
    print(f"Synced {len(synced)} global command(s)")
    if GUILD_ID:
        try:
            guild_obj = discord.Object(id=int(GUILD_ID.strip()))
            guild_synced = await bot.tree.sync(guild=guild_obj)
            print(f"Also synced {len(guild_synced)} guild command(s)")
        except Exception as e:
            print(f"Guild sync skipped: {e}")


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    print(f"[COMMAND ERROR] /{interaction.command.name if interaction.command else '?'}: {error!r}")

    if isinstance(error, app_commands.CheckFailure):
        msg = str(error) or "You don't have permission to use this command."
    else:
        msg = "Something went wrong running that command. It's been logged."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        await ctx.send("This command only works in a server.")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("You don't have permission to use this command.")
    else:
        print(f"[COMMAND ERROR] .{ctx.command.name if ctx.command else '?'}: {error!r}")
        await ctx.send("Something went wrong running that command. It's been logged.")


@bot.event
async def on_guild_channel_create(channel: discord.abc.GuildChannel):
    if not isinstance(channel, discord.TextChannel):
        return

    settings = get_settings(channel.guild.id)
    if not settings or not settings["ticket_category_id"] or not settings["ticket_name_prefix"]:
        return

    if not channel.category or str(channel.category.id) != str(settings["ticket_category_id"]):
        return

    if not channel.name.lower().startswith(settings["ticket_name_prefix"].lower()):
        return

    ignore_ids = ALWAYS_IGNORE_TICKET_USER_IDS | {int(u) for u in (settings["ticket_ignore_user_ids"] or "").split(",") if u.strip()}

    owner_id = None
    owner_member = None

    await asyncio.sleep(TICKET_OWNER_DETECT_DELAY_SECONDS)
    owner_member = await detect_ticket_opener_from_ping(channel, ignore_ids)
    if owner_member:
        owner_id = owner_member.id
    else:
        try:
            member_overwrites = [
                member for member, perms in channel.overwrites.items()
                if isinstance(member, discord.Member) and perms.view_channel and not member.bot and member.id not in ignore_ids
            ]
            if len(member_overwrites) == 1:
                owner_member = member_overwrites[0]
                owner_id = owner_member.id
        except Exception as e:
            print(f"Failed to inspect overwrites for new ticket channel {channel.id}: {e}")

    try:
        await add_waitlist_entry_for_channel(bot, channel.guild.id, channel.id, owner_id)
    except Exception as e:
        print(f"Failed to auto-add waitlist entry for new ticket channel {channel.id}: {e}")

    if owner_member and owner_member.premium_since:
        try:
            await channel.send("reminder this person is boosting 🫧🪽🍓")
        except Exception as e:
            print(f"Failed to send booster reminder in new ticket channel {channel.id}: {e}")


@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    if not isinstance(channel, discord.TextChannel):
        return
    try:
        await remove_waitlist_entry_by_channel(bot, channel.guild.id, channel.id)
    except Exception as e:
        print(f"Failed to auto-remove waitlist entry for deleted channel {channel.id}: {e}")


@bot.event
async def on_member_remove(member: discord.Member):
    if member.bot or member.joined_at is None:
        return

    guild = member.guild
    settings = get_settings(guild.id)
    if not settings or settings["quickleave_enabled"] != "1":
        return

    window = get_quickleave_minutes(settings)
    elapsed = (datetime.now(timezone.utc) - member.joined_at).total_seconds()
    if elapsed >= window * 60:
        return

    await asyncio.sleep(2)

    try:
        await guild.fetch_ban(discord.Object(id=member.id))
        return
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        print(f"Quick-leave: couldn't check bans for {member.id}: {e!r}")
        return

    try:
        async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.kick):
            if entry.target and entry.target.id == member.id and (datetime.now(timezone.utc) - entry.created_at).total_seconds() < 15:
                return
    except discord.Forbidden:
        pass

    reason = f"Auto ban: left after {format_elapsed(elapsed)} (under {format_threshold(window)})"
    try:
        await guild.ban(member, reason=reason, delete_message_seconds=0)
    except discord.HTTPException as e:
        print(f"Quick-leave: failed to ban {member.id}: {e!r}")
        return

    db_run("UPDATE temp_bans SET done = 1 WHERE guild_id = ? AND user_id = ? AND done = 0", (guild.id, member.id))

    log_channel = guild.get_channel(int(settings["quickleave_log_channel_id"])) if settings["quickleave_log_channel_id"] else None
    if not log_channel:
        return

    embed = discord.Embed(
        title="Member Banned",
        description=f"**Moderator:** {bot.user.mention}\n**User:** {member.mention}\n**Reason:** {reason}",
        color=get_theme_color("pink"),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"{bot.user} - Moderation Log", icon_url=bot.user.display_avatar.url)
    try:
        await log_channel.send(embed=embed)
    except discord.HTTPException as e:
        print(f"Quick-leave: failed to send log: {e!r}")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    await bot.process_commands(message)

    if not message.guild:
        return

    try:
        await run_autoresponders(message)
    except Exception as e:
        print(f"Autoresponder failed on message {message.id}: {e!r}")

    try:
        await run_image_responders(message)
    except Exception as e:
        print(f"Image responder failed on message {message.id}: {e!r}")

    await handle_vouch_waitlist_removal(message)


def check_trigger(content_lower: str, trigger: str, match_type: str) -> bool:
    if match_type == "anywhere":
        return trigger in content_lower
    return content_lower == f".{trigger}"


async def run_autoresponders(message: discord.Message) -> None:
    content_lower = message.content.strip().lower()
    if not content_lower:
        return
    for ar in db_all("SELECT trigger, message, ping_roles, match_type FROM autoresponders WHERE guild_id = ?", (message.guild.id,)):
        if check_trigger(content_lower, ar["trigger"], ar["match_type"] or "exact"):
            ping_text = ""
            if ar["ping_roles"]:
                role_ids = [r for r in ar["ping_roles"].split(",") if r]
                ping_text = " ".join(f"<@&{rid}>" for rid in role_ids) + " "
            await message.channel.send(ping_text + ar["message"].replace("\\n", "\n"))
            break


async def run_image_responders(message: discord.Message) -> None:
    content_lower = message.content.strip().lower()
    if not content_lower:
        return
    for img in db_all("SELECT * FROM image_responders WHERE guild_id = ?", (message.guild.id,)):
        if check_trigger(content_lower, img["trigger"], img["match_type"] or "exact"):
            await post_image_responder(message.channel, img)
            break


async def handle_vouch_waitlist_removal(message: discord.Message) -> None:
    # Vouch -> remove waitlist role + their ticket from the waitlist
    settings = get_settings(message.guild.id)
    if not settings or not settings["vouch_channel_id"] or message.channel.id != int(settings["vouch_channel_id"]):
        return

    waitlist_role = message.guild.get_role(int(settings["waitlist_role_id"])) if settings["waitlist_role_id"] else None
    if not waitlist_role or waitlist_role not in message.author.roles:
        return

    try:
        await message.author.remove_roles(waitlist_role)
    except discord.Forbidden as e:
        print(f"Failed to remove waitlist role from {message.author.id}: {e}")

    data = load_waitlists()
    key = get_waitlist_key(message.guild.id)
    if key not in data:
        return

    entries = data[key]["users"]
    linked_matches = [entry_id(e) for e in entries if entry_user_id(e) == str(message.author.id)]

    if linked_matches:
        for cid in linked_matches:
            await remove_waitlist_entry_by_channel(bot, message.guild.id, int(cid))
        return

    matches = []
    for e in entries:
        if entry_user_id(e):
            continue
        cid = entry_id(e)
        ch = message.guild.get_channel(int(cid))
        if ch and ch.permissions_for(message.author).view_channel:
            matches.append(cid)
    if len(matches) == 1:
        await remove_waitlist_entry_by_channel(bot, message.guild.id, int(matches[0]))


# ------------------------------------------------------------
# Commands - Waitlist
# ------------------------------------------------------------

@bot.tree.command(name="waitlist_create", description="Create a waitlist")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(title="Waitlist title", color="Theme name or hex")
async def waitlist_create(interaction: discord.Interaction, title: str | None = None, color: str = "pink"):
    if not interaction.guild:
        await interaction.response.send_message("Server only.", ephemeral=True)
        return

    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    final_title = title or f"{interaction.guild.name}'s waitlist"
    embed = build_waitlist_embed(interaction.guild, final_title, [], color)
    await interaction.response.send_message(f"{CHECK} Waitlist created!", ephemeral=True)
    msg = await interaction.channel.send(embed=embed)
    data[key] = {"title": final_title, "color": color, "channel_id": interaction.channel.id, "message_id": msg.id, "users": []}
    save_waitlists(data)


@bot.tree.command(name="waitlist_add", description="Add a channel to the waitlist")
@app_commands.describe(channel="Order channel", label="Optional label", user="Customer this ticket belongs to (makes vouch auto-removal exact instead of guessed)")
async def waitlist_add(interaction: discord.Interaction, channel: discord.TextChannel, label: str | None = None, user: discord.Member | None = None):
    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    if key not in data:
        await interaction.response.send_message("Run /waitlist_create first.", ephemeral=True)
        return

    cid = str(channel.id)
    if any(entry_id(e) == cid for e in data[key]["users"]):
        await interaction.response.send_message("That channel is already in the waitlist.", ephemeral=True)
        return

    entry = build_entry(cid, label, user.id if user else None)
    data[key]["users"].append(entry)
    save_waitlists(data)
    await update_waitlist_message(bot, interaction.guild.id)
    suffix = f" - {label}" if label else ""
    if user:
        suffix += f" (linked to {user.mention})"
    await interaction.response.send_message(f"{CHECK} Added {channel.mention}{suffix}", ephemeral=True)


@bot.tree.command(name="waitlist_user_add", description="Link a customer to a waitlist entry so vouch auto-removal matches them exactly")
@app_commands.describe(channel="Order channel already in the waitlist", user="Customer this ticket belongs to")
async def waitlist_user_add(interaction: discord.Interaction, channel: discord.TextChannel, user: discord.Member):
    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    if key not in data:
        await interaction.response.send_message("No waitlist found. Run /waitlist_create first.", ephemeral=True)
        return

    cid = str(channel.id)
    entries = data[key]["users"]
    for i, e in enumerate(entries):
        if entry_id(e) == cid:
            entries[i] = build_entry(cid, entry_label(e), user.id)
            save_waitlists(data)
            await interaction.response.send_message(f"{CHECK} Linked {user.mention} to {channel.mention}. Vouching from them will now remove this entry exactly, no guessing.", ephemeral=True)
            return

    await interaction.response.send_message(f"{channel.mention} isn't in the waitlist yet. Use `/waitlist_add` first.", ephemeral=True)


@bot.tree.command(name="waitlist_label", description="Set or update a waitlist entry label")
@app_commands.describe(channel="Order channel", label="New label (leave blank to clear)")
async def waitlist_label(interaction: discord.Interaction, channel: discord.TextChannel, label: str | None = None):
    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    if key not in data:
        await interaction.response.send_message("No waitlist found. Run /waitlist_create first.", ephemeral=True)
        return

    cid = str(channel.id)
    entries = data[key]["users"]
    for i, e in enumerate(entries):
        if entry_id(e) == cid:
            entries[i] = build_entry(cid, label, entry_user_id(e))
            save_waitlists(data)
            await update_waitlist_message(bot, interaction.guild.id)
            msg = f"{CHECK} Updated label for {channel.mention} → **{label}**" if label else f"{CHECK} Cleared label for {channel.mention}"
            await interaction.response.send_message(msg, ephemeral=True)
            return

    await interaction.response.send_message(f"{channel.mention} isn't in the waitlist.", ephemeral=True)


@bot.tree.command(name="waitlist_remove", description="Remove a channel from the waitlist")
@app_commands.checks.has_permissions(manage_guild=True)
async def waitlist_remove(interaction: discord.Interaction):
    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    if key not in data or not data[key]["users"]:
        await interaction.response.send_message("The waitlist is empty.", ephemeral=True)
        return

    view = WaitlistRemoveView(interaction.guild, data[key]["users"])
    await interaction.response.send_message("Select a channel to remove:", view=view, ephemeral=True)


@bot.tree.command(name="waitlist_ticket_config", description="Auto-add new ticket channels to the waitlist")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    category="Category your ticket bot creates tickets under",
    prefix="Name prefix tickets start with (e.g. ticket-)",
    ignore_users="Staff who get individual access on EVERY ticket (e.g. the owner), space-separated - so they're not mistaken for the customer",
)
async def waitlist_ticket_config(interaction: discord.Interaction, category: discord.CategoryChannel, prefix: str, ignore_users: str | None = None):
    guild = guild_only(interaction)
    kwargs = dict(ticket_category_id=str(category.id), ticket_name_prefix=prefix.strip())

    msg = f"{CHECK} New channels created under **{category.name}** starting with `{prefix.strip()}` will be added to the waitlist automatically."

    if ignore_users is not None:
        found, invalid = parse_user_list(guild, ignore_users)
        kwargs["ticket_ignore_user_ids"] = ",".join(str(u.id) for u in found) if found else ""
        if found:
            msg += f"\nIgnoring for customer-detection: {' '.join(u.mention for u in found)}"
        if invalid:
            msg += f"\nSkipped (not found): {', '.join(invalid)}"

    upsert_settings(guild.id, **kwargs)
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="waitlist_ticket_config_clear", description="Turn off auto-adding new tickets to the waitlist")
@app_commands.checks.has_permissions(manage_guild=True)
async def waitlist_ticket_config_clear(interaction: discord.Interaction):
    guild = guild_only(interaction)
    upsert_settings(guild.id, ticket_category_id="", ticket_name_prefix="", ticket_ignore_user_ids="")
    await interaction.response.send_message(f"{CHECK} Auto-adding new tickets to the waitlist is now off.", ephemeral=True)


@bot.tree.command(name="waitlist_move", description="Reorder an entry in the waitlist")
@app_commands.checks.has_permissions(manage_guild=True)
async def waitlist_move(interaction: discord.Interaction):
    data = load_waitlists()
    key = get_waitlist_key(interaction.guild.id)
    if key not in data or not data[key]["users"]:
        await interaction.response.send_message("The waitlist is empty.", ephemeral=True)
        return

    entries = data[key]["users"]
    if len(entries) < 2:
        await interaction.response.send_message("Only one entry - nothing to reorder.", ephemeral=True)
        return

    view = WaitlistMovePickView(entries, interaction.guild)
    await interaction.response.send_message("Pick an entry to move:", view=view, ephemeral=True)


@bot.tree.command(name="vouch_setup", description="When someone posts in the vouch channel, remove their waitlist role + waitlist chart entry")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(channel="Channel where vouches get posted", role="Role to remove from the person (e.g. Waitlisted)")
async def vouch_setup(interaction: discord.Interaction, channel: discord.TextChannel, role: discord.Role):
    guild = guild_only(interaction)
    upsert_settings(guild.id, vouch_channel_id=str(channel.id), waitlist_role_id=str(role.id))
    await interaction.response.send_message(
        f"{CHECK} Vouch auto-removal set up!\nWhen someone posts in {channel.mention}, I'll remove {role.mention} from them and take their ticket channel off the waitlist chart (exactly, if their ticket was linked to them; otherwise matched by which waitlisted channel they can see).",
        ephemeral=True,
    )


# ------------------------------------------------------------
# Commands - Autoresponder
# ------------------------------------------------------------

autoresponder_group = app_commands.Group(name="autoresponder", description="Text autoresponders")


@autoresponder_group.command(name="add", description="Create an autoresponder trigger")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(trigger="Trigger word (with 'exact' match people type .trigger)", message="Response message (\\n for a new line)", match_type="Match type: exact or anywhere")
@app_commands.choices(match_type=[app_commands.Choice(name="exact", value="exact"), app_commands.Choice(name="anywhere", value="anywhere")])
async def autoresponder_add(interaction: discord.Interaction, trigger: str, message: str, match_type: str = "exact"):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    if not trigger:
        await interaction.response.send_message("Give me a trigger word.", ephemeral=True)
        return
    conn = get_db()
    cur = conn.cursor()

    try:
        cur.execute("INSERT INTO autoresponders (guild_id, trigger, message, match_type) VALUES (?, ?, ?, ?)", (guild.id, trigger, message, match_type))
        conn.commit()
        await interaction.response.send_message(f"{CHECK} Autoresponder `{trigger}` created! (match: {match_type})", ephemeral=True)
    except sqlite3.IntegrityError:
        await interaction.response.send_message(f"Trigger `{trigger}` already exists.", ephemeral=True)
    finally:
        conn.close()


@autoresponder_group.command(name="edit", description="Edit an autoresponder trigger")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(trigger="Trigger to edit", message="New message", match_type="New match type")
@app_commands.choices(match_type=[app_commands.Choice(name="exact", value="exact"), app_commands.Choice(name="anywhere", value="anywhere")])
async def autoresponder_edit(interaction: discord.Interaction, trigger: str, message: str | None = None, match_type: str | None = None):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    row = db_one("SELECT * FROM autoresponders WHERE guild_id = ? AND trigger = ?", (guild.id, trigger))

    if not row:
        await interaction.response.send_message(f"No autoresponder `{trigger}` found.", ephemeral=True)
        return

    final_message = message if message is not None else row["message"]
    final_match = match_type if match_type is not None else (row["match_type"] or "exact")
    db_run("UPDATE autoresponders SET message = ?, match_type = ? WHERE guild_id = ? AND trigger = ?", (final_message, final_match, guild.id, trigger))

    await interaction.response.send_message(f"{CHECK} Autoresponder `{trigger}` updated! (match: {final_match})", ephemeral=True)


@autoresponder_group.command(name="remove", description="Delete an autoresponder trigger")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(trigger="Trigger to delete")
async def autoresponder_remove(interaction: discord.Interaction, trigger: str):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    deleted = db_run("DELETE FROM autoresponders WHERE guild_id = ? AND trigger = ?", (guild.id, trigger))

    msg = f"Autoresponder `{trigger}` deleted." if deleted else f"No autoresponder `{trigger}` found."
    await interaction.response.send_message(msg, ephemeral=True)


@autoresponder_group.command(name="list", description="List all autoresponder triggers")
@app_commands.checks.has_permissions(manage_guild=True)
async def autoresponder_list(interaction: discord.Interaction):
    guild = guild_only(interaction)
    rows = db_all("SELECT trigger, message, match_type FROM autoresponders WHERE guild_id = ? ORDER BY trigger", (guild.id,))

    if not rows:
        await interaction.response.send_message("No autoresponders set up yet.", ephemeral=True)
        return

    # 25 fields per embed max, 10 embeds per message
    embeds = []
    for i in range(0, len(rows), 25):
        chunk = rows[i:i + 25]
        title = "Autoresponders" if len(rows) <= 25 else f"Autoresponders ({i // 25 + 1}/{(len(rows) + 24) // 25})"
        embed = discord.Embed(title=title, color=get_theme_color("pink"))
        for row in chunk:
            preview = row["message"][:60] + ("..." if len(row["message"]) > 60 else "")
            embed.add_field(name=f"`{row['trigger']}` - {row['match_type'] or 'exact'}"[:256], value=preview or "\u200b", inline=False)
        embeds.append(embed)

    await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)
    for i in range(10, len(embeds), 10):
        await interaction.followup.send(embeds=embeds[i:i + 10], ephemeral=True)


bot.tree.add_command(autoresponder_group)


# ------------------------------------------------------------
# Commands - Image Responder
# ------------------------------------------------------------

imageresponder_group = app_commands.Group(name="imageresponder", description="Image / embed responders")


@imageresponder_group.command(name="add", description="Post an embed or image when a keyword is triggered")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    trigger="Keyword (no leading dot needed - with 'exact' match people type .keyword)",
    image_url="Image / gif URL (optional if you give a title or caption)",
    title="Embed title (embed mode only)",
    caption="Caption text (embed description, or text above the image if not an embed)",
    match_type="Match type",
    as_embed="True = post inside an embed (default). False = post the plain image with no embed box",
    color="Embed color - theme name or hex (embed mode only)",
    thumbnail_url="Small image shown on the side/corner of the embed (embed mode only)",
    footer="Small text shown at the bottom of the embed (embed mode only)",
    footer_icon="Small icon next to the footer text - custom emoji or image URL (embed mode only)",
    image_url2="Optional 2nd image, posted as its own embed right after the first (embed mode only)",
)
@app_commands.choices(match_type=[app_commands.Choice(name="exact", value="exact"), app_commands.Choice(name="anywhere", value="anywhere")])
async def imageresponder_add(interaction: discord.Interaction, trigger: str, image_url: str | None = None, title: str | None = None, caption: str | None = None, match_type: str = "exact", as_embed: bool = True, color: str = "pink", thumbnail_url: str | None = None, footer: str | None = None, footer_icon: str | None = None, image_url2: str | None = None):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    if not trigger:
        await interaction.response.send_message("Give me a trigger keyword.", ephemeral=True)
        return
    if not (image_url or title or caption):
        await interaction.response.send_message("Give me at least an image URL, a title, or a caption.", ephemeral=True)
        return

    exists = db_one("SELECT id FROM image_responders WHERE guild_id = ? AND trigger = ?", (guild.id, trigger))
    if exists:
        await interaction.response.send_message(f"Trigger `{trigger}` already exists. Use `/imageresponder edit {trigger}` to change it.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    blob = blob_name = None
    if image_url:
        got = await fetch_image_data(image_url)
        if not got:
            await interaction.followup.send("Couldn't download that image - the link may be expired, private, or over 8 MB. Re-upload it and paste a fresh link.", ephemeral=True)
            return
        blob, blob_name = got

    caption = caption.replace("\\n", "\n") if caption else caption
    footer_icon_url = resolve_icon_url(footer_icon)
    conn = get_db()
    cur = conn.cursor()

    try:
        cur.execute(
            "INSERT INTO image_responders (guild_id, trigger, image_url, caption, match_type, color, thumbnail_url, footer, footer_icon, as_embed, image_url2, title, image_blob, image_name) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild.id, trigger, image_url or "", caption, match_type, color or "pink", thumbnail_url, footer, footer_icon_url, 1 if as_embed else 0, image_url2, title, blob, blob_name),
        )
        conn.commit()
    except sqlite3.IntegrityError:
        await interaction.followup.send(f"Trigger `{trigger}` already exists. Use `/imageresponder edit {trigger}` to change it.", ephemeral=True)
        return
    finally:
        conn.close()

    header = f"{CHECK} Image responder `{trigger}` created! (match: {match_type}, {'embed' if as_embed else 'plain image'})"
    await send_responder_preview(
        interaction, header,
        title=title, caption=caption, image_url=image_url, image_url2=image_url2,
        color=color, thumbnail_url=thumbnail_url, footer=footer, footer_icon=footer_icon_url,
        as_embed=as_embed, blob=blob, blob_name=blob_name,
    )


@imageresponder_group.command(name="edit", description="Edit an image responder")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    trigger="Trigger to edit",
    image_url="New image / gif URL ('none' to remove)",
    title="New embed title ('none' to remove)",
    caption="New caption ('none' to remove)",
    match_type="New match type",
    as_embed="True = embed, False = plain image with no embed box",
    color="New embed color - theme name or hex ('none' clears back to pink)",
    thumbnail_url="New small side image URL ('none' to remove)",
    footer="New footer text ('none' to remove)",
    footer_icon="New footer icon - custom emoji or image URL ('none' to remove)",
    image_url2="New 2nd image URL, posted as its own embed after the first ('none' to remove, embed mode only)",
)
@app_commands.choices(match_type=[app_commands.Choice(name="exact", value="exact"), app_commands.Choice(name="anywhere", value="anywhere")])
async def imageresponder_edit(interaction: discord.Interaction, trigger: str, image_url: str | None = None, title: str | None = None, caption: str | None = None, match_type: str | None = None, as_embed: bool | None = None, color: str | None = None, thumbnail_url: str | None = None, footer: str | None = None, footer_icon: str | None = None, image_url2: str | None = None):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    row = db_one("SELECT * FROM image_responders WHERE guild_id = ? AND trigger = ?", (guild.id, trigger))

    if not row:
        await interaction.response.send_message(f"No image responder `{trigger}` found.", ephemeral=True)
        return

    final_blob = row["image_blob"]
    final_blob_name = row["image_name"]
    needs_download = False
    if image_url is None:
        final_image = row["image_url"] or ""
    elif image_url.lower() == "none":
        final_image = ""
        final_blob = None
        final_blob_name = None
    else:
        final_image = image_url
        needs_download = True

    if title is None:
        final_title = row["title"]
    else:
        final_title = None if title.lower() == "none" else title
    if caption is None:
        final_caption = row["caption"]
    else:
        final_caption = None if caption.lower() == "none" else caption.replace("\\n", "\n")
    final_match = match_type if match_type is not None else (row["match_type"] or "exact")
    if as_embed is None:
        final_as_embed = 0 if row["as_embed"] == 0 else 1
    else:
        final_as_embed = 1 if as_embed else 0
    final_color = (row["color"] or "pink") if color is None else ("pink" if color.lower() == "none" else color)
    if thumbnail_url is None:
        final_thumbnail = row["thumbnail_url"]
    else:
        final_thumbnail = None if thumbnail_url.lower() == "none" else thumbnail_url
    if footer is None:
        final_footer = row["footer"]
    else:
        final_footer = None if footer.lower() == "none" else footer
    if footer_icon is None:
        final_footer_icon = row["footer_icon"]
    else:
        final_footer_icon = None if footer_icon.lower() == "none" else resolve_icon_url(footer_icon)
    if image_url2 is None:
        final_image_url2 = row["image_url2"]
    else:
        final_image_url2 = None if image_url2.lower() == "none" else image_url2

    if not (final_image or final_title or final_caption):
        await interaction.response.send_message("That would leave the responder empty - it needs at least an image, a title, or a caption.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    if needs_download:
        got = await fetch_image_data(final_image)
        if not got:
            await interaction.followup.send("Couldn't download that image - the link may be expired, private, or over 8 MB. Re-upload it and paste a fresh link. (Nothing was changed.)", ephemeral=True)
            return
        final_blob, final_blob_name = got

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "UPDATE image_responders SET image_url = ?, title = ?, caption = ?, match_type = ?, as_embed = ?, color = ?, thumbnail_url = ?, footer = ?, footer_icon = ?, image_url2 = ?, image_blob = ?, image_name = ? WHERE guild_id = ? AND trigger = ?",
        (final_image, final_title, final_caption, final_match, final_as_embed, final_color, final_thumbnail, final_footer, final_footer_icon, final_image_url2, final_blob, final_blob_name, guild.id, trigger),
    )
    conn.commit()
    conn.close()

    header = f"{CHECK} Image responder `{trigger}` updated! (match: {final_match}, {'embed' if final_as_embed else 'plain image'})"
    await send_responder_preview(
        interaction, header,
        title=final_title, caption=final_caption, image_url=final_image, image_url2=final_image_url2,
        color=final_color, thumbnail_url=final_thumbnail, footer=final_footer, footer_icon=final_footer_icon,
        as_embed=bool(final_as_embed), blob=final_blob, blob_name=final_blob_name,
    )


@imageresponder_group.command(name="remove", description="Delete an image responder")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(trigger="Keyword to delete")
async def imageresponder_remove(interaction: discord.Interaction, trigger: str):
    guild = guild_only(interaction)
    trigger = trigger.lower().strip().lstrip(".")
    deleted = db_run("DELETE FROM image_responders WHERE guild_id = ? AND trigger = ?", (guild.id, trigger))

    msg = f"Image responder `{trigger}` deleted." if deleted else f"No image responder `{trigger}` found."
    await interaction.response.send_message(msg, ephemeral=True)


@imageresponder_group.command(name="list", description="List all image responders")
@app_commands.checks.has_permissions(manage_guild=True)
async def imageresponder_list(interaction: discord.Interaction):
    guild = guild_only(interaction)
    await interaction.response.defer(ephemeral=True)

    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT trigger, image_url, caption, match_type, color, thumbnail_url, footer, as_embed, image_url2, title, "
        "(image_blob IS NOT NULL) AS has_copy FROM image_responders WHERE guild_id = ? ORDER BY trigger",
        (guild.id,),
    )
    rows = cur.fetchall()
    conn.close()

    if not rows:
        await interaction.followup.send("No image responders set up yet.", ephemeral=True)
        return

    EMBED_CHAR_BUDGET = 4500
    pages: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_chars = 0

    for row in rows:
        is_embed = row["as_embed"] != 0
        title_text = f"\nTitle: {row['title'][:80]}" if is_embed and row["title"] else ""
        if row["image_url"]:
            image_text = f"[image]({row['image_url']})" + ("" if row["has_copy"] else " no saved copy - re-save with /imageresponder edit")
        else:
            image_text = "*(no image)*"
        caption_text = f"\nCaption: {row['caption'][:60]}" if row["caption"] else ""
        mode_text = f"\nMode: {'embed' if is_embed else 'plain image'}"
        if is_embed:
            thumb_text = f"\nSide image: [link]({row['thumbnail_url']})" if row["thumbnail_url"] else ""
            color_text = f"\nColor: {row['color'] or 'pink'}"
            footer_text = f"\nFooter: {row['footer'][:60]}" if row["footer"] else ""
            image2_text = f"\n2nd image: [link]({row['image_url2']})" if row["image_url2"] else ""
        else:
            thumb_text = color_text = footer_text = image2_text = ""

        name = f"`{row['trigger']}` - {row['match_type'] or 'exact'}"[:256]
        value = f"{image_text}{title_text}{caption_text}{mode_text}{color_text}{thumb_text}{footer_text}{image2_text}"[:1024]
        size = len(name) + len(value)

        if current and (len(current) >= 25 or current_chars + size > EMBED_CHAR_BUDGET):
            pages.append(current)
            current = []
            current_chars = 0
        current.append((name, value))
        current_chars += size

    if current:
        pages.append(current)

    for idx, page in enumerate(pages, start=1):
        page_title = f"Image Responders (page {idx}/{len(pages)})" if len(pages) > 1 else "Image Responders"
        embed = discord.Embed(title=page_title, color=get_theme_color("pink"))
        for name, value in page:
            embed.add_field(name=name, value=value, inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)


bot.tree.add_command(imageresponder_group)


# ------------------------------------------------------------
# Commands - Ticket reminder (DM)
# ------------------------------------------------------------

REMIND_TEMPLATE_NAME = "remind"

REMIND_DEFAULT_TEMPLATE = (
    "***<a:0000:1488359841830404208> {mention} reminder<a:0000:1488359841830404208>***\n\n"
    "*<:001_DNS_ggcwutie:1521723633175888002> please reply to your ticket {channel} within **24 hrs***\n"
    "*<:003_divDNS:1525296729715511396> no response = server ban*"
)


class RemindTemplateModal(discord.ui.Modal, title="Reminder DM Template"):
    template = discord.ui.TextInput(
        label="Use {mention} {channel} {username}",
        style=discord.TextStyle.paragraph,
        required=True,
        max_length=1900,
    )

    def __init__(self, prefill: str | None = None):
        super().__init__()
        self.template.default = prefill or REMIND_DEFAULT_TEMPLATE

    async def on_submit(self, interaction: discord.Interaction):
        guild_id = interaction.guild_id
        template_val = str(self.template)
        now = datetime.now(timezone.utc).isoformat()

        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT id FROM redeem_templates WHERE guild_id = ? AND name = ?", (guild_id, REMIND_TEMPLATE_NAME))
        if cur.fetchone():
            cur.execute(
                "UPDATE redeem_templates SET template = ?, updated_at = ? WHERE guild_id = ? AND name = ?",
                (template_val, now, guild_id, REMIND_TEMPLATE_NAME),
            )
        else:
            cur.execute(
                "INSERT INTO redeem_templates (guild_id, name, template, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (guild_id, REMIND_TEMPLATE_NAME, template_val, now, now),
            )
        conn.commit()
        conn.close()

        await interaction.response.send_message(f"{CHECK} Reminder template saved! Use `/remind user:@someone` to send it.", ephemeral=True)


@bot.tree.command(name="remind_set", description="Edit the DM text that /remind sends")
@app_commands.checks.has_permissions(manage_guild=True)
async def remind_set(interaction: discord.Interaction):
    guild = guild_only(interaction)
    row = db_one("SELECT template FROM redeem_templates WHERE guild_id = ? AND name = ?", (guild.id, REMIND_TEMPLATE_NAME))
    await interaction.response.send_modal(RemindTemplateModal(prefill=row["template"] if row else None))


@bot.tree.command(name="remind", description="DM a member a reminder to respond to their ticket (this channel)")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(user="The member to remind")
async def remind(interaction: discord.Interaction, user: discord.Member):
    guild = guild_only(interaction)
    channel = interaction.channel

    if user.bot:
        await interaction.response.send_message("I can't DM a bot.", ephemeral=True)
        return

    row = db_one("SELECT template FROM redeem_templates WHERE guild_id = ? AND name = ?", (guild.id, REMIND_TEMPLATE_NAME))
    template = row["template"] if row else REMIND_DEFAULT_TEMPLATE
    dm_text = (
        template
        .replace("{mention}", user.mention)
        .replace("{username}", user.name)
        .replace("{channel}", channel.mention)
        .replace("\\n", "\n")
    )

    if len(dm_text) > 2000:
        await interaction.response.send_message("That reminder is over Discord's 2000 character limit. Trim it with `/remind_set`.", ephemeral=True)
        return

    try:
        await user.send(dm_text)
    except discord.Forbidden:
        await interaction.response.send_message(f"I couldn't DM {user.mention}, they have their DMs closed.", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.response.send_message(f"Couldn't send the DM: {str(e)[:150]}", ephemeral=True)
        return

    await interaction.response.send_message(f"{CHECK} Reminder sent to {user.mention}'s DMs.", ephemeral=True)


REMIND2_TEXT = (
    "***<a:0000:1488359841830404208> {mention} reminder<a:0000:1488359841830404208>***\n\n"
    "*<:001_DNS_ggcwutie:1521723633175888002> your ticket in /cwutie is waiting for your reply {channel}*"
)


@bot.tree.command(name="remind2", description="DM a member that their ticket is waiting for a reply (this channel)")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(user="The member to remind")
async def remind2(interaction: discord.Interaction, user: discord.Member):
    guild_only(interaction)

    if user.bot:
        await interaction.response.send_message("I can't DM a bot.", ephemeral=True)
        return

    dm_text = REMIND2_TEXT.replace("{mention}", user.mention).replace("{channel}", interaction.channel.mention)

    try:
        await user.send(dm_text)
    except discord.Forbidden:
        await interaction.response.send_message(f"I couldn't DM {user.mention}, they have their DMs closed.", ephemeral=True)
        return
    except discord.HTTPException as e:
        await interaction.response.send_message(f"Couldn't send the DM: {str(e)[:150]}", ephemeral=True)
        return

    await interaction.response.send_message(f"{CHECK} Reminder sent to {user.mention}'s DMs.", ephemeral=True)


# ------------------------------------------------------------
# Commands - Forms (/ap)
# ------------------------------------------------------------

AP_FORM_TEXT = """***ʚ . ୨ ap form ˚ɞ ** <:001_DNS_ggcradle:1521723847261294723>*

*<:001_DNS_ggcwutie:1521723686187565078> roblox user & id ꒰ঌ໒꒱*
-# *<:003_divcwutieDNS:1501274190026637362> ʚɞ {roblox_user}*
*<:001_DNS_ggcwutie:1521723633175888002> roblox group & link ꒰ঌ໒꒱*
-# *<:003_divcwutieDNS:1501274190026637362> ʚɞ {roblox_group}*
*<:001_DNS_ggcwutie:1521723686187565078> discord user & id ꒰ঌ໒꒱*
-# *<:003_divcwutieDNS:1501274190026637362> ʚɞ {discord_user}*
*<:001_DNS_ggcwutie:1521723633175888002> **permanent** discord server link & server id ꒰ঌ໒꒱*
-# *<:003_divcwutieDNS:1501274190026637362> ʚɞ {server}*

✿﹒ . ๑ ︵ <:001_DNS_ggcradle:1521723847261294723> ︵ ๑ . ﹒✿

 *<a:0000:1488556886918824068> type **na** if not applicable*"""

FORM_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=True)


def fill_form(template: str, **values: str) -> str:
    for key, value in values.items():
        template = template.replace("{" + key + "}", value.strip())
    return template.replace("ʚɞ *", "ʚɞ*")  # an empty input leaves just the bare ʚɞ


@bot.tree.command(name="ap", description="Post the ap form with your answers filled in")
@app_commands.describe(
    roblox_user="roblox user & id",
    roblox_group="roblox group & link",
    discord_user="discord user & id",
    server="permanent discord server link & server id",
)
async def ap_command(interaction: discord.Interaction, roblox_user: str, roblox_group: str, discord_user: str, server: str):
    guild_only(interaction)
    text = fill_form(AP_FORM_TEXT, roblox_user=roblox_user, roblox_group=roblox_group, discord_user=discord_user, server=server)
    if len(text) > 2000:
        await interaction.response.send_message("That's over Discord's 2000 character limit - shorten an answer.", ephemeral=True)
        return
    await interaction.response.send_message(text, allowed_mentions=FORM_MENTIONS)


# ------------------------------------------------------------
# Commands - Moderation (.ban)
# ------------------------------------------------------------

TEMPBAN_CHECK_INTERVAL_SECONDS = 60

DURATION_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
PERMANENT_WORDS = {"", "perm", "permanent", "forever", "none"}


def parse_duration(raw: str | None) -> timedelta | None:
    text = (raw or "").strip().lower()
    if text in PERMANENT_WORDS:
        return None
    if not re.fullmatch(r"(?:\d+\s*[smhdw]\s*)+", text):
        raise ValueError("bad duration")
    seconds = sum(int(n) * DURATION_UNITS[u.lower()] for n, u in DURATION_RE.findall(text))
    if seconds < 60:
        raise ValueError("too short")
    return timedelta(seconds=seconds)


async def resolve_user_token(token: str) -> discord.User | None:
    m = USER_MENTION_RE.match(token)
    raw = m.group(1) if m else token
    if not raw.isdigit():
        return None
    try:
        return await bot.fetch_user(int(raw))
    except discord.NotFound:
        return None


BAN_USAGE = (
    "**Usage:** `.ban <@user or ID> [duration] [reason] [-d <delete window>]`\n"
    "`.ban @user` - permanent\n"
    "`.ban @user 7d spamming` - 7 day ban\n"
    "`.ban @user perm scam -d 24h` - permanent, and delete their last 24 hours of messages\n"
    "*Duration: `30m`, `12h`, `7d`, `2w`, `1w2d`. Delete window: up to `7d`.*"
)


@bot.command(name="ban")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
async def ban_prefix(ctx: commands.Context, *, args: str = ""):
    guild = ctx.guild
    moderator = ctx.author
    tokens = args.split()

    delete_seconds = 0
    if "-d" in tokens:
        i = tokens.index("-d")
        if i + 1 >= len(tokens):
            await ctx.send(BAN_USAGE)
            return
        try:
            window = parse_duration(tokens[i + 1])
        except ValueError:
            window = None
        if window is None or window > timedelta(days=7):
            await ctx.send("The `-d` delete window needs a time between `1m` and `7d` (e.g. `-d 24h`).")
            return
        delete_seconds = int(window.total_seconds())
        del tokens[i:i + 2]

    if not tokens:
        await ctx.send(BAN_USAGE)
        return

    user = await resolve_user_token(tokens[0])
    if user is None:
        await ctx.send("I couldn't find that user. Mention them or paste their user ID.\n" + BAN_USAGE)
        return

    rest = tokens[1:]
    delta = None
    if rest:
        if rest[0].lower() in PERMANENT_WORDS:
            rest = rest[1:]
        else:
            try:
                delta = parse_duration(rest[0])
                rest = rest[1:]
            except ValueError:
                pass
    reason = " ".join(rest) or None

    if user.id == moderator.id:
        await ctx.send("You can't ban yourself.")
        return
    if bot.user and user.id == bot.user.id:
        await ctx.send("I can't ban myself.")
        return
    if user.id == guild.owner_id:
        await ctx.send("You can't ban the server owner.")
        return

    target_member = guild.get_member(user.id)
    if target_member is not None:
        if moderator.id != guild.owner_id and target_member.top_role >= moderator.top_role:
            await ctx.send("You can't ban someone whose highest role is equal to or above yours.")
            return
        if target_member.top_role >= guild.me.top_role:
            await ctx.send("I can't ban them - their highest role is equal to or above mine. Move my role higher in Server Settings → Roles.")
            return

    unban_at = datetime.now(timezone.utc) + delta if delta else None

    audit_reason = f"{reason or 'No reason given'} (banned by {moderator} [{moderator.id}]"
    audit_reason += f", unbans {unban_at.strftime('%Y-%m-%d %H:%M UTC')})" if unban_at else ")"

    try:
        await guild.ban(user, reason=audit_reason[:512], delete_message_seconds=delete_seconds)
    except discord.Forbidden:
        await ctx.send("I don't have permission to ban that user (I need the Ban Members permission and a high enough role).")
        return
    except discord.NotFound:
        await ctx.send("I couldn't find that user.")
        return
    except discord.HTTPException as e:
        await ctx.send(f"Couldn't ban them: {str(e)[:150]}")
        return

    conn = get_db()
    cur = conn.cursor()
    cur.execute("UPDATE temp_bans SET done = 1 WHERE guild_id = ? AND user_id = ? AND done = 0", (guild.id, user.id))
    if unban_at:
        cur.execute(
            "INSERT INTO temp_bans (guild_id, user_id, unban_time, done) VALUES (?, ?, ?, 0)",
            (guild.id, user.id, unban_at.isoformat()),
        )
    conn.commit()
    conn.close()

    msg = f"{CHECK} Banned **{user}**."
    if unban_at:
        msg += f"\n**Duration:** unbans <t:{int(unban_at.timestamp())}:R>"
    else:
        msg += "\n**Duration:** permanent"
    if reason:
        msg += f"\n**Reason:** {reason}"
    await ctx.send(msg)


UNBAN_USAGE = "**Usage:** `.unban <@user, ID, or username> [reason]`"


@bot.command(name="unban")
@commands.guild_only()
@commands.has_permissions(ban_members=True)
async def unban_prefix(ctx: commands.Context, *, args: str = ""):
    guild = ctx.guild
    tokens = args.split()
    if not tokens:
        await ctx.send(UNBAN_USAGE)
        return

    query = tokens[0]
    reason = " ".join(tokens[1:]) or None

    m = USER_MENTION_RE.match(query)
    raw = m.group(1) if m else query

    ban_entry = None
    try:
        if raw.isdigit():
            ban_entry = await guild.fetch_ban(discord.Object(id=int(raw)))
        else:
            # Not an ID - look the name up in the ban list.
            wanted = query.lower()
            async for entry in guild.bans(limit=None):
                if entry.user.name.lower() == wanted or str(entry.user).lower() == wanted:
                    ban_entry = entry
                    break
    except discord.NotFound:
        ban_entry = None
    except discord.Forbidden:
        await ctx.send("I don't have permission to view bans (I need the Ban Members permission).")
        return

    if ban_entry is None:
        await ctx.send("I couldn't find that user in the ban list.")
        return

    audit_reason = f"{reason or 'No reason given'} (unbanned by {ctx.author} [{ctx.author.id}])"[:512]
    try:
        await guild.unban(ban_entry.user, reason=audit_reason)
    except discord.Forbidden:
        await ctx.send("I don't have permission to unban that user.")
        return
    except discord.HTTPException as e:
        await ctx.send(f"Couldn't unban them: {str(e)[:150]}")
        return

    db_run("UPDATE temp_bans SET done = 1 WHERE guild_id = ? AND user_id = ? AND done = 0", (guild.id, ban_entry.user.id))

    msg = f"{CHECK} Unbanned **{ban_entry.user}**."
    if reason:
        msg += f"\n**Reason:** {reason}"
    await ctx.send(msg)


@tasks.loop(seconds=TEMPBAN_CHECK_INTERVAL_SECONDS)
async def check_temp_bans():
    now = datetime.now(timezone.utc)
    rows = db_all("SELECT * FROM temp_bans WHERE done = 0")

    for row in rows:
        try:
            unban_time = datetime.fromisoformat(row["unban_time"])
        except Exception as e:
            print(f"Bad unban_time on temp ban #{row['id']}: {e}")
            continue
        if now < unban_time:
            continue

        guild = bot.get_guild(row["guild_id"])
        if not guild:
            continue

        finished = False
        try:
            await guild.unban(discord.Object(id=row["user_id"]), reason="Temporary ban expired")
            finished = True
        except discord.NotFound:
            # Already unbanned by hand - nothing left to do.
            finished = True
        except discord.Forbidden:
            print(f"Missing permission to unban {row['user_id']} in guild {guild.id}; will retry")
        except Exception as e:
            print(f"Failed to lift temp ban #{row['id']}: {e!r}")

        if finished:
            db_run("UPDATE temp_bans SET done = 1 WHERE id = ?", (row["id"],))


@check_temp_bans.before_loop
async def before_check_temp_bans():
    await bot.wait_until_ready()


# ------------------------------------------------------------
# Commands - Quick-leave ban
# ------------------------------------------------------------

@bot.tree.command(name="quickleaveban_setup", description="Auto-ban anyone who leaves too soon after joining")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(minutes="Ban if they leave within this many minutes of joining (default 60)", log_channel="Where to post the ban log")
async def quickleaveban_setup(interaction: discord.Interaction, minutes: app_commands.Range[int, 1, 10080] = DEFAULT_QUICKLEAVE_MINUTES, log_channel: discord.TextChannel | None = None):
    guild = guild_only(interaction)
    updates = dict(quickleave_enabled="1", quickleave_minutes=str(minutes))
    if log_channel is not None:
        updates["quickleave_log_channel_id"] = str(log_channel.id)
    upsert_settings(guild.id, **updates)

    settings = get_settings(guild.id)
    log_id = settings["quickleave_log_channel_id"]
    log_text = f"<#{log_id}>" if log_id else "none"
    await interaction.response.send_message(
        f"{CHECK} Quick-leave ban is on. Anyone who leaves within {format_threshold(minutes)} of joining gets banned.\nLog channel: {log_text}",
        ephemeral=True,
    )


@bot.tree.command(name="quickleaveban_status", description="Show the quick-leave ban settings")
@app_commands.checks.has_permissions(manage_guild=True)
async def quickleaveban_status(interaction: discord.Interaction):
    guild = guild_only(interaction)
    settings = get_settings(guild.id)
    enabled = bool(settings and settings["quickleave_enabled"] == "1")
    log_id = settings["quickleave_log_channel_id"] if settings else None
    await interaction.response.send_message(
        f"Quick-leave ban: {'on' if enabled else 'off'}\n"
        f"Window: {format_threshold(get_quickleave_minutes(settings))}\n"
        f"Log channel: {f'<#{log_id}>' if log_id else 'none'}",
        ephemeral=True,
    )


@bot.tree.command(name="quickleaveban_clear", description="Turn off the quick-leave ban")
@app_commands.checks.has_permissions(manage_guild=True)
async def quickleaveban_clear(interaction: discord.Interaction):
    guild = guild_only(interaction)
    upsert_settings(guild.id, quickleave_enabled="0")
    await interaction.response.send_message(f"{CHECK} Quick-leave ban is off.", ephemeral=True)


# ------------------------------------------------------------
# Commands - Logo showcase
# ------------------------------------------------------------

LOGO_TOP_TEXT = (
    "*<:001_DNS_ggcwutie:1521723633175888002> **DMCA** protected ꒰ঌ໒꒱*\n"
    "*<a:1white_paws:1517064987678343198> **do not** copy, steal, or recreate ꒰ঌ໒꒱*\n"
    "*<:001_DNS_ggcwutie:1521723633175888002> **do not** inspo off my art ꒰ঌ໒꒱*\n\n"
    "*ʚ . ୨ **made by /cwutie** ˚ɞ  <:001_DNS_ggcradle:1521723847261294723>*"
)


def logo_banner_files(settings) -> list[discord.File]:
    files = []
    if settings:
        for key in ("banner", "banner2"):
            f = stored_image_file(settings[f"logo_{key}_blob"] or None, settings[f"logo_{key}_name"] or None)
            if f:
                f.filename = f"{len(files) + 1}_{f.filename}"
                files.append(f)
    return files


@bot.tree.command(name="logoshowcase_setup", description="Set the fixed banner images that /logoshowcase posts under the logo")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(banner="1st banner image / gif URL ('none' to remove)", banner2="2nd banner image / gif URL ('none' to remove)")
async def logoshowcase_setup(interaction: discord.Interaction, banner: str | None = None, banner2: str | None = None):
    guild = guild_only(interaction)
    if banner is None and banner2 is None:
        await interaction.response.send_message("Give me at least one banner URL (or 'none' to remove one).", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    updates = {}
    for key, url in (("banner", banner), ("banner2", banner2)):
        if url is None:
            continue
        url = url.strip()
        if url.lower() == "none":
            updates.update({f"logo_{key}_url": "", f"logo_{key}_blob": b"", f"logo_{key}_name": ""})
            continue
        got = await fetch_image_data(url)
        if not got:
            await interaction.followup.send("Couldn't download that image - the link may be expired, private, or over 8 MB. Re-upload it and paste a fresh link. (Nothing was changed.)", ephemeral=True)
            return
        updates.update({f"logo_{key}_url": url, f"logo_{key}_blob": got[0], f"logo_{key}_name": got[1]})
    upsert_settings(guild.id, **updates)

    files = logo_banner_files(get_settings(guild.id))
    await interaction.followup.send(f"{CHECK} Logo banners saved! Preview:" if files else f"{CHECK} Logo banners removed.", ephemeral=True)
    for f in files:
        await interaction.followup.send(file=f, ephemeral=True)


@bot.tree.command(name="logoshowcase", description="Post a logo showcase with your saved banner under it")
@app_commands.describe(image="The logo to showcase", assets="Show the assets line?", charms="Charms (e.g. /pom) - leave empty to skip the charms line")
@app_commands.choices(assets=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")])
async def logoshowcase_command(interaction: discord.Interaction, image: discord.Attachment, assets: str = "no", charms: str | None = None):
    guild = guild_only(interaction)
    channel = interaction.channel

    if not image.content_type or not image.content_type.startswith("image/"):
        await interaction.response.send_message("Please attach an image file.", ephemeral=True)
        return

    sub = []
    if charms and charms.strip():
        sub.append(f"-# ***ʚ<:001_DNS_ggcwutie:1521723633175888002>ɞ charms {charms.strip()}***")
    if assets == "yes":
        sub.append("-# *<a:sparkly:1563578849994874992> assets /tiaras*")
    text = LOGO_TOP_TEXT + ("\n" + "\n".join(sub) if sub else "") + f"\n\n{PAYMENT_DIVIDER}"
    if len(text) > 2000:
        await interaction.response.send_message("That's over Discord's 2000 character limit - shorten the charms.", ephemeral=True)
        return

    banners = logo_banner_files(get_settings(guild.id))

    await interaction.response.defer(ephemeral=True)
    await channel.send(text, files=[await image.to_file()])
    for f in banners:
        await channel.send(file=f)  # one per message so each shows full width under the logo
    await interaction.followup.send(f"{CHECK} Logo showcase posted to {channel.mention}!" + ("" if banners else "\nNo banner set yet - use `/logoshowcase_setup`."), ephemeral=True)


# ------------------------------------------------------------
# Commands - Price
# ------------------------------------------------------------

ROBUX_EMOJI = "<:001DNSggcwutierbx:1574519900100366427>"

# starting prices - copied into the database the first time a server uses /price, then edited with /pricing edit
# category -> [(key, label, usd, robux)]
DEFAULT_PRICES = {
    "item": [
        # necklaces
        ("simple_necklace", "simple necklace", 2, 300),
        ("one_name_necklace", "one name necklace", 7, 800),
        ("two_name_necklace", "two name necklace", 13, 1400),
        ("locket", "locket", 5, 600),
        ("cuban_chain", "cuban chain", 9, 1000),
        # other ugc
        ("sticky_note_cape", "sticky note / cape", 3, 400),
        ("hairclip_headsign_bows", "hairclip / headsign / bows", 5, 600),
        ("tiara", "tiara", 7, 800),
        ("backpack", "backpack", 10, 1100),
    ],
    "upload": [
        ("self_upload", "self upload", 0, 0),
        ("regular_upload", "regular upload", 14, 1500),
        ("limited_upload", "limited upload", 3, 350),
    ],
    "fastpass": [
        ("normal_fastpass", "normal fastpass", 7, 750),
        ("same_day_fastpass", "same day fastpass", 10, 1100),
    ],
    # add-ons can be repriced but not removed (each one has its own /price option)
    "addon": [
        ("custom_charms", "custom charms", 2, 250),
        ("text_designs", "text designs", 3, 350),
        ("body_change", "body change", 1, 100),
        ("extra_copy", "extra copy", 1, 100),
    ],
}

# the one item with special pricing: extra two name necklaces are charged as body changes
TWO_NAME_KEY = "two_name_necklace"

PRICE_CATEGORY_NAMES = {"item": "items", "upload": "upload options", "fastpass": "fastpasses", "addon": "add-ons"}
PRICE_CATEGORY_CHOICES = [app_commands.Choice(name=v, value=k) for k, v in PRICE_CATEGORY_NAMES.items()]
ADDABLE_CATEGORY_CHOICES = [c for c in PRICE_CATEGORY_CHOICES if c.value != "addon"]


def init_price_table() -> None:
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS price_items (
            guild_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            key TEXT NOT NULL,
            label TEXT NOT NULL,
            usd REAL NOT NULL,
            robux INTEGER NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, category, key)
        )
        """
    )
    conn.commit()
    conn.close()


# bump this whenever DEFAULT_PRICES["item"] changes - servers on an older version get their
# item list swapped for the new defaults once (uploads, fastpasses and add-ons are left alone)
PRICE_DEFAULTS_VERSION = "2"


def _insert_default_prices(conn, guild_id: int, categories) -> None:
    for category in categories:
        for pos, (key, label, usd, robux) in enumerate(DEFAULT_PRICES[category]):
            conn.execute(
                "INSERT OR IGNORE INTO price_items (guild_id, category, key, label, usd, robux, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (guild_id, category, key, label, usd, robux, pos),
            )


def seed_prices(guild_id: int) -> None:
    has_rows = db_one("SELECT 1 FROM price_items WHERE guild_id = ? LIMIT 1", (guild_id,))
    if has_rows:
        settings = get_settings(guild_id)
        if settings and settings["price_defaults_version"] == PRICE_DEFAULTS_VERSION:
            return
        # older defaults - replace just the item list with the new one
        conn = get_db()
        conn.execute("DELETE FROM price_items WHERE guild_id = ? AND category = 'item'", (guild_id,))
        _insert_default_prices(conn, guild_id, ["item"])
        conn.commit()
        conn.close()
    else:
        conn = get_db()
        _insert_default_prices(conn, guild_id, DEFAULT_PRICES.keys())
        conn.commit()
        conn.close()
    upsert_settings(guild_id, price_defaults_version=PRICE_DEFAULTS_VERSION)


def get_price_rows(guild_id: int, category: str) -> list:
    seed_prices(guild_id)
    conn = get_db()
    try:
        return conn.execute(
            "SELECT * FROM price_items WHERE guild_id = ? AND category = ? ORDER BY position, label",
            (guild_id, category),
        ).fetchall()
    finally:
        conn.close()


def get_price_row(guild_id: int, category: str, key: str):
    seed_prices(guild_id)
    return db_one("SELECT * FROM price_items WHERE guild_id = ? AND category = ? AND key = ?", (guild_id, category, key))


def fmt_usd(value) -> str:
    return f"{float(value):.2f}".rstrip("0").rstrip(".")


def price_line(settings, label: str, robux, usd) -> str:
    fmt = price_text(settings, "price_line_format").replace("\\n", "\n")
    return fmt.replace("{name}", label).replace("{robux}", f"{int(round(robux)):,}").replace("{usd}", fmt_usd(usd))


def build_price_description(settings, lines: list[str]) -> str:
    # top text, then the price lines, then the payment prompt with the rbx / ca / pp buttons under it
    parts = [price_text(settings, "price_header"), "\n\n".join(lines), price_text(settings, "price_footer_text")]
    return "\n\n".join(p for p in parts if p)


async def open_price_embed_editor(interaction: discord.Interaction, part: str):
    guild = guild_only(interaction)
    settings = get_settings(guild.id)
    if part == "main":
        await interaction.response.send_modal(PriceEmbedModal(settings))
    else:
        await interaction.response.send_modal(PaymentTextModal(part, settings))


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "item"


async def _price_choices(interaction: discord.Interaction, category: str | None, current: str):
    if not interaction.guild_id or not category:
        return []
    out = []
    for r in get_price_rows(interaction.guild_id, category):
        name = f"{r['label']} - ${fmt_usd(r['usd'])} / {r['robux']:,}r"
        if current and current.lower() not in name.lower():
            continue
        out.append(app_commands.Choice(name=name[:100], value=r["key"]))
    return out[:25]


async def item_autocomplete(interaction: discord.Interaction, current: str):
    return await _price_choices(interaction, "item", current)


async def upload_autocomplete(interaction: discord.Interaction, current: str):
    return await _price_choices(interaction, "upload", current)


async def fastpass_autocomplete(interaction: discord.Interaction, current: str):
    return await _price_choices(interaction, "fastpass", current)


async def entry_autocomplete(interaction: discord.Interaction, current: str):
    # used by /pricing edit and /pricing remove - lists whatever is in the category picked first
    return await _price_choices(interaction, getattr(interaction.namespace, "category", None), current)


pricing_group = app_commands.Group(
    name="pricing",
    description="Edit the prices and the look of /price",
    default_permissions=discord.Permissions(manage_guild=True),
    guild_only=True,
)


@pricing_group.command(name="list", description="See every price /price uses")
@app_commands.checks.has_permissions(manage_guild=True)
async def price_list(interaction: discord.Interaction):
    guild = guild_only(interaction)
    embed = discord.Embed(title="Prices", color=get_theme_color("pink"))
    for category, title in PRICE_CATEGORY_NAMES.items():
        rows = get_price_rows(guild.id, category)
        value = "\n".join(f"{r['label']} - ${fmt_usd(r['usd'])} / {r['robux']:,}r" for r in rows) or "*(none)*"
        embed.add_field(name=title, value=value[:1024], inline=False)
    embed.set_footer(text="Change one with /pricing edit, add one with /pricing add")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@pricing_group.command(name="edit", description="Change the price (or name) of an item, upload, fastpass, or add-on")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(
    category="What kind of thing you're editing (pick this first)",
    name="Which one to edit",
    usd="New $ price (leave empty to keep)",
    robux="New Robux price (leave empty to keep)",
    new_name="Rename it (leave empty to keep)",
)
@app_commands.choices(category=PRICE_CATEGORY_CHOICES)
@app_commands.autocomplete(name=entry_autocomplete)
async def price_edit(
    interaction: discord.Interaction,
    category: str,
    name: str,
    usd: app_commands.Range[float, 0, 100000] | None = None,
    robux: app_commands.Range[int, 0, 10000000] | None = None,
    new_name: str | None = None,
):
    guild = guild_only(interaction)
    row = get_price_row(guild.id, category, name)
    if not row:
        await interaction.response.send_message("I couldn't find that one - pick it from the list that pops up.", ephemeral=True)
        return
    if usd is None and robux is None and not (new_name and new_name.strip()):
        await interaction.response.send_message("Give me a new $ price, Robux price, or name.", ephemeral=True)
        return

    final_usd = usd if usd is not None else row["usd"]
    final_robux = robux if robux is not None else row["robux"]
    final_label = new_name.strip()[:80] if new_name and new_name.strip() else row["label"]
    db_run(
        "UPDATE price_items SET usd = ?, robux = ?, label = ? WHERE guild_id = ? AND category = ? AND key = ?",
        (final_usd, final_robux, final_label, guild.id, category, name),
    )
    await interaction.response.send_message(
        f"{CHECK} **{final_label}** is now ${fmt_usd(final_usd)} / {final_robux:,}r",
        ephemeral=True,
    )


@pricing_group.command(name="add", description="Add a new item, upload option, or fastpass to /price")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(category="What kind of thing it is", name="Name shown on the price embed (e.g. charm bracelet)", usd="$ price", robux="Robux price")
@app_commands.choices(category=ADDABLE_CATEGORY_CHOICES)
async def price_add(
    interaction: discord.Interaction,
    category: str,
    name: str,
    usd: app_commands.Range[float, 0, 100000],
    robux: app_commands.Range[int, 0, 10000000],
):
    guild = guild_only(interaction)
    label = name.strip()[:80]
    if not label:
        await interaction.response.send_message("Give it a name.", ephemeral=True)
        return

    rows = get_price_rows(guild.id, category)
    if any(r["label"].lower() == label.lower() for r in rows):
        await interaction.response.send_message(f"**{label}** already exists - use `/pricing edit` to change it.", ephemeral=True)
        return
    if len(rows) >= 25:
        await interaction.response.send_message("That list is full (Discord shows 25 options max). Remove one first.", ephemeral=True)
        return

    base = slugify(label)
    key, n = base, 2
    while get_price_row(guild.id, category, key):
        key, n = f"{base}_{n}", n + 1
    position = max((r["position"] for r in rows), default=-1) + 1

    db_run(
        "INSERT INTO price_items (guild_id, category, key, label, usd, robux, position) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (guild.id, category, key, label, usd, robux, position),
    )
    await interaction.response.send_message(f"{CHECK} Added **{label}** to {PRICE_CATEGORY_NAMES[category]} - ${fmt_usd(usd)} / {robux:,}r", ephemeral=True)


@pricing_group.command(name="remove", description="Remove an item, upload option, or fastpass from /price")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(category="What kind of thing it is (pick this first)", name="Which one to remove")
@app_commands.choices(category=ADDABLE_CATEGORY_CHOICES)
@app_commands.autocomplete(name=entry_autocomplete)
async def price_remove(interaction: discord.Interaction, category: str, name: str):
    guild = guild_only(interaction)
    row = get_price_row(guild.id, category, name)
    if not row:
        await interaction.response.send_message("I couldn't find that one - pick it from the list that pops up.", ephemeral=True)
        return
    db_run("DELETE FROM price_items WHERE guild_id = ? AND category = ? AND key = ?", (guild.id, category, name))
    await interaction.response.send_message(f"{CHECK} Removed **{row['label']}** from {PRICE_CATEGORY_NAMES[category]}.", ephemeral=True)


class PriceResetView(discord.ui.View):
    def __init__(self, owner_id: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id

    @discord.ui.button(label="Reset all prices", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't your menu.", ephemeral=True)
            return
        db_run("DELETE FROM price_items WHERE guild_id = ?", (interaction.guild_id,))
        seed_prices(interaction.guild_id)
        await interaction.response.edit_message(content=f"{CHECK} Prices are back to the defaults.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This isn't your menu.", ephemeral=True)
            return
        await interaction.response.edit_message(content="Cancelled - nothing changed.", view=None)


@pricing_group.command(name="reset", description="Put every price back to the original defaults")
@app_commands.checks.has_permissions(manage_guild=True)
async def price_reset(interaction: discord.Interaction):
    guild_only(interaction)
    await interaction.response.send_message(
        "This undoes every `/pricing edit`, `/pricing add` and `/pricing remove`. Are you sure?",
        view=PriceResetView(interaction.user.id),
        ephemeral=True,
    )


@bot.tree.command(name="price", description="Show the price in $ and Robux for an item, upload option, and add-ons")
@app_commands.describe(
    item="Necklace or other ugc item (optional)",
    item2="A second, different item (optional)",
    item3="A third, different item (optional)",
    custom_charms="Add custom charms? (optional)",
    text_designs="Add text designs? (optional)",
    upload="Upload option (optional)",
    fastpass="Fastpass (optional)",
    quantity="How many of the first item? (two name necklaces are regular price + a body change each extra)",
    body_change="Body change (same design, different model)?",
    extra_copy="How many extra copies?",
    discount="Apply 10% discount?",
)
@app_commands.choices(
    custom_charms=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")],
    text_designs=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")],
    body_change=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")],
    discount=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")],
)
@app_commands.autocomplete(item=item_autocomplete, item2=item_autocomplete, item3=item_autocomplete, upload=upload_autocomplete, fastpass=fastpass_autocomplete)
async def price_command(
    interaction: discord.Interaction,
    item: str | None = None,
    item2: str | None = None,
    item3: str | None = None,
    custom_charms: str = "no",
    text_designs: str = "no",
    upload: str | None = None,
    fastpass: str | None = None,
    quantity: app_commands.Range[int, 1, 20] = 1,
    body_change: str = "no",
    extra_copy: app_commands.Range[int, 0, 50] = 0,
    discount: str = "no",
):
    guild = guild_only(interaction)

    # look everything up first so a typo or a removed item gets a clear message
    picked = {}
    for opt, category, key in (("item", "item", item), ("item2", "item", item2), ("item3", "item", item3), ("upload", "upload", upload), ("fastpass", "fastpass", fastpass)):
        if key:
            row = get_price_row(guild.id, category, key)
            if not row:
                await interaction.response.send_message(f"I don't recognize `{key}` for **{opt}** - pick it from the list that pops up.", ephemeral=True)
                return
            picked[opt] = row
    addons = {r["key"]: r for r in get_price_rows(guild.id, "addon")}

    # a two name necklace stays regular price, each extra one is just a body change
    is_two_name = item == TWO_NAME_KEY
    first_mult = 1 if is_two_name else quantity
    body_changes = 1 if body_change == "yes" else 0
    if is_two_name:
        body_changes += quantity - 1

    # charms / text designs / upload scale with the total number of items ordered
    extra_items = [picked[o] for o in ("item2", "item3") if o in picked]
    total_items = (first_mult if "item" in picked else 0) + len(extra_items)
    mult = max(total_items, 1)
    tag = f" x{mult}" if mult > 1 else ""

    rows = []
    if "item" in picked:
        r = picked["item"]
        label = r["label"] + (f" x{first_mult}" if first_mult > 1 else "")
        rows.append((label, r["usd"] * first_mult, r["robux"] * first_mult))
    for r in extra_items:
        rows.append((r["label"], r["usd"], r["robux"]))
    for opt_val, key in ((custom_charms, "custom_charms"), (text_designs, "text_designs")):
        if opt_val == "yes" and key in addons:
            a = addons[key]
            rows.append((a["label"] + tag, a["usd"] * mult, a["robux"] * mult))
    if "upload" in picked:
        r = picked["upload"]
        rows.append((r["label"] + tag, r["usd"] * mult, r["robux"] * mult))
    if "fastpass" in picked:
        r = picked["fastpass"]
        rows.append((r["label"], r["usd"], r["robux"]))
    for count, key in ((body_changes, "body_change"), (extra_copy, "extra_copy")):
        if count > 0 and key in addons:
            a = addons[key]
            label = a["label"] if count == 1 else f"{a['label']} x{count}"
            rows.append((label, a["usd"] * count, a["robux"] * count))

    if not rows:
        await interaction.response.send_message("Pick at least an item, an upload option, or an add-on.", ephemeral=True)
        return

    pset = get_settings(guild.id)
    lines = [price_line(pset, r[0], r[2], r[1]) for r in rows]

    total_usd = sum(r[1] for r in rows)
    total_robux = sum(r[2] for r in rows)

    if len(rows) > 1:
        lines.append(price_line(pset, "total", total_robux, total_usd))

    if discount == "yes":
        lines.append(price_line(pset, "after 10% discount", round(total_robux * 0.90), round(total_usd * 0.90, 2)))

    description = build_price_description(pset, lines)
    if len(description) > 4096:
        await interaction.response.send_message("That price embed is over Discord's 4096 character limit - shorten the top/bottom text with `/pricing embed`.", ephemeral=True)
        return

    embed = discord.Embed(description=description, color=get_theme_color(price_text(pset, "price_color")))
    files = apply_price_images(embed, interaction.guild_id)

    if files:
        await interaction.response.send_message(embed=embed, view=PaymentView(pset), files=files)
    else:
        await interaction.response.send_message(embed=embed, view=PaymentView(pset))


@pricing_group.command(name="embed", description="Edit the /price embed (text, images, color) or a payment button")
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.describe(part="Which part to edit", color="Embed color - theme name or hex (optional, 'default' to reset)")
@app_commands.choices(part=[
    app_commands.Choice(name="price embed (text, price lines, images)", value="main"),
    app_commands.Choice(name="robux button", value="rbx"),
    app_commands.Choice(name="cash app button", value="ca"),
    app_commands.Choice(name="paypal button", value="pp"),
])
async def price_embed_edit(interaction: discord.Interaction, part: str, color: str | None = None):
    guild = guild_only(interaction)
    if color is not None:
        upsert_settings(guild.id, price_color="" if color.strip().lower() in ("default", "none") else color.strip())
    await open_price_embed_editor(interaction, part)


bot.tree.add_command(pricing_group)


# ------------------------------------------------------------
# Commands - Channel Access
# ------------------------------------------------------------

@bot.tree.command(name="add", description="Add a user to this ticket (gives view + send access)")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(user="User to add to the ticket")
async def add_command(interaction: discord.Interaction, user: discord.Member):
    guild_only(interaction)
    channel = interaction.channel

    try:
        await channel.set_permissions(user, view_channel=True, send_messages=True, read_message_history=True)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to edit this channel's permissions.", ephemeral=True)
        return

    await interaction.response.send_message(f"{CHECK} Added {user.mention} to {channel.mention}.", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="remove", description="Remove a user from this ticket")
@app_commands.checks.has_permissions(manage_channels=True)
@app_commands.describe(user="User to remove from the ticket")
async def remove_command(interaction: discord.Interaction, user: discord.Member):
    guild_only(interaction)
    channel = interaction.channel

    try:
        await channel.set_permissions(user, overwrite=None)
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to edit this channel's permissions.", ephemeral=True)
        return

    await interaction.response.send_message(f"{CHECK} Removed {user.mention} from {channel.mention}.", allowed_mentions=discord.AllowedMentions.none())


# ------------------------------------------------------------
# Commands - Role Management
# ------------------------------------------------------------

role_group = app_commands.Group(name="role", description="Role management")

@role_group.command(name="add", description="Add a role to a user")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.describe(user="User", role="Role")
async def role_add(interaction: discord.Interaction, user: discord.Member, role: discord.Role):
    guild_only(interaction)
    if role in user.roles:
        await interaction.response.send_message(f"{user.mention} already has {role.mention}.", ephemeral=True)
        return

    try:
        await user.add_roles(role)
        await interaction.response.send_message(f"{CHECK} Added {role.mention} to {user.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to assign that role.", ephemeral=True)


@role_group.command(name="remove", description="Remove a role from a user")
@app_commands.checks.has_permissions(manage_roles=True)
@app_commands.describe(user="User", role="Role")
async def role_remove(interaction: discord.Interaction, user: discord.Member, role: discord.Role):
    guild_only(interaction)
    if role not in user.roles:
        await interaction.response.send_message(f"{user.mention} doesn't have {role.mention}.", ephemeral=True)
        return

    try:
        await user.remove_roles(role)
        await interaction.response.send_message(f"{CHECK} Removed {role.mention} from {user.mention}.")
    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to remove that role.", ephemeral=True)


bot.tree.add_command(role_group)


# ------------------------------------------------------------
# Commands - Roblox
# ------------------------------------------------------------

roblox_group = app_commands.Group(name="roblox", description="Roblox utilities")

@roblox_group.command(name="calctax", description="Calculate Roblox marketplace tax")
@app_commands.describe(amount="Robux amount", discount="Apply 10% discount")
async def roblox_calctax(interaction: discord.Interaction, amount: int, discount: bool = False):
    display_amount = round(amount * 0.90) if discount else amount
    # "after tax" here = what you have to send so they receive the full amount after Roblox's 30% cut
    after_tax = round(display_amount / 0.70)
    bullet = "<:001_DNS_ggcwutie:1521723686187565078>"

    lines = [f"*{bullet} **before tax:** {amount} {ROBUX_EMOJI}*"]
    if discount:
        lines.append(f"*{bullet} **after 10% discount:** {display_amount} {ROBUX_EMOJI}*")
    lines.append(f"*{bullet} **after tax:** {after_tax} {ROBUX_EMOJI}*")

    text = (
        "***ʚ . ୨ rbx tax ˚ɞ ** <:001_DNS_ggcradle:1521723847261294723>*\n\n"
        + "\n".join(lines)
        + f"\n\n{PAYMENT_DIVIDER}"
    )
    await interaction.response.send_message(text)


bot.tree.add_command(roblox_group)


# ------------------------------------------------------------
# Run
# ------------------------------------------------------------

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN environment variable is not set")

bot.run(TOKEN)
