"""Scorebord van de hele alliantie als webpagina: buit en eventscores van elk lid.

Haalt de gegevens op bij GGE-tracker en maakt `scoreboard/out/nobles-alliance.html`. Claude publiceert die
pagina daarna als Artifact (zie README, "Scorebord-pagina"). Bij runs van voordat iemand lid werd, staat
een streepje. Minimums die niemand op de pagina opsloeg, komen uit de database van de bot.

    python scoreboard/build.py                gegevens ophalen (twee à drie minuten) en de pagina maken
    python scoreboard/build.py --cached       de pagina opnieuw maken uit de vorige ophaling
    python scoreboard/build.py --live PAGINA  de minimums overnemen die officieren op de live pagina opsloegen

Officieren met bewerkrechten slaan minimums op de pagina zelf op: de pagina publiceert zichzelf dan opnieuw.
Daarvoor zit haar eigen bron (base64) erin, met de plekken __MINS__ en __SELF__ nog open.
"""
import asyncio
import base64
import json
import os
import re
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
BOT_DIR = HERE.parent
OUT = HERE / "out"
sys.path.insert(0, str(BOT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BOT_DIR / ".env")

import alliance  # noqa: E402
import recruit  # noqa: E402

# (sleutel bij GGE-tracker, naam op de pagina, sleutel van de minimums in de bot)
EVENTS = [("nomad", "Nomad", "nomad"), ("samurai", "Samurai", "samurai"), ("bloodcrow", "Bloodcrow", "bloodcrow"),
          ("war_realms", "War Realms", "war-realms"), ("berimond_kingdom", "Berimond Kingdom", "berimond-kingdom")]
RUNS = 4      # afgelopen runs per event
WEEKS = 4     # afgelopen buitweken
DELAY = 0.25  # hooguit vier aanvragen per seconde; anoniem mag GGE-tracker 30 per 5 seconden


async def fetch() -> dict:
    """Leden, in- en uittreders, alliantiestatistieken en per lid de buitweken en de runs van elk event."""
    settings = alliance.Settings.from_env()
    tracker = recruit.Tracker(os.getenv("GGE_SERVER") or "E4K_WORLD2", os.getenv("GGE_TRACKER_API_KEY") or "")
    bot = SimpleNamespace(alliance_settings=settings, tracker=tracker)
    try:
        alliance_id = await alliance.own_alliance(bot)
        info = await tracker.alliance(alliance_id)
        updates = await tracker.alliance_updates(alliance_id)
        stats = await tracker.alliance_statistics(alliance_id, [event.table for event in settings.events])
        members = info.get("players") or []
        if not members:
            raise RuntimeError(f"No members returned for {settings.alliance_name}")
        out = []
        for index, member in enumerate(members, start=1):
            player_id = str(member["player_id"])
            weeks = await tracker.event_runs(player_id, "player_loot_history")
            await asyncio.sleep(DELAY)
            events = {}
            for key, _, _ in EVENTS:
                events[key] = await tracker.event_runs(player_id, recruit.EVENTS[key]["table"])
                await asyncio.sleep(DELAY)
            out.append({"id": player_id, "member": member, "weeks": weeks, "events": events})
            if index % 10 == 0:
                print(f"{index}/{len(members)} members fetched", flush=True)
    finally:
        await tracker.close()
    return {"alliance_id": alliance_id, "alliance_name": info.get("alliance_name") or settings.alliance_name,
            "server": tracker.server, "members": out, "updates": updates, "stats": stats}


def saved_minimums() -> dict:
    """De eventminimums die de bot in zijn database bewaart (vroeger ingesteld met /event all); alleen gelezen."""
    path = BOT_DIR / "vertaalbot.db"
    if not path.exists():
        return {}
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    found = {}
    for (data,) in db.execute("SELECT data FROM guilds"):
        found.update({key: value for key, value in (json.loads(data).get("event_minimums") or {}).items() if value})
    db.close()
    return found


def compute(raw: dict) -> dict:
    """De gegevens voor de pagina: buit per week en de laatste runs per event, met een streepje (None)
    waar iemand toen nog geen lid was."""
    settings = alliance.Settings.from_env()
    zone = ZoneInfo(settings.timezone)
    pt = alliance.parse_time
    members = raw["members"]
    membership = alliance.Membership(raw["alliance_id"], [m["member"] for m in members], raw["updates"])
    data_time = max(pt(m["member"]["updated_at"]) for m in members if m["member"].get("updated_at"))
    finished_before = data_time - timedelta(hours=settings.inactivity_hours)
    minimums = saved_minimums()

    def period(start, end):
        s, e = start.astimezone(zone), end.astimezone(zone)
        return f"{s.day}–{e.day} {e:%b}" if (s.year, s.month) == (e.year, e.month) else f"{s.day} {s:%b} – {e.day} {e:%b}"

    # Buit: deze week plus de laatste volledige weken
    starts = {}
    for m in members:
        for week in m["weeks"]:
            moment = pt(week["started_at"])
            starts[moment.astimezone(zone).date()] = moment
    complete = sorted((s for s in starts.values() if s + timedelta(days=7) <= data_time), reverse=True)[:WEEKS]
    loot_rows = []
    for m in members:
        per = {pt(w["started_at"]).astimezone(zone).date(): round(recruit.number(w["point"])) for w in m["weeks"]}
        cells = []
        for start in complete:
            if not membership.member_at(m["id"], start + timedelta(days=7) - timedelta(minutes=1)):
                cells.append(None)
                continue
            value = per.get(start.astimezone(zone).date(), 0)
            cells.append([value, value < settings.loot_minimum])
        values = [cell[0] for cell in cells if cell]
        info = m["member"]
        loot_rows.append({
            "name": str(info["player_name"]), "now": round(recruit.number(info.get("loot_current"))), "weeks": cells,
            "avg": round(sum(values) / len(values)) if values else None,
            "best": round(recruit.number(info.get("loot_all_time"))),  # GGE "loot all time" = beste week ooit
        })
    loot = {"minimum": settings.loot_minimum, "weeks": [period(s, s + timedelta(days=6)) for s in complete],
            "players": loot_rows}

    # Events: de laatste afgelopen runs, nieuwste eerst
    events = []
    for key, label, setting_key in EVENTS:
        runs = {}
        for m in members:
            for run in m["events"][key]:
                runs.setdefault(run["started_at"], run["ended_at"])
        finished = sorted((s, e) for s, e in runs.items() if pt(e) <= finished_before)[-RUNS:][::-1]
        if not finished:
            continue
        minimum = minimums.get(setting_key)
        players = []
        for m in members:
            by_start = {run["started_at"]: round(recruit.number(run["point"])) for run in m["events"][key]}
            cells = []
            for s, e in finished:
                if not membership.member_at(m["id"], pt(e)):
                    cells.append(None)
                    continue
                score = by_start.get(s, 0)
                cells.append([score, bool(minimum) and score < minimum])
            players.append({"name": str(m["member"]["player_name"]), "cells": cells})
        events.append({"key": setting_key, "label": label, "minimum": minimum,
                       "runs": [period(pt(s), pt(e)) for s, e in finished], "players": players})

    check_against_bot(raw, membership, finished_before)
    local = data_time.astimezone(zone)
    return {"alliance": raw["alliance_name"], "server": raw["server"], "members": len(members),
            "updated": f"{local.day} {local:%B %Y}, {local:%H:%M} ({settings.timezone.split('/')[-1]} time)",
            "loot": loot, "events": events}


def check_against_bot(raw: dict, membership, finished_before) -> None:
    """Vergelijkt de scores per speler met de alliantiestatistieken die de bot voor eventuitslagen gebruikt."""
    settings = alliance.Settings.from_env()
    pt = alliance.parse_time
    points = (raw["stats"] or {}).get("points") or {}
    keys = {key for key, _, _ in EVENTS}
    compared = differ = 0
    for event in settings.events:
        key = event.key.replace("-", "_")
        if key not in keys:
            continue
        for run in alliance.split_runs(points.get(event.table), settings.inactivity_hours):
            if pt(run["date"]) > finished_before:
                continue
            bot_scores = {str(row["player_id"]): round(recruit.number(row.get("point"))) for row in run["rows"]}
            start = pt(run["start"])
            for m in raw["members"]:
                if not membership.member_at(m["id"], pt(run["date"])):
                    continue
                own = next((r for r in m["events"][key]
                            if abs((pt(r["started_at"]) - start).total_seconds()) < 12 * 3600), None)
                if own is None:
                    continue
                compared += 1
                if bot_scores.get(m["id"], 0) != round(recruit.number(own["point"])):
                    differ += 1
                    print("DIFFERS:", m["member"]["player_name"], event.label, run["start"][:10])
    print(f"checked {compared} event scores against the bot's data: {differ} differ")


def page_minimums(live: Path | None) -> dict:
    """Per bord het minimum: wat een officier op de live pagina opsloeg, anders dat van de bot."""
    settings = alliance.Settings.from_env()
    bot_values = saved_minimums()
    found = {"loot": {"value": settings.loot_minimum or None, "source": "bot", "at": None}}
    for _, _, key in EVENTS:
        found[key] = {"value": bot_values.get(key), "source": "bot", "at": None}
    if live is not None:
        match = re.search(r'<script type="application/json" id="mins">(.*?)</script>',
                          live.read_text(encoding="utf-8"), re.S)
        if not match:
            raise RuntimeError(f"No saved minimums found in {live}")
        for key, item in json.loads(match.group(1)).items():
            if key not in found or not isinstance(item, dict):
                continue
            if item.get("source") == "page":
                found[key] = {"value": item.get("value"), "source": "page", "at": item.get("at")}
            elif found[key]["value"] is None and item.get("value"):
                # Zonder database van de bot (bijvoorbeeld bij het nachtelijke verversen in de cloud) blijft
                # het minimum van de bot staan zoals het op de live pagina stond.
                found[key] = {"value": item.get("value"), "source": "bot", "at": item.get("at")}
    return found


def build(page: dict, minimums: dict) -> Path:
    payload = json.dumps(page, ensure_ascii=False).replace("<", "\\u003c")
    template = (HERE / "template.html").read_text(encoding="utf-8")
    if template.count("/*DATA*/null") != 1:
        raise RuntimeError("template.html needs exactly one /*DATA*/null placeholder")
    source = template.replace("/*DATA*/null", payload)
    if source.count("__MINS__") != 1 or source.count("__SELF__") != 1:
        raise RuntimeError("template.html needs exactly one __MINS__ and one __SELF__ placeholder")
    own = base64.b64encode(source.encode("utf-8")).decode("ascii")
    filled = json.dumps(minimums, ensure_ascii=False).replace("<", "\\u003c")
    dest = OUT / "nobles-alliance.html"
    dest.write_text(source.replace("__MINS__", filled).replace("__SELF__", own), encoding="utf-8", newline="\n")
    return dest


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    OUT.mkdir(exist_ok=True)
    cache = OUT / "raw.json"
    live = Path(sys.argv[sys.argv.index("--live") + 1]) if "--live" in sys.argv else None
    if "--cached" in sys.argv:
        raw = json.loads(cache.read_text(encoding="utf-8"))
    else:
        raw = asyncio.run(fetch())
        cache.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    page = compute(raw)
    minimums = page_minimums(live)
    dest = build(page, minimums)
    print(f"{page['members']} members, data from {page['updated']}")
    print("minimums:", ", ".join(f"{key} {item['value']} ({item['source']})" for key, item in minimums.items()))
    print(f"page: {dest}")


if __name__ == "__main__":
    main()
