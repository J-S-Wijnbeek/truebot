"""Tests voor de onderdelen die zonder Discord-verbinding werken: python -m unittest"""

import asyncio
import io
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import alliance
import bot
import recruit


class Helpers(unittest.TestCase):
    def test_is_translatable(self):
        self.assertTrue(bot.is_translatable("Привет всем!"))
        self.assertTrue(bot.is_translatable("look at this https://example.com"))
        for text in ("https://example.com/a", "😂😂 <:kek:123>", "<@123> 42", "```py\nx = 1\n```", "@everyone"):
            self.assertFalse(bot.is_translatable(text), text)

    def test_excerpt(self):
        self.assertEqual(bot.excerpt("een\ntwee   drie"), "een twee drie")
        self.assertEqual(len(bot.excerpt("a" * 200)), 80)
        self.assertEqual(bot.excerpt(""), "📎")

    def test_safe_username(self):
        self.assertNotIn("discord", bot.safe_username("Discord Fan").lower())
        self.assertEqual(len(bot.safe_username("x" * 100)), 80)
        self.assertEqual(bot.safe_username("  "), "?")

    def test_reaction_line(self):
        rows = [
            {"channel_id": 1, "emoji": "👍", "user_name": "Ivan"},
            {"channel_id": 1, "emoji": "👍", "user_name": "Olga"},
            {"channel_id": 1, "emoji": "😂", "user_name": "Dmitri"},
            {"channel_id": 2, "emoji": "❤️", "user_name": "John"},
        ]
        self.assertEqual(bot.reaction_line(rows, 2), "-# 👍 Ivan, Olga · 😂 Dmitri")
        self.assertEqual(bot.reaction_line(rows, 1), "-# ❤️ John")
        self.assertEqual(bot.reaction_line([], 1), "")

    def test_compose(self):
        self.assertEqual(bot.compose("", "hoi", "", ""), "hoi")
        self.assertEqual(bot.compose("> ↩ a", "hoi", "http://x", "-# 👍 b"), "> ↩ a\nhoi\nhttp://x\n-# 👍 b")
        long = bot.compose("> ↩ citaat", "a" * 5000, "", "-# 👍 Ivan")
        self.assertLessEqual(len(long), 2000)
        self.assertTrue(long.startswith("> ↩ citaat"))
        self.assertTrue(long.endswith("-# 👍 Ivan"))

    def test_strip_decorations(self):
        self.assertEqual(bot.strip_decorations("> ↩ **A** hoi\nde tekst\n-# 👍 B"), "de tekst")

    def test_parse_channels(self):
        self.assertEqual(bot.parse_channels("en:123, RU:456,fout,x:abc"), {"en": 123, "ru": 456})
        self.assertEqual(bot.parse_channels(""), {})

    def test_language_of_channel(self):
        config = {"languages": {"ru": {"channel_id": 10}, "en": {"channel_id": 20}}}
        self.assertEqual(bot.language_of_channel(config, 20), "en")
        self.assertIsNone(bot.language_of_channel(config, 30))

    def test_names(self):
        self.assertEqual(bot.normalize_name("  Big \n  Dyl "), "Big Dyl")
        for name in ("Big Dyl", "xX_Dark_Xx", "Иван Грозный", "a"):
            self.assertTrue(bot.looks_like_name(name), name)
        for name in ("", "x" * 33, "join discord.gg/abc", "https://example.com", "<@123>", "@everyone",
                     "hi how do i get in here"):
            self.assertFalse(bot.looks_like_name(name), name)


class EnvFile(unittest.TestCase):
    def test_fill_in_replaces_only_the_keys(self):
        import maak_env
        template = open(".env.example", encoding="utf-8").read()
        result = maak_env.fill_in(template, {"DISCORD_TOKEN": "abc", "ANTHROPIC_API_KEY": "sk-ant-x"})
        self.assertIn("DISCORD_TOKEN=abc\n", result)
        self.assertIn("ANTHROPIC_API_KEY=sk-ant-x\n", result)
        self.assertIn("LANGUAGE_CHANNELS=en:1571606720235446423,ru:1571606767924809909", result)
        self.assertIn("VERIFIED_ROLE_ID=1513904245311541308", result)
        self.assertNotIn("plak-hier", result)
        self.assertEqual(len(result.splitlines()), len(template.splitlines()))


class Limiter(unittest.TestCase):
    def test_per_minute(self):
        now = [1000.0]
        limiter = bot.RateLimiter(2, 100, clock=lambda: now[0])
        self.assertIsNone(limiter.allow(1))
        self.assertIsNone(limiter.allow(1))
        self.assertEqual(limiter.allow(1), "minuutlimiet")
        self.assertIsNone(limiter.allow(2))  # andere gebruiker heeft eigen limiet
        now[0] += 61
        self.assertIsNone(limiter.allow(1))

    def test_daily_budget(self):
        now = [1000.0]
        limiter = bot.RateLimiter(100, 1.0, clock=lambda: now[0])
        self.assertIsNone(limiter.allow(1))
        self.assertEqual(limiter.add_cost(0.4), [])
        self.assertEqual(limiter.add_cost(0.2), [50])
        self.assertEqual(limiter.add_cost(0.1), [])
        self.assertIsNone(limiter.allow(2))
        self.assertEqual(limiter.add_cost(0.4), [80, 100])
        self.assertEqual(limiter.allow(3), "dagbudget op")
        now[0] += 86400
        self.assertIsNone(limiter.allow(3))
        self.assertEqual(limiter.spent, 0.0)


class Ordering(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_translation_keeps_order(self):
        """Het tweede bericht is eerder vertaald, maar wordt toch na het eerste verstuurd."""
        import asyncio
        tails, sent, translating = {}, [], []

        async def handle(name, delay):
            turn = bot.Turn(tails, 1)
            translating.append(name)
            await asyncio.sleep(delay)  # de vertaling
            async with turn:
                sent.append(name)

        first = asyncio.create_task(handle("eerste", 0.05))
        await asyncio.sleep(0)
        second = asyncio.create_task(handle("tweede", 0.0))
        await asyncio.sleep(0.01)
        self.assertEqual(translating, ["eerste", "tweede"])  # beide lopen tegelijk
        self.assertEqual(sent, [])
        await asyncio.gather(first, second)
        self.assertEqual(sent, ["eerste", "tweede"])

    async def test_release_unblocks_next(self):
        tails = {}
        failed = bot.Turn(tails, 1)
        failed.release()
        async with bot.Turn(tails, 1):
            pass


class Storage(unittest.TestCase):
    def setUp(self):
        self.store = bot.Store(":memory:")

    def test_guild_config_roundtrip(self):
        config = self.store.guild(1)
        self.assertEqual(config, {"languages": {}, "log_level": "alles"})
        config["languages"]["ru"] = {"name": "Russisch", "flag": "🇷🇺", "channel_id": 5}
        self.store.save_guild(1)
        self.store._guilds.clear()
        self.assertEqual(self.store.guild(1)["languages"]["ru"]["channel_id"], 5)

    def test_message_groups(self):
        self.store.add_origin(100, 1, 7, "Ivan")
        self.store.add_copy(100, 100, 10, body="Привет")
        self.store.add_copy(200, 100, 20, "", "Hello", "")
        self.assertEqual(self.store.copy(200)["origin_id"], 100)
        self.assertEqual(len(self.store.copies_of(100)), 2)
        self.store.update_body(200, "Hi")
        self.assertEqual(self.store.copy(200)["body"], "Hi")

        self.store.add_reaction(100, 10, 7, "👍", "Ivan")
        self.store.add_reaction(100, 10, 8, "👍", "Olga")
        self.assertEqual(bot.reaction_line(self.store.reactions(100), 20), "-# 👍 Ivan, Olga")
        self.store.remove_reactions(100, 10, 7, "👍")
        self.assertEqual(bot.reaction_line(self.store.reactions(100), 20), "-# 👍 Olga")

        self.store.delete_group(100)
        self.assertIsNone(self.store.copy(200))
        self.assertEqual(self.store.reactions(100), [])

    def test_spend(self):
        self.assertEqual(self.store.spent(5), 0.0)
        self.store.add_spend(5, 0.25)
        self.store.add_spend(5, 0.5)
        self.assertEqual(self.store.spent(5), 0.75)
        self.assertEqual(self.store.spent(6), 0.0)

    def test_prune(self):
        self.store.add_origin(1, 1, 1, "A")
        self.store.add_copy(1, 1, 10, body="oud")
        self.store.db.execute("UPDATE origins SET created_at = 0")
        self.store.add_origin(2, 1, 1, "A")
        self.store.add_copy(2, 2, 10, body="nieuw")
        self.store.prune(30)
        self.assertIsNone(self.store.copy(1))
        self.assertIsNotNone(self.store.copy(2))

    def test_applications(self):
        self.assertIsNone(self.store.application(1, 7))
        self.store.set_application(1, 7, "Ivan")
        self.store.set_application(1, 8, "Olga", "ally")
        self.store.set_application(2, 7, "Ivan elders", "member")
        self.assertIsNone(self.store.application(1, 7)["choice"])
        self.store.set_application(1, 7, "Ivan", "member")  # de keuze vervangt de aanmelding zonder keuze
        self.assertEqual([(row["name"], row["choice"]) for row in self.store.applications(1)],
                         [("Olga", "ally"), ("Ivan", "member")])
        self.store.delete_application(1, 7)
        self.assertIsNone(self.store.application(1, 7))
        self.assertEqual(self.store.application(2, 7)["name"], "Ivan elders")  # andere server blijft staan

    def test_event_scores(self):
        self.assertIsNone(self.store.event_scores("nomad", "7", 3600))
        self.store.set_event_scores("nomad", "7", [100, 200])
        self.store.set_event_scores("nomad", "8", [])
        self.assertEqual(self.store.event_scores("nomad", "7", 3600), [100, 200])
        self.assertEqual(self.store.event_scores("nomad", "8", 3600), [])  # 'nooit meegedaan' is ook onthouden
        self.assertIsNone(self.store.event_scores("samurai", "7", 3600))
        self.store.db.execute("UPDATE event_scores SET fetched_at = ? WHERE player_id = '7'",
                              (time.time() - 7200,))
        self.assertIsNone(self.store.event_scores("nomad", "7", 3600))  # te oud: opnieuw opzoeken
        self.store.db.execute("UPDATE event_scores SET fetched_at = 0 WHERE player_id = '8'")
        self.store.prune(30)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM event_scores").fetchone()[0], 1)

    def test_state(self):
        self.assertEqual(self.store.state("event_finals", {}), {})
        self.store.set_state("event_finals", {"nomad": {"finalized": "x"}})
        self.store.set_state("event_finals", {"nomad": {"finalized": "y"}})
        self.assertEqual(self.store.state("event_finals"), {"nomad": {"finalized": "y"}})


class Client(unittest.IsolatedAsyncioTestCase):
    async def test_commands_registered(self):
        client = bot.Vertaalbot(bot.Store(":memory:"), anthropic=None, model="test")
        names = sorted(command.name for command in client.tree.get_commands())
        self.assertEqual(names, ["accept", "add-language", "ally", "berimond", "bloodcrow", "clear", "deny",
                                 "events", "log", "nomad", "pending", "player", "postevent", "recruit",
                                 "resourcecheck", "samurai", "scoreboard", "setup"])  # /event all is weg
        view = client.language_view({"languages": bot.DEFAULT_LANGUAGES})
        self.assertEqual([item.custom_id for item in view.children],
                         ["vertaalbot:taal:ru", "vertaalbot:taal:en"])

        # Kosten worden uit het tokengebruik berekend en overleven een herstart.
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock
        response = NS(content=[NS(type="text", text="Hello")],
                      usage=NS(input_tokens=1_000_000, output_tokens=1_000_000))
        client.anthropic = NS(messages=NS(create=AsyncMock(return_value=response)))
        self.assertEqual(await client.translate("Привет", "Russisch", "Engels", "Ivan", []), "Hello")
        self.assertAlmostEqual(client.limiter.spent, 0.60)
        self.assertEqual(client.budget_alerts, [50])
        sent = []
        async def audit(guild, title, text="", important=False):
            sent.append(title)
        client.audit = audit
        await client.report_budget(None)
        self.assertEqual(sent, ["⚠️ 50% van het dagbudget gebruikt"])
        self.assertEqual(client.budget_alerts, [])
        self.assertEqual(client.limiter.allow(1), None)
        await client.translate("Привет", "Russisch", "Engels", "Ivan", [])
        self.assertEqual(client.limiter.allow(1), "dagbudget op")
        restarted = bot.Vertaalbot(client.store, anthropic=None, model="test")
        self.assertAlmostEqual(restarted.limiter.spent, 1.20)
        await restarted.close()

        # Een API-fout laat het origineel door en geeft geen melding in Discord.
        client.anthropic = NS(messages=NS(create=AsyncMock(side_effect=RuntimeError("geen tegoed"))))
        client.audit = AsyncMock()
        with self.assertLogs("vertaalbot", "ERROR"):
            self.assertEqual(
                await client.translate_or_keep(None, "Привет", "Russisch", "Engels", "Ivan", []), "Привет")
        client.audit.assert_not_awaited()
        await client.close()

    async def test_application_flow(self):
        """Privé aanvragen en met /accept alle drie rollen kunnen goedkeuren."""
        import discord
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock
        client = bot.Vertaalbot(bot.Store(":memory:"), anthropic=None, model="test",
                                verify_channel=50, visitor_role=1, member_role=2, ally_role=3, rift_role=4)
        visitor = NS(id=1)
        roles = {2: NS(id=2, mention="<@&2>"), 3: NS(id=3, mention="<@&3>"),
                 4: NS(id=4, mention="<@&4>")}
        applicant = NS(id=7, mention="<@7>", bot=False, roles=[visitor],
                       add_roles=AsyncMock(), remove_roles=AsyncMock())
        guild = NS(id=9, get_role={1: visitor, **roles}.get,
                   get_member={7: applicant}.get, get_channel=lambda channel_id: None)
        self.assertEqual([item.custom_id for item in client.role_panel_view().children],
                         ["vertaalbot:role:rift", "vertaalbot:role:member", "vertaalbot:role:ally"])

        def command(allowed=True):
            return NS(guild=guild, user=NS(mention="<@5>"), permissions=NS(manage_roles=allowed),
                      response=NS(send_message=AsyncMock(), defer=AsyncMock()), followup=NS(send=AsyncMock()))
        run = lambda name, interaction: client.tree.get_command(name).callback(interaction, applicant)
        for choice, role_id in (("rift", 4), ("member", 2), ("ally", 3)):
            click = NS(type=discord.InteractionType.component, guild=guild, channel_id=50,
                       user=applicant, data={"custom_id": f"vertaalbot:role:{choice}"},
                       response=NS(send_modal=AsyncMock(), send_message=AsyncMock()))
            await client.on_interaction(click)
            form = click.response.send_modal.call_args.args[0]
            self.assertIsInstance(form, bot.ApplicationForm)
            form.name_input._value = "  Big   Dyl "
            submission = NS(guild=guild, user=applicant, response=NS(send_message=AsyncMock()))
            await form.on_submit(submission)
            self.assertTrue(submission.response.send_message.call_args.kwargs["ephemeral"])
            self.assertEqual(client.store.application(9, 7)["choice"], choice)
            self.assertEqual(client.store.application(9, 7)["name"], "Big Dyl")

            listing = command()
            await client.tree.get_command("pending").callback(listing)
            self.assertIn(f"wants **{bot.CHOICES[choice]}**", listing.response.send_message.call_args.args[0])
            await run("accept", command(allowed=False))
            accepted = command()
            await run("accept", accepted)
            self.assertIs(applicant.add_roles.call_args.args[0], roles[role_id])
            self.assertIs(applicant.remove_roles.call_args.args[0], visitor)
            self.assertIn(f"given the {bot.CHOICES[choice]} role", accepted.followup.send.call_args.args[0])
            self.assertIsNone(client.store.application(9, 7))

        invalid = bot.ApplicationForm(client, "rift")
        invalid.name_input._value = "https://example.com"
        submission = NS(guild=guild, user=applicant, response=NS(send_message=AsyncMock()))
        await invalid.on_submit(submission)
        self.assertTrue(submission.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIsNone(client.store.application(9, 7))

        wrong_channel = NS(type=discord.InteractionType.component, guild=guild, channel_id=51,
                           user=applicant, data={"custom_id": "vertaalbot:role:rift"},
                           response=NS(send_modal=AsyncMock(), send_message=AsyncMock()))
        await client.on_interaction(wrong_channel)
        wrong_channel.response.send_modal.assert_not_awaited()
        self.assertTrue(wrong_channel.response.send_message.call_args.kwargs["ephemeral"])

        client.store.set_application(9, 7, "Big Dyl", "member")
        wrong = command()
        await run("ally", wrong)
        self.assertIn("does not have a pending Ally", wrong.response.send_message.call_args.args[0])

        # Wie de server verlaat, verdwijnt van de wachtlijst.
        client.store.set_application(9, 7, "Big Dyl", "ally")
        await client.on_raw_member_remove(NS(guild_id=9, user=NS(id=7)))
        self.assertIsNone(client.store.application(9, 7))
        await client.close()

    async def test_welcome_and_persistent_role_panel(self):
        import discord
        from types import SimpleNamespace as NS
        from unittest.mock import AsyncMock
        client = bot.Vertaalbot(bot.Store(":memory:"), anthropic=None, model="test",
                                verify_channel=50, visitor_welcome_channel=60, visitor_role=1)
        visitor = NS(id=1)
        welcome = NS(id=60, send=AsyncMock())
        partial = NS(edit=AsyncMock())
        pending = NS(id=50, send=AsyncMock(return_value=NS(id=99)),
                     get_partial_message=lambda message_id: partial)
        guild = NS(id=9, get_role={1: visitor}.get, get_channel={50: pending, 60: welcome}.get)
        member = NS(id=7, mention="<@7>", bot=False, guild=guild, add_roles=AsyncMock())
        await client.on_member_join(member)
        member.add_roles.assert_awaited_once()
        self.assertIn("<@7>", welcome.send.call_args.args[0])
        pending.send.assert_not_awaited()
        message = NS(guild=guild, author=member, webhook_id=None,
                     type=discord.MessageType.default, channel=welcome, delete=AsyncMock())
        await client.on_message(message)
        message.delete.assert_awaited_once_with()
        message.channel = pending
        await client.on_message(message)
        message.delete.assert_awaited_once_with()
        await client.post_role_panel(guild, pending)
        await client.post_role_panel(guild, pending)
        pending.send.assert_awaited_once()
        partial.edit.assert_awaited_once()
        await client.close()


def player(player_id, name, loot, alliance_id=None, alliance=None, **extra):
    return {"player_id": player_id, "player_name": name, "loot_current": loot, "alliance_id": alliance_id,
            "alliance_name": alliance, "level": 70, "might_current": 5000, "honor": 300, **extra}


PLAYERS = [
    player(1, "Ivan", 40_000_000, 5, "Kings"),
    player(2, "=SUM(1)", 30_000_000, 6, "The *Best*", legendary_level=5),
    player(3, "Olga", 20_000_000),
    player(4, "Dmitri", 10_000_000),
]


class FakeTracker:
    """Staat in voor GGE-tracker: vaste spelers en eventscores, en onthoudt elke aanvraag."""
    server = "E4K_WORLD2"

    def __init__(self, players=PLAYERS, scores=None):
        self.all, self.scores, self.queries, self.lookups = players, scores or {}, [], []

    async def players(self, **filters):
        self.queries.append(filters)
        start = (filters["page"] - 1) * filters["size"]
        return {"players": self.all[start:start + filters["size"]],
                "pagination": {"total_items_count": len(self.all)}}

    async def event_scores(self, player_id, table):
        self.lookups.append((player_id, table))
        if player_id not in self.scores:
            raise recruit.TrackerError("niet gevonden")
        return self.scores[player_id]

    async def top_alliances(self, limit=20):
        return [{"alliance_id": 5, "alliance_name": "Kings", "might_current": 9000}]

    async def close(self):
        pass


@patch.object(recruit, "LOOKUP_DELAY", 0)
class Recruit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = bot.Store(":memory:")
        self.filters = recruit.default_filters()

    async def test_search_without_events(self):
        self.filters["skip_alliances"] = {"5": "Kings"}
        tracker = FakeTracker()
        result = await recruit.find_recruits(tracker, self.store, self.filters, 2)
        self.assertEqual([row["name"] for row in result["rows"]], ["=SUM(1)", "Olga"])
        self.assertEqual((result["total"], result["lookups"], result["capped"]), (4, 0, False))
        query = tracker.queries[0]
        self.assertEqual((query["minLoot"], query["orderBy"], query["allianceFilter"], query["page"]),
                         (8_000_000, "loot_current", None, 1))
        self.filters.update(min_loot=0, no_alliance=True)
        await recruit.find_recruits(tracker, self.store, self.filters, 2)
        self.assertEqual((tracker.queries[-1]["minLoot"], tracker.queries[-1]["allianceFilter"]), (None, 0))
        self.assertEqual(recruit.filter_line(self.filters), "Filters: any loot, no alliance, skip alliances: Kings")

    async def test_search_with_events(self):
        """Het beste van de laatste twee runs telt; onthouden scores worden niet opnieuw opgezocht."""
        self.filters.update(events=["nomad"], event_minimums={"nomad": 500}, runs=2)
        # Ivan: te laag in de laatste twee runs. Olga: nooit meegedaan. Dmitri: opzoeken mislukt.
        tracker = FakeTracker(scores={"1": [900, 100, 200], "2": [100, 600, 300], "3": []})
        with self.assertLogs("vertaalbot", "WARNING"):
            result = await recruit.find_recruits(tracker, self.store, self.filters, 25)
        self.assertEqual([row["name"] for row in result["rows"]], ["=SUM(1)"])
        self.assertEqual(result["rows"][0]["scores"], {"nomad": {"best": 600, "last": 300, "runs": 2}})
        self.assertEqual((result["lookups"], result["from_memory"], result["checked"]), (4, 0, 4))
        self.assertEqual(tracker.lookups[0], ("1", "player_event_nomad_history"))

        with self.assertLogs("vertaalbot", "WARNING"):
            again = await recruit.find_recruits(tracker, self.store, self.filters, 25)
        self.assertEqual((again["lookups"], again["from_memory"]), (1, 3))  # alleen de mislukte opnieuw
        self.assertEqual(again["rows"], result["rows"])

        content, files = recruit.report("Recruit search", "E4K_WORLD2", self.filters, result)
        self.assertIn("## Recruit search - E4K_WORLD2\nFilters: loot >= 8,000,000, any alliance, "
                      "Nomad >= 500 (best of last 2 runs)\n", content)
        self.assertIn("**1 match** (4 players pass the loot/level/might filters):\n"
                      "1. **=SUM(1)** [The \\*Best\\*] - lvl 70 - loot 30,000,000 - Nomad 600\n", content)
        self.assertIn("_Event scores: 0 from memory, 4 looked up now._", content)
        self.assertEqual([file.filename for file in files], ["recruit-search-E4K_WORLD2.xlsx"])

    async def test_lookup_limit(self):
        self.filters.update(events=["nomad"])
        tracker = FakeTracker(scores={"1": [], "2": [5], "3": [5], "4": [5]})
        with patch.object(recruit, "MAX_LOOKUPS", 1):
            result = await recruit.find_recruits(tracker, self.store, self.filters, 25)
        self.assertEqual((result["rows"], result["lookups"], result["checked"]), ([], 1, 1))
        content, files = recruit.report("Recruit search", "E4K_WORLD2", self.filters, result)
        self.assertIn("Nobody matches these filters.", content)
        self.assertIn("_Stopped after 1 new lookups after checking 1 of 4 players.", content)
        self.assertEqual(files, [])

    def test_workbook(self):
        from openpyxl import load_workbook
        rows = [{"id": "2", "name": "=SUM(1)", "alliance": "", "level": 70, "legendary_level": 5,
                 "loot": 30_000_000, "might": 5000, "honor": 300,
                 "scores": {"nomad": {"best": 600, "last": 300, "runs": 2}}}]
        sheet = load_workbook(io.BytesIO(recruit.build_workbook("Titel", "Filters: x", rows, ["nomad"]))).active
        self.assertEqual((sheet["A1"].value, sheet["A2"].value), ("Titel", "Filters: x"))
        self.assertEqual([cell.value for cell in sheet[4]],
                         ["#", "Player", "Alliance", "Level", "Loot (this week)", "Might", "Honor",
                          "Nomad best", "Nomad last run"])
        self.assertEqual([cell.value for cell in sheet[5]],
                         [1, "=SUM(1)", "-", "70/5", 30_000_000, 5000, 300, 600, 300])
        self.assertEqual(sheet["B5"].data_type, "s")  # tekst, geen formule
        self.assertEqual(sheet.auto_filter.ref, "A4:I5")

    async def test_tracker(self):
        """Wacht bij 429 en probeert opnieuw; een foutveld of foutcode wordt een TrackerError."""
        class Response:
            def __init__(self, status, body, headers=None):
                self.status, self.body, self.headers = status, body, headers or {}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                pass

            async def json(self, content_type=None):
                return self.body

        responses = [Response(429, None, {"Retry-After": "0"}), Response(200, {"players": [1]}),
                     Response(200, {"error": "Player not found"}), Response(400, {"code": "INVALID_SERVER"})]
        calls = []

        def get(url, headers, params):
            calls.append((url, headers, params))
            return responses.pop(0)

        tracker = recruit.Tracker("E4K_WORLD2", "sleutel")
        tracker.session = NS(get=get)
        self.assertEqual(await tracker.players(page=1, minLevel=None, banFilter=0), {"players": [1]})
        url, headers, params = calls[1]
        self.assertEqual((url, params), (recruit.API_URL + "/players", {"page": "1", "banFilter": "0"}))
        self.assertEqual((headers["gge-server"], headers["X-Api-Key"]), ("E4K_WORLD2", "sleutel"))
        with self.assertRaisesRegex(recruit.TrackerError, "Player not found"):
            await tracker.event_scores("7", "player_event_nomad_history")
        self.assertNotIn("gge-server", calls[2][1])
        with self.assertRaisesRegex(recruit.TrackerError, "GGE_SERVER"):
            await tracker.players(page=1)

        # In- en uittreders van de alliantie, en de metingen van één (oud-)lid.
        responses += [Response(200, {"updates": [{"player_id": "4"}]}), Response(200, {}),
                      Response(200, {"points": {"player_event_nomad_history": [{"date": "x", "point": "5"}]}})]
        self.assertEqual(await tracker.alliance_updates("910"), [{"player_id": "4"}])
        self.assertEqual(calls[-1][0], recruit.API_URL + "/updates/alliances/910/players")
        with self.assertRaisesRegex(recruit.TrackerError, "no member history"):  # nooit stil 'niemand vertrokken'
            await tracker.alliance_updates("910")
        points = await tracker.player_points("4", ["player_event_nomad_history"], 30)
        self.assertEqual(points, {"player_event_nomad_history": [{"date": "x", "point": "5"}]})
        self.assertEqual((calls[-1][0], calls[-1][2]), (recruit.API_URL + "/statistics/player/4",
                                                         {"events": "player_event_nomad_history", "since": "30"}))

    async def test_panel(self):
        """Startbericht, paneel openen, filters instellen en zoeken."""
        import discord
        client = bot.Vertaalbot(self.store, anthropic=None, model="test")
        client.tracker = FakeTracker(scores={"1": [900], "2": [100], "3": [800], "4": [760]})
        guild = NS(id=9)

        def action(custom_id="", allowed=True):
            return NS(type=discord.InteractionType.component, guild=guild, channel_id=77, user=NS(id=5),
                      data={"custom_id": custom_id}, permissions=NS(manage_roles=allowed),
                      response=NS(send_message=AsyncMock(), edit_message=AsyncMock(), send_modal=AsyncMock(),
                                  defer=AsyncMock()),
                      followup=NS(send=AsyncMock()), edit_original_response=AsyncMock())

        posted = action()
        await client.tree.get_command("recruit").callback(posted)
        self.assertEqual(posted.response.send_message.call_args.args[0], recruit.LAUNCH_TEXT)
        self.assertEqual([item.custom_id for item in posted.response.send_message.call_args.kwargs["view"].children],
                         ["recruit:open"])

        refused = action("recruit:open", allowed=False)
        await client.on_interaction(refused)
        self.assertIn("You need Manage Roles", refused.response.send_message.call_args.args[0])
        opened = action("recruit:open")
        await client.on_interaction(opened)
        panel = opened.followup.send.call_args.kwargs["view"]
        text = opened.followup.send.call_args.args[0]
        self.assertIn("Weekly loot: **at least 8,000,000**", text)
        self.assertIn("Daily scan: **not active**", text)
        self.assertEqual([option.label for option in panel.pick_skipped.options], ["Kings (9,000 might)"])
        self.assertTrue(panel.pick_score_event.disabled)

        # Events kiezen, en per event een eigen minimum via het formulier.
        panel.pick_events._values = ["samurai", "nomad"]
        await panel.pick_events.callback(action())
        self.assertEqual(panel.filters["events"], ["nomad", "samurai"])
        panel.pick_events._values = ["nomad"]
        await panel.pick_events.callback(action())
        asked = action()
        await panel.event_minimum.callback(asked)
        form = asked.response.send_modal.call_args.args[0]
        self.assertEqual(form.title, "Nomad minimum score")
        wrong = action()
        form.children[0]._value = "12x"
        await form.on_submit(wrong)
        self.assertEqual(wrong.response.send_message.call_args.args[0],
                         "Minimum score for this event must be a whole number.")
        saved = action()
        form.children[0]._value = " 750 "
        await form.on_submit(saved)
        self.assertEqual(panel.filters["event_minimums"], {"nomad": 750})
        self.assertIn("Events: **Nomad ≥ 750** · best of 3 runs", saved.response.edit_message.call_args.kwargs["content"])

        # Eén fout veld houdt het hele formulier tegen.
        asked = action()
        await panel.runs_and_results.callback(asked)
        form = asked.response.send_modal.call_args.args[0]
        form.children[0]._value, form.children[1]._value = "11", "5"
        wrong = action()
        await form.on_submit(wrong)
        self.assertEqual(wrong.response.send_message.call_args.args[0],
                         "Recent event runs to compare must be between 1 and 10.")
        self.assertEqual(panel.filters["results"], 25)

        panel.filters.update(min_might=10, max_might=5)
        blocked = action()
        await panel.search.callback(blocked)
        self.assertIn("Minimum might cannot be higher", blocked.response.edit_message.call_args.kwargs["content"])
        panel.filters.update(max_might=None)
        search = action()
        await panel.search.callback(search)
        self.assertTrue(search.response.edit_message.call_args.kwargs["content"].startswith("Searching E4K_WORLD2..."))
        done = search.edit_original_response.call_args.kwargs
        self.assertIn("**3 matches**", done["content"])
        self.assertIn("1. **Ivan** [Kings] - lvl 70 - loot 40,000,000 - Nomad 900", done["content"])
        self.assertEqual(len(done["attachments"]), 1)
        self.assertEqual(client.recruit_sessions, {})  # de volgende keer weer de standaardfilters
        await client.close()

    async def test_daily_scan(self):
        """Starten plaatst de lijst meteen; daarna elke 24 uur opnieuw, en een fout blijft uit Discord."""
        old = NS(delete=AsyncMock())
        channel = NS(send=AsyncMock(side_effect=[NS(id=900), NS(id=901)]),
                     get_partial_message={900: old}.get)
        guild = NS(id=9, get_channel={77: channel}.get)
        client = NS(guilds=[guild], store=self.store, tracker=FakeTracker(), scan_lock=asyncio.Lock(),
                    recruit_sessions={})
        session = {"filters": self.filters, "score_event": None, "top_alliances": []}
        panel = recruit.Panel(client, guild, 77, session)
        click = NS(response=NS(defer=AsyncMock(), edit_message=AsyncMock()), edit_original_response=AsyncMock())
        await panel.daily.callback(click)
        scan = self.store.guild(9)["daily_scan"]
        self.assertEqual((scan["channel_id"], scan["message_id"]), (77, 900))
        self.assertAlmostEqual(scan["next_run"], time.time() + recruit.DAY, delta=5)
        content = channel.send.call_args.args[0]
        self.assertTrue(content.startswith("## Daily recruit scan - E4K_WORLD2\nFilters: loot >= 8,000,000"))
        self.assertEqual(channel.send.call_args.kwargs["files"][0].filename, "daily-recruit-scan-E4K_WORLD2.xlsx")
        shown = click.edit_original_response.call_args.kwargs
        self.assertIn("Daily scan started.", shown["content"])
        self.assertIn("Daily scan: **active in this channel**", shown["content"])
        self.assertEqual(panel.daily.label, "Stop daily scan")

        # De filters van de scan staan los van het paneel en overleven een herstart.
        self.filters["min_loot"] = 0
        self.assertEqual(scan["filters"]["min_loot"], 8_000_000)
        self.store._guilds.clear()
        scan = self.store.guild(9)["daily_scan"]
        self.assertEqual((scan["message_id"], scan["filters"]["min_loot"]), (900, 8_000_000))

        await recruit.run_due_scans(client)  # nog niet aan de beurt
        self.assertEqual(channel.send.await_count, 1)
        scan["next_run"] = 0
        await recruit.run_due_scans(client)
        self.assertEqual((channel.send.await_count, scan["message_id"]), (2, 901))
        old.delete.assert_awaited_once()  # de vorige lijst is weg

        scan["next_run"] = 0
        client.tracker.players = AsyncMock(side_effect=recruit.TrackerError("storing"))
        with self.assertLogs("vertaalbot", "ERROR"):
            await recruit.run_due_scans(client)
        self.assertEqual(channel.send.await_count, 2)
        self.assertAlmostEqual(scan["next_run"], time.time() + 3600, delta=5)

        await panel.daily.callback(click)
        self.assertNotIn("daily_scan", self.store.guild(9))
        self.assertIn("Daily scan stopped.", click.response.edit_message.call_args.kwargs["content"])


class AllianceTracker(FakeTracker):
    """Staat in voor GGE-tracker met een alliantie, haar eventscores en spelersprofielen."""

    def __init__(self, members, points=None):
        super().__init__()
        self.members, self.points = members, points or {}
        self.updates, self.former = [], {}  # in- en uittreders; per oud-lid {tabel: [{date, point}]}

    async def alliance_updates(self, alliance_id):
        return self.updates

    async def player_points(self, player_id, tables, days):
        self.lookups.append(("points", player_id, tuple(tables)))
        if player_id not in self.former:
            raise recruit.TrackerError("GGE-tracker: Player not found")
        return {table: rows for table, rows in self.former[player_id].items() if table in tables}

    async def event_scores(self, player_id, table):
        self.lookups.append((player_id, table))
        return [0, 300, 200] if table == NOMAD else [0, 0]  # alleen Nomad gespeeld

    async def event_runs(self, player_id, table):
        self.lookups.append((player_id, table))
        if table == NOMAD:
            return [{"started_at": "2026-10-24T09:33:00.000Z", "ended_at": "2026-10-27T07:33:00.000Z", "point": 0},
                    {"started_at": "2026-10-31T09:33:00.000Z", "ended_at": "2026-11-03T07:33:00.000Z", "point": 300},
                    {"started_at": "2026-11-07T09:33:00.000Z", "ended_at": "2026-11-10T07:33:00.000Z", "point": 200}]
        return [{"started_at": "2026-11-06T09:33:00.000Z", "ended_at": "2026-11-07T07:33:00.000Z", "point": 0},
                {"started_at": "2026-11-13T09:33:00.000Z", "ended_at": "2026-11-14T07:33:00.000Z", "point": 0}]

    async def alliance_id(self, name):
        self.lookups.append(("alliance", name))
        return "910"

    async def alliance(self, alliance_id):
        return {"alliance_name": "NOBLES", "players": self.members,
                "ggetracker_loot_reset": {"local_time": "MON 00:00", "timezone": "Europe/Paris"}}

    async def alliance_statistics(self, alliance_id, tables):
        return {"points": {table: self.points.get(table, []) for table in tables}}

    async def player_by_name(self, name):
        if name != "Ivan":
            raise recruit.TrackerError("GGE-tracker: Player not found")
        return {"player_id": 1}

    async def player_suggestions(self, text):
        return ["Ivan"]

    async def player_profile(self, player_id):
        return {
            "player": {"player_name": "Ivan", "alliance_name": "Kings", "level": 70, "legendary_level": 5,
                       "loot_current": 40_000_000, "might_current": 5000, "honor": 300, "max_honor": 400,
                       "peace_disabled_at": "2000-01-01 00:00:00", "updated_at": "2026-11-16T20:34:14.221Z"},
            "rank": {"loot_current": 9, "might_current": 68, "honor": 80, "ranked_players": 10260},
            "castles": [{"is_main": True, "kingdom_id": 0, "position_x": 703, "position_y": 655},
                        {"kingdom_id": 3}],
            "name_history": [{"old_name": "S N O W", "new_name": "Ivan", "occurred_at": "2026-05-18T04:33:59Z"}],
        }


def member(player_id, name, loot):
    return {"player_id": player_id, "player_name": name, "loot_current": loot, "level": 70}


NOMAD = recruit.EVENTS["nomad"]["table"]
BERIMOND = (recruit.EVENTS["berimond_invasion"]["table"], recruit.EVENTS["berimond_kingdom"]["table"])


@patch.object(recruit, "LOOKUP_DELAY", 0)
class Alliance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from datetime import datetime, timezone
        async def empty_history(**kwargs):
            if False:
                yield None
        self.empty_history = empty_history
        self.channel = NS(send=AsyncMock(), history=empty_history)
        self.client = NS(store=bot.Store(":memory:"), alliance_settings=alliance.Settings(),
                         tracker=AllianceTracker([member(1, "Ivan", 9_000_000), member(2, "Olga", 1_000)]),
                         get_channel=lambda channel_id: self.channel, user=NS(id=55))
        # Zondag 15 november 2026, 23:59 in Amsterdam.
        self.sunday = datetime(2026, 11, 15, 22, 59, tzinfo=timezone.utc)

    async def test_resource_report(self):
        from openpyxl import load_workbook
        content, file = await alliance.resource_report(self.client, now=self.sunday)
        self.assertIn("## Weekly loot check\nSunday 15 November at 23:59 - 2 members - total loot: **9,001,000**",
                      content)
        self.assertIn("1. **Ivan** - 9,000,000\n2. **Olga** - 1,000", content)
        self.assertIn("**Below 8,000,000 (1):** Olga", content)
        self.assertIn("_Weekly loot resets MON 00:00 (Europe/Paris)._", content)
        self.assertNotIn("New since last check", content)  # de eerste check heeft niets om mee te vergelijken
        self.assertEqual(file.filename, "NOBLES-loot-2026-11-15.xlsx")
        self.assertEqual(self.client.tracker.lookups, [("alliance", "NOBLES")])

        # Een week later: Olga is weg, Dmitri is nieuw.
        self.client.tracker.members = [member(1, "Ivan", 9_500_000), member(3, "Dmitri", 9_000_000)]
        content, file = await alliance.resource_report(self.client, now=self.sunday.replace(day=22))
        self.assertIn("**Below 8,000,000 (0):** nobody", content)
        self.assertIn("**New since last check:** Dmitri\n**Left since last check:** Olga", content)
        self.assertEqual(self.client.tracker.lookups, [("alliance", "NOBLES")])  # het ID is onthouden
        workbook = load_workbook(file.fp)
        week, past = workbook["This week"], workbook["Loot history"]
        self.assertEqual([cell.value for cell in week[5]], [1, "Ivan", 70, 9_500_000, None])
        self.assertEqual([cell.value for cell in week[6]], [2, "Dmitri", 70, 9_000_000, "New"])
        self.assertEqual(week["B7"].value, "Total")
        self.assertEqual(week["B10"].value, "Olga")
        self.assertEqual([[cell.value for cell in row] for row in past.iter_rows()], [
            ["Player (loot per week)", "15 Nov 2026", "22 Nov 2026"],
            ["Ivan", 9_000_000, 9_500_000], ["Dmitri", None, 9_000_000], ["Olga", 1_000, None]])

        await alliance.resource_report(self.client, save=False, now=self.sunday.replace(day=29))
        self.assertEqual(len(self.client.store.state("resource_checks")["history"]), 2)

    async def test_weekly_check(self):
        from datetime import timedelta
        await alliance.weekly_check(self.client, self.sunday - timedelta(minutes=1))
        await alliance.weekly_check(self.client, self.sunday + timedelta(days=1))
        self.channel.send.assert_not_awaited()
        await alliance.weekly_check(self.client, self.sunday)
        await alliance.weekly_check(self.client, self.sunday)  # dezelfde dag niet nog een keer
        self.channel.send.assert_awaited_once()
        self.assertTrue(self.channel.send.call_args.args[0].startswith("## Weekly loot check"))
        state = self.client.store.state("resource_checks")
        self.assertEqual((state["last_run"], len(state["history"])), ("2026-11-15", 1))

        # Een fout blijft in de terminal; de volgende minuut probeert hij het opnieuw.
        self.client.tracker.members = []
        with self.assertLogs("vertaalbot", "ERROR"):
            await alliance.weekly_check(self.client, self.sunday + timedelta(days=7))
        self.assertEqual(self.client.store.state("resource_checks")["last_run"], "2026-11-15")
        self.channel.send.assert_awaited_once()

    async def test_event_scores(self):
        from datetime import timedelta
        self.client.tracker.points = {
            NOMAD: [{"date": "2026-11-15T20:00:00.000Z", "player_id": 1, "point": 1_000_000},
                    {"date": "2026-11-15T22:00:00.000Z", "player_id": 1, "point": 3_466_686},
                    {"date": "2026-11-15T22:00:00.000Z", "player_id": 2, "point": 949_999},
                    {"date": "2026-11-15T22:00:00.000Z", "player_id": 9, "point": 5}],
            BERIMOND[0]: [{"date": "2026-10-01T00:00:00.000Z", "player_id": 1, "point": 1}],
            BERIMOND[1]: [{"date": "2026-11-01T00:00:00.000Z", "player_id": 2, "point": 75_700_000}],
        }
        content, files = await alliance.current_scores(self.client, "nomad")
        self.assertEqual(content.splitlines()[:5], [  # speler 9 was nooit lid
            "## Nomad latest scores", "GGE Tracker snapshot: <t:1794780000:F> · 2 players",
            "1. **Ivan** - 3,500,000", "2. **Olga** - 900,000", ""])
        self.assertEqual([file.filename for file in files], ["nomad-latest-scores.csv", "nomad-latest-scores.xlsx"])
        self.assertEqual(files[0].fp.read().decode("utf-8-sig").splitlines()[:2],
                         ["Rank,Player,Final score", '1,"Ivan",3500000'])
        content, files = await alliance.current_scores(self.client, "berimond")  # de recentste van de twee
        self.assertTrue(content.startswith("## Berimond Kingdom latest scores"))
        with self.assertRaisesRegex(RuntimeError, "no samurai scores"):
            await alliance.current_scores(self.client, "samurai")

        # Historische afgeronde runs worden bij de eerste controle geplaatst, lopende runs pas na stilte.
        await alliance.event_finals(self.client, self.sunday)
        state = self.client.store.state("event_finals")
        self.assertNotIn("finalized", state["nomad"])
        self.assertEqual(state["berimond-kingdom"]["finalized"], "2026-11-01T00:00:00.000Z")
        self.assertEqual(self.channel.send.await_count, 2)
        await alliance.event_finals(self.client, self.sunday + timedelta(hours=3))
        self.assertEqual(self.channel.send.await_count, 3)
        self.assertTrue(self.channel.send.call_args.args[0].startswith("## Nomad final scores"))
        await alliance.event_finals(self.client, self.sunday + timedelta(hours=4))
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_event_finals_channels(self):
        import discord
        from datetime import timedelta
        settings = self.client.alliance_settings
        nomad = next(event for event in settings.events if event.key == "nomad")
        channels = {nomad.channel_id: NS(send=AsyncMock(), history=self.empty_history),
                    settings.resource_channel: NS(send=AsyncMock())}
        self.client.get_channel = channels.get
        event_send, loot_send = channels[nomad.channel_id].send, channels[settings.resource_channel].send
        self.client.tracker.points = {NOMAD: [{"date": "2026-11-15T22:00:00.000Z", "player_id": 1, "point": 5}]}
        await alliance.event_finals(self.client, self.sunday)  # het event loopt nog

        # Een mislukte post wordt opnieuw geprobeerd; het buitkanaal wordt nooit gebruikt.
        event_send.side_effect = [discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access"), None]
        with self.assertLogs("vertaalbot", "ERROR"):
            await alliance.event_finals(self.client, self.sunday + timedelta(hours=3))
        self.assertNotIn("finalized", self.client.store.state("event_finals")["nomad"])
        await alliance.event_finals(self.client, self.sunday + timedelta(hours=3, minutes=10))
        self.assertEqual((event_send.await_count, loot_send.await_count), (2, 0))
        self.assertTrue(event_send.call_args.args[0].startswith("## Nomad final scores"))
        self.assertEqual([file.filename for file in event_send.call_args.kwargs["files"]],
                         ["nomad-final-scores-2026-11-15.csv", "nomad-final-scores-2026-11-15.xlsx"])
        self.assertEqual(self.client.store.state("event_finals")["nomad"]["sent_snapshots"],
                         ["2026-11-15T22:00:00.000Z"])
        await alliance.event_finals(self.client, self.sunday + timedelta(hours=4))
        self.assertEqual((event_send.await_count, loot_send.await_count), (2, 0))

        event_send.side_effect = None
        self.client.tracker.points = {NOMAD: [{"date": "2026-11-22T22:00:00.000Z", "player_id": 1, "point": 9}]}
        await alliance.event_finals(self.client, self.sunday + timedelta(days=7))
        await alliance.event_finals(self.client, self.sunday + timedelta(days=7, hours=3))
        self.assertEqual((event_send.await_count, loot_send.await_count), (3, 0))

    async def test_event_finals_recovers_missed_runs_without_duplicates(self):
        from datetime import datetime, timedelta, timezone
        nomad = next(event for event in self.client.alliance_settings.events if event.key == "nomad")
        self.client.alliance_settings.events = [nomad]
        dates = ["2026-11-01T10:00:00Z", "2026-11-02T10:00:00Z",
                 "2026-11-03T10:00:00Z", "2026-11-04T10:00:00Z"]
        self.client.tracker.points = {NOMAD: [
            {"date": date, "player_id": 1, "point": index + 1} for index, date in enumerate(dates)]}
        existing_time = int(datetime.fromisoformat(dates[0].replace("Z", "+00:00")).timestamp())
        async def history(**kwargs):
            yield NS(author=NS(id=55), id=1, content=f"## Nomad final scores\n"
                     f"GGE Tracker snapshot: <t:{existing_time}:F>")
            yield NS(author=NS(id=99), id=2, content=f"## Nomad final scores\n"
                     f"GGE Tracker snapshot: <t:{existing_time}:F>")
        self.channel.history = history
        self.client.store.set_state("event_finals", {"nomad": {"finalized": dates[2]}})
        now = datetime(2026, 11, 4, 11, tzinfo=timezone.utc)
        await alliance.event_finals(self.client, now)
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertIn("2026-11-02", self.channel.send.await_args_list[0].kwargs["files"][0].filename)
        self.assertIn("2026-11-03", self.channel.send.await_args_list[1].kwargs["files"][0].filename)
        await alliance.event_finals(self.client, now + timedelta(hours=4))
        self.assertEqual(self.channel.send.await_count, 3)
        del self.client._event_history_checked
        await alliance.event_finals(self.client, now + timedelta(hours=5))
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_history_failure_prevents_unverified_posts(self):
        import discord
        nomad = next(event for event in self.client.alliance_settings.events if event.key == "nomad")
        self.client.alliance_settings.events = [nomad]
        self.client.tracker.points = {NOMAD: [{"date": "2026-11-01T10:00:00Z", "player_id": 1, "point": 1}]}
        async def failed_history(**kwargs):
            raise discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")
            yield
        self.channel.history = failed_history
        with self.assertLogs("vertaalbot", "ERROR"):
            await alliance.event_finals(self.client, self.sunday)
        self.channel.send.assert_not_awaited()
        self.channel.history = self.empty_history
        await alliance.event_finals(self.client, self.sunday)
        self.channel.send.assert_awaited_once()

    async def test_incomplete_tracker_history_is_an_error(self):
        self.client.tracker.alliance_statistics = AsyncMock(return_value={"points": {}})
        with self.assertRaisesRegex(recruit.TrackerError, "incomplete alliance event history"):
            await alliance.event_finals(self.client, self.sunday)

    async def test_results_show_who_was_a_member_then(self):
        """Een uitslag toont wie bij die meting lid was: nieuwkomers pas vanaf hun komst, oud-leden blijven staan."""
        nomad = next(event for event in self.client.alliance_settings.events if event.key == "nomad")
        self.client.alliance_settings.events = [nomad]
        tracker = self.client.tracker
        tracker.members.append(member(3, "Hellz", 1_000))
        first, second, running = "2026-11-03T00:32:00.000Z", "2026-11-10T07:32:00.000Z", "2026-11-15T22:00:00.000Z"
        # Alleen huidige leden staan in de alliantiestatistieken, ook met wat ze vóór hun komst scoorden.
        tracker.points = {NOMAD: [{"date": "2026-11-02T22:32:00.000Z", "player_id": "1", "point": "10"}] + [
            {"date": date, "player_id": player_id, "point": point} for date, scores in (
                (first, {"1": "2000000", "2": "500000", "3": "9000000"}),
                (second, {"1": "3000000", "2": "600000", "3": "8000000"}),
                (running, {"1": "100000", "3": "200000"})) for player_id, point in scores.items()]}

        def move(player_id, name, when, old, new):
            return {"player_id": player_id, "player_name": name, "old_alliance_id": old, "new_alliance_id": new,
                    "created_at": when}
        tracker.updates = [
            move("3", "Hellz", "2026-11-05T12:34:00.000Z", "777", "910"),         # kwam na de eerste run
            move("4", "Blaze", "2026-10-01T10:34:00.000Z", "777", "910"),
            move("4", "Blaze", "2026-11-01T06:34:00.000Z", "910", None),          # even weg, vóór de meting terug
            move("4", "Blaze", "2026-11-01T16:34:00.000Z", None, "910"),
            move("4", "Blaze", "2026-11-12T16:34:00.000Z", "910", "2429"),        # vertrok na de tweede run
            move("5", "Gappy", "2026-11-02T23:34:00.000Z", "910", None),          # weg op het moment van de meting
            move("5", "Gappy", "2026-11-11T10:34:00.000Z", None, "910"),
            move("5", "Gappy", "2026-11-12T10:34:00.000Z", "910", None),
            move("6", "Batman", "2026-10-29T06:34:00.000Z", None, "910"),          # lid, maar niet bij GGE-tracker
            move("6", "Batman", "2026-11-14T00:34:00.000Z", "910", "2992"),
            move("7", "Gone", "2026-10-20T10:34:00.000Z", "910", "2992"),          # al weg vóór alle runs
        ]
        tracker.former = {"4": {NOMAD: [{"date": "2026-11-02T23:32:00.000Z", "point": "100"},
                                        {"date": first, "point": "700000"},
                                        {"date": second, "point": "2500000"},
                                        {"date": "2026-11-14T07:32:00.000Z", "point": "999"}]}}

        # Een storing bij een oud-lid: niets plaatsen, de volgende ronde opnieuw.
        working = tracker.player_points
        tracker.player_points = AsyncMock(side_effect=recruit.TrackerError("GGE-tracker answered 500"))
        with self.assertLogs("vertaalbot", "ERROR"):
            await alliance.event_finals(self.client, self.sunday)
        self.channel.send.assert_not_awaited()
        tracker.player_points = working

        await alliance.event_finals(self.client, self.sunday)  # de lopende run nog niet
        before, last = (call.args[0] for call in self.channel.send.call_args_list)
        self.assertIn("· 3 players\n1. **Ivan** - 2,000,000\n2. **Blaze** - 700,000\n3. **Olga** - 500,000\n", before)
        self.assertIn("· 4 players\n1. **Hellz** - 8,000,000\n2. **Ivan** - 3,000,000\n3. **Blaze** - 2,500,000\n"
                      "4. **Olga** - 600,000\n", last)
        looked_up = [lookup for lookup in tracker.lookups if lookup[0] == "points"]
        self.assertEqual(looked_up, [("points", "4", (NOMAD,)), ("points", "6", (NOMAD,))])  # één keer per oud-lid

        # Het menu telt dezelfde spelers; de scores van oud-leden komen nu uit het geheugen.
        menu = await alliance.post_menu(self.client, now=self.sunday)
        self.assertEqual([option.description for option in menu.children[0].options],
                         ["Still running - current scores · 2 players", "Last run · 4 players",
                          "Run before last · 3 players"])
        self.assertEqual(len([lookup for lookup in tracker.lookups if lookup[0] == "points"]), 2)

        # Nu: wie nu lid is.
        content, files = await alliance.current_scores(self.client, "nomad")
        self.assertIn("· 2 players\n1. **Hellz** - 200,000\n2. **Ivan** - 100,000\n", content)

    def test_split_runs(self):
        rows = [{"date": "2026-11-07T14:32:00.000Z", "player_id": 1, "point": 3},
                {"date": "2026-11-07T11:32:00.000Z", "player_id": 1, "point": 2},
                {"date": "2026-11-07T09:32:00.000Z", "player_id": 1, "point": 1},
                {"date": "2026-11-07T11:32:00.000Z", "player_id": None, "point": 9},
                {"date": "", "player_id": 2, "point": 9},
                {"date": "2026-11-07T14:32:00.000Z", "player_id": 2, "point": 4}]
        runs = alliance.split_runs(rows, 3)  # twee uur tussen metingen = dezelfde run, drie uur = een nieuwe
        self.assertEqual([(run["start"], run["date"], [row["point"] for row in run["rows"]]) for run in runs], [
            ("2026-11-07T09:32:00.000Z", "2026-11-07T11:32:00.000Z", [2]),
            ("2026-11-07T14:32:00.000Z", "2026-11-07T14:32:00.000Z", [3, 4])])
        self.assertEqual(alliance.split_runs(None, 3), [])
        self.assertEqual([alliance.run_label(index) for index in (0, 1, 2, 3, 10, 20)],
                         ["Last run", "Run before last", "3rd last run", "4th last run", "11th last run",
                          "21st last run"])

    async def test_post_event_menu(self):
        import discord
        settings = self.client.alliance_settings
        nomad = next(event for event in settings.events if event.key == "nomad")
        channels = {nomad.channel_id: NS(send=AsyncMock()), settings.resource_channel: NS(send=AsyncMock())}
        self.client.get_channel = channels.get
        event_send, loot_send = channels[nomad.channel_id].send, channels[settings.resource_channel].send

        def snapshot(date, scores):
            return [{"date": date, "player_id": player_id, "point": point} for player_id, point in scores.items()]

        self.client.tracker.points = {NOMAD: snapshot("2026-11-02T22:32:00.000Z", {1: 100})
                                      + snapshot("2026-11-03T00:32:00.000Z", {1: 2_000_000, 2: 500_000})
                                      + snapshot("2026-11-10T06:32:00.000Z", {1: 50})
                                      + snapshot("2026-11-10T07:32:00.000Z", {1: 3_000_000})
                                      + snapshot("2026-11-15T21:00:00.000Z", {1: 10})
                                      + snapshot("2026-11-15T22:00:00.000Z", {1: 20, 2: 30})}

        def click(*values):
            return NS(data={"values": list(values)}, user="mod", edit_original_response=AsyncMock(),
                      response=NS(edit_message=AsyncMock(), defer=AsyncMock()))

        def menu_parts(menu):
            buttons = [item for item in menu.children if isinstance(item, discord.ui.Button)]
            selects = [item for item in menu.children if isinstance(item, discord.ui.Select)]
            return selects, buttons[0]

        menu = await alliance.post_menu(self.client, now=self.sunday)  # de laatste Nomad-run loopt nog
        selects, post = menu_parts(menu)
        self.assertEqual([(option.label, option.description) for option in selects[0].options], [
            ("Nomad", "2 finished runs + 1 running"), ("Samurai", "No runs in GGE Tracker's history"),
            ("Berimond Invasion", "No runs in GGE Tracker's history"),
            ("Berimond Kingdom", "No runs in GGE Tracker's history"),
            ("Bloodcrow", "No runs in GGE Tracker's history")])
        self.assertEqual((len(selects), post.disabled), (1, True))

        # Een event zonder runs: geen keuzelijst voor runs en niets te plaatsen.
        await menu.pick_event(click("samurai"))
        selects, post = menu_parts(menu)
        self.assertEqual((len(selects), post.disabled), (1, True))
        self.assertIn("GGE Tracker has no Samurai scores", menu.text())

        # Nomad: nieuwste eerst, de laatste afgelopen run staat al aangevinkt.
        await menu.pick_event(click("nomad"))
        selects, post = menu_parts(menu)
        self.assertEqual([(option.label, option.description, option.default) for option in selects[1].options], [
            ("Running since 15 Nov 2026", "Still running - current scores · 2 players", False),
            ("10 Nov 2026", "Last run · 1 player", True),
            ("2-3 Nov 2026", "Run before last · 2 players", False)])
        self.assertEqual((selects[1].max_values, post.label, post.disabled), (3, "Post 1 run for everyone", False))
        self.assertIn(f"**Event:** Nomad → <#{nomad.channel_id}>", menu.text())

        # Twee runs: oudste eerst geplaatst, alleen in het eventkanaal, voor iedereen.
        await menu.pick_runs(click("2026-11-10T07:32:00.000Z", "2026-11-03T00:32:00.000Z"))
        self.assertEqual(menu_parts(menu)[1].label, "Post 2 runs for everyone")
        clicked = click()
        await menu.post(clicked)
        self.assertEqual(event_send.await_count, 2)
        loot_send.assert_not_awaited()
        first, second = event_send.call_args_list
        self.assertEqual(first.args[0].splitlines()[0], "## Nomad final scores (2-3 Nov 2026)")
        self.assertIn("1. **Ivan** - 2,000,000\n2. **Olga** - 500,000", first.args[0])
        self.assertEqual([file.filename for file in first.kwargs["files"]],
                         ["nomad-final-scores-2026-11-03.csv", "nomad-final-scores-2026-11-03.xlsx"])
        self.assertEqual(second.args[0].splitlines()[0], "## Nomad final scores (10 Nov 2026)")
        self.assertEqual(clicked.edit_original_response.call_args.kwargs,
                         {"content": f"✅ Posted 2 Nomad runs in <#{nomad.channel_id}>.", "view": None})
        again = click()
        await menu.post(again)  # tweede klik: niets dubbel
        again.response.defer.assert_awaited_once()
        self.assertEqual(event_send.await_count, 2)

        # De lopende run komt als 'latest scores'.
        menu = await alliance.post_menu(self.client, now=self.sunday)
        await menu.pick_event(click("nomad"))
        await menu.pick_runs(click("2026-11-15T22:00:00.000Z"))
        await menu.post(click())
        self.assertEqual(event_send.call_args.args[0].splitlines()[0],
                         "## Nomad latest scores (running since 15 Nov 2026)")

        # Mislukt het plaatsen, dan zegt het menu dat; daarna afbreken en verlopen.
        event_send.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Access")
        menu = await alliance.post_menu(self.client, now=self.sunday)
        await menu.pick_event(click("nomad"))
        clicked = click()
        with self.assertLogs("vertaalbot", "ERROR"):
            await menu.post(clicked)
        self.assertTrue(clicked.edit_original_response.call_args.kwargs["content"].startswith(
            f"⚠️ Posted 0 of 1 in <#{nomad.channel_id}>, then it failed: 403 Forbidden"))
        menu = await alliance.post_menu(self.client, now=self.sunday)
        clicked = click()
        await menu.cancel(clicked)
        self.assertEqual(clicked.response.edit_message.call_args.kwargs["content"], "Cancelled - nothing was posted.")
        menu.message = NS(edit=AsyncMock())
        await menu.on_timeout()
        self.assertEqual(menu.message.edit.call_args.kwargs["content"], "This menu expired - run /postevent again.")
        loot_send.assert_not_awaited()

    async def test_post_event_menu_in_event_chat(self):
        import discord
        settings = self.client.alliance_settings
        channel = {event.key: event.channel_id for event in settings.events}
        self.client.tracker.points = {NOMAD: [{"date": "2026-11-10T07:32:00.000Z", "player_id": 1, "point": 5}]}

        def selects(menu):
            return [item for item in menu.children if isinstance(item, discord.ui.Select)]

        # In de Nomad-chat: alleen Nomad, al gekozen, meteen de runs met de laatste aangevinkt.
        menu = await alliance.post_menu(self.client, now=self.sunday, channel_id=channel["nomad"])
        self.assertEqual(list(menu.events), ["nomad"])
        self.assertEqual([[option.label for option in select.options] for select in selects(menu)], [["10 Nov 2026"]])
        self.assertEqual(menu.selected, ["2026-11-10T07:32:00.000Z"])
        self.assertIn("Pick one or more runs. The results are posted for everyone in this chat.", menu.text())

        # In de Berimond-chat: de twee Berimond-events; een ander event kiezen kan niet.
        menu = await alliance.post_menu(self.client, now=self.sunday, channel_id=channel["berimond-kingdom"])
        self.assertEqual([option.label for option in selects(menu)[0].options],
                         ["Berimond Invasion", "Berimond Kingdom"])
        self.assertIn("Pick an event and one or more runs. The results are posted for everyone in this chat.",
                      menu.text())
        clicked = NS(data={"values": ["nomad"]}, response=NS(edit_message=AsyncMock(), defer=AsyncMock()))
        await menu.pick_event(clicked)
        clicked.response.defer.assert_awaited_once()
        self.assertIsNone(menu.event)

        # Ergens anders, ook in het buitkanaal: alle events.
        for elsewhere in (None, 42, settings.resource_channel):
            menu = await alliance.post_menu(self.client, now=self.sunday, channel_id=elsewhere)
            self.assertEqual(len(menu.events), 5)
            self.assertIn("posted for everyone in that event's chat", menu.text())

    async def test_player_card(self):
        card = await alliance.player_card(self.client, "Ivan")
        self.assertEqual((card.title, card.url), ("Ivan", "https://gge-tracker.com/player/1"))
        self.assertEqual(card.description, "**Alliance:** Kings\n**Level:** 70 (legendary 5)\nNot in protection")
        fields = {field.name: field.value for field in card.fields}
        self.assertEqual(fields["Loot this week"], "40,000,000\nrank #9 / 10,260")
        self.assertEqual(fields["Castles (2)"], "Main castle: 703:655\nGreat Empire: 1\nFire Peaks: 1")
        self.assertEqual(fields["Event scores (best / last, last 3 runs)"], "Nomad: 300 / 200")
        self.assertTrue(fields["Name history"].startswith("S N O W -> Ivan <t:"))
        self.assertNotIn("Alliance history", fields)
        self.assertEqual(card.footer.text, "E4K_WORLD2 - data from gge-tracker.com")
        self.assertEqual(await alliance.player_card(self.client, "Iva"), ["Ivan"])
        self.assertEqual(await alliance.player_card(self.client, "I"), [])

    async def test_player_events(self):
        card = await alliance.player_events(self.client, "Ivan", "nomad")
        self.assertEqual(card.title, "Ivan - event scores")
        self.assertEqual(card.description, "**Nomad** (best 300, 3 runs)\n7-10 Nov 2026: **200**\n"
                                           "31 Oct - 03 Nov 2026: **300**\n24-27 Oct 2026: **0**")
        self.assertEqual(len(card.fields), 0)  # alleen events, geen spelergegevens
        self.assertEqual(self.client.store.event_scores(NOMAD, "1", 60), [0, 300, 200])  # vers onthouden
        card = await alliance.player_events(self.client, "Ivan", "all")
        blocks = card.description.split("\n\n")
        self.assertEqual(len(blocks), len(recruit.EVENTS))
        self.assertTrue(blocks[0].startswith("**Nomad** (best 300, 3 runs)\n7-10 Nov 2026: **200**"))
        self.assertEqual(blocks[1], "**Samurai** (best 0, 2 runs)\n13-14 Nov 2026: **0**\n6-7 Nov 2026: **0**")
        self.assertEqual(await alliance.player_events(self.client, "Iva"), ["Ivan"])

    async def test_player_events_starts_without_events(self):
        self.client.tracker.lookups.clear()
        card = await alliance.player_events(self.client, "Ivan")
        self.assertEqual(card.description, "Pick an event (or All events) below.")
        self.assertNotIn(NOMAD, [lookup[1] for lookup in self.client.tracker.lookups if len(lookup) > 1])
        self.assertFalse(any(option.default for option in alliance.EventPicker(self.client, "Ivan").children[0].options))

    async def test_event_picker(self):
        picker = alliance.EventPicker(self.client, "Ivan", "all")
        options = picker.children[0].options
        self.assertEqual([option.value for option in options], ["all", *recruit.EVENTS])
        self.assertTrue(options[0].default)
        picked = NS(data={"values": ["samurai"]}, response=NS(defer=AsyncMock()),
                    edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))
        await picker.pick(picked)
        card = picked.edit_original_response.call_args.kwargs["embed"]
        self.assertEqual(card.description, "**Samurai** (best 0, 2 runs)\n13-14 Nov 2026: **0**\n6-7 Nov 2026: **0**")
        new_options = picked.edit_original_response.call_args.kwargs["view"].children[0].options
        self.assertEqual([option.value for option in new_options if option.default], ["samurai"])
        picked = NS(data={"values": ["nope"]}, response=NS(defer=AsyncMock()),
                    edit_original_response=AsyncMock(), followup=NS(send=AsyncMock()))
        await picker.pick(picked)
        picked.edit_original_response.assert_not_called()

    async def test_commands(self):
        client = bot.Vertaalbot(self.client.store, anthropic=None, model="test")
        client.tracker = self.client.tracker
        client.tracker.points = {NOMAD: [{"date": "2026-11-15T22:00:00.000Z", "player_id": 1, "point": 5}]}

        def command():
            return NS(guild=NS(id=9), user=NS(id=5), permissions=NS(manage_roles=True),
                      response=NS(send_message=AsyncMock(), defer=AsyncMock()), followup=NS(send=AsyncMock()))

        asked = command()
        await client.tree.get_command("nomad").callback(asked)
        self.assertTrue(asked.followup.send.call_args.args[0].startswith("## Nomad latest scores"))
        self.assertTrue(asked.followup.send.call_args.kwargs["ephemeral"])
        asked = command()
        with self.assertLogs("vertaalbot", "ERROR"):
            await client.tree.get_command("bloodcrow").callback(asked)
        self.assertEqual(asked.followup.send.call_args.args[0],
                         "Could not check bloodcrow scores: GGE Tracker has no bloodcrow scores recorded yet.")
        asked = command()
        asked.channel_id = 1560019252323549214  # in de Nomad-chat
        await client.tree.get_command("postevent").callback(asked)
        self.assertTrue(asked.followup.send.call_args.args[0].startswith("## Post event results"))
        self.assertEqual(list(asked.followup.send.call_args.kwargs["view"].events), ["nomad"])
        self.assertTrue(asked.followup.send.call_args.kwargs["ephemeral"])  # het menu is alleen voor de aanvrager
        asked = command()
        await client.tree.get_command("player").callback(asked, " Iva_n ")
        self.assertEqual(asked.followup.send.call_args.args[0],
                         "No player called **Iva\\_n** found.\nDid you mean: Ivan")
        asked = command()
        with patch.object(client, "get_channel", lambda channel_id: self.channel):
            await client.tree.get_command("resourcecheck").callback(asked)
        self.assertTrue(asked.followup.send.call_args.args[0].startswith("## Weekly loot check"))
        self.assertTrue(asked.followup.send.call_args.kwargs["ephemeral"])
        self.assertIn("file", asked.followup.send.call_args.kwargs)
        self.assertIsNone(client.store.state("resource_checks", {}).get("history"))  # niet bewaard
        asked = command()  # zelfde persoon meteen opnieuw: wachten
        await client.tree.get_command("resourcecheck").callback(asked)
        asked.followup.send.assert_not_called()
        self.assertIn("wait", asked.response.send_message.call_args.args[0])
        asked = command()
        asked.permissions = NS(manage_roles=False)  # ook voor gewone leden
        await client.tree.get_command("scoreboard").callback(asked)
        self.assertIn(alliance.Settings().scoreboard_url, asked.response.send_message.call_args.args[0])
        self.assertTrue(asked.response.send_message.call_args.kwargs["ephemeral"])
        self.assertIsNone(client.tree.get_command("scoreboard").default_permissions)
        await client.close()

    async def test_clear_keeps_bot_messages(self):
        client = bot.Vertaalbot(self.client.store, anthropic=None, model="test")

        def message(id, bot=False, webhook=None, pinned=False):
            return NS(id=id, author=NS(bot=bot), webhook_id=webhook, pinned=pinned)

        # Nieuwste eerst, zoals channel.history; 7, 5 en 3 zijn van leden.
        latest = [message(8, bot=True), message(7), message(6, webhook=77), message(5),
                  message(4, pinned=True), message(3), message(2, bot=True)]
        purged = {}

        async def history(limit):
            for item in latest:
                yield item

        async def purge(limit, after, check, reason):
            purged.update(limit=limit, after=after.id)
            return [item for item in latest if item.id > after.id and check(item)]

        def command(manage_messages=True):
            return NS(guild=NS(id=9), user=NS(id=5, mention="<@5>"), permissions=NS(manage_messages=manage_messages),
                      channel=NS(purge=purge, history=history, mention="<#1>"),
                      response=NS(send_message=AsyncMock(), defer=AsyncMock()), followup=NS(send=AsyncMock()))

        asked = command(manage_messages=False)
        await client.tree.get_command("clear").callback(asked)
        asked.response.send_message.assert_awaited_once()
        asked.response.defer.assert_not_called()
        asked = command()
        with patch.object(client, "audit", AsyncMock()):
            await client.tree.get_command("clear").callback(asked, 2)
        self.assertEqual(purged, {"limit": None, "after": 4})  # stopt bij de tweede van de leden (5)
        self.assertTrue(asked.followup.send.call_args.args[0].startswith("🧹 Deleted 2 message"))
        asked = command()
        with patch.object(client, "audit", AsyncMock()):
            await client.tree.get_command("clear").callback(asked, 100)
        self.assertTrue(asked.followup.send.call_args.args[0].startswith("🧹 Deleted 3 message"))
        await client.close()

    async def test_report_channels_are_kept_clean(self):
        client = bot.Vertaalbot(self.client.store, anthropic=None, model="test")
        settings = client.alliance_settings
        hint = NS(delete=AsyncMock())
        member = NS(reply=AsyncMock(return_value=hint), delete=AsyncMock(),
                    author=NS(mention="<@5>", bot=False), webhook_id=None, guild=NS(id=9),
                    type=bot.discord.MessageType.default)
        for channel_id in (settings.resource_channel, settings.events[0].channel_id):
            member.channel = NS(id=channel_id)
            member.delete.reset_mock()
            await client.on_message(member)
            member.delete.assert_awaited_once_with(delay=15)
            hint.delete.assert_awaited_with(delay=15)
        await client.close()


if __name__ == "__main__":
    unittest.main()
