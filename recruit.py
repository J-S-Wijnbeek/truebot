"""Recruit search voor de Vertaalbot.

Zoekt spelers op buit, level, might en eventscores via de openbare GGE-tracker API.
Hoort bij bot.py; zie README.md voor de werking.
"""

from __future__ import annotations

import asyncio
import copy
import io
import logging
import math
import time
from typing import NamedTuple
from urllib.parse import quote as url_quote

import aiohttp
import discord
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

log = logging.getLogger("vertaalbot")

API_URL = "https://api.gge-tracker.com/api/v1"
# Zelfde ID als in de oude rollenbot, zodat het startbericht dat al in de server staat blijft werken.
OPEN_BUTTON = "recruit:open"
LAUNCH_TEXT = ("## Recruit search\nOpen the private filter panel to run a one-time search or set up "
               "the Daily scan with your chosen filters.")
EVENTS = {  # keuze in het paneel -> naam en tabel bij GGE-tracker
    "nomad": {"label": "Nomad", "table": "player_event_nomad_history"},
    "samurai": {"label": "Samurai", "table": "player_event_samurai_history"},
    "bloodcrow": {"label": "Bloodcrow", "table": "player_event_bloodcrow_history"},
    "war_realms": {"label": "War Realms", "table": "player_event_war_realms_history"},
    "berimond_invasion": {"label": "Berimond Invasion", "table": "player_event_berimond_invasion_history"},
    "berimond_kingdom": {"label": "Berimond Kingdom", "table": "player_event_berimond_kingdom_history"},
}
PAGE_SIZE = 100
MAX_PAGES = 15         # hooguit de 1500 beste plunderaars die door de filters komen
MAX_LOOKUPS = 1500     # nieuwe aanvragen per zoekopdracht; onthouden scores tellen niet mee
LOOKUP_DELAY = 0.2     # hooguit 5 aanvragen per seconde; anoniem mag 30 per 5 seconden
TIME_BUDGET = 13 * 60  # Discord laat een antwoord 15 minuten bewerken, dus op tijd stoppen
CACHE_HOURS = 72       # een eventscore verandert alleen als een event afloopt
DAILY_RESULTS = 1000
DAY = 86400

escape = discord.utils.escape_markdown


class TrackerError(Exception):
    """GGE-tracker gaf een fout terug."""


API_ERRORS = (TrackerError, aiohttp.ClientError, asyncio.TimeoutError)


def quote(value) -> str:
    """Eén stuk van een URL-pad; een / of spatie in een spelersnaam wordt gecodeerd."""
    return url_quote(str(value), safe="")


def number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def fmt(value) -> str:
    """1234567 -> '1,234,567'."""
    return f"{round(number(value)):,}"


def default_filters() -> dict:
    return {
        "min_loot": 8_000_000, "min_level": None, "min_might": None, "max_might": None, "min_honor": None,
        "no_alliance": False, "skip_alliances": {},  # alliantie-ID -> naam
        "events": [], "event_minimums": {}, "runs": 3, "results": 25,
    }


def filter_line(filters: dict) -> str:
    events = ", ".join(f"{EVENTS[key]['label']} >= {fmt(filters['event_minimums'].get(key))}"
                       for key in filters["events"])
    parts = [
        f"loot >= {fmt(filters['min_loot'])}" if filters["min_loot"] else "any loot",
        "no alliance" if filters["no_alliance"] else "any alliance",
        filters["skip_alliances"] and "skip alliances: " + ", ".join(filters["skip_alliances"].values()),
        filters["min_level"] and f"level >= {filters['min_level']}",
        filters["min_might"] is not None and f"might >= {fmt(filters['min_might'])}",
        filters["max_might"] is not None and f"might <= {fmt(filters['max_might'])}",
        filters["min_honor"] is not None and f"honor >= {fmt(filters['min_honor'])}",
        events and f"{events} (best of last {filters['runs']} runs)",
    ]
    return "Filters: " + ", ".join(part for part in parts if part)


# --------------------------------------------------------------------------
# GGE-tracker
# --------------------------------------------------------------------------

class Tracker:
    """Kleine client voor de openbare GGE-tracker API (https://api.gge-tracker.com/api/v1/docs).

    Een sleutel is niet nodig; anonieme aanvragen hebben een limiet, een partnersleutel verhoogt die.
    """

    def __init__(self, server: str = "E4K_WORLD2", api_key: str = ""):
        self.server = server
        self.api_key = api_key
        self.session: aiohttp.ClientSession | None = None

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def get(self, path: str, *, with_server: bool = True, **query):
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        headers = {"Accept": "application/json", "User-Agent": "Vertaalbot/1.0 (recruit search)"}
        if with_server:
            headers["gge-server"] = self.server
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        params = {key: str(value) for key, value in query.items() if value is not None}
        for attempt in range(3):
            async with self.session.get(API_URL + path, headers=headers, params=params) as response:
                status, wait = response.status, response.headers.get("Retry-After", "")
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
            if status == 429 and attempt < 2:
                await asyncio.sleep(float(wait) if wait.isdigit() else 5)
                continue
            details = body if isinstance(body, dict) else {}
            if details.get("code") in ("INVALID_SERVER", "SERVER_UNAVAILABLE"):
                raise TrackerError(f'GGE-tracker does not accept server "{self.server}". Check GGE_SERVER '
                                   f"against {API_URL}/servers")
            if status >= 400:
                raise TrackerError(f"GGE-tracker answered {status}: {details.get('error') or 'no details'}")
            if details.get("error"):  # sommige 'niet gevonden'-antwoorden komen als 200 met een foutveld
                raise TrackerError(f"GGE-tracker: {details['error']}")
            return body

    async def top_alliances(self, limit: int = 20) -> list[dict]:
        """De sterkste allianties van de server, op might."""
        alliances, page = [], 1
        while len(alliances) < limit:
            data = await self.get("/alliances", page=page, orderBy="might_current", orderType="DESC")
            current = (data or {}).get("alliances") or []
            alliances += current
            if len(current) < 15:  # laatste pagina
                break
            page += 1
        return alliances[:limit]

    async def players(self, **filters) -> dict:
        """Spelers van de hele server; `filters` zijn de queryparameters van /players."""
        return await self.get("/players", **filters) or {}

    async def event_runs(self, player_id: str, table: str) -> list[dict]:
        """Per run van een event: started_at, ended_at en de eindscore (point), oudste eerst."""
        data = await self.get(f"/statistics/player/{quote(player_id)}/{table}/occurrences", with_server=False)
        return (data or {}).get("occurrences") or []

    async def event_scores(self, player_id: str, table: str) -> list[int]:
        """De eindscore van een speler per run van een event, oudste eerst."""
        return [round(number(run.get("point"))) for run in await self.event_runs(player_id, table)]

    async def alliance_id(self, name: str) -> str:
        data = await self.get(f"/alliances/name/{quote(name)}") or {}
        if not data.get("alliance_id"):
            raise TrackerError(f'Alliance "{name}" was not found on {self.server}')
        return str(data["alliance_id"])

    async def alliance(self, alliance_id: str) -> dict:
        """De alliantie met haar leden: player_id, player_name, level, loot_current, ..."""
        return await self.get(f"/alliances/id/{quote(alliance_id)}", with_server=False) or {}

    async def alliance_statistics(self, alliance_id: str, tables: list[str]) -> dict:
        """De scoregeschiedenis van de leden per eventtabel: {"points": {tabel: [{date, player_id, point}]}}."""
        return await self.get(f"/statistics/alliance/{quote(alliance_id)}", events=",".join(tables)) or {}

    async def alliance_updates(self, alliance_id: str) -> list[dict]:
        """Wie er bij de alliantie in- en uitging, nieuwste eerst: player_id, player_name,
        old_alliance_id, new_alliance_id en created_at. Gaat terug tot het begin van GGE-tracker."""
        data = await self.get(f"/updates/alliances/{quote(alliance_id)}/players")
        updates = data.get("updates") if isinstance(data, dict) else None
        if not isinstance(updates, list):
            raise TrackerError("GGE-tracker returned no member history for the alliance")
        return updates

    async def player_points(self, player_id: str, tables: list[str], days: int) -> dict[str, list[dict]]:
        """Alle metingen van één speler van de laatste `days` dagen, per eventtabel: {tabel: [{date, point}]}."""
        data = await self.get(f"/statistics/player/{quote(player_id)}", with_server=False,
                              events=",".join(tables), since=days) or {}
        return data.get("points") or {}

    async def player_by_name(self, name: str) -> dict:
        return await self.get(f"/players/{quote(name)}") or {}

    async def player_suggestions(self, text: str) -> list[str]:
        """Hooguit tien spelers waarvan de naam `text` bevat."""
        data = await self.get("/players/search", query=text) or {}
        return [str(item["name"]) for item in data.get("suggestions") or []]

    async def player_profile(self, player_id: str) -> dict:
        """Speler, kastelen, positie op de ranglijst, oude namen en oude allianties in één aanvraag."""
        return await self.get(f"/players/{quote(player_id)}/profile", with_server=False,
                              include="castles,rank,names,alliances") or {}


# --------------------------------------------------------------------------
# Zoeken
# --------------------------------------------------------------------------

async def find_recruits(tracker: Tracker, store, filters: dict, wanted: int, progress=None) -> dict:
    """Zoekt hooguit `wanted` spelers die door alle filters komen, de beste plunderaars eerst.

    `progress(tekst)` wordt af en toe aangeroepen tijdens het opzoeken van eventscores.
    """
    events = filters["events"]
    skip = set(filters["skip_alliances"])
    started = time.monotonic()

    # Stap 1: de hele server filteren op buit, level, might en alliantie.
    base = dict(
        size=PAGE_SIZE, orderBy="loot_current", orderType="DESC", banFilter=0,
        minLoot=filters["min_loot"] or None, minLevel=filters["min_level"],
        minMight=filters["min_might"], maxMight=filters["max_might"], minHonor=filters["min_honor"],
        allianceFilter=0 if filters["no_alliance"] else None,
    )
    candidates, total = [], None
    for page in range(1, MAX_PAGES + 1):
        data = await tracker.players(**base, page=page)
        players = data.get("players") or []
        if total is None:
            total = round(number((data.get("pagination") or {}).get("total_items_count"))) or None
        candidates += [player for player in players if str(player.get("alliance_id")) not in skip]
        # Zonder eventfilter is de eerste lading genoeg; met eventfilter vallen er nog veel af.
        if len(players) < PAGE_SIZE or (not events and len(candidates) >= wanted):
            break

    def to_row(player: dict) -> dict:
        return {
            "id": str(player["player_id"]), "name": str(player["player_name"]),
            "alliance": player.get("alliance_name") or "",
            "level": round(number(player.get("level"))) or None,
            "legendary_level": round(number(player.get("legendary_level"))) or None,
            "loot": round(number(player.get("loot_current"))), "might": round(number(player.get("might_current"))),
            "honor": round(number(player.get("honor"))), "scores": {},
        }

    rows: list[dict] = []
    result = {"rows": rows, "total": total, "candidates": len(candidates), "checked": 0,
              "lookups": 0, "from_memory": 0, "capped": False, "out_of_time": False}
    if not events:
        rows += [to_row(player) for player in candidates[:wanted]]
        return result

    # Stap 2: de eventscores per kandidaat. Onthouden scores zijn er meteen; elke andere
    # kost één aanvraag, met een maximum per zoekopdracht.
    skipped = 0  # spelers die niet bekeken zijn omdat het maximum of de tijd op was

    async def scores_of(row: dict, key: str) -> list[int] | None:
        nonlocal skipped
        table = EVENTS[key]["table"]
        scores = store.event_scores(table, row["id"], CACHE_HOURS * 3600)
        if scores is not None:
            result["from_memory"] += 1
            return scores
        out_of_time = time.monotonic() - started > TIME_BUDGET
        if out_of_time or result["lookups"] >= MAX_LOOKUPS:
            result["capped"], result["out_of_time"] = True, out_of_time
            skipped += 1
            return None
        if result["lookups"]:
            await asyncio.sleep(LOOKUP_DELAY)
        result["lookups"] += 1
        try:
            scores = await tracker.event_scores(row["id"], table)
        except API_ERRORS as error:
            log.warning("%s opzoeken voor %s mislukt: %s", EVENTS[key]["label"], row["name"], error)
            return None
        store.set_event_scores(table, row["id"], scores)
        if progress and result["lookups"] % 20 == 0:
            left = (len(candidates) - result["checked"]) * len(events) * (LOOKUP_DELAY + 0.15)
            await progress(f"Looked up {result['lookups']} event scores ({result['from_memory']} from "
                           f"memory), {len(rows)} match so far... (up to ~{math.ceil(left / 60)} min left)")
        return scores

    for player in candidates:
        if len(rows) >= wanted:
            break
        row = to_row(player)
        for key in events:
            scores = await scores_of(row, key)
            recent = (scores or [])[-filters["runs"]:]
            if not recent or max(recent) < (filters["event_minimums"].get(key) or 0):
                break
            row["scores"][key] = {"best": max(recent), "last": recent[-1], "runs": len(recent)}
        else:
            rows.append(row)  # voldoet aan elk gekozen event
        result["checked"] += 1
    result["checked"] -= skipped
    result["capped"] = result["capped"] and len(rows) < wanted
    return result


# --------------------------------------------------------------------------
# Uitkomst: bericht en spreadsheet
# --------------------------------------------------------------------------

HEADER_FILL = PatternFill("solid", fgColor="FF1F3A5F")
HEADER_FONT = Font(bold=True, color="FFFFFFFF")


def build_workbook(title: str, line: str, rows: list[dict], events: list[str]) -> bytes:
    """Eén werkblad met elke speler die door de filters kwam."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Recruits"
    sheet.freeze_panes = "A5"
    sheet["A1"], sheet["A2"] = title, line
    sheet["A1"].font = Font(bold=True, size=14)
    sheet["A2"].font = Font(italic=True, color="FF666666")

    columns = [("#", 6), ("Player", 24), ("Alliance", 22), ("Level", 9),
               ("Loot (this week)", 18), ("Might", 16), ("Honor", 12)]
    for key in events:
        columns += [(f"{EVENTS[key]['label']} best", 20), (f"{EVENTS[key]['label']} last run", 20)]
    for index, (header, width) in enumerate(columns, start=1):
        cell = sheet.cell(row=4, column=index, value=header)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[4].height = 20

    for rank, row in enumerate(rows, start=1):
        level = f"{row['level']}/{row['legendary_level']}" if row["legendary_level"] else row["level"]
        values = [rank, row["name"], row["alliance"] or "-", level, row["loot"], row["might"], row["honor"]]
        for key in events:
            values += [row["scores"][key]["best"], row["scores"][key]["last"]]
        sheet.append(values)
        cells = sheet[sheet.max_row]
        for cell in cells[1:3]:
            cell.data_type = "s"  # een naam die met = begint is tekst, geen formule
        for cell in cells[4:]:
            cell.number_format = "#,##0"
    if rows:
        sheet.auto_filter.ref = f"A4:{get_column_letter(len(columns))}{4 + len(rows)}"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def report(name: str, server: str, filters: dict, result: dict) -> tuple[str, list[discord.File]]:
    """Het bericht met de eerste tien spelers, en de volledige lijst als spreadsheet."""
    title, line = f"{name} - {server}", filter_line(filters)
    events, rows = filters["events"], result["rows"]
    lines = [f"## {title}", line, ""]
    if not rows:
        lines.append("Nobody matches these filters.")
    else:
        passing = (f" ({fmt(result['total'])} players pass the loot/level/might filters)"
                   if result["total"] else "")
        lines.append(f"**{len(rows)} match{'' if len(rows) == 1 else 'es'}**{passing}:")
        for rank, row in enumerate(rows[:10], start=1):
            alliance = f" [{escape(row['alliance'])}]" if row["alliance"] else ""
            scores = "".join(f" - {EVENTS[key]['label']} {fmt(row['scores'][key]['best'])}" for key in events)
            lines.append(f"{rank}. **{escape(row['name'])}**{alliance} - lvl {row['level'] or '?'} - "
                         f"loot {fmt(row['loot'])}{scores}")
        if len(rows) > 10:
            lines.append(f"...and {len(rows) - 10} more in the spreadsheet.")
    if events:
        lines += ["", f"_Event scores: {result['from_memory']} from memory, {result['lookups']} looked up now._"]
    if result["capped"]:
        why = ("Ran out of time (Discord allows 15 minutes)" if result["out_of_time"]
               else f"Stopped after {result['lookups']} new lookups")
        lines.append(f"_{why} after checking {result['checked']} of {result['candidates']} players. Run the "
                     "same search again to continue - everything found so far is remembered._")
    content = "\n".join(lines)
    if len(content) > 1900:
        content = content[:1860] + "\n... (see spreadsheet)"
    files = []
    if rows:
        filename = f"{name.lower().replace(' ', '-')}-{server}.xlsx"
        files.append(discord.File(io.BytesIO(build_workbook(title, line, rows, events)), filename=filename))
    return content, files


# --------------------------------------------------------------------------
# Dagelijkse scan
# --------------------------------------------------------------------------

async def post_daily_scan(bot, guild: discord.Guild, scan: dict) -> None:
    """Plaatst de lijst opnieuw in het kanaal van de scan en haalt daarna de vorige weg."""
    channel = guild.get_channel(scan["channel_id"])
    if channel is None:
        raise RuntimeError("het kanaal van de dagelijkse scan bestaat niet meer")
    result = await find_recruits(bot.tracker, bot.store, scan["filters"], DAILY_RESULTS)
    content, files = report("Daily recruit scan", bot.tracker.server, scan["filters"], result)
    posted = await channel.send(content, files=files)
    if scan["message_id"]:
        try:
            await channel.get_partial_message(scan["message_id"]).delete()
        except discord.HTTPException as error:
            log.warning("Vorige dagelijkse scan weghalen mislukt: %s", error)
    scan.update(message_id=posted.id, next_run=time.time() + DAY)


async def run_due_scans(bot) -> None:
    """Voert de dagelijkse scans uit die aan de beurt zijn; na een fout over een uur opnieuw."""
    async with bot.scan_lock:  # de knop in het paneel en de minuutcontrole lopen nooit door elkaar
        for guild in bot.guilds:
            scan = bot.store.guild(guild.id).get("daily_scan")
            if not scan or time.time() < scan["next_run"]:
                continue
            try:
                await post_daily_scan(bot, guild, scan)
            except Exception:  # API-fout, kanaal weg, rechten kwijt, enz.
                log.exception("Dagelijkse scan mislukt")  # alleen in de terminal, niet in Discord
                scan["next_run"] = time.time() + 3600
            bot.store.save_guild(guild.id)


# --------------------------------------------------------------------------
# Het paneel
# --------------------------------------------------------------------------

def launcher() -> discord.ui.View:
    """De knop onder het startbericht; de klik komt binnen via on_interaction in bot.py."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label="Set filters and search", custom_id=OPEN_BUTTON,
                                    style=discord.ButtonStyle.primary))
    return view


async def open_panel(bot, interaction: discord.Interaction) -> None:
    """Klik op de knop onder het startbericht: opent het privépaneel van deze moderator."""
    if not interaction.permissions.manage_roles:
        await interaction.response.send_message("You need Manage Roles to run recruit searches.",
                                                ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    # De filters blijven staan als je het paneel sluit en opnieuw opent, tot je gezocht hebt.
    session = bot.recruit_sessions.setdefault(
        interaction.user.id, {"filters": default_filters(), "score_event": None, "top_alliances": []})
    if not session["top_alliances"]:
        try:
            session["top_alliances"] = await bot.tracker.top_alliances(20)
        except API_ERRORS as error:
            log.warning("Top-allianties ophalen mislukt: %s", error)
    panel = Panel(bot, interaction.guild, interaction.channel_id, session)
    await interaction.followup.send(panel.text(), view=panel, ephemeral=True)


class Panel(discord.ui.View):
    """Het privépaneel van één moderator: filters kiezen, zoeken of de dagelijkse scan starten."""

    def __init__(self, bot, guild: discord.Guild, channel_id: int, session: dict):
        super().__init__(timeout=15 * 60)  # zo lang laat Discord een privébericht bewerken
        self.bot, self.guild, self.channel_id, self.session = bot, guild, channel_id, session
        self.filters: dict = session["filters"]
        self.fill()

    def daily_here(self) -> bool:
        scan = self.bot.store.guild(self.guild.id).get("daily_scan")
        return bool(scan) and scan["channel_id"] == self.channel_id

    def text(self, note: str = "") -> str:
        filters = self.filters
        events = ", ".join(f"{EVENTS[key]['label']} ≥ {fmt(filters['event_minimums'].get(key))}"
                           for key in filters["events"])
        skipped = ", ".join(escape(name) for name in filters["skip_alliances"].values())

        def shown(value) -> str:
            return "Any" if value is None else fmt(value)

        lines = [
            "## Recruit search",
            note,
            f"Weekly loot: **{'at least ' + fmt(filters['min_loot']) if filters['min_loot'] else 'any'}**",
            f"Alliance: **{'no alliance' if filters['no_alliance'] else 'any'}**",
            f"Skip top-20 alliances: **{skipped or 'none'}**",
            f"Events: **{events or 'none'}**" + (f" · best of {filters['runs']} runs" if events else ""),
            f"Level: **{shown(filters['min_level'])}** · Might: **{shown(filters['min_might'])} to "
            f"{shown(filters['max_might'])}** · Honor: **{shown(filters['min_honor'])}**",
            f"Results: **{filters['results']}**",
            f"Daily scan: **{'active in this channel' if self.daily_here() else 'not active'}** · "
            "uses these filters, scans up to 1,000 players",
        ]
        return "\n".join(line for line in lines if line)

    def fill(self) -> None:
        """Zet de keuzelijsten en knoppen naar de huidige filters."""
        filters, option = self.filters, discord.SelectOption
        self.pick_events.options = [
            option(label=event["label"], value=key, default=key in filters["events"])
            for key, event in EVENTS.items()]
        self.pick_alliance.options = [
            option(label="Any alliance", value="any", default=not filters["no_alliance"]),
            option(label="No alliance", value="none", default=filters["no_alliance"])]
        top = [
            option(label=f"{alliance['alliance_name']} ({fmt(alliance.get('might_current'))} might)"[:100],
                   value=str(alliance["alliance_id"]),
                   default=str(alliance["alliance_id"]) in filters["skip_alliances"])
            for alliance in self.session["top_alliances"]]
        self.pick_skipped.options = top or [option(label="Top alliances unavailable; reopen this panel", value="-")]
        self.pick_skipped.max_values = max(len(top), 1)
        self.pick_skipped.disabled = not top
        chosen = [
            option(label=f"{EVENTS[key]['label']} minimum: {fmt(filters['event_minimums'].get(key))}",
                   value=key, default=key == self.session["score_event"])
            for key in filters["events"]]
        self.pick_score_event.options = chosen or [option(label="Select events first", value="-")]
        self.pick_score_event.placeholder = ("Choose event to set its own minimum score" if chosen
                                             else "Select events first")
        self.pick_score_event.disabled = not chosen
        active = self.daily_here()
        self.daily.label = "Stop daily scan" if active else "Start daily scan with these filters"
        self.daily.style = discord.ButtonStyle.danger if active else discord.ButtonStyle.success

    async def show(self, interaction: discord.Interaction, note: str = "") -> None:
        self.fill()
        await interaction.response.edit_message(content=self.text(note), view=self)

    # Keuzelijsten ---------------------------------------------------------

    @discord.ui.select(placeholder="Select one or more event filters", min_values=0,
                       max_values=len(EVENTS), row=0)
    async def pick_events(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.filters["events"] = [key for key in EVENTS if key in select.values]
        if self.session["score_event"] not in self.filters["events"]:
            self.session["score_event"] = next(iter(self.filters["events"]), None)
        await self.show(interaction)

    @discord.ui.select(placeholder="Choose alliance filter", row=1)
    async def pick_alliance(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.filters["no_alliance"] = select.values[0] == "none"
        await self.show(interaction)

    @discord.ui.select(placeholder="Choose top-20 alliances to skip (optional)", min_values=0, row=2)
    async def pick_skipped(self, interaction: discord.Interaction, select: discord.ui.Select):
        names = {str(alliance["alliance_id"]): alliance["alliance_name"]
                 for alliance in self.session["top_alliances"]}
        self.filters["skip_alliances"] = {key: names[key] for key in select.values if key in names}
        await self.show(interaction)

    @discord.ui.select(row=3)
    async def pick_score_event(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.session["score_event"] = select.values[0]
        await self.show(interaction)

    # Knoppen --------------------------------------------------------------

    @discord.ui.button(label="Loot and player filters", style=discord.ButtonStyle.secondary, row=4)
    async def player_filters(self, interaction: discord.Interaction, button: discord.ui.Button):
        filters = self.filters
        await interaction.response.send_modal(Form(self, "Loot and player filters", [
            Field(filters, "min_loot", "Minimum weekly loot", "8000000; enter 0 for any", 8_000_000),
            Field(filters, "min_level", "Minimum level", low=1, high=70),
            Field(filters, "min_might", "Minimum might"),
            Field(filters, "max_might", "Maximum might"),
            Field(filters, "min_honor", "Minimum honor"),
        ]))

    @discord.ui.button(label="Set event minimum", style=discord.ButtonStyle.secondary, row=4)
    async def event_minimum(self, interaction: discord.Interaction, button: discord.ui.Button):
        key = self.session["score_event"]
        if key not in self.filters["events"]:
            await self.show(interaction, "Select an event first, then set its minimum score.")
            return
        await interaction.response.send_modal(Form(self, f"{EVENTS[key]['label']} minimum score", [
            Field(self.filters["event_minimums"], key, "Minimum score for this event",
                  "Enter 0 for any recorded score", 0),
        ]))

    @discord.ui.button(label="Runs and results", style=discord.ButtonStyle.secondary, row=4)
    async def runs_and_results(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(Form(self, "Event and result filters", [
            Field(self.filters, "runs", "Recent event runs to compare", "1 to 10; default 3", 3, 1, 10),
            Field(self.filters, "results", "Number of spreadsheet results", "1 to 1500; default 25", 25, 1, 1500),
        ]))

    @discord.ui.button(row=4)
    async def daily(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = self.bot.store.guild(self.guild.id)
        if self.daily_here():
            del config["daily_scan"]
            self.bot.store.save_guild(self.guild.id)
            await self.show(interaction, "Daily scan stopped. The latest posted list remains in the channel.")
            return
        scan = config["daily_scan"] = {"channel_id": self.channel_id, "message_id": None, "next_run": 0,
                                       "filters": copy.deepcopy(self.filters)}
        self.bot.store.save_guild(self.guild.id)
        await interaction.response.defer()
        await run_due_scans(self.bot)  # de eerste lijst meteen
        note = ("Daily scan started. It is posted now, then refreshed every 24 hours with these saved filters."
                if scan["message_id"] else
                "Daily scan is on, but the first list could not be posted. The bot tries again in an hour.")
        self.fill()
        await interaction.edit_original_response(content=self.text(note), view=self)

    @discord.ui.button(label="Search", style=discord.ButtonStyle.primary, row=4)
    async def search(self, interaction: discord.Interaction, button: discord.ui.Button):
        filters, server = self.filters, self.bot.tracker.server
        if None not in (filters["min_might"], filters["max_might"]) and filters["min_might"] > filters["max_might"]:
            await self.show(interaction, "Minimum might cannot be higher than maximum might.")
            return
        self.bot.recruit_sessions.pop(interaction.user.id, None)  # de volgende keer weer de standaardfilters
        self.stop()
        line = filter_line(filters)
        wait = " Event checks can take several minutes; you can leave this open." if filters["events"] else ""
        await interaction.response.edit_message(content=f"Searching {server}...{wait}\n{line}", view=None)

        last = 0.0

        async def progress(text: str) -> None:
            nonlocal last
            if time.monotonic() - last < 3:
                return
            last = time.monotonic()
            try:
                await interaction.edit_original_response(content=f"{text}\n{line}")
            except discord.HTTPException:
                pass

        try:
            result = await find_recruits(self.bot.tracker, self.bot.store, filters, filters["results"], progress)
        except API_ERRORS as error:
            log.warning("Recruit search mislukt: %s", error)
            await interaction.edit_original_response(content=f"Recruit search failed: {error}")
            return
        content, files = report("Recruit search", server, filters, result)
        await interaction.edit_original_response(content=content, attachments=files)


class Field(NamedTuple):
    """Eén getalveld in een formulier; de uitkomst komt in target[key]."""
    target: dict
    key: str
    label: str
    hint: str = "Leave blank to skip this filter"
    fallback: int | None = None  # de waarde als het veld leeg blijft
    low: int = 0
    high: int | None = None


class Form(discord.ui.Modal):
    """Formulier met getalvelden; na het versturen laat het paneel de nieuwe filters zien."""

    def __init__(self, panel: Panel, title: str, fields: list[Field]):
        super().__init__(title=title)
        self.panel, self.fields = panel, fields
        for field in fields:
            value = field.target.get(field.key)
            self.add_item(discord.ui.TextInput(
                label=field.label, placeholder=field.hint, required=False, max_length=16,
                default=None if value is None else str(value)))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = []
        for field, box in zip(self.fields, self.children):
            raw = box.value.strip()
            problem = None
            if raw and not (raw.isascii() and raw.isdigit()):
                problem = "must be a whole number"
            else:
                value = int(raw) if raw else field.fallback
                if field.high and value is not None and not field.low <= value <= field.high:
                    problem = f"must be between {field.low} and {field.high}"
            if problem:
                await interaction.response.send_message(f"{field.label} {problem}.", ephemeral=True)
                return
            values.append(value)
        # Pas opslaan als elk veld klopt, zodat een fout niet de helft van het formulier doorvoert.
        for field, value in zip(self.fields, values):
            field.target[field.key] = value
        await self.panel.show(interaction)
