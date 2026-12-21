# Python 3.10+ | discord.py 2.7.1+ | Ryouka: security and moderation bot
import asyncio
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
from collections import defaultdict, deque
from datetime import timedelta

import discord
from discord import app_commands, ui
from discord.ext import commands, tasks
from dotenv import load_dotenv

load_dotenv()
log = logging.getLogger("ryouka")

PREFIX = os.getenv("DEFAULT_PREFIX", "x")
STREAM_URL = os.getenv("STREAM_URL", "https://twitch.tv/lynx")
STREAM_NAME = os.getenv("STREAM_NAME", "Ryouka !")

ARROW = "<a:bluearrow:1583824904313249923>"
CYAN = "<a:cyanarrow:1583824882884677753>"
INSTA = "<:Instagram:1583824861988659230>"
LOADING = "<a:loading:1583824844124983346>"
COLOUR = 0xFFFFFF
BANNER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "banner.gif")
BANNER_URL = os.getenv("BANNER_URL", "https://cdn.discordapp.com/attachments/1581857664751894660/1583127994355154954/96648da271d83135ea74cde49ecafd54.gif?ex=6b254256&is=6b23f0d6&hm=39ef25d34d74aa5fe2d2a4c1d24ebec52975e476ab4b7803a23fd3bf897bffe7&")

OWNER_IDS = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_ID", ""))}

DEFAULTS = {
    "prefix": PREFIX, "log": None, "whitelist": [],
    "antinuke": False, "nuke_limit": 1, "nuke_window": 10, "human_action": "strip",
    "antispam": True, "spam_count": 5, "spam_window": 6, "spam_timeout": 120,
    "antiraid": True, "raid_joins": 5, "raid_window": 15, "raid_action": "kick",
    "antilink": False, "antiinvite": True, "antimention": True, "mention_limit": 5,
    "antizalgo": False, "min_age_days": 0,
}
DANGEROUS = discord.Permissions(
    administrator=True, manage_guild=True, manage_roles=True, manage_channels=True,
    manage_webhooks=True, ban_members=True, kick_members=True, mention_everyone=True,
    manage_messages=True, moderate_members=True, manage_expressions=True)
INVITE_RE = re.compile(r"(discord\.gg|discord(?:app)?\.com/invite)/[\w-]+", re.I)
LINK_RE = re.compile(r"https?://\S+", re.I)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)")
        self.cache = {}

    def get(self, key, default=None):
        if key not in self.cache:
            row = self.db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            self.cache[key] = json.loads(row[0]) if row else default
        return self.cache[key]

    def set(self, key, value):
        self.cache[key] = value
        with self.db:
            self.db.execute("REPLACE INTO kv VALUES(?,?)", (key, json.dumps(value)))

    def config(self, guild_id):
        return {**DEFAULTS, **self.get(f"cfg:{guild_id}", {})}

    def update(self, guild_id, **values):
        self.set(f"cfg:{guild_id}", {**self.get(f"cfg:{guild_id}", {}), **values})


store = Store(os.getenv("DB_PATH", "ryouka.db"))


def hit(bucket, window, item=None, now=None):
    """Add an event to a sliding window and return the number still inside it."""
    now = time.monotonic() if now is None else now
    bucket.append((now, item))
    while bucket and now - bucket[0][0] > window:
        bucket.popleft()
    return len(bucket)


def is_zalgo(text):
    marks = sum(unicodedata.category(c) == "Mn" for c in unicodedata.normalize("NFD", text))
    return marks > 15 and marks > len(text) * 0.4


class Panel(ui.LayoutView):
    def __init__(self, title, *lines, error=False):
        super().__init__(timeout=180)
        body = "\n".join(lines) or "\u200b"
        self.add_item(ui.Container(
            ui.TextDisplay(f"## {title}"), ui.Separator(), ui.TextDisplay(body[:3800]),
            accent_colour=COLOUR))


async def say(dest, title, *lines, error=False, **kwargs):
    return await dest.send(view=Panel(title, *lines, error=error),
                           allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def send_log(guild, title, *lines):
    channel = guild.get_channel(store.config(guild.id)["log"] or 0)
    if channel:
        try:
            await say(channel, title, *lines)
        except discord.HTTPException:
            log.warning("cannot write to log channel in %s", guild.id)


async def attempt(coro):
    try:
        return await coro
    except discord.HTTPException as exc:
        log.warning("action failed: %s", exc)
        return None


# ---------- snapshots and restore ----------

def dump_channel(c):
    data = {"name": c.name, "type": c.type.value, "position": c.position,
            "category": c.category_id,
            "overwrites": {str(t.id): [a.value, d.value, isinstance(t, discord.Role)]
                           for t, o in c.overwrites.items() for a, d in [o.pair()]}}
    for attr in ("topic", "nsfw", "slowmode_delay", "bitrate", "user_limit"):
        if getattr(c, attr, None) is not None:
            data[attr] = getattr(c, attr)
    return data


def dump_role(r):
    return {"name": r.name, "permissions": r.permissions.value, "colour": r.colour.value,
            "hoist": r.hoist, "mentionable": r.mentionable, "position": r.position,
            "members": [m.id for m in r.members]}


def snapshot(guild):
    # Merge only: entries leave the snapshot when a trusted user deletes the object.
    snap = store.get(f"snap:{guild.id}", {"channels": {}, "roles": {}, "map": {}})
    snap["channels"].update({str(c.id): dump_channel(c) for c in guild.channels})
    snap["roles"].update({str(r.id): dump_role(r) for r in guild.roles
                          if not r.is_default() and not r.managed})
    store.set(f"snap:{guild.id}", snap)


async def restore_role(guild, snap, old_id):
    data = snap["roles"].get(str(old_id))
    if not data or guild.get_role(int(old_id)) or guild.get_role(snap["map"].get(str(old_id), 0)):
        return
    role = await attempt(guild.create_role(
        name=data["name"], permissions=discord.Permissions(data["permissions"]),
        colour=discord.Colour(data["colour"]), hoist=data["hoist"],
        mentionable=data["mentionable"], reason="Ryouka restore"))
    if not role:
        return
    snap["map"][str(old_id)] = role.id
    snap["roles"][str(role.id)] = snap["roles"].pop(str(old_id))
    await attempt(role.edit(position=max(1, min(data["position"], guild.me.top_role.position - 1))))
    for cid, chan in snap["channels"].items():
        pair = chan["overwrites"].pop(str(old_id), None)
        if pair:
            chan["overwrites"][str(role.id)] = pair
            channel = guild.get_channel(int(cid))
            if channel:
                await attempt(channel.set_permissions(role, overwrite=discord.PermissionOverwrite.from_pair(
                    discord.Permissions(pair[0]), discord.Permissions(pair[1]))))
    for member_id in data["members"]:
        member = guild.get_member(member_id)
        if member:
            await attempt(member.add_roles(role, reason="Ryouka restore"))


async def restore_channel(guild, snap, old_id):
    live = guild.get_channel(int(old_id)) or guild.get_channel(snap["map"].get(str(old_id), 0))
    data = snap["channels"].get(str(old_id))
    if live or not data:
        return live
    category = None
    if data["category"]:
        category = await restore_channel(guild, snap, data["category"])
    overwrites = {}
    for tid, (allow, deny, is_role) in data["overwrites"].items():
        target = guild.get_role(int(tid)) if is_role else guild.get_member(int(tid))
        if target:
            overwrites[target] = discord.PermissionOverwrite.from_pair(
                discord.Permissions(allow), discord.Permissions(deny))
    kind = discord.ChannelType(data["type"])
    args = {"name": data["name"], "overwrites": overwrites, "reason": "Ryouka restore"}
    if kind is discord.ChannelType.category:
        coro = guild.create_category(**args)
    elif kind is discord.ChannelType.voice:
        coro = guild.create_voice_channel(
            category=category, user_limit=data.get("user_limit", 0),
            bitrate=min(data.get("bitrate", 64000), int(guild.bitrate_limit)), **args)
    elif kind is discord.ChannelType.stage_voice:
        coro = guild.create_stage_channel(category=category, **args)
    elif kind is discord.ChannelType.forum:
        coro = guild.create_forum(category=category, **args)
    else:
        coro = guild.create_text_channel(
            category=category, topic=data.get("topic") or "", nsfw=data.get("nsfw", False),
            slowmode_delay=data.get("slowmode_delay", 0), **args)
    channel = None
    try:
        channel = await coro
    except discord.HTTPException as exc:
        log.warning("could not restore channel %s (%s): %s", data["name"], kind.name, exc)
    if not channel:
        return None
    snap["map"][str(old_id)] = channel.id
    snap["channels"][str(channel.id)] = snap["channels"].pop(str(old_id))
    for cid, child in snap["channels"].items():
        if child["category"] == int(old_id):
            child["category"] = channel.id
            alive = guild.get_channel(int(cid))
            if alive and getattr(alive, "category_id", None) is None and alive.type is not discord.ChannelType.category:
                await attempt(alive.edit(category=channel))
    await attempt(channel.edit(position=data["position"]))
    return channel


restore_locks = defaultdict(asyncio.Lock)
lost = defaultdict(lambda: {"roles": set(), "channels": set()})  # guild id -> ids removed by an attacker


def missing_from_snapshot(guild):
    snap = store.get(f"snap:{guild.id}", {"channels": {}, "roles": {}, "map": {}})
    roles = {int(k) for k in snap["roles"] if guild.get_role(int(k)) is None}
    channels = {int(k) for k in snap["channels"] if guild.get_channel(int(k)) is None}
    return roles, channels


async def restore_pass(guild, roles, channels):
    """Bring back roles first, then categories, then every other channel in its old order."""
    snap = store.get(f"snap:{guild.id}", {"channels": {}, "roles": {}, "map": {}})
    for old_id in sorted(roles, key=lambda i: -snap["roles"].get(str(i), {}).get("position", 0)):
        try:
            await restore_role(guild, snap, old_id)
        except Exception:
            log.exception("role restore failed for %s", old_id)
    order = sorted(channels, key=lambda i: (
        snap["channels"].get(str(i), {}).get("type") != discord.ChannelType.category.value,
        snap["channels"].get(str(i), {}).get("position", 0)))
    for old_id in order:
        try:
            await restore_channel(guild, snap, old_id)
        except Exception:
            log.exception("channel restore failed for %s", old_id)
    store.set(f"snap:{guild.id}", snap)


async def restore_lost(guild, tries=3):
    """Restore everything an attacker removed. One run at a time per server, so nothing is made twice."""
    async with restore_locks[guild.id]:
        for attempt_no in range(tries):
            pending = lost[guild.id]
            snap = store.get(f"snap:{guild.id}", {"channels": {}, "roles": {}, "map": {}})
            done = snap["map"]
            pending["roles"] = {i for i in pending["roles"]
                                if guild.get_role(i) is None and guild.get_role(done.get(str(i), 0)) is None}
            pending["channels"] = {i for i in pending["channels"]
                                   if guild.get_channel(i) is None and guild.get_channel(done.get(str(i), 0)) is None}
            if not pending["roles"] and not pending["channels"]:
                return
            await restore_pass(guild, set(pending["roles"]), set(pending["channels"]))
            if attempt_no < tries - 1:
                await asyncio.sleep(3)


# ---------- bot ----------

async def get_prefix(bot, message):
    if not message.guild:
        return PREFIX
    prefixes = [store.config(message.guild.id)["prefix"]]
    own = store.get(f"self:{message.author.id}")
    if own:
        prefixes.append(own)
    prefixes.sort(key=len, reverse=True)
    return commands.when_mentioned_or(*prefixes)(bot, message)


class Ryouka(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=get_prefix, intents=intents, help_command=None,
            case_insensitive=True, allowed_mentions=discord.AllowedMentions.none(),
            allowed_contexts=app_commands.AppCommandContext(guild=True),
            activity=discord.Streaming(name=STREAM_NAME, url=STREAM_URL))
        self.strikes = defaultdict(deque)
        self.messages = defaultdict(deque)
        self.joins = defaultdict(deque)
        self.raid_until = {}
        self.incident = {}
        self.locks = defaultdict(asyncio.Lock)
        self.snipes = {}
        self.repeats = defaultdict(deque)
        self.muted = {}

    async def is_owner(self, user):
        # Anyone listed in OWNER_ID counts. Otherwise fall back to the Discord application owner or team.
        if user.id in OWNER_IDS:
            return True
        return await super().is_owner(user)

    async def setup_hook(self):
        await self.tree.sync()
        self.snapshot_loop.start()

    @tasks.loop(minutes=5)
    async def snapshot_loop(self):
        for guild in self.guilds:
            if time.monotonic() - self.incident.get(guild.id, -1e9) > 300:
                snapshot(guild)

    @snapshot_loop.before_loop
    async def before_snapshot(self):
        await self.wait_until_ready()


bot = Ryouka()


def trusted(guild, user_id):
    return user_id in (guild.owner_id, bot.user.id) or user_id in store.config(guild.id)["whitelist"]


@bot.check
async def guild_only(ctx):
    if ctx.guild is None:
        raise commands.NoPrivateMessage()
    return True


# ---------- anti nuke ----------

async def punish(guild, user_id, reason):
    cfg = store.config(guild.id)
    member = guild.get_member(user_id)
    if member is None:
        member = await attempt(guild.fetch_member(user_id))
    if member is None or member.bot or cfg["human_action"] == "ban":
        await attempt(guild.ban(discord.Object(user_id), reason=reason, delete_message_seconds=0))
        return "banned"
    roles = [r for r in member.roles if r.is_assignable() and r.permissions.value & DANGEROUS.value]
    await asyncio.gather(
        attempt(member.remove_roles(*roles, reason=reason)) if roles else asyncio.sleep(0),
        attempt(member.timeout(timedelta(days=1), reason=reason)))
    left = [r for r in member.roles if r.permissions.value & DANGEROUS.value and not r.is_assignable()]
    return "stripped and timed out" + (", but some roles are above mine" if left else "")


async def revert(guild, entry):
    A = discord.AuditLogAction
    target_id = getattr(entry.target, "id", None)
    snap = store.get(f"snap:{guild.id}", {"channels": {}, "roles": {}, "map": {}})
    action = entry.action
    if action is A.channel_delete:
        lost[guild.id]["channels"].add(target_id)
        await restore_lost(guild)
        return
    elif action is A.role_delete:
        lost[guild.id]["roles"].add(target_id)
        await restore_lost(guild)
        return
    elif action is A.channel_create:
        channel = guild.get_channel(target_id)
        if channel:
            await attempt(channel.delete(reason="Ryouka anti nuke"))
        fresh = store.get(f"snap:{guild.id}", snap)
        fresh["channels"].pop(str(target_id), None)
        store.set(f"snap:{guild.id}", fresh)
        return
    elif action is A.role_create:
        role = guild.get_role(target_id)
        if role and role.is_assignable():
            await attempt(role.delete(reason="Ryouka anti nuke"))
        fresh = store.get(f"snap:{guild.id}", snap)
        fresh["roles"].pop(str(target_id), None)
        store.set(f"snap:{guild.id}", fresh)
        return
    elif action is A.ban:
        await attempt(guild.unban(discord.Object(target_id), reason="Ryouka anti nuke"))
    elif action is A.webhook_create:
        for hook in await attempt(guild.webhooks()) or []:
            if hook.id == target_id:
                await attempt(hook.delete(reason="Ryouka anti nuke"))
    elif action is A.bot_add:
        await attempt(guild.ban(discord.Object(target_id), reason="Ryouka: unapproved bot"))
    elif action is A.role_update:
        role = guild.get_role(target_id)
        old = getattr(entry.before, "permissions", None)
        if role and old is not None and role.is_assignable():
            await attempt(role.edit(permissions=old, reason="Ryouka anti nuke"))
    elif action is A.member_role_update:
        member = guild.get_member(target_id)
        added = [guild.get_role(r.id) for r in getattr(entry.after, "roles", [])]
        added = [r for r in added if r and r.is_assignable() and r.permissions.value & DANGEROUS.value]
        if member and added:
            await attempt(member.remove_roles(*added, reason="Ryouka anti nuke"))
    elif action is A.guild_update and getattr(entry.before, "name", None):
        await attempt(guild.edit(name=entry.before.name, reason="Ryouka anti nuke"))
    store.set(f"snap:{guild.id}", snap)


INSTANT = {discord.AuditLogAction.bot_add, discord.AuditLogAction.role_update,
           discord.AuditLogAction.member_role_update}
flagged = {}  # (guild id, user id) -> time until which every hostile action is undone at once


async def safe_revert(guild, entry):
    try:
        await revert(guild, entry)
    except Exception:
        log.exception("revert failed for %s", entry.action)


def is_hostile(entry):
    A = discord.AuditLogAction
    if entry.action in (A.channel_delete, A.channel_create, A.role_delete, A.role_create,
                        A.ban, A.kick, A.member_prune, A.webhook_create, A.bot_add):
        return True
    if entry.action is A.role_update:
        new = getattr(entry.after, "permissions", None)
        old = getattr(entry.before, "permissions", None)
        return new is not None and old is not None and bool(new.value & ~old.value & DANGEROUS.value)
    if entry.action is A.member_role_update:
        roles = [entry.guild.get_role(r.id) for r in getattr(entry.after, "roles", [])]
        return any(r and r.permissions.value & DANGEROUS.value for r in roles)
    return entry.action is A.guild_update and getattr(entry.before, "name", None) is not None


@bot.event
async def on_audit_log_entry_create(entry):
    guild = entry.guild
    actor = entry.user_id
    cfg = store.config(guild.id)
    if actor is None or not cfg["antinuke"]:
        return
    if trusted(guild, actor):
        if entry.action in (discord.AuditLogAction.channel_delete, discord.AuditLogAction.role_delete):
            snap = store.get(f"snap:{guild.id}")
            if snap:
                kind = "channels" if entry.action is discord.AuditLogAction.channel_delete else "roles"
                snap[kind].pop(str(entry.target.id), None)
                store.set(f"snap:{guild.id}", snap)
                lost[guild.id][kind].discard(entry.target.id)
        return
    if not is_hostile(entry):
        return
    if entry.action is discord.AuditLogAction.channel_delete:
        lost[guild.id]["channels"].add(entry.target.id)
    elif entry.action is discord.AuditLogAction.role_delete:
        lost[guild.id]["roles"].add(entry.target.id)
    key, now = (guild.id, actor), time.monotonic()
    bucket = bot.strikes[key]
    count = hit(bucket, cfg["nuke_window"], entry)
    if entry.action in INSTANT:
        count = max(count, cfg["nuke_limit"])
    caught = flagged.get(key, 0) > now
    if caught:
        # Already caught: undo everything they do from now on, immediately.
        await safe_revert(guild, entry)
        return
    if count < cfg["nuke_limit"]:
        return
    flagged[key] = now + 900
    bot.incident[guild.id] = now
    async with bot.locks[guild.id]:
        pending = [item for _, item in bucket if item is not None]
        for i, (stamp, _) in enumerate(bucket):
            bucket[i] = (stamp, None)
        # Stop the attacker and clean up at the same time.
        done = await asyncio.gather(punish(guild, actor, f"Ryouka anti nuke: {entry.action.name}"),
                                    *(safe_revert(guild, item) for item in pending))
        result = done[0]
    await send_log(guild, "Anti Nuke", f"Actor: <@{actor}> ({actor})",
                   f"Trigger: {entry.action.name}", f"Result: {result}")
    await asyncio.sleep(5)
    await restore_lost(guild)


@bot.event
async def on_guild_channel_delete(channel):
    snap = store.get(f"snap:{channel.guild.id}")
    if snap is not None and str(channel.id) not in snap["channels"]:
        snap["channels"][str(channel.id)] = dump_channel(channel)
        store.set(f"snap:{channel.guild.id}", snap)


@bot.event
async def on_guild_join(guild):
    snapshot(guild)
    me = guild.me
    channel = guild.system_channel
    if channel is None or not channel.permissions_for(me).send_messages:
        channel = next((c for c in guild.text_channels if c.permissions_for(me).send_messages), None)
    if channel is not None:
        await attempt(channel.send(view=HelpView(store.config(guild.id)["prefix"]), files=banner_args()))


@bot.event
async def on_ready():
    log.info("online as %s in %s servers", bot.user, len(bot.guilds))
    if not OWNER_IDS:
        log.warning("OWNER_ID is not set in .env. Only the Discord application owner can use owner commands")


# ---------- anti raid, spam, automod ----------

@bot.event
async def on_member_join(member):
    guild = member.guild
    cfg = store.config(guild.id)
    jailed = store.get(f"jail:{guild.id}", {})
    if str(member.id) in jailed:
        role = discord.utils.get(guild.roles, name="Jailed")
        if role:
            await attempt(member.add_roles(role, reason="Ryouka: rejoin while jailed"))
    if member.bot:
        return
    reason = None
    age = (discord.utils.utcnow() - member.created_at).days
    if cfg["min_age_days"] and age < cfg["min_age_days"]:
        reason = f"account is {age} days old"
    targets = [member]
    if cfg["antiraid"]:
        bucket = bot.joins[guild.id]
        count = hit(bucket, cfg["raid_window"], member)
        now = time.monotonic()
        if count >= cfg["raid_joins"] and now > bot.raid_until.get(guild.id, 0):
            await_log = True
            bot.raid_until[guild.id] = now + 300
        else:
            await_log = False
        if now < bot.raid_until.get(guild.id, 0):
            bot.raid_until[guild.id] = now + 300
            # Also remove the accounts that joined before the limit was reached.
            targets = [m for _, m in bucket if m is not None] or [member]
            for i, (stamp, _) in enumerate(bucket):
                bucket[i] = (stamp, None)
            reason = "join during raid"
        if await_log:
            await alert(guild, "Anti Raid", "Raid mode is on. New joins are removed until 5 quiet minutes pass")
    if not reason:
        return
    text = f"Ryouka: {reason}"
    for target in targets:
        try:
            if cfg["raid_action"] == "ban":
                await target.ban(reason=text)
            elif cfg["raid_action"] == "timeout":
                await target.timeout(timedelta(hours=1), reason=text)
            else:
                await target.kick(reason=text)
            await alert(guild, "Join Blocked", f"{target} ({target.id}): {reason}")
        except discord.HTTPException as exc:
            await alert(guild, "Anti Raid Failed", f"{target}: {exc.text}. Check my permissions and role position")


async def alert(guild, title, *lines):
    """Write to the log channel, or the system channel when none is set."""
    channel = guild.get_channel(store.config(guild.id)["log"] or 0) or guild.system_channel
    if channel:
        await attempt(say(channel, title, *lines))


async def stop_spam(message, batch):
    guild, member = message.guild, message.author
    cfg = store.config(guild.id)
    key = (guild.id, member.id)
    bot.muted[key] = time.monotonic() + 10
    bot.messages.pop(key, None)
    bot.repeats.pop(key, None)
    try:
        if member.bot:
            await member.kick(reason="Ryouka: bot spam")
            result = "kicked"
        else:
            await member.timeout(timedelta(seconds=cfg["spam_timeout"]), reason="Ryouka: spam")
            result = f"timed out for {cfg['spam_timeout']}s"
    except discord.HTTPException as exc:
        result = f"not punished ({exc.text}). Move my role higher and give me Timeout Members"
    for channel in {m.channel for m in batch}:
        await attempt(channel.delete_messages([m for m in batch if m.channel == channel][-100:]))
    await attempt(say(message.channel, "Anti Spam", f"{member.mention} {result}"))
    await send_log(guild, "Anti Spam", f"{member} {result}")


async def moderate(message, new=True):
    """Return True when the message was removed."""
    member, cfg = message.author, store.config(message.guild.id)
    if not isinstance(member, discord.Member) or trusted(message.guild, member.id):
        return False
    if member.guild_permissions.manage_messages:
        return False
    text = message.content
    reason = None
    if cfg["antiinvite"] and INVITE_RE.search(text):
        reason = "invite link"
    elif cfg["antilink"] and LINK_RE.search(text):
        reason = "link"
    elif cfg["antimention"] and (message.mention_everyone or
                                 len(message.raw_mentions) + len(message.raw_role_mentions) > cfg["mention_limit"]):
        reason = "mass mention"
    elif cfg["antizalgo"] and is_zalgo(text):
        reason = "zalgo text"
    key = (message.guild.id, member.id)
    if cfg["antispam"] and new:
        if time.monotonic() < bot.muted.get(key, 0):
            await attempt(message.delete())
            return True
        count = hit(bot.messages[key], cfg["spam_window"], message)
        hit(bot.repeats[key], 30, message)
        same = [m for _, m in bot.repeats[key] if text and m.content == text]
        if count >= cfg["spam_count"]:
            await stop_spam(message, [m for _, m in bot.messages[key]])
            return True
        if len(same) >= 4:
            await stop_spam(message, same)
            return True
    if reason:
        await attempt(message.delete())
        await send_log(message.guild, "Auto Mod", f"Removed message from {member}: {reason}")
        return True
    return False


@bot.event
async def on_message(message):
    if message.guild is None or message.author.id == bot.user.id:
        return
    if message.webhook_id:
        cfg = store.config(message.guild.id)
        if cfg["antispam"] and not message.application_id:
            bucket = bot.messages[(message.guild.id, message.webhook_id)]
            if hit(bucket, cfg["spam_window"], message) >= cfg["spam_count"] + 3:
                batch = [m for _, m in bucket]
                bucket.clear()
                await attempt(message.channel.delete_messages(batch[-100:]))
                for hook in await attempt(message.channel.webhooks()) or []:
                    if hook.id == message.webhook_id:
                        await attempt(hook.delete(reason="Ryouka: webhook spam"))
                await send_log(message.guild, "Anti Spam", "Removed a spamming webhook")
        return
    if await moderate(message) or message.author.bot:
        return
    bot.dispatch("clean_message", message)
    afk = store.get(f"afk:{message.guild.id}", {})
    if afk.pop(str(message.author.id), None) is not None:
        store.set(f"afk:{message.guild.id}", afk)
        await attempt(say(message.channel, "Welcome Back", "Your AFK status is removed"))
    for user in message.mentions[:3]:
        if str(user.id) in afk:
            await attempt(say(message.channel, "AFK", f"{user.display_name} is AFK", f"{ARROW} Reason : {afk[str(user.id)]}"))
    await bot.process_commands(message)


@bot.event
async def on_message_edit(before, after):
    if after.guild and before.content != after.content and after.author.id != bot.user.id:
        await moderate(after, new=False)


@bot.event
async def on_message_delete(message):
    if message.guild and not message.author.bot and message.content:
        bot.snipes[message.channel.id] = (str(message.author), message.content[:1000])


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    cause = error
    while getattr(cause, "original", None):
        cause = cause.original
    if isinstance(cause, commands.NotOwner):
        text = "Only the bot owner can use this command"
    elif isinstance(cause, discord.Forbidden):
        text = "I lack permission, or the target's role is above mine"
    elif isinstance(cause, (commands.UserInputError, commands.CheckFailure, app_commands.CheckFailure)):
        text = str(cause)
    else:
        log.error("command %s failed", ctx.command, exc_info=error)
        text = "The command failed. Check the console log"
    await attempt(say(ctx, "Error", text, error=True, ephemeral=True))


# ---------- checks ----------

def needs(**perms):
    def wrap(func):
        func = commands.has_guild_permissions(**perms)(func)
        return app_commands.default_permissions(**perms)(func)
    return wrap


def server_owner():
    async def predicate(ctx):
        if ctx.author.id != ctx.guild.owner_id:
            raise commands.CheckFailure("Only the server owner can use this")
        return True
    return commands.check(predicate)


def check_target(ctx, member):
    if member.id in (ctx.author.id, ctx.guild.owner_id, bot.user.id):
        raise commands.CheckFailure("You cannot target that member")
    if ctx.author.id != ctx.guild.owner_id and member.top_role >= ctx.author.top_role:
        raise commands.CheckFailure("That member's role is not below yours")


def check_role(ctx, role):
    if not role.is_assignable():
        raise commands.CheckFailure("I cannot manage that role")
    if ctx.author.id != ctx.guild.owner_id and role >= ctx.author.top_role:
        raise commands.CheckFailure("That role is not below yours")


# ---------- help ----------

CATEGORIES = {
    "Security": ["antinuke", "restore", "whitelist", "antispam", "antiraid", "automod", "logchannel"],
    "Moderation": ["ban", "unban", "kick", "timeout", "untimeout", "purge", "jail", "unjail",
                   "role", "unrole", "nick"],
    "Channel": ["lock", "unlock", "slow", "unslow"],
    "Music": [],
    "Voice": ["vmute", "vunmute", "deafen", "undeafen", "drag"],
    "Welcome": ["welcome", "leave", "boost"],
    "Utility": ["help", "say", "announce", "ping", "afk", "snipe", "clearsnipe", "serverinfo", "userinfo",
                "avatar", "instagram", "steal"],
    "Customize": ["prefix", "selfprefix", "botprofile"],
}


PER_PAGE = 15



def catalog():
    groups = {name: [] for name in CATEGORIES}
    lookup = {n: c for c, names in CATEGORIES.items() for n in names}
    for cmd in sorted(bot.walk_commands(), key=lambda c: c.qualified_name):
        root = cmd.root_parent or cmd
        category = cmd.extras.get("category") or lookup.get(root.name, "Utility")
        groups.setdefault(category, []).append(cmd)
    return {k: v for k, v in groups.items() if v}


def banner_args():
    return [discord.File(BANNER_FILE, "banner.gif")] if os.path.isfile(BANNER_FILE) else []


def entry(prefix, cmd):
    """Just the command name, normal size. No usage arguments and no description."""
    return f"{ARROW} `{prefix}{cmd.qualified_name}`"


class CategorySelect(ui.Select):
    def __init__(self, prefix):
        super().__init__(placeholder="Select a category...",
                         options=[discord.SelectOption(label=n, description=f"{len(c)} commands")
                                  for n, c in catalog().items()][:25])
        self.prefix = prefix

    async def callback(self, interaction):
        await interaction.response.edit_message(
            view=HelpView(self.prefix, self.values[0]), attachments=banner_args())


class PageButton(ui.Button):
    def __init__(self, label, prefix, category, page, disabled):
        super().__init__(label=label, style=discord.ButtonStyle.secondary, disabled=disabled)
        self.target = (prefix, category, page)

    async def callback(self, interaction):
        await interaction.response.edit_message(view=HelpView(*self.target), attachments=banner_args())


class HelpView(ui.LayoutView):
    def __init__(self, prefix, category="Security", page=0):
        super().__init__(timeout=300)
        groups = catalog()
        items = groups[category]
        pages = (len(items) - 1) // PER_PAGE + 1
        lines = "\n".join(entry(prefix, c) for c in items[page * PER_PAGE:(page + 1) * PER_PAGE])
        total = sum(map(len, groups.values()))
        banner = "attachment://banner.gif" if os.path.isfile(BANNER_FILE) else BANNER_URL
        self.add_item(ui.Container(
            ui.MediaGallery(discord.MediaGalleryItem(banner)),
            ui.Section(f"## {CYAN} Ryouka Help\nPrefix `{prefix}`\n{total} commands",
                       accessory=ui.Thumbnail(bot.user.display_avatar.url)),
            ui.Separator(),
            ui.TextDisplay(f"### {CYAN} {category} ({page + 1}/{pages})\n{lines}"[:3500]),
            ui.ActionRow(CategorySelect(prefix)),
            ui.ActionRow(PageButton("Back", prefix, category, page - 1, page == 0),
                         PageButton("Next", prefix, category, page + 1, page >= pages - 1)),
            accent_colour=COLOUR))


@bot.hybrid_command(name="help", description="Show every command with how to use it")
async def help_(ctx):
    await ctx.send(view=HelpView(store.config(ctx.guild.id)["prefix"]), files=banner_args())


# ---------- security settings ----------

LABELS = {
    "antinuke": "Anti nuke", "nuke_limit": "Actions allowed", "nuke_window": "Within seconds",
    "human_action": "Action on humans", "antispam": "Anti spam", "spam_count": "Messages allowed",
    "spam_window": "Within seconds", "spam_timeout": "Timeout seconds", "antiraid": "Anti raid",
    "raid_joins": "Joins allowed", "raid_window": "Within seconds", "raid_action": "Action on raiders",
    "min_age_days": "Minimum account age (days)", "antilink": "Block links", "antiinvite": "Block invites",
    "antimention": "Block mass mentions", "antizalgo": "Block zalgo text",
}


async def show(ctx, *keys):
    cfg = store.config(ctx.guild.id)
    await say(ctx, "Settings", *[f"{LABELS.get(k, k)}: `{cfg[k]}`" for k in keys])


@bot.hybrid_group(fallback="status", description="Show anti nuke status and settings")
@needs(administrator=True)
async def antinuke(ctx):
    await show(ctx, "antinuke", "nuke_limit", "nuke_window", "human_action")


@antinuke.command(description="Turn anti nuke on (server owner only)")
@server_owner()
async def enable(ctx):
    missing = [p for p in ("view_audit_log", "ban_members", "manage_roles", "manage_channels",
                           "manage_webhooks", "moderate_members") if not getattr(ctx.me.guild_permissions, p)]
    if missing:
        raise commands.CheckFailure("I am missing: " + ", ".join(missing))
    snapshot(ctx.guild)
    store.update(ctx.guild.id, antinuke=True)
    await say(ctx, "Anti Nuke", "Enabled. Whitelist your trusted staff and bots",
              "Keep my role at the top of the role list")


@bot.hybrid_command(description="Bring back every deleted channel and role from the saved copy")
@server_owner()
async def restore(ctx):
    await ctx.defer()
    roles, channels = missing_from_snapshot(ctx.guild)
    if not roles and not channels:
        return await say(ctx, "Restore", "Nothing is missing")
    async with restore_locks[ctx.guild.id]:
        await restore_pass(ctx.guild, roles, channels)
    left_roles, left_channels = missing_from_snapshot(ctx.guild)
    await say(ctx, "Restore", f"Channels brought back: {len(channels) - len(left_channels)} of {len(channels)}",
              f"Roles brought back: {len(roles) - len(left_roles)} of {len(roles)}")


@antinuke.command(description="Turn anti nuke off (server owner only)")
@server_owner()
async def disable(ctx):
    store.update(ctx.guild.id, antinuke=False)
    await say(ctx, "Anti Nuke", "Disabled")


@antinuke.command(name="set", description="Set how many actions in how many seconds trigger it")
@server_owner()
async def antinuke_set(ctx, limit: commands.Range[int, 1, 20], seconds: commands.Range[int, 1, 600],
                       human_action: str = "strip"):
    if human_action.lower() not in ("strip", "ban"):
        raise commands.BadArgument("human_action must be strip or ban")
    store.update(ctx.guild.id, nuke_limit=limit, nuke_window=seconds, human_action=human_action.lower())
    await show(ctx, "nuke_limit", "nuke_window", "human_action")


@bot.hybrid_group(fallback="list", description="Show the users and bots anti nuke ignores")
@server_owner()
async def whitelist(ctx):
    ids = store.config(ctx.guild.id)["whitelist"]
    await say(ctx, "Whitelist", *([f"<@{i}>" for i in ids] or ["Empty"]))


@whitelist.command(description="Add a user or bot to the trusted list")
@server_owner()
async def add(ctx, user: discord.User):
    ids = set(store.config(ctx.guild.id)["whitelist"]) | {user.id}
    store.update(ctx.guild.id, whitelist=list(ids))
    await say(ctx, "Whitelist", f"Added {user}")


@whitelist.command(description="Remove a user or bot from the trusted list")
@server_owner()
async def remove(ctx, user: discord.User):
    ids = set(store.config(ctx.guild.id)["whitelist"]) - {user.id}
    store.update(ctx.guild.id, whitelist=list(ids))
    await say(ctx, "Whitelist", f"Removed {user}")


@bot.hybrid_command(description="Set how many messages count as spam and the timeout")
@needs(administrator=True)
async def antispam(ctx, enabled: bool = True, messages: commands.Range[int, 3, 30] = 6,
                   seconds: commands.Range[int, 2, 60] = 5,
                   timeout_seconds: commands.Range[int, 10, 2419200] = 120):
    store.update(ctx.guild.id, antispam=enabled, spam_count=messages, spam_window=seconds,
                 spam_timeout=timeout_seconds)
    await show(ctx, "antispam", "spam_count", "spam_window", "spam_timeout")


@bot.hybrid_command(description="Set how many joins count as a raid and what happens")
@needs(administrator=True)
async def antiraid(ctx, enabled: bool = True, joins: commands.Range[int, 3, 100] = 8,
                   seconds: commands.Range[int, 3, 120] = 10, action: str = "kick",
                   min_account_days: commands.Range[int, 0, 365] = 0):
    if action.lower() not in ("kick", "ban", "timeout"):
        raise commands.BadArgument("action must be kick, ban or timeout")
    store.update(ctx.guild.id, antiraid=enabled, raid_joins=joins, raid_window=seconds,
                 raid_action=action.lower(), min_age_days=min_account_days)
    if not enabled:
        bot.raid_until.pop(ctx.guild.id, None)
    await show(ctx, "antiraid", "raid_joins", "raid_window", "raid_action", "min_age_days")


@bot.hybrid_command(description="Turn link, invite, mention and zalgo filters on or off")
@needs(administrator=True)
async def automod(ctx, feature: str = "status", enabled: bool = True):
    keys = ("antilink", "antiinvite", "antimention", "antizalgo")
    if feature.lower() in keys:
        store.update(ctx.guild.id, **{feature.lower(): enabled})
    elif feature.lower() != "status":
        raise commands.BadArgument("feature must be one of: " + ", ".join(keys))
    await show(ctx, *keys)


@bot.hybrid_command(description="Choose the channel where security logs go")
@needs(administrator=True)
async def logchannel(ctx, channel: discord.TextChannel):
    store.update(ctx.guild.id, log=channel.id)
    await say(ctx, "Logs", f"Security logs go to {channel.mention}")


# ---------- moderation ----------

def mod_embed(title, user, mod, reason, colour=0xED4245, extra=None):
    embed = discord.Embed(title=title, colour=colour, timestamp=discord.utils.utcnow())
    embed.set_thumbnail(url=user.display_avatar.url)
    embed.add_field(name="User", value=f"{user.mention}\n`{user.id}`", inline=True)
    embed.add_field(name="Moderator", value=f"{mod.mention}\n`{mod.id}`", inline=True)
    for name, value in (extra or {}).items():
        embed.add_field(name=name, value=value, inline=True)
    embed.add_field(name="Reason", value=reason[:1000] or "No reason provided", inline=False)
    return embed


async def tell_user(user, guild, title, reason, extra=""):
    """Send the person a DM with the reason. Ignore it when their DMs are closed."""
    embed = discord.Embed(title=f"{title} in {guild.name}", colour=0xED4245)
    embed.add_field(name="Reason", value=reason[:1000] or "No reason provided", inline=False)
    if extra:
        embed.add_field(name="Info", value=extra, inline=False)
    try:
        await user.send(embed=embed)
    except discord.HTTPException:
        pass


@bot.hybrid_command(description="Ban a user and show the reason")
@needs(ban_members=True)
async def ban(ctx, user: discord.User, *, reason: str = "No reason provided"):
    member = ctx.guild.get_member(user.id)
    if member:
        check_target(ctx, member)
    await tell_user(user, ctx.guild, "You were banned", reason)
    await ctx.guild.ban(user, reason=f"{ctx.author}: {reason}"[:512], delete_message_seconds=0)
    await ctx.send(embed=mod_embed("Member Banned", user, ctx.author, reason))


@bot.hybrid_command(description="Unban a user by ID or name")
@needs(ban_members=True)
async def unban(ctx, user: discord.User, *, reason: str = "No reason provided"):
    await ctx.guild.unban(user, reason=f"{ctx.author}: {reason}"[:512])
    await ctx.send(embed=mod_embed("Member Unbanned", user, ctx.author, reason, colour=0x57F287))


@bot.hybrid_command(description="Kick a member and show the reason")
@needs(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason: str = "No reason provided"):
    check_target(ctx, member)
    await tell_user(member, ctx.guild, "You were kicked", reason)
    await member.kick(reason=f"{ctx.author}: {reason}"[:512])
    await ctx.send(embed=mod_embed("Member Kicked", member, ctx.author, reason, colour=0xFEE75C))


@bot.hybrid_command(name="timeout", description="Mute a member for a number of minutes")
@needs(moderate_members=True)
async def timeout_(ctx, member: discord.Member, minutes: commands.Range[int, 1, 40320] = 2,
                   *, reason: str = "No reason"):
    check_target(ctx, member)
    await member.timeout(timedelta(minutes=minutes), reason=f"{ctx.author}: {reason}"[:512])
    await say(ctx, "Timed Out", f"{member} for {minutes} minutes")


@bot.hybrid_command(description="End a member's timeout early")
@needs(moderate_members=True)
async def untimeout(ctx, member: discord.Member):
    check_target(ctx, member)
    await member.timeout(None, reason=str(ctx.author))
    await say(ctx, "Timeout Removed", str(member))


@bot.hybrid_command(description="Delete the last messages in this channel")
@needs(manage_messages=True)
async def purge(ctx, amount: commands.Range[int, 1, 500]):
    await ctx.defer(ephemeral=True)
    before = None if ctx.interaction else ctx.message
    deleted = await ctx.channel.purge(limit=amount, before=before)
    if not ctx.interaction:
        await attempt(ctx.message.delete())
    await say(ctx, "Purge", f"Deleted {len(deleted)} messages",
              ephemeral=True, delete_after=None if ctx.interaction else 5)


@bot.hybrid_command(description="Take away a member's roles and hide the server")
@needs(manage_roles=True)
async def jail(ctx, member: discord.Member):
    check_target(ctx, member)
    await ctx.defer()
    role = discord.utils.get(ctx.guild.roles, name="Jailed")
    if role is None:
        role = await ctx.guild.create_role(name="Jailed", reason="Ryouka jail")
    for channel in ctx.guild.channels:
        if channel.overwrites_for(role).view_channel is not False:
            await attempt(channel.set_permissions(role, view_channel=False))
    removed = [r for r in member.roles if r.is_assignable()]
    jailed = store.get(f"jail:{ctx.guild.id}", {})
    if str(member.id) in jailed:
        raise commands.CheckFailure("That member is already jailed")
    jailed[str(member.id)] = [r.id for r in removed if r != role]
    store.set(f"jail:{ctx.guild.id}", jailed)
    kept = [r for r in member.roles if not r.is_default() and not r.is_assignable()]
    await member.edit(roles=kept + [role], reason=f"Jailed by {ctx.author}")
    await say(ctx, "Jailed", str(member))


@bot.hybrid_command(description="Give a jailed member their roles back")
@needs(manage_roles=True)
async def unjail(ctx, member: discord.Member):
    check_target(ctx, member)
    jailed = store.get(f"jail:{ctx.guild.id}", {})
    if str(member.id) not in jailed:
        raise commands.CheckFailure("That member is not jailed")
    roles = [ctx.guild.get_role(i) for i in jailed[str(member.id)]]
    roles = [r for r in roles if r and r.is_assignable()]
    kept = [r for r in member.roles if not r.is_default() and r.name != "Jailed" and r not in roles]
    await member.edit(roles=kept + roles, reason=f"Released by {ctx.author}")
    del jailed[str(member.id)]
    store.set(f"jail:{ctx.guild.id}", jailed)
    await say(ctx, "Released", str(member))


@bot.hybrid_command(description="Give a role to a member")
@needs(manage_roles=True)
async def role(ctx, member: discord.Member, *, target: discord.Role):
    check_role(ctx, target)
    await member.add_roles(target, reason=str(ctx.author))
    await say(ctx, "Role Added", f"{target.name} to {member}")


@bot.hybrid_command(description="Take a role from a member")
@needs(manage_roles=True)
async def unrole(ctx, member: discord.Member, *, target: discord.Role):
    check_role(ctx, target)
    await member.remove_roles(target, reason=str(ctx.author))
    await say(ctx, "Role Removed", f"{target.name} from {member}")


@bot.hybrid_command(description="Change a member's nickname")
@needs(manage_nicknames=True)
async def nick(ctx, member: discord.Member, *, name: str):
    check_target(ctx, member)
    await member.edit(nick=name[:32])
    await say(ctx, "Nickname", f"{member} is now {name[:32]}")


async def set_send(ctx, value):
    overwrite = ctx.channel.overwrites_for(ctx.guild.default_role)
    overwrite.send_messages = value
    await ctx.channel.set_permissions(ctx.guild.default_role, overwrite=overwrite, reason=str(ctx.author))
    await say(ctx, "Channel", "Locked" if value is False else "Unlocked")


@bot.hybrid_command(description="Stop everyone from sending messages here")
@needs(manage_channels=True)
async def lock(ctx):
    await set_send(ctx, False)


@bot.hybrid_command(description="Let everyone send messages here again")
@needs(manage_channels=True)
async def unlock(ctx):
    await set_send(ctx, None)


@bot.hybrid_command(description="Set slowmode in seconds for this channel")
@needs(manage_channels=True)
async def slow(ctx, seconds: commands.Range[int, 1, 21600]):
    await ctx.channel.edit(slowmode_delay=seconds)
    await say(ctx, "Slowmode", f"{seconds}s")


@bot.hybrid_command(description="Turn slowmode off in this channel")
@needs(manage_channels=True)
async def unslow(ctx):
    await ctx.channel.edit(slowmode_delay=0)
    await say(ctx, "Slowmode", "Off")


# ---------- voice ----------

async def voice_edit(ctx, member, label, **changes):
    check_target(ctx, member)
    if not member.voice:
        raise commands.CheckFailure("That member is not in voice")
    await member.edit(reason=str(ctx.author), **changes)
    await say(ctx, "Voice", f"{label}: {member}")


@bot.hybrid_command(description="Mute a member in voice")
@needs(mute_members=True)
async def vmute(ctx, member: discord.Member):
    await voice_edit(ctx, member, "Muted", mute=True)


@bot.hybrid_command(description="Unmute a member in voice")
@needs(mute_members=True)
async def vunmute(ctx, member: discord.Member):
    await voice_edit(ctx, member, "Unmuted", mute=False)


@bot.hybrid_command(description="Deafen a member in voice")
@needs(deafen_members=True)
async def deafen(ctx, member: discord.Member):
    await voice_edit(ctx, member, "Deafened", deafen=True)


@bot.hybrid_command(description="Undeafen a member in voice")
@needs(deafen_members=True)
async def undeafen(ctx, member: discord.Member):
    await voice_edit(ctx, member, "Undeafened", deafen=False)


@bot.hybrid_command(description="Pull a member into your voice channel")
@needs(move_members=True)
async def drag(ctx, member: discord.Member):
    if not ctx.author.voice:
        raise commands.CheckFailure("Join a voice channel first")
    await voice_edit(ctx, member, "Moved", voice_channel=ctx.author.voice.channel)


# ---------- say / announce ----------

async def post_embed(ctx, channel, text, title=None):
    embed = discord.Embed(title=title, description=text[:4000], colour=COLOUR)
    await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    if ctx.interaction:
        await say(ctx, "Sent", f"Posted in {channel.mention}", ephemeral=True)
    else:
        await attempt(ctx.message.delete())


@bot.hybrid_command(name="say", description="Make the bot post an embed in this channel")
@needs(manage_messages=True)
async def say_(ctx, *, message: str):
    await post_embed(ctx, ctx.channel, message)


@bot.hybrid_command(description="Post an announcement embed in a channel")
@needs(manage_guild=True)
async def announce(ctx, channel: discord.TextChannel, *, message: str):
    await post_embed(ctx, channel, message, title="Announcement")


# ---------- utility ----------

@bot.hybrid_command(description="Show the bot ping")
async def ping(ctx):
    await say(ctx, "Ping", f"{round(bot.latency * 1000)} ms")


@bot.hybrid_command(description="afk")
async def afk(ctx, *, reason: str = "AFK"):
    data = store.get(f"afk:{ctx.guild.id}", {})
    data[str(ctx.author.id)] = reason[:200]
    store.set(f"afk:{ctx.guild.id}", data)
    await say(ctx, "AFK", f"{ARROW} Reason : {reason[:200]}")


@bot.hybrid_command(description="Show the last deleted message in this channel")
@needs(manage_messages=True)
async def snipe(ctx):
    item = bot.snipes.get(ctx.channel.id)
    await say(ctx, "Snipe", *([item[0], item[1]] if item else ["Nothing to show"]))


@bot.hybrid_command(description="Remove the saved deleted message")
@needs(manage_messages=True)
async def clearsnipe(ctx):
    bot.snipes.pop(ctx.channel.id, None)
    await say(ctx, "Snipe", "Cleared")


def profile(title, thumb, banner, head, *blocks):
    items = [ui.MediaGallery(discord.MediaGalleryItem(banner))] if banner else []
    text = f"## {title}\n{head}"[:1000]
    items.append(ui.Section(text, accessory=ui.Thumbnail(thumb)) if thumb else ui.TextDisplay(text))
    for block in blocks:
        items += [ui.Separator(), ui.TextDisplay(block[:1000])]
    view = ui.LayoutView(timeout=180)
    view.add_item(ui.Container(*items, accent_colour=COLOUR))
    return view


def stamp(date):
    return f"{discord.utils.format_dt(date, 'D')} ({discord.utils.format_dt(date, 'R')})" if date else "Unknown"


def titled(names):
    return ", ".join(n.replace("_", " ").title() for n in names)


@bot.hybrid_command(description="Show server details")
async def serverinfo(ctx):
    g = ctx.guild
    bots = sum(x.bot for x in g.members)
    roles = [r.mention for r in reversed(g.roles) if not r.is_default()]
    features = titled(g.features[:8])
    view = profile(
        g.name, g.icon.url if g.icon else None, g.banner.url if g.banner else None,
        g.description or f"ID `{g.id}`",
        f"**Owner** <@{g.owner_id}>\n**Created** {stamp(g.created_at)}\n"
        f"**Verification** {g.verification_level.name.title()}\n"
        f"**2FA for mods** {'On' if g.mfa_level.value else 'Off'}",
        f"**Members** {g.member_count} ({g.member_count - bots} humans, {bots} bots)\n"
        f"**Channels** {len(g.text_channels)} text, {len(g.voice_channels)} voice, {len(g.categories)} categories\n"
        f"**Roles** {len(roles)}\n**Emojis** {len(g.emojis)}/{g.emoji_limit}\n**Stickers** {len(g.stickers)}",
        f"**Boost level** {g.premium_tier}\n**Boosts** {g.premium_subscription_count}\n"
        f"**Boosters** {len(g.premium_subscribers)}" + (f"\n**Features** {features}" if features else ""),
        f"**Top roles**\n{' '.join(roles[:10]) or 'None'}" + (f" +{len(roles) - 10} more" if len(roles) > 10 else ""))
    await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())


@bot.hybrid_command(description="Show details about a member")
async def userinfo(ctx, member: discord.Member = None):
    await ctx.defer()
    m = member or ctx.author
    user = await attempt(bot.fetch_user(m.id))
    banner = user.banner.url if user and user.banner else None
    order = sorted(ctx.guild.members, key=lambda x: x.joined_at or x.created_at)
    position = order.index(m) + 1 if m in order else None
    roles = [r.mention for r in reversed(m.roles) if not r.is_default()]
    perms = ["Administrator"] if m.guild_permissions.administrator else [
        p for p, v in DANGEROUS if v and getattr(m.guild_permissions, p)]
    badges = titled(f for f, v in m.public_flags if v)
    server = [f"**Nickname** {m.nick or 'None'}", f"**Joined** {stamp(m.joined_at)}"]
    if position:
        server.append(f"**Join position** {position} of {len(order)}")
    server.append(f"**Top role** {m.top_role.mention if not m.top_role.is_default() else 'None'}")
    if m.premium_since:
        server.append(f"**Boosting since** {stamp(m.premium_since)}")
    if m.is_timed_out():
        server.append(f"**Timed out until** {stamp(m.timed_out_until)}")
    if m.voice and m.voice.channel:
        server.append(f"**Voice** {m.voice.channel.mention}")
    blocks = [
        f"**Username** {m}\n**ID** `{m.id}`\n**Created** {stamp(m.created_at)}\n"
        f"**Bot** {'Yes' if m.bot else 'No'}" + (f"\n**Badges** {badges}" if badges else ""),
        "\n".join(server),
        f"**Roles ({len(roles)})**\n{' '.join(roles[:15]) or 'None'}" + (f" +{len(roles) - 15} more" if len(roles) > 15 else "")]
    if perms:
        blocks.append(f"**Key permissions**\n{titled(perms)}")
    await ctx.send(view=profile(m.display_name, m.display_avatar.url, banner, m.mention, *blocks),
                   allowed_mentions=discord.AllowedMentions.none())


@bot.hybrid_command(description="Show a member's avatar")
async def avatar(ctx, user: discord.User = None):
    u = user or ctx.author
    view = ui.LayoutView()
    view.add_item(ui.Container(ui.TextDisplay(f"## {u.display_name}"), ui.MediaGallery(
        discord.MediaGalleryItem(u.display_avatar.url)), accent_colour=COLOUR))
    await ctx.send(view=view)


@bot.hybrid_command(description="Look up an Instagram profile")
async def instagram(ctx, username: str):
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        raise commands.BadArgument("Invalid Instagram username")
    view = ui.LayoutView()
    view.add_item(ui.Container(ui.TextDisplay(
        f"## {INSTA} Instagram\nhttps://instagram.com/{username}"), accent_colour=COLOUR))
    await ctx.send(view=view)


# ---------- steal emojis and stickers ----------

EMOJI_RE = re.compile(r"<(a?):([A-Za-z0-9_]{2,32}):(\d{15,20})>")
STEAL_MAX = 10


async def replied_message(ctx):
    ref = ctx.message.reference
    if ref is None:
        return None
    if isinstance(ref.resolved, discord.Message):
        return ref.resolved
    if ref.message_id:
        return await attempt(ctx.channel.fetch_message(ref.message_id))
    return None


def why(exc):
    return str(getattr(exc, "text", None) or exc)[:150]


@bot.command(aliases=["stealemoji", "stealsticker"],
             description="Steal an emoji or sticker. Send the emoji, or reply to a message that has it")
@needs(manage_expressions=True)
async def steal(ctx, *, emojis: str = ""):
    replied = await replied_message(ctx)
    extra = replied.content if replied else ""
    found, seen = [], set()
    for animated, name, eid in EMOJI_RE.findall(f"{emojis} {extra}"):
        if eid not in seen:
            seen.add(eid)
            found.append((bool(animated), name, eid))
    stickers = list(replied.stickers) if replied else []
    if not found and not stickers:
        raise commands.BadArgument("Send a custom emoji with the command, or reply to a message that has an emoji or sticker")
    total = len(found) + len(stickers)
    found = found[:STEAL_MAX]
    stickers = stickers[:max(STEAL_MAX - len(found), 0)]
    # one item and a word after it: that word becomes the new name
    rest = EMOJI_RE.sub("", emojis).split()
    rename = re.sub(r"[^A-Za-z0-9_]", "", rest[0]) if rest and len(found) + len(stickers) == 1 else ""
    rename = rename if len(rename) >= 2 else ""

    emoji_left = {True: ctx.guild.emoji_limit, False: ctx.guild.emoji_limit}
    for old in ctx.guild.emojis:
        emoji_left[old.animated] -= 1
    sticker_left = ctx.guild.sticker_limit - len(ctx.guild.stickers)
    convert = commands.PartialEmojiConverter().convert
    lines = []
    async with ctx.typing():
        for animated, name, eid in found:
            label = (rename or name)[:32]
            kind = "animated" if animated else "static"
            if emoji_left[animated] <= 0:
                lines.append(f"Could not add {label}: no free {kind} emoji slots")
                continue
            tag = "a" if animated else ""
            try:
                partial = await convert(ctx, f"<{tag}:{name}:{eid}>")
                emoji = await ctx.guild.create_custom_emoji(
                    name=label, image=await partial.read(), reason=f"Stolen by {ctx.author}")
            except (discord.HTTPException, ValueError) as exc:
                lines.append(f"Could not add {label}: {why(exc)}")
                continue
            emoji_left[animated] -= 1
            lines.append(f"Added {emoji} **{emoji.name}**")
        for item in stickers:
            label = (rename or item.name)[:30]
            if item.format is discord.StickerFormatType.lottie:
                lines.append(f"Could not add {label}: Lottie stickers cannot be added")
                continue
            if sticker_left <= 0:
                lines.append(f"Could not add {label}: no free sticker slots")
                continue
            try:
                file = discord.File(io.BytesIO(await item.read()),
                                    filename=f"{label}.{item.format.file_extension}")
                sticker = await ctx.guild.create_sticker(
                    name=label, description=label, emoji="🙂", file=file, reason=f"Stolen by {ctx.author}")
            except (discord.HTTPException, ValueError) as exc:
                lines.append(f"Could not add {label}: {why(exc)}")
                continue
            sticker_left -= 1
            lines.append(f"Added sticker **{sticker.name}**")
    if total > len(found) + len(stickers):
        lines.append(f"Only the first {STEAL_MAX} were used")
    await say(ctx, "Steal", *lines)


# ---------- welcome and leave messages (components v2 profile card) ----------

GREET = {
    "welcome": "Welcome {user} to {server}!",
    "leave": "{name} has left {server}.",
    "boost": "Thank you {user} for boosting {server}!",
}


def greet_cfg(guild_id, kind):
    return store.get(f"greet:{guild_id}", {}).get(kind) or {}


def greet_save(guild_id, kind, **values):
    data = store.get(f"greet:{guild_id}", {})
    data[kind] = {**(data.get(kind) or {}), **values}
    store.set(f"greet:{guild_id}", data)


def greet_fill(text, member, kind):
    who = member.mention if kind in ("welcome", "boost") else f"**{member.display_name}**"
    for key, value in (("{user}", who), ("{name}", member.display_name),
                       ("{server}", member.guild.name), ("{count}", str(member.guild.member_count))):
        text = text.replace(key, value)
    return text


def greet_view(kind, member):
    """Profile card: name as a heading, member number, the message, and their picture on the right."""
    cfg = greet_cfg(member.guild.id, kind)
    text = greet_fill(cfg.get("message") or GREET[kind], member, kind)
    view = ui.LayoutView(timeout=None)
    view.add_item(ui.Container(ui.Section(
        f"# {discord.utils.escape_markdown(member.display_name)}",
        f"`#` **{member.guild.member_count}**" if kind != "boost"
        else f"**{member.guild.premium_subscription_count}** boosts · level **{member.guild.premium_tier}**",
        text[:3000],
        accessory=ui.Thumbnail(member.display_avatar.url))))
    return view


async def send_greeting(kind, member):
    channel = member.guild.get_channel(greet_cfg(member.guild.id, kind).get("channel") or 0)
    if channel is None:
        return
    mentions = discord.AllowedMentions(users=[member]) if kind in ("welcome", "boost") else discord.AllowedMentions.none()
    await attempt(channel.send(view=greet_view(kind, member), allowed_mentions=mentions))


async def greet_join(member):
    await send_greeting("welcome", member)


async def greet_leave(member):
    await send_greeting("leave", member)


# on_member_join already has a handler above, so these are added as extra listeners
bot.add_listener(greet_join, "on_member_join")
bot.add_listener(greet_leave, "on_member_remove")


async def greet_boost(before, after):
    if before.premium_since is None and after.premium_since is not None:
        await send_greeting("boost", after)


bot.add_listener(greet_boost, "on_member_update")


def greet_commands(kind, title):
    @bot.hybrid_group(name=kind, fallback="status", description=f"Show the {kind} message settings")
    @needs(manage_guild=True)
    async def group(ctx):
        cfg = greet_cfg(ctx.guild.id, kind)
        channel = ctx.guild.get_channel(cfg.get("channel") or 0)
        await say(ctx, f"{title} Settings",
                  f"Channel: {channel.mention if channel else 'not set (off)'}",
                  f"Message: {cfg.get('message') or GREET[kind]}")

    @group.command(name="channel", description=f"Set where the {kind} message is sent (empty turns it off)")
    @needs(manage_guild=True)
    async def set_channel(ctx, channel: discord.TextChannel = None):
        greet_save(ctx.guild.id, kind, channel=channel.id if channel else None)
        await say(ctx, title, f"Sending in {channel.mention}" if channel else "Turned off")

    @group.command(name="message", description=f"Set the {kind} message. Use {{user}} {{name}} {{server}} {{count}}")
    @needs(manage_guild=True)
    async def set_message(ctx, *, text: str):
        greet_save(ctx.guild.id, kind, message=text[:1500])
        lines = ["Message saved. It shows on a card with their profile picture",
                 "Placeholders: {user} {name} {server} {count}"]
        if not greet_cfg(ctx.guild.id, kind).get("channel"):
            lines.append(f"Now pick a channel with {ctx.clean_prefix}{kind} channel")
        await say(ctx, title, *lines)


greet_commands("welcome", "Welcome")
greet_commands("leave", "Leave")
greet_commands("boost", "Boost")


# ---------- prefixes and server profile ----------

def clean_prefix(value):
    if not 1 <= len(value) <= 5 or any(c.isspace() for c in value) or value.startswith(("/", "<")):
        raise commands.BadArgument("Prefix must be 1 to 5 characters, no spaces, not starting with / or <")
    return value


@bot.hybrid_group(fallback="show", description="Show the server prefix")
async def prefix(ctx):
    await say(ctx, "Prefix", f"Server prefix: `{store.config(ctx.guild.id)['prefix']}`")


@prefix.command(name="set", description="Change the server prefix")
@needs(administrator=True)
async def prefix_set(ctx, value: str):
    store.update(ctx.guild.id, prefix=clean_prefix(value))
    await say(ctx, "Prefix", f"Server prefix is now `{value}`")


@bot.hybrid_group(fallback="show", description="Show your personal prefix")
async def selfprefix(ctx):
    await say(ctx, "Self Prefix", f"`{store.get(f'self:{ctx.author.id}') or 'not set'}`")


@selfprefix.command(name="set", description="Set your personal prefix")
async def selfprefix_set(ctx, value: str):
    store.set(f"self:{ctx.author.id}", clean_prefix(value))
    await say(ctx, "Self Prefix", f"Your prefix is now `{value}`")


@selfprefix.command(name="reset", description="Remove your personal prefix")
async def selfprefix_reset(ctx):
    store.set(f"self:{ctx.author.id}", None)
    await say(ctx, "Self Prefix", "Removed")


@bot.hybrid_group(fallback="help", description="Change my avatar, banner and bio in this server")
@needs(administrator=True)
async def botprofile(ctx):
    await say(ctx, "Bot Profile", "Use botprofile avatar, banner, bio or reset")


async def edit_profile(ctx, **changes):
    message = await say(ctx, "Profile", f"{LOADING} Updating")
    await ctx.guild.me.edit(**changes)
    await message.edit(view=Panel("Profile", "Updated for this server"))


async def read_image(image):
    if not (image.content_type or "").startswith("image/") or image.size > 8_000_000:
        raise commands.BadArgument("Attach an image under 8 MB")
    return await image.read()


@botprofile.command(name="avatar", description="Set my avatar for this server")
@needs(administrator=True)
async def profile_avatar(ctx, image: discord.Attachment):
    await ctx.defer()
    await edit_profile(ctx, avatar=await read_image(image))


@botprofile.command(name="banner", description="Set my banner for this server")
@needs(administrator=True)
async def profile_banner(ctx, image: discord.Attachment):
    await ctx.defer()
    await edit_profile(ctx, banner=await read_image(image))


@botprofile.command(name="bio", description="Set my bio for this server")
@needs(administrator=True)
async def profile_bio(ctx, *, text: str):
    await ctx.defer()
    await edit_profile(ctx, bio=text[:190])


@botprofile.command(name="reset", description="Restore the default profile")
@needs(administrator=True)
async def profile_reset(ctx):
    await ctx.defer()
    await edit_profile(ctx, avatar=None, banner=None, bio=None)


import extras  # noqa: E402
import features  # noqa: E402
import site_sync  # noqa: E402
import more  # noqa: E402

extras.register(sys.modules[__name__])
features.register(sys.modules[__name__])
site_sync.register(sys.modules[__name__])
more.register(sys.modules[__name__])

if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in .env")
    bot.run(token, root_logger=True)
