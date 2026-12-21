"""Sends the server list and some members to the website. Put next to main.py and load it like extras."""
import os
import random

import aiohttp
from discord.ext import tasks


def register(m):
    bot = m.bot
    url = os.getenv("SITE_URL", "https://ryouka.xyz").rstrip("/") + "/api/sync"
    key = os.getenv("SITE_KEY", "")

    @tasks.loop(minutes=10)
    async def push():
        try:
            servers = [{"id": str(g.id), "name": g.name, "icon": g.icon.url if g.icon else "", "members": g.member_count or 0} for g in bot.guilds]
            people = {x.id: x for g in bot.guilds for x in g.members if not x.bot}
            picked = random.sample(list(people.values()), min(60, len(people)))
            members = [{"id": str(x.id), "name": x.display_name, "username": x.name, "avatar": x.display_avatar.url} for x in picked]
            async with aiohttp.ClientSession() as s:
                await s.post(url, json={"servers": servers, "members": members}, headers={"Authorization": "Bearer " + key},
                             timeout=aiohttp.ClientTimeout(total=20))
        except Exception as exc:
            m.log.warning("site sync failed: %s", exc)

    async def start_sync():
        if key and not push.is_running():
            push.start()

    bot.add_listener(start_sync, "on_ready")
