"""Auto react/response, swear tracking, levels, tickets, polls, announcements, owner logs."""
import asyncio
import io
import os
import random
import re
import time
from datetime import timedelta
from typing import Union

import discord
from discord import ui
from discord.ext import commands

SWEARS = ["fuck", "fucking", "shit", "bitch", "asshole", "bastard", "dick", "cunt"]


def register(m):
    bot, store, say, needs, attempt = m.bot, m.store, m.say, m.needs, m.attempt
    Fail, Bad = commands.CheckFailure, commands.BadArgument
    xp_cooldown, ticket_lock = {}, asyncio.Lock()

    # Never crash on a name your other files already use: skip the duplicate and keep the old command.
    original_add = bot.add_command

    def safe_add(command, *args, **kwargs):
        if any(n in bot.all_commands for n in (command.name, *command.aliases)):
            m.log.warning("features: kept existing command, skipped duplicate %s", command.name)
            return
        original_add(command, *args, **kwargs)

    bot.add_command = safe_add
    owners = {int(x) for x in re.findall(r"\d+", os.getenv("OWNER_ID", ""))}
    if owners:
        bot.owner_ids = owners

    def data(name, gid):
        return store.get(f"{name}:{gid}", {})

    def save(name, gid, value):
        store.set(f"{name}:{gid}", value)

    def ranked(prefix, gid, key):
        like = f"{prefix}:{gid}:"
        keys = [r[0] for r in store.db.execute("SELECT k FROM kv WHERE k LIKE ?", (like + "%",))]
        rows = [(int(k[len(like):]), key(store.get(k))) for k in keys]
        return sorted(rows, key=lambda r: r[1], reverse=True)[:10]

    def board(rows, unit):
        return [f"**{i}.** <@{u}> : {v} {unit}" for i, (u, v) in enumerate(rows, 1)] or ["Nothing yet"]

    # ---------- auto react ----------
    @bot.hybrid_group(fallback="list", description="Auto react in channels")
    @needs(manage_guild=True)
    async def autoreact(ctx):
        rows = [f"<#{c}> {' '.join(e)}" for c, e in data("react", ctx.guild.id).items()]
        await say(ctx, "Auto React", *(rows or ["None set"]))

    @autoreact.command(name="add", description="React to every message in a channel")
    @needs(manage_guild=True)
    async def react_add(ctx, channel: discord.TextChannel, emoji: str):
        cfg = data("react", ctx.guild.id)
        current = cfg.get(str(channel.id), [])
        if len(current) >= 5:
            raise Bad("5 emojis per channel maximum")
        try:
            await ctx.message.add_reaction(emoji) if not ctx.interaction else None
        except discord.HTTPException:
            raise Bad("I cannot use that emoji")
        cfg[str(channel.id)] = list(dict.fromkeys(current + [emoji]))
        save("react", ctx.guild.id, cfg)
        await say(ctx, "Auto React", f"{emoji} added in {channel.mention}")

    @autoreact.command(name="remove", description="Stop reacting in a channel")
    @needs(manage_guild=True)
    async def react_remove(ctx, channel: discord.TextChannel):
        cfg = data("react", ctx.guild.id)
        cfg.pop(str(channel.id), None)
        save("react", ctx.guild.id, cfg)
        await say(ctx, "Auto React", f"Removed from {channel.mention}")

    # ---------- auto response ----------
    @bot.hybrid_group(fallback="list", description="Auto responses")
    @needs(manage_guild=True)
    async def autoresponse(ctx):
        rows = [f"`{k}` : {v[:60]}" for k, v in data("resp", ctx.guild.id).items()]
        await say(ctx, "Auto Response", *(rows or ["None set"]))

    @autoresponse.command(name="add", description='Add one. Quote multi-word triggers')
    @needs(manage_guild=True)
    async def resp_add(ctx, trigger: str, *, response: str):
        cfg = data("resp", ctx.guild.id)
        if len(cfg) >= 40 and trigger.lower() not in cfg:
            raise Bad("40 auto responses maximum")
        cfg[trigger.lower()[:100]] = response[:1500]
        save("resp", ctx.guild.id, cfg)
        await say(ctx, "Auto Response", f"Saved `{trigger}`")

    @autoresponse.command(name="remove", description="Delete a trigger")
    @needs(manage_guild=True)
    async def resp_remove(ctx, *, trigger: str):
        cfg = data("resp", ctx.guild.id)
        if cfg.pop(trigger.lower().strip('"'), None) is None:
            raise Bad("No such trigger")
        save("resp", ctx.guild.id, cfg)
        await say(ctx, "Auto Response", "Removed")

    # ---------- swear count, logs, auto mod ----------
    def swear_cfg(gid):
        return {"words": SWEARS, "delete": False, "limit": 0, "minutes": 5, "log": None, **data("swearcfg", gid)}

    def swear_set(gid, **values):
        save("swearcfg", gid, {**data("swearcfg", gid), **values})

    def found(gid, text):
        words = swear_cfg(gid)["words"]
        return re.findall(r"\b(?:%s)\b" % "|".join(map(re.escape, words)), text, re.I) if words else []

    def staff(member):
        return member.guild_permissions.manage_messages or m.trusted(member.guild, member.id)

    async def check_swears(message):
        gid, user = message.guild.id, message.author
        hits = found(gid, message.content)
        if not hits:
            return False
        cfg, key = swear_cfg(gid), f"swear:{gid}:{user.id}"
        rec = store.get(key, {"count": 0, "strikes": 0})
        rec = {"count": rec["count"] + len(hits), "strikes": rec["strikes"] + 1}
        action = ""
        removed = cfg["delete"] and not staff(user)
        if removed:
            await attempt(message.delete())
        if cfg["limit"] and rec["strikes"] >= cfg["limit"] and not staff(user):
            rec["strikes"] = 0
            try:
                await user.timeout(timedelta(minutes=cfg["minutes"]), reason="Ryouka: swearing")
                action = f"Timed out for {cfg['minutes']}m"
            except discord.HTTPException:
                action = "Could not time out (check my role)"
        store.set(key, rec)
        channel = message.guild.get_channel(cfg["log"] or 0)
        if channel:
            await attempt(say(channel, "Swear Log", f"{user.mention} in {message.channel.mention}",
                              f"||{discord.utils.escape_markdown(message.content[:500])}||",
                              f"Total: {rec['count']}", action))
        return removed

    @bot.hybrid_group(fallback="count", description="Swear counter")
    async def swear(ctx, member: discord.Member = None):
        u = member or ctx.author
        rec = store.get(f"swear:{ctx.guild.id}:{u.id}", {"count": 0})
        await say(ctx, "Swear Count", f"{u.mention} : {rec['count']}")

    @swear.command(name="top", description="Swear leaderboard")
    async def swear_top(ctx):
        await say(ctx, "Swear Leaderboard", *board(ranked("swear", ctx.guild.id, lambda r: r["count"]), "swears"))

    @swear.command(name="logs", description="Set the swear log channel")
    @needs(manage_guild=True)
    async def swear_logs(ctx, channel: discord.TextChannel):
        swear_set(ctx.guild.id, log=channel.id)
        await say(ctx, "Swear Log", f"Logging to {channel.mention}")

    @swear.command(name="automod", description="Delete swears, time out after N messages (0 = never)")
    @needs(manage_guild=True)
    async def swear_automod(ctx, delete: bool, limit: commands.Range[int, 0, 50] = 0,
                            minutes: commands.Range[int, 1, 1440] = 5):
        swear_set(ctx.guild.id, delete=delete, limit=limit, minutes=minutes)
        await say(ctx, "Swear Auto Mod", f"Delete: {delete}", f"Timeout after: {limit or 'off'}", f"Minutes: {minutes}")

    @swear.command(name="word", description="Add or remove a filtered word")
    @needs(manage_guild=True)
    async def swear_word(ctx, action: str, *, word: str):
        words, word = list(swear_cfg(ctx.guild.id)["words"]), word.lower().strip()
        if action.lower() == "add" and word not in words:
            words.append(word)
        elif action.lower() == "remove" and word in words:
            words.remove(word)
        else:
            raise Bad("Use add or remove with a word that is not already in that state")
        swear_set(ctx.guild.id, words=words)
        await say(ctx, "Swear Words", f"{len(words)} words filtered")

    # ---------- levels ----------
    def level_of(xp):
        level = 0
        while xp >= 5 * level * level + 50 * level + 100:
            xp -= 5 * level * level + 50 * level + 100
            level += 1
        return level

    async def add_xp(message):
        gid, user = message.guild.id, message.author
        cfg = data("levelcfg", gid)
        if not cfg.get("on", True) or time.monotonic() - xp_cooldown.get((gid, user.id), -60) < 60:
            return
        xp_cooldown[(gid, user.id)] = time.monotonic()
        key = f"xp:{gid}:{user.id}"
        old = store.get(key, 0)
        new = old + random.randint(15, 25)
        store.set(key, new)
        level = level_of(new)
        if level == level_of(old):
            return
        channel = message.guild.get_channel(cfg.get("channel") or 0) or message.channel
        await attempt(say(channel, "Level Up", f"{user.mention} reached level **{level}**"))
        role = message.guild.get_role(cfg.get("roles", {}).get(str(level), 0))
        if role and role.is_assignable():
            await attempt(user.add_roles(role, reason="Ryouka: level reward"))

    @bot.hybrid_group(fallback="rank", description="Level system")
    async def level(ctx, member: discord.Member = None):
        u = member or ctx.author
        xp = store.get(f"xp:{ctx.guild.id}:{u.id}", 0)
        await say(ctx, "Rank", f"{u.mention}", f"Level **{level_of(xp)}** ({xp} XP)")

    @level.command(name="top", description="XP leaderboard")
    async def level_top(ctx):
        await say(ctx, "Leaderboard", *board(ranked("xp", ctx.guild.id, int), "XP"))

    @level.command(name="setup", description="Turn levels on/off and pick a level-up channel")
    @needs(manage_guild=True)
    async def level_setup(ctx, enabled: bool = True, channel: discord.TextChannel = None):
        save("levelcfg", ctx.guild.id, {**data("levelcfg", ctx.guild.id), "on": enabled,
                                        "channel": channel.id if channel else None})
        await say(ctx, "Levels", "On" if enabled else "Off")

    @level.command(name="reward", description="Give a role at a level")
    @needs(manage_roles=True)
    async def level_reward(ctx, number: commands.Range[int, 1, 200], role: discord.Role):
        m.check_role(ctx, role)
        if role.permissions.value & m.DANGEROUS.value:
            raise Bad("Reward roles cannot have moderation permissions")
        cfg = data("levelcfg", ctx.guild.id)
        save("levelcfg", ctx.guild.id, {**cfg, "roles": {**cfg.get("roles", {}), str(number): role.id}})
        await say(ctx, "Levels", f"Level {number} gives {role.mention}")

    # ---------- message hooks ----------
    async def on_clean_message(message):
        gid = message.guild.id
        if (await bot.get_context(message)).valid:
            return
        if await check_swears(message):
            return
        for emoji in data("react", gid).get(str(message.channel.id), []):
            await attempt(message.add_reaction(emoji))
        text = message.content.lower()
        for trigger, response in data("resp", gid).items():
            if re.search(rf"(?<!\w){re.escape(trigger)}(?!\w)", text):
                await attempt(message.channel.send(response, allowed_mentions=discord.AllowedMentions.none()))
                break
        await add_xp(message)

    async def on_edit(before, after):
        if (after.guild and not after.author.bot and before.content != after.content
                and swear_cfg(after.guild.id)["delete"] and not staff(after.author)
                and found(after.guild.id, after.content)):
            await attempt(after.delete())

    bot.add_listener(on_clean_message, "on_clean_message")
    bot.add_listener(on_edit, "on_message_edit")

    # ---------- tickets ----------
    def is_staff(member, cfg):
        allowed = set(cfg.get("staff", []))
        return (member.guild_permissions.manage_guild or member.id in allowed
                or any(r.id in allowed for r in member.roles))

    async def answer(interaction, text):
        await interaction.followup.send(text, ephemeral=True)

    async def open_ticket(interaction):
        guild, user = interaction.guild, interaction.user
        async with ticket_lock:
            cfg, tickets = data("ticketcfg", guild.id), data("tickets", guild.id)
            for cid, t in list(tickets.items()):
                if not guild.get_channel(int(cid)):
                    tickets.pop(cid)
                elif t["user"] == user.id:
                    return await answer(interaction, f"You already have <#{cid}>")
            see = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                              attach_files=True)
            over = {guild.default_role: discord.PermissionOverwrite(view_channel=False), user: see, guild.me: see}
            for sid in cfg.get("staff", []):
                target = guild.get_role(sid) or guild.get_member(sid)
                if target:
                    over[target] = see
            try:
                channel = await guild.create_text_channel(
                    f"ticket-{user.name}"[:90], category=guild.get_channel(cfg.get("category") or 0),
                    overwrites=over, reason="Ryouka ticket")
            except discord.HTTPException:
                return await answer(interaction, "I could not create the channel. Check my permissions")
            tickets[str(channel.id)] = {"user": user.id, "claim": None}
            save("tickets", guild.id, tickets)
        await channel.send(view=TicketControls(f"{user.mention} describe your issue. Staff will be with you."),
                           allowed_mentions=discord.AllowedMentions(users=[user]))
        await answer(interaction, f"Created {channel.mention}")

    async def handle_ticket(interaction, action):
        await interaction.response.defer(ephemeral=True)
        if action == "open":
            return await open_ticket(interaction)
        guild, user, channel = interaction.guild, interaction.user, interaction.channel
        cfg, tickets = data("ticketcfg", guild.id), data("tickets", guild.id)
        ticket = tickets.get(str(channel.id))
        if not ticket:
            return await answer(interaction, "This is not an open ticket")
        if action == "claim":
            if not is_staff(user, cfg) or user.id == ticket["user"]:
                return await answer(interaction, "Only staff can claim")
            if ticket["claim"]:
                return await answer(interaction, f"Already claimed by <@{ticket['claim']}>")
            ticket["claim"] = user.id
            save("tickets", guild.id, tickets)
            await say(channel, "Claimed", f"{user.mention} is handling this ticket")
            return await answer(interaction, "Claimed")
        if not is_staff(user, cfg) and user.id != ticket["user"]:
            return await answer(interaction, "You cannot close this ticket")
        tickets.pop(str(channel.id))
        save("tickets", guild.id, tickets)
        await answer(interaction, "Closing in 5 seconds")
        log = guild.get_channel(cfg.get("log") or 0)
        if log:
            lines = [f"[{x.created_at:%Y-%m-%d %H:%M}] {x.author}: {x.content}"
                     + "".join(f" {a.url}" for a in x.attachments)
                     async for x in channel.history(limit=1000, oldest_first=True)]
            file = discord.File(io.BytesIO("\n".join(lines).encode()), f"{channel.name}.txt")
            await attempt(log.send(
                f"Ticket of <@{ticket['user']}> closed by {user.mention}. Claimed by: "
                f"{'<@%s>' % ticket['claim'] if ticket['claim'] else 'nobody'}",
                file=file, allowed_mentions=discord.AllowedMentions.none()))
        await asyncio.sleep(5)
        await attempt(channel.delete(reason=f"Ticket closed by {user}"))

    class TicketButton(ui.Button):
        def __init__(self, action, label, style):
            super().__init__(label=label, style=style, custom_id=f"tk:{action}")
            self.action = action

        async def callback(self, interaction):
            await handle_ticket(interaction, self.action)

    class TicketOpen(ui.LayoutView):
        def __init__(self):
            super().__init__(timeout=None)
            self.add_item(ui.Container(
                ui.TextDisplay("## Support\nPress the button to open a private ticket."),
                ui.ActionRow(TicketButton("open", "Open Ticket", discord.ButtonStyle.primary)),
                accent_colour=m.COLOUR))

    class TicketControls(ui.LayoutView):
        def __init__(self, text="Ticket"):
            super().__init__(timeout=None)
            self.add_item(ui.Container(
                ui.TextDisplay(f"## Ticket\n{text}"),
                ui.ActionRow(TicketButton("claim", "Claim", discord.ButtonStyle.success),
                             TicketButton("close", "Close", discord.ButtonStyle.danger)),
                accent_colour=m.COLOUR))

    bot.add_view(TicketOpen())
    bot.add_view(TicketControls())

    @bot.hybrid_command(description="Post the ticket panel here")
    @needs(manage_guild=True)
    async def ticket(ctx, log_channel: discord.TextChannel = None, category: discord.CategoryChannel = None):
        cfg = data("ticketcfg", ctx.guild.id)
        if log_channel:
            cfg["log"] = log_channel.id
        if category:
            cfg["category"] = category.id
        save("ticketcfg", ctx.guild.id, cfg)
        await ctx.send(view=TicketOpen())

    @bot.hybrid_group(name="staff", fallback="list", description="Who can handle tickets")
    @needs(manage_guild=True)
    async def staff_(ctx):
        rows = [f"<@&{i}>" if ctx.guild.get_role(i) else f"<@{i}>"
                for i in data("ticketcfg", ctx.guild.id).get("staff", [])]
        await say(ctx, "Ticket Staff", *(rows or ["None set. Manage Server can always handle tickets"]))

    async def set_staff(ctx, target, add):
        cfg = data("ticketcfg", ctx.guild.id)
        ids = [i for i in cfg.get("staff", []) if i != target.id]
        if add:
            if target == ctx.guild.default_role:
                raise Bad("@everyone cannot be staff")
            ids.append(target.id)
        save("ticketcfg", ctx.guild.id, {**cfg, "staff": ids})
        await say(ctx, "Ticket Staff", f"{target.mention} {'added' if add else 'removed'}")

    @staff_.command(name="add", description="Add a user or role as ticket staff")
    @needs(manage_guild=True)
    async def staff_add(ctx, target: Union[discord.Member, discord.Role]):
        await set_staff(ctx, target, True)

    @staff_.command(name="remove", description="Remove a user or role from ticket staff")
    @needs(manage_guild=True)
    async def staff_remove(ctx, target: Union[discord.Member, discord.Role]):
        await set_staff(ctx, target, False)

    # ---------- polls and announcements ----------
    @bot.hybrid_command(description='Poll: "question" option1 | option2 | ...')
    @needs(manage_messages=True)
    async def poll(ctx, question: str, *, options: str):
        choices = [o.strip()[:55] for o in options.split("|") if o.strip()]
        if not 2 <= len(choices) <= 10:
            raise Bad("Give 2 to 10 options separated by |")
        p = discord.Poll(question=question[:300], duration=timedelta(hours=24))
        for choice in choices:
            p.add_answer(text=choice)
        await ctx.send(poll=p)

    @bot.hybrid_command(description="Send an announcement, optionally pinging a role")
    @needs(administrator=True)
    async def announce(ctx, channel: discord.TextChannel, ping: discord.Role = None, *, message: str):
        view = ui.LayoutView()
        if ping:
            view.add_item(ui.TextDisplay("@everyone" if ping.is_default() else ping.mention))
        view.add_item(ui.Container(ui.TextDisplay(f"## Announcement\n{message[:3500]}"), accent_colour=m.COLOUR))
        mentions = discord.AllowedMentions(everyone=bool(ping and ping.is_default()),
                                           roles=[ping] if ping and not ping.is_default() else False, users=False)
        await channel.send(view=view, allowed_mentions=mentions)
        await say(ctx, "Announcement", f"Sent to {channel.mention}")

    # ---------- owner only: server list and join/leave logs ----------
    async def owner_log(title, guild):
        channel = bot.get_channel(store.get("ownerlog") or 0)
        lines = (f"**{guild.name}** `{guild.id}`", f"Owner: <@{guild.owner_id}>",
                 f"Members: {guild.member_count}", f"Total servers: {len(bot.guilds)}")
        if channel:
            return await attempt(say(channel, title, *lines))
        ids = set(owners)
        if not ids:
            app = await bot.application_info()
            ids = {x.id for x in app.team.members} if app.team else {app.owner.id}
        for uid in ids - {bot.user.id}:
            user = bot.get_user(uid) or await attempt(bot.fetch_user(uid))
            if user and hasattr(user, "send"):
                await attempt(say(user, title, *lines))

    async def joined(guild):
        await owner_log("Joined Server", guild)

    async def removed(guild):
        await owner_log("Left Server", guild)

    bot.add_listener(joined, "on_guild_join")
    bot.add_listener(removed, "on_guild_remove")

    @commands.command(help="Set the join/leave log channel (bot owner)")
    @commands.is_owner()
    async def botlog(ctx, channel: discord.TextChannel):
        store.set("ownerlog", channel.id)
        await say(ctx, "Owner Logs", f"Join and leave logs go to {channel.mention}")

    @commands.command(help="List my servers (bot owner)")
    @commands.is_owner()
    async def servers(ctx):
        rows = [f"{g.name[:40]} `{g.id}` : {g.member_count}" for g in bot.guilds]
        await attempt(say(ctx.author, f"Servers ({len(rows)})", *rows))
        await say(ctx, "Servers", "Sent to your DMs")

    @commands.command(help="Make me leave a server (bot owner)")
    @commands.is_owner()
    async def leaveserver(ctx, guild_id: int):
        guild = bot.get_guild(guild_id)
        if not guild:
            raise Bad("I am not in that server")
        await say(ctx, "Servers", f"Leaving {guild.name}")
        await guild.leave()

    # ---------- helpful ----------
    @commands.command(help="Remind you later: remind 10 drink water (minutes, lost on restart)")
    async def remind(ctx, minutes: commands.Range[int, 1, 1440], *, text: str):
        await say(ctx, "Reminder", f"I'll remind you in {minutes}m")
        await asyncio.sleep(minutes * 60)
        await ctx.send(f"{ctx.author.mention} reminder: {text[:1500]}",
                       allowed_mentions=discord.AllowedMentions(users=[ctx.author]))

    @commands.command(help="Pick one: choose a | b | c")
    async def choose(ctx, *, options: str):
        await say(ctx, "I choose", random.choice(options.split("|")).strip()[:500])

    @commands.command(help="Roll a die")
    async def roll(ctx, sides: commands.Range[int, 2, 1000] = 6):
        await say(ctx, "Roll", str(random.randint(1, sides)))

    @commands.command(help="Flip a coin")
    async def coinflip(ctx):
        await say(ctx, "Coin", random.choice(("Heads", "Tails")))

    for command in (botlog, servers, leaveserver, remind, choose, roll, coinflip):
        command.description = command.help
        bot.add_command(command)

    # ---------- more moderation and server tools ----------
    async def run_all(coros):
        sem = asyncio.Semaphore(5)

        async def one(c):
            async with sem:
                return await attempt(c)
        return await asyncio.gather(*(one(c) for c in coros))

    @bot.hybrid_command(description="Warn a member")
    @needs(moderate_members=True)
    async def warn(ctx, member: discord.Member, *, reason: str = "No reason"):
        m.check_target(ctx, member)
        key = f"warns:{ctx.guild.id}:{member.id}"
        warns = store.get(key, []) + [{"by": ctx.author.id, "why": reason[:200], "at": int(time.time())}]
        store.set(key, warns)
        await attempt(say(member, f"Warned in {ctx.guild.name}", reason))
        await say(ctx, "Warned", f"{member.mention}: {reason}", f"Total warnings: {len(warns)}")

    @bot.hybrid_command(description="Show a member's warnings")
    @needs(moderate_members=True)
    async def warnings(ctx, member: discord.Member):
        warns = store.get(f"warns:{ctx.guild.id}:{member.id}", [])
        rows = [f"**{i}.** <t:{w['at']}:d> by <@{w['by']}>: {w['why']}" for i, w in enumerate(warns[-10:], 1)]
        await say(ctx, f"Warnings ({len(warns)})", *(rows or ["None"]))

    @bot.hybrid_command(description="Clear a member's warnings")
    @needs(moderate_members=True)
    async def clearwarns(ctx, member: discord.Member):
        store.set(f"warns:{ctx.guild.id}:{member.id}", [])
        await say(ctx, "Warnings", f"Cleared for {member.mention}")

    @bot.hybrid_command(description="Ban many user IDs at once (raid cleanup)")
    @needs(ban_members=True)
    async def massban(ctx, *, user_ids: str):
        ids = list(dict.fromkeys(int(x) for x in re.findall(r"\d{15,21}", user_ids)))[:25]
        if not ids:
            raise Bad("Give user IDs separated by spaces")
        for uid in ids:
            member = ctx.guild.get_member(uid)
            if member:
                m.check_target(ctx, member)
        await ctx.defer()
        res = await run_all(ctx.guild.ban(discord.Object(uid), reason=f"Massban by {ctx.author}"[:512])
                            for uid in ids)
        await say(ctx, "Massban", f"Banned {sum(r is not None for r in res)} of {len(ids)}")

    @bot.hybrid_command(description="Delete recent messages from one member")
    @needs(manage_messages=True)
    async def purgeuser(ctx, member: discord.Member, amount: commands.Range[int, 1, 200] = 50):
        await ctx.defer(ephemeral=True)
        deleted = await ctx.channel.purge(limit=500, check=lambda x: x.author == member and x.id != ctx.message.id)
        await say(ctx, "Purged", f"Deleted {len(deleted[:amount])} messages from {member.mention}")

    async def lock_all(ctx, allow):
        channels = [c for c in ctx.guild.text_channels if c.permissions_for(ctx.guild.me).manage_roles]
        base = ctx.guild.default_role
        await ctx.defer()
        res = await run_all(c.set_permissions(base, send_messages=allow, reason=f"Lockdown by {ctx.author}")
                            for c in channels)
        await say(ctx, "Lockdown off" if allow else "Lockdown on",
                  f"{len(res)} channels updated")

    @bot.hybrid_command(description="Lock every channel (raid emergency)")
    @needs(manage_guild=True)
    async def lockdown(ctx):
        await lock_all(ctx, False)

    @bot.hybrid_command(description="Unlock every channel")
    @needs(manage_guild=True)
    async def unlockdown(ctx):
        await lock_all(ctx, None)

    @bot.hybrid_command(name="say", description="Send a message as the bot")
    @needs(manage_messages=True)
    async def say_(ctx, channel: discord.TextChannel, *, text: str):
        await channel.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())
        if ctx.interaction:
            await say(ctx, "Sent", channel.mention)

    m.CATEGORIES.update({
        "Automation": ["autoreact", "autoresponse", "swear"],
        "Moderation+": ["warn", "warnings", "clearwarns", "massban", "purgeuser", "lockdown", "unlockdown", "say"],
        "Community": ["level", "ticket", "staff", "poll", "announce"],
        "Fun & Tools": ["remind", "choose", "roll", "coinflip"],
        "Bot Owner": ["botlog", "servers", "leaveserver"],
    })

    del bot.add_command
