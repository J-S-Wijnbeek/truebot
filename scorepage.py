"""Scorebord-pagina van de alliantiebot: buit en eventscores van elk lid, per server op een eigen link.

Dezelfde pagina als het scorebord van NOBLES (scoreboard/), maar zonder de handmatige stappen: de bot
bouwt hem zelf, met drie aanvragen bij GGE-tracker per alliantie in plaats van zes per lid.
- Buitweken: de wekelijkse buitchecks die de bot al opslaat (de pagina vult zich week na week).
- Eventruns: de alliantiestatistieken (ongeveer vier weken), aangevuld met afgelopen runs die de bot
  eerder zag en bewaarde, zodat de geschiedenis langer wordt dan die van GGE-tracker.
- Minimums: de buit uit /setup of /minimum, de events uit /minimum.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import alliance
import recruit
from recruit import number

# (sleutel bij recruit.EVENTS, naam op de pagina); de sleutel met '-' is die van /minimum.
EVENTS = [("nomad", "Nomad"), ("samurai", "Samurai"), ("bloodcrow", "Bloodcrow"), ("war_realms", "War Realms"),
          ("berimond_kingdom", "Berimond Kingdom")]
RUNS = 4             # afgelopen runs per event op de pagina
WEEKS = 4            # buitchecks op de pagina
KEEP_RUNS = 8        # zoveel afgelopen runs per event bewaart de bot
HISTORY_KEY = "scoreboard_runs"
TEMPLATE = (Path(__file__).with_name("scorepage.html")).read_text(encoding="utf-8")
if TEMPLATE.count("/*DATA*/null") != 1 or TEMPLATE.count("__TITLE__") != 1:
    raise RuntimeError("scorepage.html needs exactly one /*DATA*/null and one __TITLE__")
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,64}")
HEADERS = {
    # Alles staat in de pagina zelf; niets van buiten laden, en de link (met de sleutel) nergens doorgeven.
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                               "img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
}


def board_key(key: str) -> str:
    return key.replace("_", "-")


def parse_amount(text: str) -> int | None:
    """'25M', '150k', '8,5M', '8.000.000' of '20,000,000' -> een getal; leeg, 'none' of 0 -> None.

    Dezelfde regels als het invulveld op de pagina. ValueError bij iets anders."""
    s = re.sub(r"[\s_']", "", text.strip().lower())
    if s in ("", "none", "off"):
        return None
    s = re.sub(r"[.,](?=\d{3}(?:[.,]|[kmb]?$))", "", s).replace(",", ".")
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kmb]?)", s)
    if not match:
        raise ValueError(f"not an amount: {text!r}")
    value = round(float(match.group(1)) * {"": 1, "k": 1e3, "m": 1e6, "b": 1e9}[match.group(2)])
    return value or None


def period(start: str, end: str, zone: ZoneInfo) -> str:
    """De dagen van een run, bijvoorbeeld '12–15 Nov' of '30 Nov – 2 Dec'."""
    s, e = alliance.parse_time(start).astimezone(zone), alliance.parse_time(end).astimezone(zone)
    if s.date() == e.date():
        return f"{e.day} {e:%b}"
    return f"{s.day}–{e.day} {e:%b}" if (s.year, s.month) == (e.year, e.month) else f"{s.day} {s:%b} – {e.day} {e:%b}"


def remember_runs(history: dict, table: str, rows, inactivity_hours: float, now: datetime) -> dict:
    """Voegt de afgelopen runs uit de alliantiestatistieken toe aan wat de bot al bewaarde.

    Een run heet naar zijn laatste meting; die verandert niet meer als de run voorbij is, ook als het begin
    al uit het venster van GGE-tracker viel. Houdt de nieuwste KEEP_RUNS. Geeft {laatste meting: run}."""
    known = history.setdefault(table, {})
    for run in alliance.split_runs(rows, inactivity_hours):
        if (now - alliance.parse_time(run["date"])).total_seconds() < inactivity_hours * 3600:
            continue  # loopt nog
        start = run["start"]
        if run["date"] in known:
            start = min(start, known[run["date"]]["start"], key=alliance.parse_time)
        known[run["date"]] = {"start": start, "scores": {
            str(row["player_id"]): round(number(row.get("point"))) for row in run["rows"]}}
    for date in sorted(known, key=alliance.parse_time)[:-KEEP_RUNS]:
        del known[date]
    return known


async def build_data(ctx, now: datetime | None = None) -> dict:
    """De gegevens van de pagina voor één server (ctx is een alliancebot.GuildContext)."""
    settings, saved = ctx.alliance_settings, ctx.data
    now = now or datetime.now(timezone.utc)
    zone = ZoneInfo(settings.timezone)
    alliance_id = settings.alliance_id
    info = await ctx.tracker.alliance(alliance_id)
    members = [member for member in info.get("players") or [] if member.get("player_id") is not None]
    if not members:
        raise RuntimeError(f"GGE Tracker returned no members for {settings.alliance_name}")
    updates = await ctx.tracker.alliance_updates(alliance_id)
    statistics = await ctx.tracker.alliance_statistics(
        alliance_id, [recruit.EVENTS[key]["table"] for key, _ in EVENTS])
    membership = alliance.Membership(alliance_id, members, updates)
    minimums = saved.get("minimums") or {}

    # Buit: de laatste wekelijkse buitchecks van deze alliantie, nieuwste eerst. Wie niet in een check
    # staat, was toen geen lid en krijgt een streepje.
    loot_minimum = settings.loot_minimum
    checks = [check for check in (ctx.store.state("resource_checks", {}) or {}).get("history", [])
              if check.get("players") and str(check.get("alliance_id")) == str(alliance_id)][-WEEKS:][::-1]
    loot_rows = []
    for member in members:
        player_id = str(member["player_id"])
        cells = []
        for check in checks:
            found = check["players"].get(player_id)
            cells.append(None if found is None else [found["loot"], bool(loot_minimum) and found["loot"] < loot_minimum])
        values = [cell[0] for cell in cells if cell]
        loot_rows.append({
            "name": str(member["player_name"]), "now": round(number(member.get("loot_current"))), "weeks": cells,
            "avg": round(sum(values) / len(values)) if values else None,
            "best": round(number(member.get("loot_all_time"))),  # GGE "loot all time" = beste week ooit
        })
    days = [datetime.fromisoformat(check["checked_at"]).astimezone(zone) for check in checks]
    loot = {"minimum": loot_minimum or None, "players": loot_rows, "weeks": [f"{day.day} {day:%b}" for day in days]}

    # Events: de laatste afgelopen runs, nieuwste eerst, met een streepje als iemand toen geen lid was.
    points = statistics.get("points") or {}
    history = ctx.store.state(HISTORY_KEY, {})
    events = []
    for key, label in EVENTS:
        known = remember_runs(history, recruit.EVENTS[key]["table"], points.get(recruit.EVENTS[key]["table"]),
                              settings.inactivity_hours, now)
        finished = sorted(known, key=alliance.parse_time, reverse=True)[:RUNS]
        if not finished:
            continue
        minimum = minimums.get(board_key(key))
        players = []
        for member in members:
            player_id = str(member["player_id"])
            cells = []
            for date in finished:
                if not membership.member_at(player_id, alliance.parse_time(date)):
                    cells.append(None)
                    continue
                score = known[date]["scores"].get(player_id, 0)
                cells.append([score, bool(minimum) and score < minimum])
            players.append({"name": str(member["player_name"]), "cells": cells})
        events.append({"key": board_key(key), "label": label, "minimum": minimum, "players": players,
                       "runs": [period(known[date]["start"], date, zone) for date in finished]})
    ctx.store.set_state(HISTORY_KEY, history)

    moments = [moment for member in members if (moment := alliance.parse_time(member.get("updated_at") or ""))]
    local = (max(moments) if moments else now).astimezone(zone)
    return {
        "alliance": str(info.get("alliance_name") or settings.alliance_name), "server": ctx.tracker.server,
        "members": len(members), "loot": loot, "events": events,
        "updated": f"{local.day} {local:%B %Y}, {local:%H:%M} ({settings.timezone.split('/')[-1]} time)",
        "mins": {"loot": loot_minimum or None, **{event["key"]: event["minimum"] for event in events}},
    }


def render(data: dict) -> str:
    """De pagina met de gegevens erin. '<' in de gegevens wordt \\u003c, zodat een naam het script niet kan sluiten."""
    before, after = TEMPLATE.split("/*DATA*/null")
    payload = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    return before.replace("__TITLE__", html.escape(f"{data['alliance']} alliance scores")) + payload + after


def notice(title: str, text: str) -> str:
    """Een kale pagina met één melding (gepauzeerd, tijdelijk niet beschikbaar)."""
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport "
            f"content='width=device-width,initial-scale=1'><meta name=robots content=noindex>"
            f"<title>{html.escape(title)}</title><style>body{{background:#1a0f1f;color:#fbf7fc;margin:0;"
            f"padding:max(5vw,16px);font:16px/1.55 system-ui,-apple-system,'Segoe UI',sans-serif}}"
            f"h1{{font-weight:300}}</style></head><body><h1>{html.escape(title)}</h1>"
            f"<p>{html.escape(text)}</p></body></html>")
