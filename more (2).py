"""Ban tools, owner dmall, music (xplay / xskip / xstop) and a few small helper commands."""
import asyncio
import os
import platform
import re
import shutil
import time
from collections import deque

import discord
from discord.ext import commands, tasks

try:
    import yt_dlp
except ImportError:  # the play command tells the user how to fix this
    yt_dlp = None

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
YTDL = {"format": "bestaudio/best", "noplaylist": True, "quiet": True, "no_warnings": True,
        "default_search": "ytsearch", "source_address": "0.0.0.0"}
# Current YouTube needs a JavaScript runtime. Deno is the default, Node 22+ also works.
if not shutil.which("deno") and shutil.which("node"):
    YTDL["js_runtimes"] = {"node": {}}
YTDL["remote_components"] = ["ejs:github"]
if os.getenv("YTDL_COOKIES"):
    YTDL["cookiefile"] = os.getenv("YTDL_COOKIES")
FFMPEG = {"before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5", "options": "-vn"}


def register(m):
    bot, store, say, needs, attempt = m.bot, m.store, m.say, m.needs, m.attempt
    Fail, Bad = commands.CheckFailure, commands.BadArgument
    started = time.time()

    def clock(seconds):
        seconds = int(seconds)
        hours, rest = divmod(seconds, 3600)
        minutes, secs = divmod(rest, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

    def words(seconds):
        parts = []
        for label, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
            value, seconds = divmod(int(seconds), size)
            if value:
                parts.append(f"{value}{label}")
        return " ".join(parts) or "0s"

    def parse_duration(text):
        text = text.lower().replace(" ", "")
        if not re.fullmatch(r"(\d+[smhdw])+", text):
            raise Bad("Use a time like 30m, 2h, 1d or 1w")
        total = sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+)([smhdw])", text))
        if not 60 <= total <= 365 * 86400:
            raise Bad("The time must be between 1 minute and 365 days")
        return total

    # ---------- ban tools ----------
    @bot.hybrid_command(description="Ban for a set time, then unban. Example: tempban @user 1d spam")
    @needs(ban_members=True)
    async def tempban(ctx, user: discord.User, duration: str, *, reason: str = "No reason provided"):
        seconds = parse_duration(duration)
        member = ctx.guild.get_member(user.id)
        if member:
            m.check_target(ctx, member)
        until = int(time.time()) + seconds
        await m.tell_user(user, ctx.guild, "You were banned", reason, f"Your ban ends in {words(seconds)}")
        await ctx.guild.ban(user, reason=f"{ctx.author} (temp {words(seconds)}): {reason}"[:512], delete_message_seconds=0)
        data = store.get("tempbans", {})
        data[f"{ctx.guild.id}:{user.id}"] = until
        store.set("tempbans", data)
        await ctx.send(embed=m.mod_embed("Member Temp Banned", user, ctx.author, reason,
                                         extra={"Length": words(seconds), "Unban": f"<t:{until}:R>"}))

    @tasks.loop(seconds=30)
    async def tempban_sweep():
        data = store.get("tempbans", {})
        now = time.time()
        for key, until in list(data.items()):
            if until > now:
                continue
            gid, uid = map(int, key.split(":"))
            guild = bot.get_guild(gid)
            if guild is None:
                continue
            await attempt(guild.unban(discord.Object(uid), reason="Temporary ban ended"))
            data.pop(key, None)
            store.set("tempbans", data)

    async def start_sweep():
        if not tempban_sweep.is_running():
            tempban_sweep.start()

    bot.add_listener(start_sweep, "on_ready")

    @bot.hybrid_command(description="Show the first 20 banned users and why")
    @needs(ban_members=True)
    async def banlist(ctx):
        await ctx.defer()
        rows = []
        async for entry in ctx.guild.bans(limit=20):
            rows.append(f"`{entry.user.id}` {entry.user}: {(entry.reason or 'No reason')[:70]}")
        await say(ctx, "Banned Users", *(rows or ["Nobody is banned"]))

    @bot.hybrid_command(description="Show why one user was banned")
    @needs(ban_members=True)
    async def baninfo(ctx, user: discord.User):
        try:
            entry = await ctx.guild.fetch_ban(user)
        except discord.NotFound:
            raise Bad("That user is not banned")
        embed = discord.Embed(title="Ban Info", colour=0xED4245)
        embed.set_thumbnail(url=user.display_avatar.url)
        embed.add_field(name="User", value=f"{user.mention}\n`{user.id}`", inline=True)
        embed.add_field(name="Reason", value=(entry.reason or "No reason")[:1000], inline=False)
        await ctx.send(embed=embed)

    @bot.command(description="Reset a member's nickname", extras={"category": "Moderation"})
    @needs(manage_nicknames=True)
    async def resetnick(ctx, member: discord.Member):
        m.check_target(ctx, member)
        await member.edit(nick=None, reason=str(ctx.author))
        await say(ctx, "Nickname Reset", str(member))

    @bot.command(description="Move everyone from your voice channel to another one", extras={"category": "Voice"})
    @needs(move_members=True)
    async def moveall(ctx, channel: discord.VoiceChannel):
        source = ctx.author.voice and ctx.author.voice.channel
        if not source:
            raise Fail("Join the voice channel you want to move first")
        moved = 0
        for member in list(source.members):
            if await attempt(member.move_to(channel, reason=str(ctx.author))) is None:
                continue
            moved += 1
        await say(ctx, "Moved", f"{moved} members to {channel.mention}")

    # ---------- owner only: dmall ----------
    dm_running, dm_stop = set(), set()

    @bot.hybrid_command(description="DM every member 1 to 3 times (bot owner only)", extras={"category": "Owner"})
    @commands.is_owner()
    async def dmall(ctx, amount: commands.Range[int, 1, 3], *, message: str):
        if ctx.guild.id in dm_running:
            raise Fail("A DM run is already going. Use dmallstop to stop it")
        members = [x for x in ctx.guild.members if not x.bot]
        total = len(members) * amount
        await say(ctx, "DM All Started", f"Members: {len(members)}", f"Messages each: {amount}",
                  f"About {words(total * 1.3)} to finish")
        dm_running.add(ctx.guild.id)
        dm_stop.discard(ctx.guild.id)
        sent = failed = 0
        embed = discord.Embed(description=message[:4000], colour=m.COLOUR)
        embed.set_footer(text=f"Message from {ctx.guild.name}")
        try:
            for member in members:
                if ctx.guild.id in dm_stop:
                    break
                for _ in range(amount):
                    try:
                        await member.send(embed=embed)
                        sent += 1
                    except discord.HTTPException:
                        failed += 1
                        break  # DMs closed or blocked: skip the rest for this member
                    await asyncio.sleep(1.3)
        finally:
            dm_running.discard(ctx.guild.id)
        stopped = ctx.guild.id in dm_stop
        dm_stop.discard(ctx.guild.id)
        await say(ctx.channel, "DM All Stopped" if stopped else "DM All Finished",
                  f"Sent: {sent}", f"Members who could not be reached: {failed}")

    @bot.command(description="Stop a running dmall (bot owner only)", extras={"category": "Owner"})
    @commands.is_owner()
    async def dmallstop(ctx):
        if ctx.guild.id not in dm_running:
            raise Fail("No DM run is going")
        dm_stop.add(ctx.guild.id)
        await say(ctx, "DM All", "Stopping after the current member")

    # ---------- bot info ----------
    @bot.command(description="How long the bot has been online", extras={"category": "Utility"})
    async def uptime(ctx):
        await say(ctx, "Uptime", f"Online for {words(time.time() - started)}",
                  f"Since <t:{int(started)}:F>")

    @bot.command(description="Servers, members and versions", extras={"category": "Utility"})
    async def botinfo(ctx):
        await say(ctx, "Bot Info", f"Servers: {len(bot.guilds)}",
                  f"Members: {sum(g.member_count or 0 for g in bot.guilds)}",
                  f"Commands: {len(set(bot.walk_commands()))}",
                  f"Ping: {round(bot.latency * 1000)} ms",
                  f"Python {platform.python_version()}, discord.py {discord.__version__}")

    @bot.command(description="Get the link to add me to a server", extras={"category": "Utility"})
    async def invite(ctx):
        perms = discord.Permissions(
            view_channel=True, send_messages=True, embed_links=True, attach_files=True,
            read_message_history=True, manage_channels=True, manage_roles=True, manage_messages=True,
            manage_nicknames=True, kick_members=True, ban_members=True, moderate_members=True,
            move_members=True, mute_members=True, deafen_members=True, view_audit_log=True,
            manage_webhooks=True, connect=True, speak=True)
        await say(ctx, "Invite", discord.utils.oauth_url(bot.user.id, permissions=perms,
                                                         scopes=("bot", "applications.commands")))

    @bot.command(description="Show someone's profile banner", extras={"category": "Utility"})
    async def banner(ctx, user: discord.User = None):
        user = await bot.fetch_user((user or ctx.author).id)
        if not user.banner:
            raise Fail("That user has no banner")
        embed = discord.Embed(title=f"{user} banner", colour=m.COLOUR)
        embed.set_image(url=user.banner.url)
        await ctx.send(embed=embed)

    # ---------- music ----------
    players = {}  # guild id -> {"queue": deque, "current": dict or None, "idle": task, "text": channel}

    def state(guild_id):
        return players.setdefault(guild_id, {"queue": deque(), "current": None, "idle": None, "text": None})

    def extract(query):
        with yt_dlp.YoutubeDL(YTDL) as ydl:
            info = ydl.extract_info(query, download=False)
        if info and "entries" in info:
            info = next((e for e in info["entries"] if e), None)
        if not info:
            raise ValueError("nothing found")
        return info

    def check_music():
        if yt_dlp is None:
            raise Fail("Music needs yt-dlp. Run: pip install -U yt-dlp  then restart me")
        if not shutil.which("ffmpeg"):
            raise Fail("Music needs ffmpeg installed on the host")

    async def join_author(ctx):
        channel = ctx.author.voice and ctx.author.voice.channel
        if not channel:
            raise Fail("Join a voice channel first")
        perms = channel.permissions_for(ctx.guild.me)
        if not (perms.view_channel and perms.connect and perms.speak):
            raise Fail("I need View Channel, Connect and Speak in that voice channel")
        voice = ctx.guild.voice_client
        try:
            if voice and voice.is_connected():
                if voice.channel != channel:
                    if voice.is_playing() or voice.is_paused():
                        raise Fail(f"I am already playing in {voice.channel.mention}")
                    await voice.move_to(channel)
            else:
                if voice:
                    await voice.disconnect(force=True)
                await channel.connect(self_deaf=True, reconnect=True)
        except RuntimeError as exc:
            m.log.error("voice unavailable: %s", exc)
            raise Fail(f'{exc}. Run: pip install -U "discord.py[voice]" then restart me')
        except asyncio.TimeoutError:
            raise Fail("Voice connection timed out. Check that the host allows UDP, then try again")
        except discord.ClientException as exc:
            raise Fail(str(exc))
        # The AFK join mutes me. Unmute so the music can be heard.
        await attempt(ctx.guild.change_voice_state(channel=channel, self_mute=False, self_deaf=True))

    def active(ctx):
        voice = ctx.guild.voice_client
        if not voice or not voice.is_connected():
            raise Fail("I am not in a voice channel")
        if not (ctx.author.voice and ctx.author.voice.channel == voice.channel):
            raise Fail("Join my voice channel first")
        return voice

    def schedule_idle(guild):
        st = state(guild.id)
        if st["idle"]:
            st["idle"].cancel()

        async def leave():
            await asyncio.sleep(180)
            voice = guild.voice_client
            if voice and not voice.is_playing() and not voice.is_paused() and not store.get(f"vc:{guild.id}"):
                await attempt(voice.disconnect())

        st["idle"] = bot.loop.create_task(leave())

    async def start_next(guild, announce=True):
        st = state(guild.id)
        voice = guild.voice_client
        if not voice or not voice.is_connected():
            st["queue"].clear()
            st["current"] = None
            return
        if not st["queue"]:
            st["current"] = None
            schedule_idle(guild)
            return
        if st["idle"]:
            st["idle"].cancel()
        track = st["queue"].popleft()
        st["current"] = track
        try:
            info = await bot.loop.run_in_executor(None, extract, track["page"])
            source = discord.FFmpegPCMAudio(info["url"], **FFMPEG)
        except Exception as exc:
            m.log.warning("could not play %s: %s", track["title"], exc)
            if st["text"]:
                await attempt(say(st["text"], "Music", f"Could not play {track['title']}. Skipping"))
            return await start_next(guild)

        def after(error):
            if error:
                m.log.warning("player error: %s", error)
            asyncio.run_coroutine_threadsafe(start_next(guild), bot.loop)

        voice.play(source, after=after)
        if announce and st["text"]:
            await attempt(say(st["text"], "Now Playing", f"[{track['title']}]({track['page']})",
                              f"Length: {track['length']}", f"Requested by {track['by']}"))

    async def voice_changed(member, before, after):
        if member.id == bot.user.id and after.channel is None:
            st = players.pop(member.guild.id, None)
            if st and st["idle"]:
                st["idle"].cancel()

    bot.add_listener(voice_changed, "on_voice_state_update")

    @bot.hybrid_command(aliases=["p"], description="Play a YouTube link or search words in your voice channel",
                        extras={"category": "Music"})
    async def play(ctx, *, link: str):
        check_music()
        await ctx.defer()
        await join_author(ctx)
        try:
            info = await asyncio.wait_for(bot.loop.run_in_executor(None, extract, link.strip("<> ")), 60)
        except asyncio.TimeoutError:
            raise Fail("YouTube took too long to answer. Try again")
        except Exception as exc:
            m.log.warning("yt-dlp failed for %s: %s", link, exc)
            reason = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).replace("ERROR: ", "").strip()
            if "Sign in" in reason or "not a bot" in reason:
                reason = "YouTube wants a login. Set YTDL_COOKIES in .env"
            elif "JavaScript runtime" in reason or "n challenge" in reason or "not available" in reason:
                reason = "YouTube blocked the request. Install deno or node 22+ and update yt-dlp"
            raise Fail(f"Could not open that: {reason[:250]}")
        track = {"title": info.get("title", "Unknown")[:100],
                 "page": info.get("webpage_url") or info.get("original_url") or link,
                 "length": clock(info["duration"]) if info.get("duration") else "Live",
                 "by": str(ctx.author)}
        st = state(ctx.guild.id)
        st["text"] = ctx.channel
        voice = ctx.guild.voice_client
        idle = not voice.is_playing() and not voice.is_paused() and st["current"] is None
        st["queue"].append(track)
        if idle:
            await start_next(ctx.guild, announce=False)
            await say(ctx, "Now Playing", f"[{track['title']}]({track['page']})", f"Length: {track['length']}")
        else:
            await say(ctx, "Added to Queue", f"[{track['title']}]({track['page']})",
                      f"Position: {len(st['queue'])}", f"Length: {track['length']}")

    @bot.hybrid_command(aliases=["s"], description="Skip the song that is playing", extras={"category": "Music"})
    async def skip(ctx):
        voice = active(ctx)
        current = state(ctx.guild.id)["current"]
        if not current:
            raise Fail("Nothing is playing")
        voice.stop()
        await say(ctx, "Skipped", current["title"])

    @bot.hybrid_command(description="Stop the music and clear the queue", extras={"category": "Music"})
    async def stop(ctx):
        voice = active(ctx)
        st = state(ctx.guild.id)
        st["queue"].clear()
        voice.stop()
        if not store.get(f"vc:{ctx.guild.id}"):
            await attempt(voice.disconnect())
        await say(ctx, "Stopped", "Queue cleared")

    @bot.command(description="Pause the music", extras={"category": "Music"})
    async def pause(ctx):
        voice = active(ctx)
        if not voice.is_playing():
            raise Fail("Nothing is playing")
        voice.pause()
        await say(ctx, "Paused", "Use resume to continue")

    @bot.command(description="Continue the music", extras={"category": "Music"})
    async def resume(ctx):
        voice = active(ctx)
        if not voice.is_paused():
            raise Fail("Nothing is paused")
        voice.resume()
        await say(ctx, "Resumed", state(ctx.guild.id)["current"]["title"])

    @bot.command(aliases=["q"], description="Show the song queue", extras={"category": "Music"})
    async def queue(ctx):
        st = state(ctx.guild.id)
        lines = [f"Now: {st['current']['title']}"] if st["current"] else []
        lines += [f"**{i}.** {t['title']} ({t['length']})" for i, t in enumerate(list(st["queue"])[:10], 1)]
        if len(st["queue"]) > 10:
            lines.append(f"and {len(st['queue']) - 10} more")
        await say(ctx, "Queue", *(lines or ["Nothing in the queue"]))

    @bot.command(aliases=["np"], description="Show the song that is playing", extras={"category": "Music"})
    async def nowplaying(ctx):
        current = state(ctx.guild.id)["current"]
        if not current:
            raise Fail("Nothing is playing")
        await say(ctx, "Now Playing", f"[{current['title']}]({current['page']})",
                  f"Length: {current['length']}", f"Requested by {current['by']}")

    @bot.command(description="Shuffle the queue", extras={"category": "Music"})
    async def shuffle(ctx):
        import random
        active(ctx)
        items = list(state(ctx.guild.id)["queue"])
        random.shuffle(items)
        state(ctx.guild.id)["queue"] = deque(items)
        await say(ctx, "Shuffled", f"{len(items)} songs")
