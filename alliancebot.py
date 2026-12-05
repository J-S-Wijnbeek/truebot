"""Alliantiebot: de alliantietools als losse bot die andere allianties per maand afnemen.

Elke server koppelt met /setup zijn eigen alliantie, spelwereld en kanalen. Daarna werken de
wekelijkse buitcheck, de eindscores van events, /postevent en het opzoeken van spelers voor die
server, zolang hij toegang heeft: een betaling die de eigenaar van de bot met /activate aanzet, een
proefperiode, of later een Discord-abonnement (ALLIANCE_BOT_SKU_ID). Het rekenwerk zelf staat in
alliance.py; deze bot roept het per server aan met de instellingen van die server.
Zie ALLIANCEBOT.md voor de installatie en de werking.
"""

from __future__ import annotations

import asyncio
import json
import logging
import logging.handlers
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo, available_timezones

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

import alliance
import recruit
import scorepage

log = logging.getLogger("alliancebot")

DAY = 86400
REMIND_DAYS = 3          # zoveel dagen voor het einde krijgt de servereigenaar een herinnering
ACCESS_CACHE = 600       # zo lang (seconden) onthoudt de bot of een server een Discord-abonnement heeft
RESOURCE_COOLDOWN = 60   # seconden per persoon tussen twee /resourcecheck; elke aanvraag belast GGE-tracker
REQUESTS_PER_SECOND = 5  # naar GGE-tracker, alle werelden samen; anoniem mag 30 per 5 seconden (per IP-adres)
WEEKLY_PARALLEL = 8      # buitchecks tegelijk; de rem hierboven houdt GGE-tracker binnen de limiet
BOARD_CACHE = 900        # seconden dat een scorebord-pagina bewaard blijft voor ze opnieuw wordt gemaakt
DEFAULT_WORLD = "E4K_WORLD2"  # alleen voor het ophalen van de lijst met werelden
DEFAULT_TIMEZONE = "UTC"
DEFAULT_MINIMUM = 8_000_000
CATEGORY_NAME = "Alliance tools"
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
COMMON_ZONES = ("UTC", "Europe/Amsterdam", "Europe/London", "Europe/Berlin", "Europe/Paris", "Europe/Istanbul",
                "Europe/Moscow", "America/New_York", "America/Chicago", "America/Los_Angeles", "America/Sao_Paulo",
                "Asia/Dubai", "Asia/Kolkata", "Asia/Shanghai", "Asia/Tokyo", "Australia/Sydney")
# Soort kanaal -> naam van een nieuw kanaal en het onderwerp ervan. De sleutel is ook het begin van
# de eventsleutels in alliance.Settings (beide Berimond-events delen één kanaal).
CHANNELS = {
    "loot": ("loot-check", "Weekly loot check of the alliance"),
    "nomad": ("nomad-results", "Final Nomad scores of the alliance"),
    "samurai": ("samurai-results", "Final Samurai scores of the alliance"),
    "berimond": ("berimond-results", "Final Berimond Invasion and Berimond Kingdom scores of the alliance"),
    "bloodcrow": ("bloodcrow-results", "Final Bloodcrow scores of the alliance"),
}
CHANNEL_NEEDS = ("view_channel", "send_messages", "embed_links", "attach_files", "read_message_history")
BOT_PERMISSIONS = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                                      read_message_history=True, manage_channels=True)
DEFAULT_SUBSCRIBE_TEXT = ("The bot costs €5 per month per server. Contact the bot owner to subscribe "
                          "and send them the server ID below.")
SKU_SUBSCRIBE_TEXT = "Subscribe with the button below (€5 per month per server)."

escape = discord.utils.escape_markdown


# --------------------------------------------------------------------------
# Opslag
# --------------------------------------------------------------------------

class Store:
    """Serverinstellingen, abonnementen en de toestand van alliance.py, in één SQLite-bestand."""

    def __init__(self, path: str = "alliancebot.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS servers (guild_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS subscriptions (
                guild_id INTEGER PRIMARY KEY, paid_until REAL NOT NULL DEFAULT 0, kind TEXT NOT NULL DEFAULT '',
                trial_used INTEGER NOT NULL DEFAULT 0, reminded REAL NOT NULL DEFAULT 0,
                ended REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS event_scores (
                event TEXT, player_id TEXT, fetched_at REAL, scores TEXT,
                PRIMARY KEY (event, player_id));
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, data TEXT NOT NULL);
            """
        )
        self.db.commit()

    # Serverinstellingen ---------------------------------------------------

    def server(self, guild_id: int) -> dict | None:
        row = self.db.execute("SELECT data FROM servers WHERE guild_id = ?", (guild_id,)).fetchone()
        return json.loads(row["data"]) if row else None

    def save_server(self, guild_id: int, data: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO servers (guild_id, data) VALUES (?, ?)", (guild_id, json.dumps(data)))
        self.db.commit()

    def server_by_token(self, token: str) -> int | None:
        """De server met deze scorebord-sleutel, of None."""
        row = self.db.execute("SELECT guild_id FROM servers WHERE json_extract(data, '$.scoreboard_token') = ?",
                              (token,)).fetchone()
        return row["guild_id"] if row else None

    # Abonnementen ---------------------------------------------------------

    def subscription(self, guild_id: int) -> dict:
        row = self.db.execute("SELECT * FROM subscriptions WHERE guild_id = ?", (guild_id,)).fetchone()
        if row:
            return dict(row)
        return {"guild_id": guild_id, "paid_until": 0.0, "kind": "", "trial_used": 0, "reminded": 0.0, "ended": 0.0}

    def _save_subscription(self, sub: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO subscriptions (guild_id, paid_until, kind, trial_used, reminded, ended) "
            "VALUES (:guild_id, :paid_until, :kind, :trial_used, :reminded, :ended)", sub)
        self.db.commit()

    def extend(self, guild_id: int, days: int, now: float | None = None) -> float:
        """Na een betaling: `days` dagen erbij, vanaf nu of vanaf het einde van wat er nog loopt."""
        now = time.time() if now is None else now
        sub = self.subscription(guild_id)
        sub.update(paid_until=max(now, sub["paid_until"]) + days * DAY, kind="paid")
        self._save_subscription(sub)
        return sub["paid_until"]

    def start_trial(self, guild_id: int, days: int, now: float | None = None) -> float | None:
        """Eén proefperiode per server, alleen als hij nooit toegang had. Geeft het einde, of None."""
        now = time.time() if now is None else now
        sub = self.subscription(guild_id)
        if days <= 0 or sub["trial_used"] or sub["kind"] or sub["paid_until"] > now:
            return None
        sub.update(paid_until=now + days * DAY, kind="trial", trial_used=1)
        self._save_subscription(sub)
        return sub["paid_until"]

    def end(self, guild_id: int, now: float | None = None) -> None:
        now = time.time() if now is None else now
        sub = self.subscription(guild_id)
        sub["paid_until"] = min(sub["paid_until"], now)
        self._save_subscription(sub)

    def mark(self, guild_id: int, **fields) -> None:
        """Onthoudt dat de herinnering (`reminded`) of het eindbericht (`ended`) voor dit einde verstuurd is."""
        sub = self.subscription(guild_id)
        sub.update({key: value for key, value in fields.items() if key in ("reminded", "ended")})
        self._save_subscription(sub)

    # Eventscores van spelers (gedeeld tussen servers op dezelfde wereld) ----

    def event_scores(self, event: str, player_id: str, max_age: float) -> list[int] | None:
        row = self.db.execute(
            "SELECT scores FROM event_scores WHERE event = ? AND player_id = ? AND fetched_at > ?",
            (event, player_id, time.time() - max_age)).fetchone()
        return json.loads(row["scores"]) if row else None

    def set_event_scores(self, event: str, player_id: str, scores: list[int]) -> None:
        self.db.execute("INSERT OR REPLACE INTO event_scores VALUES (?, ?, ?, ?)",
                        (event, player_id, time.time(), json.dumps(scores)))
        self.db.commit()

    def prune(self, days: int = 30) -> None:
        self.db.execute("DELETE FROM event_scores WHERE fetched_at < ?", (time.time() - days * DAY,))
        self.db.commit()

    # Overige toestand -----------------------------------------------------

    def state(self, key: str, default=None):
        row = self.db.execute("SELECT data FROM state WHERE key = ?", (key,)).fetchone()
        return json.loads(row["data"]) if row else default

    def set_state(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO state (key, data) VALUES (?, ?)", (key, json.dumps(value)))
        self.db.commit()


class GuildStore:
    """De opslag zoals alliance.py hem ziet, voor één server.

    De toestand (buitchecks, geplaatste eindscores, scores van oud-leden) is per server. De onthouden
    eventscores van spelers zijn per wereld, zodat servers op dezelfde wereld ze delen."""

    def __init__(self, store: Store, guild_id: int, world: str):
        self.store, self.guild_id, self.world = store, guild_id, world

    def state(self, key: str, default=None):
        return self.store.state(f"{self.guild_id}:{key}", default)

    def set_state(self, key: str, value) -> None:
        self.store.set_state(f"{self.guild_id}:{key}", value)

    def event_scores(self, event: str, player_id: str, max_age: float) -> list[int] | None:
        return self.store.event_scores(f"{self.world}:{event}", player_id, max_age)

    def set_event_scores(self, event: str, player_id: str, scores: list[int]) -> None:
        self.store.set_event_scores(f"{self.world}:{event}", player_id, scores)


class Throttle:
    """Hooguit `per_second` aanvragen per seconde, verdeeld over iedereen die wacht."""

    def __init__(self, per_second: float):
        self.interval = 1 / per_second
        self.lock = asyncio.Lock()
        self.next = 0.0  # het vroegste moment voor de volgende aanvraag

    async def wait(self) -> None:
        async with self.lock:
            now = time.monotonic()
            slot = max(now, self.next)
            self.next = slot + self.interval
        await asyncio.sleep(slot - now)


class ThrottledTracker(recruit.Tracker):
    """De GGE-tracker client van recruit.py, met één gedeelde rem voor alle werelden.

    GGE-tracker telt per IP-adres, dus de buitchecks, eindscores en commando's van alle servers samen
    moeten onder de limiet blijven, ook als ze tegelijk lopen."""

    def __init__(self, server: str, api_key: str, throttle: Throttle):
        super().__init__(server, api_key)
        self.throttle = throttle

    async def get(self, path: str, **kwargs):
        await self.throttle.wait()
        return await super().get(path, **kwargs)


def build_settings(data: dict) -> alliance.Settings:
    """alliance.Settings uit de opgeslagen instellingen van een server.

    Een event zonder kanaal valt weg, zodat de bot nooit naar een standaardkanaal van NOBLES zoekt."""
    channels = data.get("channels") or {}
    settings = alliance.Settings(
        alliance_name=data["alliance_name"], alliance_id=str(data["alliance_id"]),
        resource_channel=int(channels.get("loot") or 0), day=data.get("day") or "sunday",
        at=data.get("at") or "23:59", timezone=data.get("timezone") or DEFAULT_TIMEZONE,
        loot_minimum=int(data.get("loot_minimum", DEFAULT_MINIMUM)), scoreboard_url="")
    for event in settings.events:
        event.channel_id = int(channels.get(event.key.split("-")[0]) or 0)
    settings.events = [event for event in settings.events if event.channel_id]
    return settings


class GuildContext:
    """Staat voor alliance.py in voor 'de bot', voor één server: eigen instellingen, opslag en wereld.

    Alles wat hier niet staat (user, wait_until_ready, ...) komt van de echte bot. Kanalen worden
    alleen gevonden als ze in deze server staan, zodat een server nooit in een andere kan posten."""

    def __init__(self, bot: AllianceBot, guild_id: int, data: dict):
        self.bot, self.guild_id, self.data = bot, guild_id, data
        self.alliance_settings = build_settings(data)
        self.tracker = bot.tracker(data["world"])
        self.store = GuildStore(bot.store, guild_id, data["world"])
        self._event_results_lock = asyncio.Lock()   # gebruikt door alliance.event_results_lock
        self._event_history_checked: set[str] = set()  # gebruikt door alliance.event_finals

    def __getattr__(self, name):
        if name == "bot":  # nog niet gezet (bijvoorbeeld bij kopiëren): geen eindeloze lus
            raise AttributeError(name)
        return getattr(self.bot, name)

    def get_channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        return channel if getattr(getattr(channel, "guild", None), "id", None) == self.guild_id else None

    async def fetch_channel(self, channel_id: int):
        channel = await self.bot.fetch_channel(channel_id)
        if getattr(getattr(channel, "guild", None), "id", None) != self.guild_id:
            raise RuntimeError(f"channel {channel_id} is not in this server")
        return channel


# --------------------------------------------------------------------------
# /setup
# --------------------------------------------------------------------------

class SetupError(Exception):
    """Een fout in /setup die de servereigenaar zelf kan oplossen; de tekst gaat zo naar Discord."""


def valid_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except (KeyError, ValueError):  # ZoneInfoNotFoundError is een KeyError
        return False
    return True


def clock(text: str) -> str | None:
    """'9:05' -> '09:05'; None als het geen tijd is."""
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text.strip())
    return f"{int(match.group(1)):02d}:{match.group(2)}" if match else None


async def ensure_channels(guild, saved: dict, chosen: dict) -> tuple[dict[str, int], list[int]]:
    """Per soort het gekozen kanaal, anders het eerder ingestelde, anders een nieuw kanaal in 'Alliance tools'.

    Geeft {soort: kanaal-ID} en de ID's van de kanalen die nieuw zijn gemaakt."""
    channels, created, category = {}, [], None
    for kind, (name, topic) in CHANNELS.items():
        channel = chosen.get(kind) or guild.get_channel(int(saved.get(kind) or 0))
        if channel is None:
            if category is None:
                category = (discord.utils.get(guild.categories, name=CATEGORY_NAME)
                            or await guild.create_category(CATEGORY_NAME, reason="Alliance bot /setup"))
            channel = await guild.create_text_channel(name, category=category, topic=topic,
                                                      reason="Alliance bot /setup")
            created.append(channel.id)
        channels[kind] = channel.id
    return channels, created


def missing_permissions(guild, channels: dict[str, int]) -> list[str]:
    """Per kanaal wat de bot daar mist om uitslagen met bestanden te plaatsen en terug te lezen."""
    problems = []
    for channel_id in dict.fromkeys(channels.values()):
        channel = guild.get_channel(channel_id)
        if channel is None:
            continue
        allowed = channel.permissions_for(guild.me)
        missing = [need.replace("_", " ") for need in CHANNEL_NEEDS if not getattr(allowed, need)]
        if missing:
            problems.append(f"<#{channel_id}>: {', '.join(missing)}")
    return problems


def forget_alliance(ctx: GuildContext) -> None:
    """Een andere alliantie: de buitgeschiedenis en geplaatste uitslagen van de vorige horen er niet bij."""
    for key, empty in (("resource_checks", {"last_run": None, "history": []}), ("event_finals", {}),
                       (alliance.FORMER_SCORES, {}), (scorepage.HISTORY_KEY, {})):
        ctx.store.set_state(key, empty)


async def mark_past_runs(ctx: GuildContext, now: datetime | None = None) -> int:
    """Na /setup voor een nieuwe alliantie: runs die al afgelopen zijn gelden als geplaatst.

    Anders plaatst de eerste ronde van alliance.event_finals alle uitslagen van de laatste vier weken
    tegelijk. Oudere uitslagen kan een moderator zelf plaatsen met /postevent. Geeft het aantal runs."""
    settings = ctx.alliance_settings
    if not settings.events:
        return 0
    now = now or datetime.now(timezone.utc)
    statistics = await ctx.tracker.alliance_statistics(
        settings.alliance_id, list(dict.fromkeys(event.table for event in settings.events)))
    points = statistics.get("points") or {}
    state = ctx.store.state("event_finals", {})
    marked = 0
    for event in settings.events:
        finished = [run["date"] for run in alliance.split_runs(points.get(event.table), settings.inactivity_hours)
                    if (now - alliance.parse_time(run["date"])).total_seconds() >= settings.inactivity_hours * 3600]
        seen = state.setdefault(event.key, {})
        seen["sent_snapshots"] = sorted(set(seen.get("sent_snapshots", [])) | set(finished))
        marked += len(finished)
    ctx.store.set_state("event_finals", state)
    return marked


async def configure(bot: AllianceBot, guild, *, alliance_name: str, world: str, time_zone: str | None = None,
                    loot_minimum: int | None = None, day: str | None = None, at: str | None = None,
                    chosen: dict | None = None) -> dict:
    """Het werk van /setup: controleren, de alliantie opzoeken, kanalen klaarzetten en opslaan.

    Wat niet is opgegeven, blijft zoals het was (of krijgt de standaardwaarde). Geeft de instellingen."""
    old = bot.store.server(guild.id) or {}
    world = world.strip().upper()
    zone = (time_zone or old.get("timezone") or DEFAULT_TIMEZONE).strip()
    at = clock(at) if at else old.get("at") or "23:59"
    day = day or old.get("day") or "sunday"
    minimum = loot_minimum if loot_minimum is not None else old.get("loot_minimum", DEFAULT_MINIMUM)

    worlds = await bot.known_worlds()
    if worlds and world not in worlds:
        raise SetupError(f"Unknown world `{escape(world)}`. Pick one from the list, for example `{DEFAULT_WORLD}`.")
    if not valid_zone(zone):
        raise SetupError(f"Unknown time zone `{escape(zone)}`. Pick one from the list, for example `Europe/Amsterdam`.")
    if at is None:
        raise SetupError("Write the check time as HH:MM, for example `23:59`.")
    if day not in WEEKDAYS:
        raise SetupError("Pick the check day from the list.")

    tracker = bot.tracker(world)
    try:
        alliance_id = await tracker.alliance_id(alliance_name.strip())
        info = await tracker.alliance(alliance_id)
    except recruit.API_ERRORS as error:
        raise SetupError(f"Could not find the alliance **{escape(alliance_name)}** on {world}. Check the exact "
                         f"in-game name and the world. ({error})") from error
    if not info.get("players"):
        raise SetupError(f"GGE Tracker has no members for **{escape(alliance_name)}** on {world} yet.")

    try:
        channels, _ = await ensure_channels(guild, old.get("channels") or {}, chosen or {})
    except discord.Forbidden as error:
        raise SetupError("I need the **Manage Channels** permission to create the channels. Give it to my role, "
                         "or pick existing channels with the channel options of /setup.") from error

    # Wat /setup niet regelt (de scorebord-link, minimums van /minimum) blijft staan.
    data = {**old, "alliance_name": str(info.get("alliance_name") or alliance_name.strip()),
            "alliance_id": alliance_id, "world": world, "timezone": zone, "day": day, "at": at,
            "loot_minimum": int(minimum), "channels": channels}
    bot.store.save_server(guild.id, data)
    bot.boards.pop(guild.id, None)
    ctx = bot.reset_context(guild.id)
    if (old.get("alliance_id"), old.get("world")) != (alliance_id, world):
        forget_alliance(ctx)
        try:
            await mark_past_runs(ctx)
        except (*recruit.API_ERRORS, sqlite3.Error):
            log.exception("Afgelopen runs markeren mislukt voor server %s; oude uitslagen kunnen alsnog komen",
                          guild.id)
    log.info("Server %s gekoppeld aan %s (%s) op %s", guild.id, data["alliance_name"], alliance_id, world)
    return data


# --------------------------------------------------------------------------
# De bot
# --------------------------------------------------------------------------

class AllianceBot(discord.Client):
    def __init__(self, store: Store, *, api_key: str = "", home_guild: int | None = None,
                 sku_id: int | None = None, trial_days: int = 7, subscribe_text: str = "",
                 public_url: str = "", web_port: int = 8080):
        # Geen bevoorrechte intents nodig: de bot leest alleen zijn eigen berichten terug.
        super().__init__(intents=discord.Intents.default(), allowed_mentions=discord.AllowedMentions.none())
        self.store = store
        self.api_key = api_key
        self.home_guild = home_guild  # de eigen server: altijd actief, en alleen daar staan de eigenaarcommando's
        self.sku_id = sku_id          # het Discord-abonnement, zodra de bot geverifieerd is
        self.trial_days = trial_days
        self.subscribe_text = subscribe_text or (SKU_SUBSCRIBE_TEXT if sku_id else DEFAULT_SUBSCRIBE_TEXT)
        self.owner_ids: set[int] = set()  # uit de Developer Portal, bij het starten
        self.trackers: dict[str, recruit.Tracker] = {}
        self.throttle = Throttle(REQUESTS_PER_SECOND)
        self.contexts: dict[int, GuildContext] = {}
        self.entitled: dict[int, tuple[float, bool]] = {}  # server -> (opgevraagd, heeft Discord-abonnement)
        self.worlds: list[str] = []
        self.resource_asked: dict[int, float] = {}
        # Scorebord-pagina's: het adres van de bot op internet (leeg = geen pagina's) en per server de laatste pagina.
        self.public_url = public_url.rstrip("/")
        self.web_port = web_port
        self.web_runner: web.AppRunner | None = None
        self.boards: dict[int, tuple[float, str]] = {}
        self.board_locks: dict[int, asyncio.Lock] = {}
        self.tree = app_commands.CommandTree(self)
        register_commands(self)

    async def setup_hook(self) -> None:
        if self.public_url:  # eerst, zodat de gezondheidscheck van Fly meteen antwoord krijgt
            self.web_runner = web.AppRunner(self.web_app(), access_log=None)  # geen log: de links bevatten sleutels
            await self.web_runner.setup()
            await web.TCPSite(self.web_runner, "0.0.0.0", self.web_port).start()
            log.info("Scorebord-pagina's op %s (poort %d)", self.public_url, self.web_port)
        app = await self.application_info()
        self.owner_ids = {app.owner.id} | ({member.id for member in app.team.members} if app.team else set())
        self.store.prune()
        await self.tree.sync()
        if self.home_guild:
            await self.tree.sync(guild=discord.Object(self.home_guild))
        else:
            log.warning("ALLIANCE_BOT_HOME_GUILD_ID ontbreekt: /activate en /subscriptions zijn er dan niet")
        for loop in (self.weekly_checks, self.event_finals, self.reminders):
            loop.start()

    async def close(self) -> None:
        for loop in (self.weekly_checks, self.event_finals, self.reminders):
            loop.cancel()
        for tracker in self.trackers.values():
            await tracker.close()
        if self.web_runner is not None:
            await self.web_runner.cleanup()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Ingelogd als %s in %d server(s)", self.user, len(self.guilds))
        log.info("Uitnodigingslink: %s", discord.utils.oauth_url(
            self.user.id, permissions=BOT_PERMISSIONS, scopes=("bot", "applications.commands")))

    # Per server -----------------------------------------------------------

    def tracker(self, world: str) -> recruit.Tracker:
        if world not in self.trackers:
            self.trackers[world] = ThrottledTracker(world, self.api_key, self.throttle)
        return self.trackers[world]

    def context(self, guild_id: int | None) -> GuildContext | None:
        """De instellingen van een server zoals alliance.py ze nodig heeft; None zolang /setup niet gedaan is."""
        if guild_id is None:
            return None
        if guild_id not in self.contexts:
            data = self.store.server(guild_id)
            if not data:
                return None
            self.contexts[guild_id] = GuildContext(self, guild_id, data)
        return self.contexts[guild_id]

    def reset_context(self, guild_id: int) -> GuildContext | None:
        self.contexts.pop(guild_id, None)
        return self.context(guild_id)

    async def known_worlds(self, wait: float | None = None) -> list[str]:
        """De werelden die GGE-tracker kent; één keer opgehaald. Leeg als dat (nog) niet lukte."""
        if not self.worlds:
            try:
                data = await asyncio.wait_for(self.tracker(DEFAULT_WORLD).get("/servers", with_server=False), wait)
                self.worlds = [world for world in data or [] if isinstance(world, str)]
            except recruit.API_ERRORS as error:
                log.warning("Werelden van GGE-tracker ophalen mislukt: %s", error)
        return self.worlds

    # Scorebord-pagina -----------------------------------------------------

    def scoreboard_token(self, guild_id: int, renew: bool = False) -> str:
        """De geheime sleutel in de link van een server; nieuw als er nog geen is of als `renew`."""
        data = self.store.server(guild_id)
        if renew or not data.get("scoreboard_token"):
            data["scoreboard_token"] = secrets.token_urlsafe(16)
            self.store.save_server(guild_id, data)
            self.boards.pop(guild_id, None)
        return data["scoreboard_token"]

    async def scoreboard_html(self, guild_id: int) -> str:
        """De pagina van een server; hooguit BOARD_CACHE seconden oud, zodat vaak openen GGE-tracker niet belast."""
        cached = self.boards.get(guild_id)
        if cached and time.monotonic() - cached[0] < BOARD_CACHE:
            return cached[1]
        async with self.board_locks.setdefault(guild_id, asyncio.Lock()):  # tien mensen tegelijk: één keer maken
            cached = self.boards.get(guild_id)
            if cached and time.monotonic() - cached[0] < BOARD_CACHE:
                return cached[1]
            page = scorepage.render(await scorepage.build_data(self.context(guild_id)))
            self.boards[guild_id] = (time.monotonic(), page)
            return page

    def web_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/health", self.health_page)
        app.router.add_get("/s/{token}", self.scoreboard_page)
        return app

    async def health_page(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def scoreboard_page(self, request: web.Request) -> web.Response:
        token = request.match_info["token"]
        guild_id = self.store.server_by_token(token) if scorepage.TOKEN.fullmatch(token) else None
        if guild_id is None or self.context(guild_id) is None:
            return web.Response(status=404, text="Not found")
        headers = scorepage.HEADERS
        if not await self.has_access(guild_id):
            return web.Response(status=403, content_type="text/html", headers=headers, text=scorepage.notice(
                "Scoreboard paused", "This alliance's subscription to the bot has ended. The server owner can "
                                     "check it in Discord with /subscription."))
        try:
            page = await self.scoreboard_html(guild_id)
        except Exception:
            log.exception("Scorebord van server %s maken mislukt", guild_id)
            return web.Response(status=503, content_type="text/html", headers=headers, text=scorepage.notice(
                "Scoreboard unavailable", "GGE-tracker could not be reached. Try again in a few minutes."))
        return web.Response(content_type="text/html", headers=headers, text=page)

    # Toegang --------------------------------------------------------------

    async def has_access(self, guild_id: int) -> bool:
        if guild_id == self.home_guild or self.store.subscription(guild_id)["paid_until"] > time.time():
            return True
        return await self.entitled_to(guild_id)

    async def entitled_to(self, guild_id: int) -> bool:
        """Heeft de server een lopend Discord-abonnement? Tien minuten onthouden, om Discord te sparen."""
        if not self.sku_id:
            return False
        cached = self.entitled.get(guild_id)
        if cached and time.monotonic() - cached[0] < ACCESS_CACHE:
            return cached[1]
        found = False
        try:
            async for entitlement in self.entitlements(guild=discord.Object(guild_id),
                                                       skus=[discord.Object(self.sku_id)], exclude_ended=True):
                if not entitlement.is_expired():
                    found = True
                    break
        except discord.HTTPException as error:
            log.warning("Discord-abonnement van server %s opvragen mislukt: %s", guild_id, error)
            return cached[1] if cached else False
        self.entitled[guild_id] = (time.monotonic(), found)
        return found

    async def on_entitlement_create(self, entitlement: discord.Entitlement) -> None:
        self.entitled.pop(entitlement.guild_id, None)

    async def on_entitlement_update(self, entitlement: discord.Entitlement) -> None:
        self.entitled.pop(entitlement.guild_id, None)

    async def on_entitlement_delete(self, entitlement: discord.Entitlement) -> None:
        self.entitled.pop(entitlement.guild_id, None)

    def paywall(self, guild_id: int) -> dict:
        """Het antwoord voor een server zonder toegang; met een abonneerknop als er een SKU is."""
        reply = {"content": f"🔒 This bot isn't active in this server.\n{self.subscribe_text}\nServer ID: `{guild_id}`",
                 "ephemeral": True}
        if self.sku_id:
            view = discord.ui.View()
            view.add_item(discord.ui.Button(style=discord.ButtonStyle.premium, sku_id=self.sku_id))
            reply["view"] = view
        return reply

    async def access_text(self, guild_id: int) -> str:
        if guild_id == self.home_guild:
            return "✅ This is the bot owner's own server - always active."
        sub = self.store.subscription(guild_id)
        until = int(sub["paid_until"])
        if until > time.time():
            what = "Free trial" if sub["kind"] == "trial" else "Active"
            return f"✅ {what} until <t:{until}:D> (<t:{until}:R>)."
        if await self.entitled_to(guild_id):
            return "✅ Active (Discord subscription)."
        ended = f" It ended <t:{until}:R>." if until else ""
        return f"🔒 Not active.{ended}\n{self.subscribe_text}\nServer ID: `{guild_id}`"

    async def require_access(self, interaction: discord.Interaction) -> GuildContext | None:
        """De server van dit commando als hij is ingesteld en toegang heeft; anders antwoordt dit zelf."""
        ctx = self.context(interaction.guild_id)
        if ctx is None:
            await interaction.response.send_message(
                "This server isn't set up yet. The server owner can run `/setup`.", ephemeral=True)
            return None
        if not await self.has_access(interaction.guild_id):
            await interaction.response.send_message(**self.paywall(interaction.guild_id))
            return None
        return ctx

    def can_setup(self, interaction: discord.Interaction) -> bool:
        """Alleen de eigenaar van de server, of de eigenaar van de bot."""
        guild = interaction.guild
        return interaction.user.id in self.owner_ids or (guild is not None and interaction.user.id == guild.owner_id)

    # Berichten aan eigenaars ----------------------------------------------

    async def tell_owner(self, guild, text: str) -> bool:
        try:
            owner = guild.owner or await self.fetch_user(guild.owner_id)
            await owner.send(text)
        except discord.HTTPException as error:  # privéberichten uit, of de eigenaar is onbekend
            log.warning("Bericht aan de eigenaar van server %s mislukt: %s", guild.id, error)
            return False
        return True

    async def tell_bot_owners(self, text: str) -> None:
        for user_id in self.owner_ids:
            try:
                user = self.get_user(user_id) or await self.fetch_user(user_id)
                await user.send(text)
            except discord.HTTPException as error:
                log.warning("Bericht aan de eigenaar van de bot mislukt: %s", error)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Toegevoegd aan %s (%s)", guild.name, guild.id)
        await self.tell_bot_owners(f"➕ Added to **{escape(guild.name)}** (`{guild.id}`), owner <@{guild.owner_id}>, "
                                   f"{guild.member_count} members.")
        channel = guild.system_channel
        if channel is not None and channel.permissions_for(guild.me).send_messages:
            trial = f" The first {self.trial_days} days are free." if self.trial_days > 0 else ""
            try:
                await channel.send("👋 Thanks for adding me! The server owner can run `/setup` to connect your GGE "
                                   f"alliance and create the loot check and event result channels.{trial}")
            except discord.HTTPException:
                pass

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        log.info("Verwijderd uit %s (%s)", guild.name, guild.id)
        await self.tell_bot_owners(f"➖ Removed from **{escape(guild.name)}** (`{guild.id}`).")

    # Terugkerende taken ---------------------------------------------------

    async def active_contexts(self) -> list[GuildContext]:
        found = []
        for guild in self.guilds:
            ctx = self.context(guild.id)
            if ctx is not None and await self.has_access(guild.id):
                found.append(ctx)
        return found

    async def run_weekly_checks(self, now: datetime | None = None) -> None:
        """Alle buitchecks die nu aan de beurt zijn, tot WEEKLY_PARALLEL tegelijk.

        Veel allianties houden de standaardtijd (zondag 23:59, vlak voor de wekelijkse reset van de buit).
        Na elkaar zou de laatste pas minuten later aan de beurt zijn, mogelijk na de reset. Ook telt voor
        iedereen hetzelfde moment, zodat wie op een vrije plek wacht niet na middernacht valt en overslaat."""
        now = now or datetime.now(timezone.utc)
        slots = asyncio.Semaphore(WEEKLY_PARALLEL)

        async def check(ctx: GuildContext) -> None:
            async with slots:
                try:
                    await alliance.weekly_check(ctx, now)
                except Exception:
                    log.exception("Buitcheck van server %s mislukt", ctx.guild_id)

        await asyncio.gather(*(check(ctx) for ctx in await self.active_contexts()
                               if ctx.alliance_settings.resource_channel))

    async def run_event_finals(self, now: datetime | None = None) -> None:
        # Na elkaar, zodat GGE-tracker niet tientallen aanvragen tegelijk krijgt.
        for ctx in await self.active_contexts():
            if ctx.alliance_settings.events:
                try:
                    await alliance.event_finals(ctx, now)
                except Exception:
                    log.exception("Eindscores van server %s controleren mislukt", ctx.guild_id)

    async def send_reminders(self, now: float | None = None) -> None:
        """Een herinnering een paar dagen voor het einde, en één bericht als de toegang voorbij is."""
        now = time.time() if now is None else now
        for guild in self.guilds:
            if guild.id == self.home_guild:
                continue
            sub = self.store.subscription(guild.id)
            until = sub["paid_until"]
            if not until or await self.entitled_to(guild.id):
                continue
            what = "free trial" if sub["kind"] == "trial" else "subscription"
            footer = f"\n{self.subscribe_text}\nServer ID: `{guild.id}`"
            if now < until <= now + REMIND_DAYS * DAY and sub["reminded"] != until:
                await self.tell_owner(guild, f"⏰ The alliance bot {what} for **{escape(guild.name)}** ends "
                                             f"<t:{int(until)}:R>.{footer}")
                self.store.mark(guild.id, reminded=until)
            elif until <= now and sub["ended"] != until:
                await self.tell_owner(guild, f"🔒 The alliance bot {what} for **{escape(guild.name)}** has ended. "
                                             f"The loot check and event results are paused.{footer}")
                await self.tell_bot_owners(f"🔒 {what.capitalize()} ended: **{escape(guild.name)}** (`{guild.id}`).")
                self.store.mark(guild.id, ended=until)

    @tasks.loop(minutes=1)
    async def weekly_checks(self) -> None:
        try:
            await self.run_weekly_checks()
        except Exception:  # een fout mag de lus niet stoppen
            log.exception("Buitchecks mislukt")

    @tasks.loop(minutes=10)
    async def event_finals(self) -> None:
        try:
            await self.run_event_finals()
        except Exception:
            log.exception("Eindscores controleren mislukt")

    @tasks.loop(hours=1)
    async def reminders(self) -> None:
        try:
            await self.send_reminders()
        except Exception:
            log.exception("Herinneringen versturen mislukt")

    @weekly_checks.before_loop
    @event_finals.before_loop
    @reminders.before_loop
    async def wait_for_guilds(self) -> None:
        await self.wait_until_ready()


# --------------------------------------------------------------------------
# Commando's
# --------------------------------------------------------------------------

def setup_summary(data: dict, access: str, problems: list[str]) -> str:
    channels = data["channels"]
    minimum = f", minimum {recruit.fmt(data['loot_minimum'])}" if data["loot_minimum"] else ""
    lines = [
        f"✅ **{escape(data['alliance_name'])}** on **{data['world']}** is connected.",
        f"**Weekly loot check:** every {data['day'].title()} at {data['at']} ({data['timezone']}) in "
        f"<#{channels['loot']}>{minimum}",
        "**Event results** (posted automatically when an event ends): "
        + " · ".join(f"{kind.title()} <#{channels[kind]}>" for kind in CHANNELS if kind != "loot"),
        "Results of events that already ended are not posted; moderators can post them with `/postevent`.",
        "", f"**Access:** {access}",
    ]
    if problems:
        lines += ["", "⚠️ **I am missing permissions in:**", *problems,
                  "Give my role these permissions in those channels, otherwise nothing gets posted there."]
    return "\n".join(lines)


def not_found(name: str, suggestions: list[str]) -> str:
    hint = f"\nDid you mean: {', '.join(escape(other) for other in suggestions[:10])}" if suggestions else ""
    return f"No player called **{escape(name)}** found.{hint}"


def register_commands(bot: AllianceBot) -> None:
    tree = bot.tree

    async def moderator(interaction: discord.Interaction) -> GuildContext | None:
        # Discord verbergt deze commando's al voor wie geen rollen mag beheren; dit dekt aangepaste instellingen af.
        if not interaction.permissions.manage_roles:
            await interaction.response.send_message("⛔ You need the Manage Roles permission for this.", ephemeral=True)
            return None
        return await bot.require_access(interaction)

    async def world_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        worlds = await bot.known_worlds(wait=2)  # een keuzelijst moet binnen drie seconden antwoorden
        current = current.strip().upper()
        return [app_commands.Choice(name=world, value=world) for world in worlds if current in world][:25]

    async def zone_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.strip().casefold()
        zones = sorted(available_timezones()) if current else COMMON_ZONES
        return [app_commands.Choice(name=zone, value=zone) for zone in zones if current in zone.casefold()][:25]

    @tree.command(name="setup", description="Connect your GGE alliance and create the result channels (server owner)")
    @app_commands.rename(time_zone="timezone")
    @app_commands.describe(
        alliance_name="Alliance name exactly as in the game",
        world="Game world the alliance plays on, for example E4K_WORLD2",
        time_zone="Time zone for the weekly loot check and dates (default UTC)",
        loot_minimum="Weekly loot below this is flagged; 0 = no minimum (default 8,000,000)",
        check_day="Day of the weekly loot check (default Sunday)",
        check_time="Time of the weekly loot check as HH:MM (default 23:59)",
        loot_channel="Existing channel for the weekly loot check (empty = create one)",
        nomad_channel="Existing channel for Nomad results (empty = create one)",
        samurai_channel="Existing channel for Samurai results (empty = create one)",
        berimond_channel="Existing channel for Berimond results (empty = create one)",
        bloodcrow_channel="Existing channel for Bloodcrow results (empty = create one)",
    )
    @app_commands.choices(check_day=[app_commands.Choice(name=day.title(), value=day) for day in WEEKDAYS])
    @app_commands.autocomplete(world=world_choices, time_zone=zone_choices)
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup(interaction: discord.Interaction, alliance_name: app_commands.Range[str, 1, 60], world: str,
                    time_zone: Optional[str] = None,
                    loot_minimum: Optional[app_commands.Range[int, 0, 10_000_000_000]] = None,
                    check_day: Optional[app_commands.Choice[str]] = None, check_time: Optional[str] = None,
                    loot_channel: Optional[discord.TextChannel] = None,
                    nomad_channel: Optional[discord.TextChannel] = None,
                    samurai_channel: Optional[discord.TextChannel] = None,
                    berimond_channel: Optional[discord.TextChannel] = None,
                    bloodcrow_channel: Optional[discord.TextChannel] = None):
        if not bot.can_setup(interaction):
            await interaction.response.send_message("⛔ Only the server owner can run /setup.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        chosen = {"loot": loot_channel, "nomad": nomad_channel, "samurai": samurai_channel,
                  "berimond": berimond_channel, "bloodcrow": bloodcrow_channel}
        try:
            data = await configure(bot, guild, alliance_name=alliance_name, world=world, time_zone=time_zone,
                                   loot_minimum=loot_minimum, day=check_day.value if check_day else None,
                                   at=check_time, chosen={kind: channel for kind, channel in chosen.items() if channel})
        except SetupError as error:
            await interaction.followup.send(f"⚠️ {error}", ephemeral=True)
            return
        except Exception as error:
            log.exception("/setup mislukt in server %s", guild.id)
            await interaction.followup.send(f"⚠️ Setup failed: {error}", ephemeral=True)
            return
        if not await bot.has_access(guild.id):
            bot.store.start_trial(guild.id, bot.trial_days)
        text = setup_summary(data, await bot.access_text(guild.id), missing_permissions(guild, data["channels"]))
        await interaction.followup.send(text, ephemeral=True)

    @tree.command(name="subscription", description="Show whether the alliance bot is active in this server")
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.guild_only()
    async def subscription(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await bot.access_text(interaction.guild_id), ephemeral=True)

    @tree.command(name="scoreboard", description="Get the link to the alliance scoreboard page - only you see it")
    @app_commands.describe(new_link="Make a new link and stop the old one (Manage Server)")
    @app_commands.guild_only()
    async def scoreboard(interaction: discord.Interaction, new_link: bool = False):
        if not bot.public_url:
            await interaction.response.send_message("The scoreboard page is not available on this bot.",
                                                    ephemeral=True)
            return
        if new_link and not (interaction.permissions.manage_guild or bot.can_setup(interaction)):
            await interaction.response.send_message("⛔ You need the Manage Server permission for a new link.",
                                                    ephemeral=True)
            return
        ctx = await bot.require_access(interaction)
        if ctx is None:
            return
        url = f"{bot.public_url}/s/{bot.scoreboard_token(interaction.guild_id, renew=new_link)}"
        lines = [f"**{escape(ctx.alliance_settings.alliance_name)} scoreboard:** {url}",
                 "Weekly loot and the last event runs of every member. Anyone with this link can open it."]
        if new_link:
            lines.insert(0, "🔁 New link made; the old one no longer works.")
            log.info("Nieuwe scorebord-link voor server %s door %s", interaction.guild_id, interaction.user)
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    minimum_boards = [("loot", "Loot")] + [(scorepage.board_key(key), label) for key, label in scorepage.EVENTS]

    @tree.command(name="minimum", description="Set the alliance minimum for loot or an event, shown on the scoreboard")
    @app_commands.describe(board="Loot or an event",
                           amount="For example 25M, 150k or 8000000; 0 or none = no minimum")
    @app_commands.choices(board=[app_commands.Choice(name=label, value=key) for key, label in minimum_boards])
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def minimum(interaction: discord.Interaction, board: app_commands.Choice[str],
                      amount: app_commands.Range[str, 1, 20]):
        ctx = await moderator(interaction)
        if ctx is None:
            return
        try:
            value = scorepage.parse_amount(amount)
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Write an amount such as 25M, 150k or 8000000, or 0 for no minimum.", ephemeral=True)
            return
        data = bot.store.server(interaction.guild_id)
        if board.value == "loot":
            data["loot_minimum"] = value or 0
        else:
            data.setdefault("minimums", {})[board.value] = value
        bot.store.save_server(interaction.guild_id, data)
        bot.reset_context(interaction.guild_id)
        bot.boards.pop(interaction.guild_id, None)
        shown = recruit.fmt(value) if value else "no minimum"
        extra = " The weekly loot check uses it too." if board.value == "loot" else ""
        await interaction.response.send_message(f"✅ {board.name}: {shown}.{extra}", ephemeral=True)

    @tree.command(name="resourcecheck", description="Show the alliance loot check right now - only you see it")
    @app_commands.guild_only()
    async def resource_check(interaction: discord.Interaction):
        # Voor iedereen, maar het antwoord is alleen voor de aanvrager; de wekelijkse post blijft in het kanaal.
        last = bot.resource_asked.get(interaction.user.id, 0)
        if time.monotonic() - last < RESOURCE_COOLDOWN:
            await interaction.response.send_message(
                "Please wait a minute before asking for the loot check again.", ephemeral=True)
            return
        ctx = await bot.require_access(interaction)
        if ctx is None:
            return
        bot.resource_asked[interaction.user.id] = time.monotonic()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            content, file = await alliance.resource_report(ctx, save=False)  # telt niet als de wekelijkse check
        except Exception as error:
            log.exception("Buitcheck met de hand mislukt")
            await interaction.followup.send(f"Could not run the loot check: {error}", ephemeral=True)
            return
        await interaction.followup.send(content, file=file, ephemeral=True)

    @tree.command(name="player", description="Show everything GGE-tracker knows about a player - only you see it")
    @app_commands.describe(name="In-game name of the player")
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def player(interaction: discord.Interaction, name: app_commands.Range[str, 1, 40]):
        ctx = await moderator(interaction)
        if ctx is None:
            return
        name = name.strip()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            card = await alliance.player_card(ctx, name)
        except Exception as error:
            log.exception("Speler opzoeken mislukt")
            await interaction.followup.send(f"Could not look up that player: {error}", ephemeral=True)
            return
        if isinstance(card, discord.Embed):
            await interaction.followup.send(embed=card, ephemeral=True)
        else:
            await interaction.followup.send(not_found(name, card), ephemeral=True)

    @tree.command(name="events", description="Look up a player's score per event run - pick the event afterwards")
    @app_commands.describe(name="In-game name of the player")
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def player_events(interaction: discord.Interaction, name: app_commands.Range[str, 1, 40]):
        ctx = await moderator(interaction)
        if ctx is None:
            return
        name = name.strip()
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            card = await alliance.player_events(ctx, name)
        except Exception as error:
            log.exception("Eventscores van speler opzoeken mislukt")
            await interaction.followup.send(f"Could not look up that player: {error}", ephemeral=True)
            return
        if isinstance(card, discord.Embed):
            await interaction.followup.send(embed=card, view=alliance.EventPicker(ctx, name), ephemeral=True)
        else:
            await interaction.followup.send(not_found(name, card), ephemeral=True)

    def score_command(command: str, label: str) -> None:
        @tree.command(name=command, description=f"Privately check the latest {label} scores of the alliance")
        @app_commands.default_permissions(manage_roles=True)
        @app_commands.guild_only()
        async def scores(interaction: discord.Interaction):
            ctx = await moderator(interaction)
            if ctx is None:
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                content, files = await alliance.current_scores(ctx, command)
            except Exception as error:
                log.exception("Eventscores opzoeken mislukt")
                await interaction.followup.send(f"Could not check {command} scores: {error}", ephemeral=True)
                return
            await interaction.followup.send(content, files=files, ephemeral=True)

    for command, (label, _) in alliance.SCORE_COMMANDS.items():
        score_command(command, label)

    @tree.command(name="postevent",
                  description="Post the alliance results of event runs in that event's chat - pick them from a menu")
    @app_commands.default_permissions(manage_roles=True)
    @app_commands.guild_only()
    async def post_event(interaction: discord.Interaction):
        ctx = await moderator(interaction)
        if ctx is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            menu = await alliance.post_menu(ctx, channel_id=interaction.channel_id)  # in een eventkanaal: alleen dat
        except Exception as error:
            log.exception("Eventuitslagen ophalen mislukt")
            await interaction.followup.send(f"Could not load the event results: {error}", ephemeral=True)
            return
        menu.message = await interaction.followup.send(menu.text(), view=menu, ephemeral=True)

    # Eigenaarcommando's: alleen in de eigen server, zodat klanten ze niet zien ----

    if not bot.home_guild:
        return
    home = discord.Object(bot.home_guild)

    async def owner_only(interaction: discord.Interaction) -> bool:
        if interaction.user.id in bot.owner_ids:
            return True
        await interaction.response.send_message("⛔ Only the bot owner can do this.", ephemeral=True)
        return False

    async def server_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.strip().casefold()
        return [app_commands.Choice(name=f"{guild.name} ({guild.id})"[:100], value=str(guild.id))
                for guild in sorted(bot.guilds, key=lambda guild: guild.name.casefold())
                if current in guild.name.casefold() or current in str(guild.id)][:25]

    def server_id(text: str) -> int | None:
        return int(text.strip()) if text.strip().isdigit() else None

    @tree.command(name="activate", description="Unlock a server for a number of days after it paid", guild=home)
    @app_commands.describe(server="The server (pick from the list or paste its ID)", days="Days to add (default 30)")
    @app_commands.autocomplete(server=server_choices)
    @app_commands.default_permissions(administrator=True)
    async def activate(interaction: discord.Interaction, server: str, days: app_commands.Range[int, 1, 400] = 30):
        if not await owner_only(interaction):
            return
        guild_id = server_id(server)
        if guild_id is None:
            await interaction.response.send_message("Pick a server from the list or paste its ID.", ephemeral=True)
            return
        until = int(bot.store.extend(guild_id, days))
        guild = bot.get_guild(guild_id)
        name = escape(guild.name) if guild else "a server the bot is not in yet"
        await interaction.response.send_message(
            f"✅ **{name}** (`{guild_id}`) is active until <t:{until}:D> (<t:{until}:R>).", ephemeral=True)
        log.info("Server %s actief tot %s (+%d dagen) door %s", guild_id, until, days, interaction.user)
        if guild is not None:
            await bot.tell_owner(guild, f"✅ Thanks! The alliance bot is active in **{escape(guild.name)}** "
                                        f"until <t:{until}:D>.")

    @tree.command(name="deactivate", description="End a server's access right away", guild=home)
    @app_commands.describe(server="The server (pick from the list or paste its ID)")
    @app_commands.autocomplete(server=server_choices)
    @app_commands.default_permissions(administrator=True)
    async def deactivate(interaction: discord.Interaction, server: str):
        if not await owner_only(interaction):
            return
        guild_id = server_id(server)
        if guild_id is None:
            await interaction.response.send_message("Pick a server from the list or paste its ID.", ephemeral=True)
            return
        bot.store.end(guild_id)
        await interaction.response.send_message(f"🔒 Access of `{guild_id}` ended.", ephemeral=True)
        log.info("Toegang van server %s beëindigd door %s", guild_id, interaction.user)

    @tree.command(name="subscriptions", description="List every server the bot is in and its access", guild=home)
    @app_commands.default_permissions(administrator=True)
    async def subscriptions(interaction: discord.Interaction):
        if not await owner_only(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now, lines, active = time.time(), [], 0
        for guild in sorted(bot.guilds, key=lambda guild: guild.name.casefold()):
            data = bot.store.server(guild.id)
            sub = bot.store.subscription(guild.id)
            until = int(sub["paid_until"])
            if guild.id == bot.home_guild:
                status = "home server"
            elif until > now:
                status = f"{'trial' if sub['kind'] == 'trial' else 'paid'} until <t:{until}:d>"
            elif await bot.entitled_to(guild.id):
                status = "Discord subscription"
            else:
                status = f"🔒 ended <t:{until}:R>" if until else "🔒 never active"
            active += not status.startswith("🔒")
            what = f"{escape(data['alliance_name'])} on {data['world']}" if data else "not set up"
            lines.append(f"**{escape(guild.name)}** `{guild.id}` · {what} · {status}")
        chunks, chunk = [], f"**{active} of {len(lines)} servers active**"
        for line in lines:
            if len(chunk) + len(line) > 1900:
                chunks.append(chunk)
                chunk = ""
            chunk += "\n" + line
        for text in chunks + [chunk]:
            await interaction.followup.send(text, ephemeral=True)


# --------------------------------------------------------------------------
# Starten
# --------------------------------------------------------------------------

def main() -> None:
    load_dotenv()
    token = os.getenv("ALLIANCE_BOT_TOKEN")
    if not token:
        raise SystemExit("ALLIANCE_BOT_TOKEN ontbreekt in .env. Zie ALLIANCEBOT.md, stap 1.")
    bot = AllianceBot(
        Store(os.getenv("ALLIANCE_BOT_DATABASE") or "alliancebot.db"),
        api_key=os.getenv("GGE_TRACKER_API_KEY", ""),
        home_guild=int(os.getenv("ALLIANCE_BOT_HOME_GUILD_ID") or 0) or None,
        sku_id=int(os.getenv("ALLIANCE_BOT_SKU_ID") or 0) or None,
        trial_days=int(os.getenv("ALLIANCE_BOT_TRIAL_DAYS") or 7),
        subscribe_text=os.getenv("ALLIANCE_BOT_SUBSCRIBE_TEXT", ""),
        public_url=os.getenv("ALLIANCE_BOT_PUBLIC_URL", ""),
        web_port=int(os.getenv("ALLIANCE_BOT_WEB_PORT") or 8080),
    )
    # Hooguit vier bestanden van 5 MB, zodat het log op een server nooit de schijf volschrijft.
    file_handler = logging.handlers.RotatingFileHandler(
        os.getenv("ALLIANCE_BOT_LOG_FILE") or "alliancebot.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(file_handler)
    bot.run(token, root_logger=True)


if __name__ == "__main__":
    main()
