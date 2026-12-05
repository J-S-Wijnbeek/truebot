"""Alliantiecontroles voor de Vertaalbot.

De wekelijkse buitcheck van de eigen alliantie, de eventscores van de leden en de spelerskaart,
met gegevens van GGE-tracker. Komt uit de oude rollenbot; zie README.md voor de werking.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from openpyxl import Workbook
from openpyxl.styles import Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import recruit
from recruit import API_ERRORS, EVENTS, HEADER_FILL, HEADER_FONT, escape, fmt, number

log = logging.getLogger("vertaalbot")

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
MAX_HISTORY = 12      # ongeveer drie maanden aan wekelijkse buitchecks
SCORE_UNIT = 100_000  # eventscores worden op honderdduizend afgerond
MAX_RUNS_ONE = 10     # runs per event in /events als één event gekozen is
MAX_RUNS_ALL = 3      # runs per event in /events bij "All events"
FORMER_SCORES = "former_member_scores"  # onthouden eventscores van oud-leden, per meting
FORMER_SCORES_DAYS = 120                # zo lang; GGE-tracker geeft de alliantie maar ongeveer vier weken
LOW_FILL = PatternFill("solid", fgColor="FFFDE2E1")
KINGDOMS = {0: "Great Empire", 1: "Burning Sands", 2: "Everwinter Glacier", 3: "Fire Peaks", 4: "Storm Islands"}
# Commando -> de events in config die erbij horen (Berimond heeft er twee).
SCORE_COMMANDS = {
    "nomad": ("Nomad", ["nomad"]),
    "samurai": ("Samurai", ["samurai"]),
    "berimond": ("Berimond", ["berimond-invasion", "berimond-kingdom"]),
    "bloodcrow": ("Bloodcrow", ["bloodcrow"]),
}


@dataclass
class EventChannel:
    key: str
    label: str
    table: str
    channel_id: int


@dataclass
class Settings:
    """De instellingen uit .env, met dezelfde standaardwaarden als de oude rollenbot."""
    alliance_name: str = "NOBLES"
    alliance_id: str = ""  # leeg = opzoeken op naam
    resource_channel: int = 1523830862896959648
    day: str = "sunday"
    at: str = "23:59"
    timezone: str = "Europe/Amsterdam"
    loot_minimum: int = 8_000_000
    inactivity_hours: float = 3   # zo lang geen nieuwe scores = het event is voorbij
    poll_minutes: float = 10
    scoreboard_url: str = "https://claude.ai/artifact/VJpvSw7Y1cjrgNjvwaRYBh"  # de scorebord-pagina (/scoreboard)
    events: list[EventChannel] = field(default_factory=lambda: [
        EventChannel("nomad", "Nomad", EVENTS["nomad"]["table"], 1560019252323549214),
        EventChannel("samurai", "Samurai", EVENTS["samurai"]["table"], 1560020202173898762),
        EventChannel("berimond-invasion", "Berimond Invasion", EVENTS["berimond_invasion"]["table"],
                     1560020301150949457),
        EventChannel("berimond-kingdom", "Berimond Kingdom", EVENTS["berimond_kingdom"]["table"],
                     1560020301150949457),
        EventChannel("bloodcrow", "Bloodcrow", EVENTS["bloodcrow"]["table"], 1560021133233885316),
    ])

    @classmethod
    def from_env(cls) -> Settings:
        settings = cls()

        def env(key: str, default):
            return os.getenv(key) or default

        settings.alliance_name = env("GGE_ALLIANCE_NAME", settings.alliance_name)
        settings.alliance_id = env("GGE_ALLIANCE_ID", "")
        settings.resource_channel = int(env("RESOURCE_CHECK_CHANNEL_ID", settings.resource_channel))
        settings.day = env("RESOURCE_CHECK_DAY", settings.day)
        settings.at = env("RESOURCE_CHECK_TIME", settings.at)
        settings.timezone = env("RESOURCE_CHECK_TIMEZONE", settings.timezone)
        settings.loot_minimum = int(env("RESOURCE_CHECK_LOOT_MINIMUM", settings.loot_minimum))
        settings.inactivity_hours = float(env("GGE_EVENT_END_INACTIVITY_HOURS", settings.inactivity_hours))
        settings.poll_minutes = float(env("GGE_EVENT_POLL_INTERVAL_MINUTES", settings.poll_minutes))
        settings.scoreboard_url = env("SCOREBOARD_URL", settings.scoreboard_url)
        for event in settings.events:
            name = event.key.split("-")[0].upper()  # beide Berimond-events delen één kanaal
            event.channel_id = int(env(f"RESOURCE_CHECK_{name}_CHANNEL_ID", event.channel_id))
        return settings


async def own_alliance(bot) -> str:
    """Het ID van de eigen alliantie; één keer opgezocht en daarna onthouden."""
    settings = bot.alliance_settings
    if not settings.alliance_id:
        settings.alliance_id = await bot.tracker.alliance_id(settings.alliance_name)
    return settings.alliance_id


async def text_channel(bot, channel_id: int):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    if not hasattr(channel, "send"):  # een categorie of forum
        raise RuntimeError(f"channel {channel_id} is not a text channel")
    return channel


def parse_time(text: str) -> datetime | None:
    """'2026-10-13T06:32:47.000Z' of '2026-10-13 06:32:47' (UTC) -> datetime."""
    try:
        moment = datetime.fromisoformat(str(text).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def relative(text) -> str:
    moment = parse_time(text) if text else None
    return f"<t:{int(moment.timestamp())}:R>" if moment else "-"


def dash(value) -> str:
    return "-" if value is None or value == "" else fmt(value)


def style_header(sheet, row: int) -> None:
    for cell in sheet[row]:
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
    sheet.row_dimensions[row].height = 20


def as_text(*cells) -> None:
    for cell in cells:
        cell.data_type = "s"  # een naam die met = begint is tekst, geen formule


def workbook_bytes(workbook: Workbook) -> bytes:
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


# --------------------------------------------------------------------------
# Wekelijkse buitcheck
# --------------------------------------------------------------------------

def loot_workbook(title: str, checked: str, minimum: int, rows: list[dict], left: list[str],
                  history: list[dict], label_for) -> bytes:
    """Blad 'This week' met elk lid, en 'Loot history' met de buit per week, nieuwste rechts."""
    workbook = Workbook()
    week = workbook.active
    week.title = "This week"
    week.freeze_panes = "A5"
    for column, width in zip("ABCDE", (7, 26, 8, 18, 22)):
        week.column_dimensions[column].width = width
    week["A1"] = title
    week["A1"].font = Font(bold=True, size=14)
    week["A2"] = f"Checked {checked}" + (f" - minimum loot {fmt(minimum)}" if minimum > 0 else "")
    week["A2"].font = Font(italic=True, color="FF666666")
    for index, header in enumerate(["Rank", "Player", "Level", "Loot (this week)", "Status"], start=1):
        week.cell(row=4, column=index, value=header)
    style_header(week, 4)

    for row in rows:
        status = ", ".join(text for text, on in (("Below minimum", row["below"]), ("New", row["new"])) if on)
        week.append([row["rank"], row["name"], row["level"], row["loot"], status])
        cells = week[week.max_row]
        as_text(cells[1])
        cells[3].number_format = "#,##0"
        if row["below"]:
            for cell in cells:
                cell.fill = LOW_FILL
    week.append([None, "Total", None, sum(row["loot"] for row in rows)])
    total = week[week.max_row]
    for cell in total:
        cell.font = Font(bold=True)
    total[3].number_format = "#,##0"
    total[3].border = Border(top=Side(style="thin"))
    week.auto_filter.ref = f"A4:E{4 + len(rows)}"
    if left:
        week.append([])
        week.append([None, "Left since last check"])
        week[week.max_row][1].font = Font(bold=True)
        for name in left:
            week.append([None, name])
            as_text(week[week.max_row][1])

    past = workbook.create_sheet("Loot history")
    past.freeze_panes = "B2"
    checks = [check for check in history if check and check.get("players")]
    past.column_dimensions["A"].width = 26
    for index in range(len(checks)):
        past.column_dimensions[get_column_letter(index + 2)].width = 16
    past.append(["Player (loot per week)"] + [label_for(check["checked_at"]) for check in checks])
    style_header(past, 1)
    # Eerst de huidige leden in de volgorde van deze week, daarna wie vertrokken is.
    ids = [row["id"] for row in rows]
    for check in checks:
        ids += [player_id for player_id in check["players"] if player_id not in ids]
    names = {row["id"]: row["name"] for row in rows}
    for player_id in ids:
        name = names.get(player_id) or next(
            (check["players"][player_id]["name"] for check in reversed(checks) if player_id in check["players"]),
            player_id)
        past.append([name] + [check["players"].get(player_id, {}).get("loot") for check in checks])
        cells = past[past.max_row]
        as_text(cells[0])
        for cell in cells[1:]:
            cell.number_format = "#,##0"
    return workbook_bytes(workbook)


async def resource_report(bot, *, save: bool = True, now: datetime | None = None) -> tuple[str, discord.File]:
    """Vergelijkt de leden met de vorige check, bewaart deze check als `save` en geeft bericht en spreadsheet."""
    settings, server = bot.alliance_settings, bot.tracker.server
    alliance_id = await own_alliance(bot)
    alliance = await bot.tracker.alliance(alliance_id)
    players = alliance.get("players") or []
    if not players:
        raise RuntimeError(f"No members returned for {settings.alliance_name}")

    state = bot.store.state("resource_checks", {"last_run": None, "history": []})
    history = state["history"]
    before = history[-1]["players"] if history else {}
    minimum = settings.loot_minimum
    zone = ZoneInfo(settings.timezone)
    now = (now or datetime.now(timezone.utc)).astimezone(zone)

    rows = sorted(({
        "id": str(player["player_id"]), "name": str(player["player_name"]),
        "level": round(number(player.get("level"))) or None, "loot": round(number(player.get("loot_current"))),
    } for player in players), key=lambda row: -row["loot"])
    for rank, row in enumerate(rows, start=1):
        row.update(rank=rank, below=minimum > 0 and row["loot"] < minimum,
                   new=bool(history) and row["id"] not in before)
    current = {row["id"] for row in rows}
    left = [player["name"] for player_id, player in before.items() if player_id not in current]
    below = [row["name"] for row in rows if row["below"]]
    joined = [row["name"] for row in rows if row["new"]]
    alliance_name = alliance.get("alliance_name") or settings.alliance_name

    snapshot = {"checked_at": now.isoformat(), "alliance_id": alliance_id,
                "players": {row["id"]: {"name": row["name"], "loot": row["loot"]} for row in rows}}
    if save:
        state["history"] = (history + [snapshot])[-MAX_HISTORY:]
        bot.store.set_state("resource_checks", state)

    def label_for(iso: str) -> str:
        return datetime.fromisoformat(iso).astimezone(zone).strftime("%d %b %Y")

    spreadsheet = loot_workbook(
        f"{alliance_name} ({server}) - weekly loot check",
        f"{now:%A} {now.day} {now:%B %Y} at {now:%H:%M}", minimum, rows, left,
        (history + [snapshot])[-MAX_HISTORY:], label_for)
    filename = re.sub(r"[^\w.-]+", "_", f"{alliance_name}-loot-{now:%Y-%m-%d}.xlsx")

    lines = [
        "## Weekly loot check",
        f"{now:%A} {now.day} {now:%B} at {now:%H:%M} - {len(rows)} members - total loot: "
        f"**{fmt(sum(row['loot'] for row in rows))}**",
        "", "**Top looters**",
        *(f"{row['rank']}. **{escape(row['name'])}** - {fmt(row['loot'])}" for row in rows[:5]),
    ]
    if minimum > 0:
        names = ", ".join(escape(name) for name in below) or "nobody"
        lines += ["", f"**Below {fmt(minimum)} ({len(below)}):** {names}"]
    if joined:
        lines.append("**New since last check:** " + ", ".join(escape(name) for name in joined))
    if left:
        lines.append("**Left since last check:** " + ", ".join(escape(name) for name in left))
    reset = alliance.get("ggetracker_loot_reset") or {}
    if reset.get("local_time"):
        lines += ["", f"_Weekly loot resets {reset['local_time']} ({reset.get('timezone')})._"]
    lines += ["", "_Full list per player in the attached spreadsheet. Data from gge-tracker.com "
                  "(refreshes about hourly)._"]
    content = "\n".join(lines)
    if len(content) > 1900:
        content = content[:1860] + "\n... (see spreadsheet)"
    return content, discord.File(io.BytesIO(spreadsheet), filename=filename)


async def post_resource_report(bot, *, save: bool = True) -> None:
    channel = await text_channel(bot, bot.alliance_settings.resource_channel)
    content, file = await resource_report(bot, save=save)
    await channel.send(content, file=file)


async def weekly_check(bot, now: datetime | None = None) -> None:
    """Plaatst de buitcheck op de ingestelde dag en tijd; de opgeslagen datum voorkomt een dubbele post."""
    settings = bot.alliance_settings
    now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(settings.timezone))
    hour, minute = (int(part) for part in settings.at.split(":"))
    target = hour * 60 + minute
    minutes = now.hour * 60 + now.minute
    # Op de minuut zelf, of tot een half uur later als de bot op dat moment net herstartte.
    if now.weekday() != WEEKDAYS[settings.day[:3].lower()] or not target <= minutes < target + 30:
        return
    state = bot.store.state("resource_checks", {"last_run": None, "history": []})
    today = now.strftime("%Y-%m-%d")
    if state["last_run"] == today:
        return
    try:
        await post_resource_report(bot)
    except Exception:  # API-fout, kanaal weg, rechten kwijt: volgende minuut opnieuw
        log.exception("Wekelijkse buitcheck mislukt")  # alleen in de terminal, niet in Discord
        return
    state = bot.store.state("resource_checks", state)  # post_resource_report heeft de geschiedenis bijgewerkt
    state["last_run"] = today
    bot.store.set_state("resource_checks", state)
    log.info("Wekelijkse buitcheck geplaatst (%s)", today)


# --------------------------------------------------------------------------
# Eventscores van de alliantie
# --------------------------------------------------------------------------

def rounded(score) -> int:
    return round(number(score) / SCORE_UNIT) * SCORE_UNIT


class Membership:
    """Wie wanneer lid was, uit de huidige leden en de lijst met in- en uittreders van GGE-tracker.

    Een uitslag toont wie op het moment van de meting lid was: wie vandaag binnenkomt, staat niet in
    eerdere uitslagen, en wie later vertrok, blijft in de uitslagen van toen staan."""

    def __init__(self, alliance_id: str, members: list[dict], updates: list[dict]):
        own = str(alliance_id)
        members = [player for player in members if player.get("player_id") is not None]
        self.current = {str(player["player_id"]) for player in members}
        self.moves: dict[str, list[tuple[datetime, bool, bool]]] = {}  # (moment, lid ervoor, lid erna)
        self.names: dict[str, str] = {}
        timed = [(moment, update) for update in updates
                 if update.get("player_id") is not None and (moment := parse_time(update.get("created_at") or ""))]
        for moment, update in sorted(timed, key=lambda pair: pair[0]):
            player_id = str(update["player_id"])
            self.moves.setdefault(player_id, []).append(
                (moment, str(update.get("old_alliance_id")) == own, str(update.get("new_alliance_id")) == own))
            if update.get("player_name"):
                self.names[player_id] = str(update["player_name"])
        self.names.update({str(player["player_id"]): str(player["player_name"]) for player in members})
        self.former = sorted(set(self.moves) - self.current)  # in- of uitgegaan en nu geen lid

    def member_at(self, player_id, moment: datetime) -> bool:
        moves = self.moves.get(str(player_id))
        if not moves:  # nooit in- of uitgegaan: lid als hij nu lid is
            return str(player_id) in self.current
        before = [after for when, _, after in moves if when <= moment]
        return before[-1] if before else moves[0][1]  # vóór de eerste wissel: was hij lid van wat hij verliet?


async def load_membership(bot, alliance_id: str) -> Membership:
    alliance = await bot.tracker.alliance(alliance_id)
    players = alliance.get("players") or []
    if not players:  # zonder ledenlijst zou elke uitslag leeg lijken
        raise RuntimeError(f"No members returned for {bot.alliance_settings.alliance_name}")
    return Membership(alliance_id, players, await bot.tracker.alliance_updates(alliance_id))


def point_in_run(rows, start: str, end: str) -> int:
    """De score bij de laatste meting van een run (van `start` tot en met `end`); 0 zonder meting."""
    first, last = parse_time(start), parse_time(end)
    found = [(moment, row) for row in rows or []
             if (moment := parse_time(row.get("date") or "")) and first <= moment <= last]
    return round(number(max(found, key=lambda pair: pair[0])[1].get("point"))) if found else 0


async def former_scores(bot, wanted: dict[str, dict[tuple[str, str], str]],
                        now: datetime | None = None) -> dict[tuple[str, str, str], int]:
    """De scores van oud-leden bij de gevraagde metingen.

    `wanted` is {speler: {(tabel, datum van de meting): start van de run}}. De alliantiestatistieken van
    GGE-tracker hebben alleen de huidige leden, dus per oud-lid volgt één aanvraag voor alle tabellen.
    Een oude meting verandert niet meer, dus de bot onthoudt het antwoord in de database."""
    now = now or datetime.now(timezone.utc)
    cache = bot.store.state(FORMER_SCORES, {})
    limit = now - timedelta(days=FORMER_SCORES_DAYS)
    for player_id in list(cache):
        cache[player_id] = {key: point for key, point in cache[player_id].items()
                            if (moment := parse_time(key.split("|", 1)[-1])) and moment >= limit}
        if not cache[player_id]:
            del cache[player_id]
    found = {}
    for player_id, needed in wanted.items():
        known = cache.setdefault(player_id, {})
        missing = {key: start for key, start in needed.items() if "|".join(key) not in known}
        if missing:
            days = max(1, int((now - min(parse_time(start) for start in missing.values())).total_seconds() // 86400) + 2)
            try:
                points = await bot.tracker.player_points(player_id, sorted({table for table, _ in missing}), days)
            except recruit.TrackerError as error:
                if not re.search(r"not found|404", str(error), re.IGNORECASE):
                    raise
                points = {}  # niet meer bij GGE-tracker bekend: geen scores
            for (table, date), start in missing.items():
                known["|".join((table, date))] = point_in_run(points.get(table), start, date)
            bot.store.set_state(FORMER_SCORES, cache)  # na elke speler, zodat een storing niets weggooit
            await asyncio.sleep(recruit.LOOKUP_DELAY)
        found.update({(player_id, table, date): known["|".join((table, date))] for table, date in needed})
    return found


async def members_only(bot, membership: Membership, items: list[tuple[EventChannel, dict]],
                       now: datetime | None = None) -> list[dict]:
    """Elke run met alleen wie bij die meting lid was, ook wie inmiddels vertrokken is, in dezelfde volgorde."""
    wanted: dict[str, dict[tuple[str, str], str]] = {}
    for event, run in items:
        moment = parse_time(run["date"])
        for player_id in membership.former:
            if membership.member_at(player_id, moment):
                wanted.setdefault(player_id, {})[(event.table, run["date"])] = run["start"]
    scores = await former_scores(bot, wanted, now)
    settled = []
    for event, run in items:
        moment = parse_time(run["date"])
        rows = [row for row in run["rows"] if membership.member_at(row["player_id"], moment)]
        present = {str(row["player_id"]) for row in rows}
        rows += [{"date": run["date"], "player_id": player_id, "point": point}
                 for player_id in wanted if player_id not in present
                 and (point := scores.get((player_id, event.table, run["date"]), 0)) > 0]
        settled.append({**run, "rows": rows})
    return settled


def score_report(event: EventChannel, snapshot: dict, names: dict, kind: str,
                 period: str = "") -> tuple[str, list[discord.File]]:
    """Top tien in het bericht; de hele alliantie als CSV en als spreadsheet.

    Met `period` (de data van de run) staat die in de titel en de datum in de bestandsnamen."""
    title = f"{event.label} {kind} scores" + (f" ({period})" if period else "")
    stem = f"{event.key}-{kind}-scores" + (f"-{snapshot['date'][:10]}" if period else "")
    rows = sorted(({
        "name": names.get(str(row["player_id"])) or str(row["player_id"]), "score": number(row.get("point")),
    } for row in snapshot["rows"]), key=lambda row: (-row["score"], row["name"].casefold()))

    csv = ["Rank,Player,Final score"] + [
        f'{rank},"{row["name"].replace(chr(34), chr(34) * 2)}",{rounded(row["score"])}'
        for rank, row in enumerate(rows, start=1)]

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Scores"
    sheet.freeze_panes = "A5"
    for column, width in zip("ABC", (10, 30, 20)):
        sheet.column_dimensions[column].width = width
    sheet["A1"] = title
    sheet["A1"].font = Font(bold=True, size=16)
    sheet["A2"] = f"GGE Tracker snapshot: {snapshot['date']}"
    sheet["A2"].font = Font(italic=True, color="FF666666")
    for index, header in enumerate(["Rank", "Player", "Rounded score"], start=1):
        sheet.cell(row=4, column=index, value=header)
    style_header(sheet, 4)
    for rank, row in enumerate(rows, start=1):
        sheet.append([rank, row["name"], rounded(row["score"])])
        as_text(sheet[sheet.max_row][1])
        sheet[sheet.max_row][2].number_format = "#,##0"
    sheet.auto_filter.ref = f"A4:C{4 + len(rows)}"

    moment = parse_time(snapshot["date"])
    content = "\n".join([
        f"## {title}",
        f"GGE Tracker snapshot: <t:{int(moment.timestamp()) if moment else 0}:F> · {len(rows)} players",
        *(f"{rank}. **{escape(row['name'])}** - {fmt(rounded(row['score']))}"
          for rank, row in enumerate(rows[:10], start=1)),
        "", "_Full alliance scores are attached as CSV and Excel files._",
    ])
    return content[:1990], [
        discord.File(io.BytesIO(("﻿" + "\r\n".join(csv)).encode("utf-8")), filename=f"{stem}.csv"),
        discord.File(io.BytesIO(workbook_bytes(workbook)), filename=f"{stem}.xlsx"),
    ]


async def current_scores(bot, command: str) -> tuple[str, list[discord.File]]:
    """Voor /nomad, /samurai, /berimond en /bloodcrow: de laatste meting van dat event, met wie toen lid was."""
    settings = bot.alliance_settings
    keys = SCORE_COMMANDS[command][1]
    events = [event for event in settings.events if event.key in keys]
    alliance_id = await own_alliance(bot)
    statistics = await bot.tracker.alliance_statistics(alliance_id, list(dict.fromkeys(e.table for e in events)))
    found = [(event, runs[-1]) for event in events
             if (runs := split_runs((statistics.get("points") or {}).get(event.table), settings.inactivity_hours))]
    if not found:
        raise RuntimeError(f"GGE Tracker has no {command} scores recorded yet.")
    event, run = max(found, key=lambda pair: parse_time(pair[1]["date"]))  # bij Berimond het recentste van de twee
    membership = await load_membership(bot, alliance_id)
    [run] = await members_only(bot, membership, [(event, run)])
    return score_report(event, run, membership.names, "latest")


def event_results_lock(bot) -> asyncio.Lock:
    if not hasattr(bot, "_event_results_lock"):
        bot._event_results_lock = asyncio.Lock()
    return bot._event_results_lock


def run_was_posted(run: dict, snapshots: list[str]) -> bool:
    start, end = parse_time(run["start"]), parse_time(run["date"])
    return any(start <= moment <= end for value in snapshots if (moment := parse_time(value)))


async def posted_event_snapshots(bot, channel, event: EventChannel, runs: list[dict]) -> list[str]:
    """Vind eerdere automatische en handmatige einduitslagen, inclusief oudere berichtformaten."""
    since = parse_time(runs[0]["start"])
    title = re.compile(rf"^## {re.escape(event.label)} final scores(?:\s|\(|$)", re.IGNORECASE)
    snapshot = re.compile(r"GGE Tracker snapshot:\s*<t:(\d+)(?::[A-Za-z])?>", re.IGNORECASE)
    found = []
    async for message in channel.history(limit=None, after=since):
        if message.author.id != bot.user.id or not title.match(message.content):
            continue
        match = snapshot.search(message.content)
        if match:
            found.append(datetime.fromtimestamp(int(match.group(1)), timezone.utc).isoformat())
        else:
            raise RuntimeError(f"Cannot identify the snapshot in {event.label} final message {message.id}")
    return found


async def event_finals(bot, now: datetime | None = None) -> None:
    """Vergelijk beschikbare afgeronde runs met geplaatste uitslagen en herstel gemiste posts."""
    async with event_results_lock(bot):
        settings = bot.alliance_settings
        now = now or datetime.now(timezone.utc)
        state = bot.store.state("event_finals", {})
        alliance_id = await own_alliance(bot)
        statistics = await bot.tracker.alliance_statistics(
            alliance_id, list(dict.fromkeys(event.table for event in settings.events)))
        points = statistics.get("points")
        if not isinstance(points, dict) or any(event.table not in points for event in settings.events):
            raise recruit.TrackerError("GGE Tracker returned incomplete alliance event history")
        if not hasattr(bot, "_event_history_checked"):
            bot._event_history_checked = set()
        due = []  # (event, kanaal, run): afgelopen en nog niet geplaatst, oudste eerst per event
        for event in settings.events:
            if not isinstance(points[event.table], list):
                raise recruit.TrackerError(f"GGE Tracker returned invalid {event.label} event history")
            runs = split_runs(points[event.table], settings.inactivity_hours)
            if not runs:
                continue
            seen = state.setdefault(event.key, {})
            try:
                channel = await text_channel(bot, event.channel_id)
                if event.key not in bot._event_history_checked:
                    found = await posted_event_snapshots(bot, channel, event, runs)
                    seen["sent_snapshots"] = sorted(set(seen.get("sent_snapshots", []) + found))
                    bot.store.set_state("event_finals", state)
                    bot._event_history_checked.add(event.key)
            except (*API_ERRORS, discord.HTTPException, RuntimeError, sqlite3.Error):
                bot._event_history_checked.discard(event.key)
                log.exception("Eindscores van %s controleren mislukt", event.label)
                continue
            due += [(event, channel, run) for run in runs
                    if (now - parse_time(run["date"])).total_seconds() >= settings.inactivity_hours * 3600
                    and not run_was_posted(run, seen.get("sent_snapshots", []))]
        if not due:
            return
        try:
            # Alle runs in één keer, zodat elk oud-lid maar één aanvraag kost.
            membership = await load_membership(bot, alliance_id)
            finals = await members_only(bot, membership, [(event, run) for event, _, run in due], now)
        except (*API_ERRORS, RuntimeError, sqlite3.Error):
            log.exception("Leden bij de eindscores bepalen mislukt; de volgende ronde opnieuw")
            return
        failed = set()
        for (event, channel, run), final in zip(due, finals):
            if event.key in failed:  # niet een latere run plaatsen vóór een eerdere die mislukte
                continue
            try:
                period = run_dates({"started_at": run["start"], "ended_at": run["date"]}, ZoneInfo(settings.timezone))
                content, files = score_report(event, final, membership.names, "final", period)
                await channel.send(content, files=files)
                seen = state.setdefault(event.key, {})
                seen.setdefault("sent_snapshots", []).append(run["date"])
                seen.update(last_seen=run["date"], finalized=run["date"])
                bot.store.set_state("event_finals", state)
                log.info("Eindscores van %s geplaatst (%s)", event.label, run["date"])
            except (discord.HTTPException, RuntimeError, sqlite3.Error):
                failed.add(event.key)
                bot._event_history_checked.discard(event.key)
                log.exception("Eindscores van %s plaatsen mislukt", event.label)


# --------------------------------------------------------------------------
# /postevent: uitslagen van eerdere runs met de hand plaatsen
# --------------------------------------------------------------------------

def split_runs(rows, gap_hours: float) -> list[dict]:
    """De metingen van één event per run, oudste eerst; `gap_hours` zonder meting betekent een nieuwe run.

    Elke run: {"start": eerste meting, "date": laatste meting, "rows": de scores van die laatste meting}.
    GGE-tracker geeft ongeveer vier weken geschiedenis, dus oudere runs zijn er niet."""
    snapshots: dict[str, list] = {}
    for row in rows or []:
        if row.get("player_id") is not None and parse_time(row.get("date") or "") is not None:
            snapshots.setdefault(str(row["date"]), []).append(row)
    runs, previous = [], None
    for date in sorted(snapshots, key=parse_time):
        moment = parse_time(date)
        if previous is None or (moment - previous).total_seconds() >= gap_hours * 3600:
            runs.append({"start": date})
        runs[-1].update(date=date, rows=snapshots[date])
        previous = moment
    return runs


def run_label(index: int) -> str:
    """0 -> 'Last run', 1 -> 'Run before last', 2 -> '3rd last run', ..."""
    if index < 2:
        return ("Last run", "Run before last")[index]
    place = index + 1
    suffix = "th" if 10 <= place % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(place % 10, "th")
    return f"{place}{suffix} last run"


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


class PostEventMenu(discord.ui.View):
    """Menu van /postevent, alleen voor de aanvrager: kies een event en een of meer runs en plaats
    hun uitslag voor iedereen in het kanaal van dat event (niet in het buitkanaal).

    In het kanaal van een event staan alleen de events van dat kanaal in het menu (Berimond heeft er twee);
    is dat er één, dan staat het al gekozen. Elders staan alle events erin."""

    def __init__(self, bot, runs: dict[str, list[dict]], names: dict[str, str], now: datetime | None = None,
                 channel_id: int | None = None):
        super().__init__(timeout=600)
        self.bot, self.runs, self.names = bot, runs, names
        self.now = now or datetime.now(timezone.utc)
        self.zone = ZoneInfo(bot.alliance_settings.timezone)
        events = bot.alliance_settings.events
        here = [event for event in events if event.channel_id == channel_id]
        self.in_event_chat = bool(here)
        self.events = {event.key: event for event in here or events}
        self.event: EventChannel | None = None
        self.selected: list[str] = []  # per gekozen run de datum van de laatste meting
        self.busy = False
        self.message = None  # het menubericht, om het na de timeout af te sluiten
        if len(self.events) == 1:
            self.choose(next(iter(self.events.values())))
        self.fill()

    def choose(self, event: EventChannel) -> None:
        """Kiest het event en vinkt de laatste afgelopen run aan, zodat één klik op Post genoeg is."""
        self.event = event
        finished = [run for run, label in self.choices() if not self.running(run)]
        self.selected = [finished[0]["date"]] if finished else []

    def running(self, run: dict) -> bool:
        """Nog bezig: GGE-tracker heeft korter dan `inactivity_hours` geleden nog gemeten."""
        hours = self.bot.alliance_settings.inactivity_hours
        return (self.now - parse_time(run["date"])).total_seconds() < hours * 3600

    def period(self, run: dict) -> str:
        if self.running(run):
            return f"running since {parse_time(run['start']).astimezone(self.zone):%d %b %Y}"
        return run_dates({"started_at": run["start"], "ended_at": run["date"]}, self.zone)

    def choices(self) -> list[tuple[dict, str]]:
        """De runs van het gekozen event, nieuwste eerst, elk met 'Last run', 'Run before last', enzovoort."""
        found, finished = [], 0
        for run in list(reversed(self.runs.get(self.event.key) or []))[:25]:  # een keuzelijst heeft hooguit 25 regels
            if self.running(run):
                found.append((run, "Still running - current scores"))
            else:
                found.append((run, run_label(finished)))
                finished += 1
        return found

    def summary(self, key: str) -> str:
        runs = self.runs.get(key) or []
        if not runs:
            return "No runs in GGE Tracker's history"
        finished = sum(not self.running(run) for run in runs)
        return plural(finished, "finished run") + (" + 1 running" if finished < len(runs) else "")

    def text(self, note: str = "") -> str:
        what = "Pick one or more runs." if len(self.events) == 1 else "Pick an event and one or more runs."
        where = "this chat" if self.in_event_chat else "that event's chat"
        lines = ["## Post event results", f"{what} The results are posted for everyone in {where}."]
        if self.event:
            lines.append(f"**Event:** {self.event.label} → <#{self.event.channel_id}>")
            if not self.runs.get(self.event.key):
                lines.append(f"GGE Tracker has no {self.event.label} scores for the alliance in the last weeks.")
        if note:
            lines += ["", note]
        return "\n".join(lines)

    def fill(self) -> None:
        self.clear_items()
        if len(self.events) > 1:  # met één event valt er niets te kiezen
            events = discord.ui.Select(placeholder="Pick an event", row=0, options=[
                discord.SelectOption(label=event.label, value=key, description=self.summary(key),
                                     default=self.event is not None and key == self.event.key)
                for key, event in self.events.items()])
            events.callback = self.pick_event
            self.add_item(events)
        choices = self.choices() if self.event else []
        if choices:
            runs = discord.ui.Select(
                placeholder="Pick one or more runs", row=1, min_values=1, max_values=len(choices),
                options=[discord.SelectOption(
                    label=self.period(run)[:1].upper() + self.period(run)[1:], value=run["date"],
                    description=f"{label} · {plural(len(run['rows']), 'player')}", default=run["date"] in self.selected)
                    for run, label in choices])
            runs.callback = self.pick_runs
            self.add_item(runs)
        count = len(self.selected)
        post = discord.ui.Button(label=f"Post {plural(count, 'run')} for everyone" if count else "Post for everyone",
                                 style=discord.ButtonStyle.success, row=2, disabled=not count)
        post.callback = self.post
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary, row=2)
        cancel.callback = self.cancel
        self.add_item(post)
        self.add_item(cancel)

    async def pick_event(self, interaction: discord.Interaction) -> None:
        key = interaction.data["values"][0]
        if self.busy or key not in self.events:  # ook een event van een ander kanaal
            await interaction.response.defer()
            return
        self.choose(self.events[key])
        self.fill()
        await interaction.response.edit_message(content=self.text(), view=self)

    async def pick_runs(self, interaction: discord.Interaction) -> None:
        if self.busy:
            await interaction.response.defer()
            return
        self.selected = list(interaction.data["values"])
        self.fill()
        await interaction.response.edit_message(content=self.text(), view=self)

    async def post(self, interaction: discord.Interaction) -> None:
        event = self.event
        # Oudste eerst, zodat de nieuwste uitslag onderaan in het kanaal komt.
        chosen = [run for run in self.runs.get(event.key) or [] if run["date"] in self.selected] if event else []
        if self.busy or not chosen:  # een tweede klik terwijl hij nog plaatst
            await interaction.response.defer()
            return
        self.busy = True
        self.stop()
        await interaction.response.edit_message(content=self.text(f"Posting {plural(len(chosen), 'run')}..."),
                                                view=None)
        posted = 0
        try:
            async with event_results_lock(self.bot):
                channel = await text_channel(self.bot, event.channel_id)
                for run in chosen:
                    content, files = score_report(event, run, self.names, "latest" if self.running(run) else "final",
                                                  self.period(run))
                    await channel.send(content, files=files)
                    posted += 1
                    if not self.running(run):
                        state = self.bot.store.state("event_finals", {})
                        seen = state.setdefault(event.key, {})
                        seen.setdefault("sent_snapshots", []).append(run["date"])
                        self.bot.store.set_state("event_finals", state)
        except Exception as error:  # kanaal weg of rechten kwijt
            if hasattr(self.bot, "_event_history_checked"):
                self.bot._event_history_checked.discard(event.key)
            log.exception("Eventuitslag van %s plaatsen mislukt", event.label)
            note = f"⚠️ Posted {posted} of {len(chosen)} in <#{event.channel_id}>, then it failed: {error}"
        else:
            note = f"✅ Posted {plural(posted, f'{event.label} run')} in <#{event.channel_id}>."
            log.info("%s met de hand geplaatst door %s", plural(posted, f"{event.label}-run"), interaction.user)
        await interaction.edit_original_response(content=note, view=None)

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled - nothing was posted.", view=None)

    async def on_timeout(self) -> None:
        if self.message is not None:
            try:
                await self.message.edit(content="This menu expired - run /postevent again.", view=None)
            except discord.HTTPException:
                pass


async def post_menu(bot, now: datetime | None = None, channel_id: int | None = None) -> PostEventMenu:
    """Haalt de scoregeschiedenis van alle events in één aanvraag op en maakt het menu van /postevent.

    `channel_id` is het kanaal waar het commando gebruikt is; in een eventkanaal toont het menu alleen dat event.
    Elke run toont wie bij die meting lid was; de scores van oud-leden worden de eerste keer opgezocht."""
    settings = bot.alliance_settings
    events = [event for event in settings.events if event.channel_id == channel_id] or settings.events
    alliance_id = await own_alliance(bot)
    statistics = await bot.tracker.alliance_statistics(
        alliance_id, list(dict.fromkeys(event.table for event in events)))
    points = statistics.get("points") or {}
    items = [(event, run) for event in events
             for run in split_runs(points.get(event.table), settings.inactivity_hours)]
    membership = await load_membership(bot, alliance_id)
    runs: dict[str, list[dict]] = {event.key: [] for event in events}
    for (event, _), run in zip(items, await members_only(bot, membership, items, now)):
        runs[event.key].append(run)
    return PostEventMenu(bot, runs, membership.names, now, channel_id)


# --------------------------------------------------------------------------
# Spelerskaart
# --------------------------------------------------------------------------

async def recent_events(bot, player_id: str) -> list[tuple[str, int, int]]:
    """Per event het beste en het laatste van de laatste drie runs; dezelfde onthouden scores als /recruit."""
    found = []
    for key, event in EVENTS.items():
        scores = bot.store.event_scores(event["table"], player_id, recruit.CACHE_HOURS * 3600)
        if scores is None:
            try:
                scores = await bot.tracker.event_scores(player_id, event["table"])
            except API_ERRORS as error:
                log.warning("%s opzoeken mislukt: %s", event["label"], error)
                continue
            bot.store.set_event_scores(event["table"], player_id, scores)
            await asyncio.sleep(recruit.LOOKUP_DELAY)
        recent = scores[-3:]
        if any(score > 0 for score in recent):
            found.append((event["label"], max(recent), recent[-1]))
    return found


async def find_player(bot, name: str) -> tuple[dict, list[str]]:
    """De speler met die naam, of (leeg, lijst met namen die erop lijken)."""
    try:
        player = await bot.tracker.player_by_name(name)
    except recruit.TrackerError as error:
        if not re.search(r"not found|404", str(error), re.IGNORECASE):
            raise
        player = {}
    if player.get("player_id"):
        return player, []
    if len(name) < 2:
        return {}, []
    try:
        return {}, await bot.tracker.player_suggestions(name)
    except API_ERRORS:
        return {}, []


async def player_card(bot, name: str) -> discord.Embed | list[str]:
    """Alles wat GGE-tracker van een speler weet, of een lijst met namen die erop lijken."""
    player, suggestions = await find_player(bot, name)
    if not player:
        return suggestions

    player_id = str(player["player_id"])
    profile, events = await asyncio.gather(bot.tracker.player_profile(player_id), recent_events(bot, player_id))
    p = profile.get("player") or player
    rank = profile.get("rank") or {}
    castles = profile.get("castles") or []
    ranked = f" / {fmt(rank['ranked_players'])}" if rank.get("ranked_players") else ""

    per_kingdom: dict = {}
    for castle in castles:
        per_kingdom[castle.get("kingdom_id")] = per_kingdom.get(castle.get("kingdom_id"), 0) + 1
    castle_lines = [f"{KINGDOMS.get(kingdom, f'Kingdom {kingdom}')}: {count}" for kingdom, count in per_kingdom.items()]
    main = next((castle for castle in castles if castle.get("is_main")), None)
    if main:
        castle_lines.insert(0, f"Main castle: {main.get('position_x')}:{main.get('position_y')}")

    peace = parse_time(p["peace_disabled_at"]) if p.get("peace_disabled_at") else None
    protection = (f"In protection until <t:{int(peace.timestamp())}:R>"
                  if peace and peace > datetime.now(timezone.utc) else "Not in protection")
    legendary = f" (legendary {p['legendary_level']})" if p.get("legendary_level") else ""
    embed = discord.Embed(
        title=str(p.get("player_name") or name), url=f"https://gge-tracker.com/player/{recruit.quote(player_id)}",
        color=0x1F3A5F, description="\n".join([
            f"**Alliance:** {escape(p['alliance_name'])}" if p.get("alliance_name") else "**Alliance:** none",
            f"**Level:** {p.get('level') or '?'}{legendary}",
            protection,
        ]))
    for label, value, inline in [
        ("Loot this week", f"{dash(p.get('loot_current'))}\nrank #{dash(rank.get('loot_current'))}{ranked}", True),
        ("Might", f"{dash(p.get('might_current'))}\nrank #{dash(rank.get('might_current'))}{ranked}", True),
        ("Honor", f"{dash(p.get('honor'))} (max {dash(p.get('max_honor'))})\nrank #{dash(rank.get('honor'))}{ranked}",
         True),
        ("Loot all time", dash(p.get("loot_all_time")), True),
        ("Might all time", dash(p.get("might_all_time")), True),
        ("Glory", f"{dash(p.get('current_fame'))} (best {dash(p.get('highest_fame'))})", True),
        (f"Castles ({len(castles)})", "\n".join(castle_lines) or "none", False),
        ("Event scores (best / last, last 3 runs)",
         "\n".join(f"{label}: {fmt(best)} / {fmt(last)}" for label, best, last in events)
         or "No event scores recorded", False),
    ]:
        embed.add_field(name=label, value=value[:1024], inline=inline)

    names = [f"{escape(str(item.get('old_name')))} -> {escape(str(item.get('new_name')))} "
             f"{relative(item.get('occurred_at'))}" for item in (profile.get("name_history") or [])[:5]]
    if names:
        embed.add_field(name="Name history", value="\n".join(names)[:1024], inline=False)
    moves = [f"{escape(item.get('old_alliance_name') or 'none')} -> {escape(item.get('new_alliance_name') or 'none')} "
             f"{relative(item.get('occurred_at'))}" for item in (profile.get("alliance_history") or [])[:5]]
    if moves:
        embed.add_field(name="Alliance history", value="\n".join(moves)[:1024], inline=False)
    embed.set_footer(text=f"{bot.tracker.server} - data from gge-tracker.com")
    if p.get("updated_at"):
        embed.timestamp = parse_time(p["updated_at"])
    return embed


class EventPicker(discord.ui.View):
    """Keuzelijst onder het resultaat van /events om naar één event (of weer alle) te schakelen."""

    def __init__(self, bot, name: str, selected: str | None = None):
        super().__init__(timeout=600)
        self.bot, self.name = bot, name
        options = [discord.SelectOption(label="All events", value="all", default=selected == "all")] + [
            discord.SelectOption(label=info["label"], value=key, default=key == selected)
            for key, info in EVENTS.items()]
        select = discord.ui.Select(placeholder="Pick an event to look up", options=options)
        select.callback = self.pick
        self.add_item(select)

    async def pick(self, interaction: discord.Interaction) -> None:
        event = interaction.data["values"][0]
        if event != "all" and event not in EVENTS:
            return
        await interaction.response.defer()
        try:
            card = await player_events(self.bot, self.name, event)
        except Exception as error:
            log.exception("Eventscores van speler opzoeken mislukt")
            await interaction.followup.send(f"Could not look up that player: {error}", ephemeral=True)
            return
        if not isinstance(card, discord.Embed):
            await interaction.followup.send("That player could not be found anymore.", ephemeral=True)
            return
        await interaction.edit_original_response(embed=card, view=EventPicker(self.bot, self.name, event))


def run_dates(run: dict, zone: ZoneInfo) -> str:
    """De datum van een eventrun, bijvoorbeeld '15-17 Feb 2026'."""
    start = parse_time(run.get("started_at") or "")
    end = parse_time(run.get("ended_at") or "")
    if start is None:
        return "unknown date"
    start = start.astimezone(zone)
    if end is None:
        return f"{start:%d %b %Y} (still running)"
    end = end.astimezone(zone)
    if start.date() == end.date():
        return f"{end:%d %b %Y}"
    if (start.year, start.month) == (end.year, end.month):
        return f"{start.day}-{end.day} {end:%b %Y}"
    if start.year == end.year:
        return f"{start:%d %b} - {end:%d %b %Y}"
    return f"{start:%d %b %Y} - {end:%d %b %Y}"


async def player_events(bot, name: str, event: str | None = None) -> discord.Embed | list[str]:
    """De runs van één speler met datum en score, nieuwste eerst: van één event of de laatste runs van alle events.

    Zonder `event` volgt alleen de keuzelijst; de runs komen pas als er een event gekozen is."""
    player, suggestions = await find_player(bot, name)
    if not player:
        return suggestions
    player_id = str(player["player_id"])
    keys = [] if event is None else list(EVENTS) if event == "all" else [event]
    zone = ZoneInfo(bot.alliance_settings.timezone)
    shown = MAX_RUNS_ALL if len(keys) > 1 else MAX_RUNS_ONE

    blocks = []
    for key in keys:
        label, table = EVENTS[key]["label"], EVENTS[key]["table"]
        try:
            # Altijd vers opgevraagd: een net afgelopen event mag niet uit de onthouden scores komen.
            runs = await bot.tracker.event_runs(player_id, table)
        except API_ERRORS as error:
            log.warning("%s opzoeken mislukt: %s", label, error)
            blocks.append(f"**{label}**\ncould not be checked right now")
            continue
        bot.store.set_event_scores(table, player_id, [round(number(run.get("point"))) for run in runs])
        if len(keys) > 1:
            await asyncio.sleep(recruit.LOOKUP_DELAY)
        if not runs:
            blocks.append(f"**{label}**\nno runs recorded")
            continue
        lines = [f"{run_dates(run, zone)}: **{fmt(number(run.get('point')))}**" for run in reversed(runs[-shown:])]
        best = fmt(max(number(run.get("point")) for run in runs))
        blocks.append(f"**{label}** (best {best}, {len(runs)} runs)\n" + "\n".join(lines))

    embed = discord.Embed(
        title=f"{player.get('player_name') or name} - event scores",
        url=f"https://gge-tracker.com/player/{recruit.quote(player_id)}", color=0x1F3A5F,
        description="\n\n".join(blocks)[:4000] if blocks else "Pick an event (or All events) below.")
    if blocks:
        embed.set_footer(text="Newest run first")
    return embed
