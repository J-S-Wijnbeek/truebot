"""Tests voor alliancebot.py. Draaien met: python -m unittest test_alliancebot"""

import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, PropertyMock, patch

import discord

import alliance
import alliancebot
import recruit
import scorepage

NOMAD = recruit.EVENTS["nomad"]["table"]
SAMURAI = recruit.EVENTS["samurai"]["table"]
SUNDAY = datetime(2026, 11, 15, 22, 59, tzinfo=timezone.utc)  # 23:59 in Amsterdam


def server(name="NOBLES", alliance_id="910", world="E4K_WORLD2", base=100):
    """Instellingen zoals /setup ze opslaat; de kanalen zijn base+1 .. base+5."""
    return {"alliance_name": name, "alliance_id": alliance_id, "world": world, "timezone": "Europe/Amsterdam",
            "day": "sunday", "at": "23:59", "loot_minimum": 8_000_000,
            "channels": {kind: base + index for index, kind in enumerate(alliancebot.CHANNELS, start=1)}}


class FakeTracker:
    """Staat in voor GGE-tracker: één alliantie met vaste leden en eventscores."""

    def __init__(self, world="E4K_WORLD2", name="NOBLES", members=None, points=None):
        self.server, self.name = world, name
        self.members = members if members is not None else [
            {"player_id": 1, "player_name": "Ivan", "loot_current": 9_000_000, "level": 70}]
        self.points = points or {}
        self.requests = []

    async def get(self, path, *, with_server=True, **query):
        self.requests.append(path)
        return ["E4K_WORLD2", "E4K_NL1"] if path == "/servers" else {}

    async def alliance_id(self, name):
        if name.casefold() != self.name.casefold():
            raise recruit.TrackerError(f'Alliance "{name}" was not found on {self.server}')
        return "910"

    async def alliance(self, alliance_id):
        return {"alliance_name": self.name, "players": self.members}

    async def alliance_updates(self, alliance_id):
        return []

    async def alliance_statistics(self, alliance_id, tables):
        return {"points": {table: self.points.get(table, []) for table in tables}}

    async def close(self):
        pass


class SlowTracker(FakeTracker):
    """Een GGE-tracker die even nadenkt, en onthoudt hoeveel aanvragen er tegelijk liepen."""

    def __init__(self):
        super().__init__()
        self.running = self.most = 0

    async def alliance(self, alliance_id):
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0.01)
        self.running -= 1
        return await super().alliance(alliance_id)


def channel(channel_id, guild_id):
    async def history(**kwargs):
        if False:
            yield None
    return NS(id=channel_id, guild=NS(id=guild_id), send=AsyncMock(), history=history)


class Storage(unittest.TestCase):
    def setUp(self):
        self.store = alliancebot.Store(":memory:")

    def test_extend_and_trial(self):
        now = 1_000_000.0
        self.assertEqual(self.store.subscription(1)["paid_until"], 0)
        # Proef: één keer per server, niet als er al iets loopt.
        self.assertEqual(self.store.start_trial(1, 7, now), now + 7 * alliancebot.DAY)
        self.assertIsNone(self.store.start_trial(1, 7, now + 30 * alliancebot.DAY))
        self.assertEqual(self.store.subscription(1)["kind"], "trial")
        # Betalen tijdens de proef telt vanaf het einde van de proef.
        self.assertEqual(self.store.extend(1, 30, now), now + 37 * alliancebot.DAY)
        self.assertEqual(self.store.subscription(1)["kind"], "paid")
        # Na afloop telt een betaling vanaf nu.
        later = now + 100 * alliancebot.DAY
        self.assertEqual(self.store.extend(1, 30, later), later + 30 * alliancebot.DAY)
        self.store.end(1, later)
        self.assertEqual(self.store.subscription(1)["paid_until"], later)
        # Wie al betaalde, krijgt geen proef meer.
        self.store.extend(2, 30, now)
        self.assertIsNone(self.store.start_trial(2, 7, now + 31 * alliancebot.DAY - 1))
        self.assertIsNone(self.store.start_trial(3, 0, now))  # proef uit

    def test_guild_store_keeps_servers_apart(self):
        first = alliancebot.GuildStore(self.store, 1, "E4K_WORLD2")
        second = alliancebot.GuildStore(self.store, 2, "E4K_WORLD2")
        other_world = alliancebot.GuildStore(self.store, 3, "E4K_NL1")
        first.set_state("resource_checks", {"history": [1]})
        self.assertIsNone(second.state("resource_checks"))
        self.assertEqual(first.state("resource_checks"), {"history": [1]})
        # Eventscores van spelers delen servers op dezelfde wereld, niet op een andere.
        first.set_event_scores(NOMAD, "7", [1, 2])
        self.assertEqual(second.event_scores(NOMAD, "7", 60), [1, 2])
        self.assertIsNone(other_world.event_scores(NOMAD, "7", 60))


class Settings(unittest.TestCase):
    def test_build_settings(self):
        settings = alliancebot.build_settings(server())
        self.assertEqual((settings.alliance_name, settings.alliance_id, settings.resource_channel),
                         ("NOBLES", "910", 101))
        self.assertEqual({event.key: event.channel_id for event in settings.events}, {
            "nomad": 102, "samurai": 103, "berimond-invasion": 104, "berimond-kingdom": 104, "bloodcrow": 105})
        # Zonder kanaal geen event, en nooit een standaardkanaal van NOBLES.
        data = server()
        del data["channels"]["samurai"]
        settings = alliancebot.build_settings(data)
        self.assertNotIn("samurai", [event.key for event in settings.events])
        self.assertNotEqual(alliancebot.build_settings(server(base=200)).events[0].channel_id,
                            settings.events[0].channel_id)  # elke server eigen objecten

    def test_clock_and_zone(self):
        self.assertEqual(alliancebot.clock("9:05"), "09:05")
        self.assertEqual(alliancebot.clock("23:59"), "23:59")
        self.assertIsNone(alliancebot.clock("24:00"))
        self.assertIsNone(alliancebot.clock("noon"))
        self.assertTrue(alliancebot.valid_zone("Europe/Amsterdam"))
        self.assertFalse(alliancebot.valid_zone("Mars/Base"))
        self.assertFalse(alliancebot.valid_zone("../etc/passwd"))


class Bot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = alliancebot.Store(":memory:")
        self.bot = alliancebot.AllianceBot(self.store, home_guild=99)
        self.channels = {}
        self.bot.get_channel = lambda channel_id: self.channels.get(channel_id)

    def guilds(self, *guilds):
        return patch.object(alliancebot.AllianceBot, "guilds", new_callable=PropertyMock, return_value=list(guilds))

    def test_context_only_sees_own_channels(self):
        self.store.save_server(1, server(base=100))
        self.channels = {101: channel(101, 1), 201: channel(201, 2)}
        ctx = self.bot.context(1)
        self.assertIs(ctx.get_channel(101), self.channels[101])
        self.assertIsNone(ctx.get_channel(201))  # kanaal van een andere server
        self.assertIsNone(self.bot.context(2))   # nog geen /setup

    async def test_fetch_channel_of_other_server_is_refused(self):
        self.store.save_server(1, server())
        self.bot.fetch_channel = AsyncMock(return_value=channel(201, 2))
        with self.assertRaises(RuntimeError):
            await self.bot.context(1).fetch_channel(201)

    async def test_access(self):
        self.assertTrue(await self.bot.has_access(99))  # eigen server
        self.assertFalse(await self.bot.has_access(1))
        self.store.extend(1, 30)
        self.assertTrue(await self.bot.has_access(1))
        self.store.end(1)
        self.assertFalse(await self.bot.has_access(1))

    async def test_discord_subscription(self):
        self.bot.sku_id = 77
        found = [NS(is_expired=lambda: False)]
        calls = []

        async def entitlements(**kwargs):
            calls.append(kwargs)
            for entitlement in found:
                yield entitlement

        self.bot.entitlements = entitlements
        self.assertTrue(await self.bot.has_access(1))
        self.assertEqual((calls[0]["guild"].id, [sku.id for sku in calls[0]["skus"]]), (1, [77]))
        found.clear()
        self.assertTrue(await self.bot.has_access(1))  # tien minuten onthouden
        self.assertEqual(len(calls), 1)
        await self.bot.on_entitlement_delete(NS(guild_id=1))  # Discord meldt een wijziging
        self.assertFalse(await self.bot.has_access(1))

    async def test_paywall(self):
        reply = self.bot.paywall(5)
        self.assertNotIn("view", reply)
        self.assertIn("Server ID: `5`", reply["content"])
        self.assertIn("€5", reply["content"])
        bot = alliancebot.AllianceBot(alliancebot.Store(":memory:"), sku_id=77)
        [button] = bot.paywall(5)["view"].children
        self.assertEqual((button.style, button.sku_id), (discord.ButtonStyle.premium, 77))

    async def test_weekly_check_per_server(self):
        self.store.save_server(1, server("NOBLES", base=100))
        self.store.save_server(2, server("KINGS", world="E4K_NL1", base=200))
        self.bot.trackers = {"E4K_WORLD2": FakeTracker(), "E4K_NL1": FakeTracker("E4K_NL1", "KINGS", [
            {"player_id": 5, "player_name": "Olga", "loot_current": 1_000, "level": 60}])}
        self.channels = {101: channel(101, 1), 201: channel(201, 2)}
        self.store.extend(1, 30)
        with self.guilds(NS(id=1), NS(id=2)):
            await self.bot.run_weekly_checks(SUNDAY)
            self.channels[101].send.assert_awaited_once()
            self.channels[201].send.assert_not_awaited()  # geen toegang
            self.store.extend(2, 30)
            await self.bot.run_weekly_checks(SUNDAY)
        self.channels[101].send.assert_awaited_once()  # niet twee keer op dezelfde dag
        content = self.channels[201].send.call_args.args[0]
        self.assertIn("**Olga**", content)
        self.assertNotIn("Ivan", content)
        self.assertEqual(len(self.store.state("2:resource_checks")["history"]), 1)
        self.assertEqual(len(self.store.state("1:resource_checks")["history"]), 1)

    async def test_weekly_checks_run_side_by_side(self):
        # 200 allianties met dezelfde tijd: allemaal geplaatst, met hooguit WEEKLY_PARALLEL tegelijk.
        # SUNDAY is niet de echte klok, dus dit laat ook zien dat iedereen hetzelfde moment gebruikt.
        tracker = SlowTracker()
        self.bot.trackers = {"E4K_WORLD2": tracker}
        guilds = []
        for guild_id in range(1, 201):
            self.store.save_server(guild_id, server(base=guild_id * 10))
            self.store.extend(guild_id, 30)
            self.channels[guild_id * 10 + 1] = channel(guild_id * 10 + 1, guild_id)
            guilds.append(NS(id=guild_id))
        with self.guilds(*guilds):
            await self.bot.run_weekly_checks(SUNDAY)
        self.assertEqual([self.channels[guild_id * 10 + 1].send.await_count for guild_id in range(1, 201)], [1] * 200)
        self.assertEqual(tracker.most, alliancebot.WEEKLY_PARALLEL)

    async def test_trackers_share_one_throttle(self):
        first, second = self.bot.tracker("E4K_WORLD2"), self.bot.tracker("E4K_NL1")
        self.assertIsInstance(first, alliancebot.ThrottledTracker)
        self.assertIs(first.throttle, second.throttle)
        self.assertIs(self.bot.tracker("E4K_WORLD2"), first)
        first.throttle = NS(wait=AsyncMock())
        with patch.object(recruit.Tracker, "get", AsyncMock(return_value=["E4K_WORLD2"])) as get:
            self.assertEqual(await first.get("/servers", with_server=False), ["E4K_WORLD2"])
        first.throttle.wait.assert_awaited_once()
        get.assert_awaited_once_with("/servers", with_server=False)

    async def test_throttle_spaces_requests(self):
        throttle = alliancebot.Throttle(per_second=20)  # 50 ms uit elkaar
        start = time.monotonic()
        await asyncio.gather(*(throttle.wait() for _ in range(5)))
        self.assertGreaterEqual(time.monotonic() - start, 0.15)  # vier tussenpozen; Windows-klok is grof
        self.assertAlmostEqual(throttle.next - start, 0.25, delta=0.05)

    async def test_setup_creates_channels_and_skips_old_results(self):
        old_run = [{"date": "2026-11-10T20:00:00.000Z", "player_id": 1, "point": 1_000_000}]
        tracker = FakeTracker(points={NOMAD: old_run})
        self.bot.trackers = {"E4K_WORLD2": tracker}
        ids = iter(range(500, 600))
        made = {}

        async def create_text_channel(name, **kwargs):
            made[name] = channel(next(ids), 1)
            self.channels[made[name].id] = made[name]
            return made[name]

        picked = self.channels[42] = channel(42, 1)
        guild = NS(id=1, categories=[], get_channel=lambda channel_id: self.channels.get(channel_id),
                   create_category=AsyncMock(return_value=NS(name="Alliance tools")),
                   create_text_channel=create_text_channel)

        with self.assertRaises(alliancebot.SetupError):
            await alliancebot.configure(self.bot, guild, alliance_name="NOBLES", world="E4K_MARS")
        with self.assertRaises(alliancebot.SetupError):
            await alliancebot.configure(self.bot, guild, alliance_name="Nobody", world="E4K_WORLD2")
        with self.assertRaises(alliancebot.SetupError):
            await alliancebot.configure(self.bot, guild, alliance_name="NOBLES", world="e4k_world2", at="25:00")
        self.assertEqual(made, {})  # bij een fout niets aangemaakt

        data = await alliancebot.configure(self.bot, guild, alliance_name="nobles", world="e4k_world2",
                                           time_zone="Europe/Amsterdam", chosen={"loot": picked})
        self.assertEqual((data["alliance_name"], data["world"], data["at"], data["day"]),
                         ("NOBLES", "E4K_WORLD2", "23:59", "sunday"))
        self.assertEqual(data["channels"]["loot"], 42)
        self.assertEqual(sorted(made), ["berimond-results", "bloodcrow-results", "nomad-results", "samurai-results"])
        guild.create_category.assert_awaited_once()
        # De run die al voorbij was, geldt als geplaatst: geen weken aan oude uitslagen in het nieuwe kanaal.
        ctx = self.bot.context(1)
        await alliance.event_finals(ctx, SUNDAY)
        made["nomad-results"].send.assert_not_awaited()
        # Een run die daarna afloopt, komt wel.
        tracker.points[NOMAD] = old_run + [{"date": "2026-11-15T12:00:00.000Z", "player_id": 1, "point": 2_000_000}]
        await alliance.event_finals(ctx, SUNDAY)
        made["nomad-results"].send.assert_awaited_once()
        self.assertTrue(made["nomad-results"].send.call_args.args[0].startswith("## Nomad final scores"))

        # Opnieuw /setup: bestaande kanalen blijven, er komt niets bij; lege opties houden hun waarde.
        again = await alliancebot.configure(self.bot, guild, alliance_name="NOBLES", world="E4K_WORLD2",
                                            at="9:30")
        self.assertEqual(again["channels"], data["channels"])
        self.assertEqual((again["at"], again["timezone"]), ("09:30", "Europe/Amsterdam"))
        self.assertEqual(len(made), 4)

    async def test_setup_without_manage_channels(self):
        self.bot.trackers = {"E4K_WORLD2": FakeTracker()}
        forbidden = discord.Forbidden(NS(status=403, reason="Forbidden"), "Missing Permissions")
        guild = NS(id=1, categories=[], get_channel=lambda channel_id: None,
                   create_category=AsyncMock(side_effect=forbidden))
        with self.assertRaisesRegex(alliancebot.SetupError, "Manage Channels"):
            await alliancebot.configure(self.bot, guild, alliance_name="NOBLES", world="E4K_WORLD2")
        self.assertIsNone(self.store.server(1))

    async def test_reminders(self):
        now = time.time()
        owner = NS(send=AsyncMock())
        guild = NS(id=5, name="Kings", owner=owner, owner_id=9)
        home = NS(id=99, name="Home", owner=NS(send=AsyncMock()), owner_id=9)
        self.store.extend(5, 2, now)  # loopt over twee dagen af
        with self.guilds(guild, home):
            await self.bot.send_reminders(now - 10 * alliancebot.DAY)  # nog lang niet
            owner.send.assert_not_awaited()
            await self.bot.send_reminders(now)
            await self.bot.send_reminders(now + 60)  # maar één herinnering
            owner.send.assert_awaited_once()
            self.assertIn("ends", owner.send.call_args.args[0])
            await self.bot.send_reminders(now + 3 * alliancebot.DAY)  # afgelopen
            await self.bot.send_reminders(now + 30 * alliancebot.DAY)  # maar één eindbericht
        self.assertEqual(owner.send.await_count, 2)
        self.assertIn("has ended", owner.send.call_args.args[0])
        home.owner.send.assert_not_awaited()


class ScorePage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = alliancebot.Store(":memory:")
        self.bot = alliancebot.AllianceBot(self.store, home_guild=99)
        self.tracker = FakeTracker(members=[
            {"player_id": 1, "player_name": "Ivan", "loot_current": 5_000_000, "loot_all_time": 40_000_000,
             "updated_at": "2026-11-15T21:00:00.000Z"},
            {"player_id": 2, "player_name": "Olga</script>", "loot_current": 0, "loot_all_time": 9_000_000}])
        self.bot.trackers = {"E4K_WORLD2": self.tracker}
        data = server()
        data["minimums"] = {"nomad": 1_000_000}
        self.store.save_server(1, data)
        # Twee wekelijkse checks; Olga was er de eerste week nog niet.
        self.store.set_state("1:resource_checks", {"last_run": None, "history": [
            {"checked_at": "2026-11-08T23:59:00+01:00", "alliance_id": "910",
             "players": {"1": {"name": "Ivan", "loot": 9_000_000}}},
            {"checked_at": "2026-11-15T23:59:00+01:00", "alliance_id": "910",
             "players": {"1": {"name": "Ivan", "loot": 7_000_000}, "2": {"name": "Olga", "loot": 8_500_000}}}]})
        self.tracker.points = {
            # Eén run over middernacht (in Amsterdam 12 nov 23:00 tot 13 nov 01:30).
            NOMAD: [{"date": "2026-11-12T22:00:00.000Z", "player_id": 1, "point": 500_000},
                    {"date": "2026-11-13T00:30:00.000Z", "player_id": 1, "point": 2_000_000},
                    {"date": "2026-11-13T00:30:00.000Z", "player_id": 2, "point": 300_000}],
            SAMURAI: [{"date": "2026-11-15T21:00:00.000Z", "player_id": 1, "point": 10}],  # loopt nog
        }

    def test_parse_amount(self):
        for text, value in [("25M", 25_000_000), ("150k", 150_000), ("8,5M", 8_500_000), ("8.000.000", 8_000_000),
                            ("20,000,000", 20_000_000), ("1.5b", 1_500_000_000), ("0", None), ("none", None)]:
            self.assertEqual(scorepage.parse_amount(text), value, text)
        for text in ("lots", "5x", "-3"):
            with self.assertRaises(ValueError):
                scorepage.parse_amount(text)

    async def test_build_data(self):
        data = await scorepage.build_data(self.bot.context(1), SUNDAY)
        self.assertEqual((data["alliance"], data["server"], data["members"]), ("NOBLES", "E4K_WORLD2", 2))
        self.assertEqual(data["updated"], "15 November 2026, 22:00 (Amsterdam time)")
        loot = data["loot"]
        self.assertEqual(loot["weeks"], ["15 Nov", "8 Nov"])  # nieuwste eerst
        ivan, olga = loot["players"]
        self.assertEqual(ivan, {"name": "Ivan", "now": 5_000_000, "weeks": [[7_000_000, True], [9_000_000, False]],
                                "avg": 8_000_000, "best": 40_000_000})
        self.assertEqual(olga["weeks"], [[8_500_000, False], None])  # streepje: toen geen lid
        # Nomad: één afgelopen run; Samurai loopt nog en staat er niet in.
        [nomad] = data["events"]
        self.assertEqual((nomad["key"], nomad["runs"], nomad["minimum"]), ("nomad", ["12–13 Nov"], 1_000_000))
        self.assertEqual([player["cells"] for player in nomad["players"]], [[[2_000_000, False]], [[300_000, True]]])
        self.assertEqual(data["mins"], {"loot": 8_000_000, "nomad": 1_000_000})

        # GGE-tracker vergeet de run na een paar weken; de bot heeft hem bewaard.
        self.tracker.points = {}
        data = await scorepage.build_data(self.bot.context(1), SUNDAY + timedelta(days=30))
        self.assertEqual(data["events"][0]["runs"], ["12–13 Nov"])

    def test_render_is_safe(self):
        page = scorepage.render({"alliance": "<b>Kings</b>", "server": "W", "members": 1, "updated": "",
                                 "loot": {}, "events": [], "mins": {}, "x": "</script><script>alert(1)"})
        self.assertIn("<title>&lt;b&gt;Kings&lt;/b&gt; alliance scores</title>", page)
        self.assertNotIn("</script><script>alert", page)
        self.assertEqual(page.count("</script>"), 1)

    async def test_web_page(self):
        from aiohttp.test_utils import TestClient, TestServer
        token = self.bot.scoreboard_token(1)
        self.assertEqual(self.bot.scoreboard_token(1), token)  # blijft dezelfde
        async with TestClient(TestServer(self.bot.web_app())) as client:
            self.assertEqual((await client.get("/health")).status, 200)
            self.assertEqual((await client.get("/s/" + "x" * 22)).status, 404)
            self.assertEqual((await client.get("/s/../etc")).status, 404)
            response = await client.get(f"/s/{token}")
            self.assertEqual(response.status, 403)  # geen abonnement: gepauzeerd, zonder gegevens
            self.assertNotIn("Ivan", await response.text())

            self.store.extend(1, 30)
            response = await client.get(f"/s/{token}")
            self.assertEqual(response.status, 200)
            text = await response.text()
            self.assertIn("<title>NOBLES alliance scores</title>", text)
            self.assertIn('"name": "Ivan"', text)
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
            # Tien keer openen: één keer gebouwd (bewaard), dus geen extra aanvragen bij GGE-tracker.
            with patch.object(scorepage, "build_data", AsyncMock(side_effect=AssertionError("rebuilt"))):
                for _ in range(10):
                    self.assertEqual((await client.get(f"/s/{token}")).status, 200)

            # Een nieuwe link: de oude werkt niet meer.
            new = self.bot.scoreboard_token(1, renew=True)
            self.assertNotEqual(new, token)
            self.assertEqual((await client.get(f"/s/{token}")).status, 404)
            self.assertEqual((await client.get(f"/s/{new}")).status, 200)

    async def test_setup_keeps_link_and_minimums(self):
        token = self.bot.scoreboard_token(1)
        guild = NS(id=1, categories=[], get_channel=lambda channel_id: NS(id=channel_id))
        data = await alliancebot.configure(self.bot, guild, alliance_name="NOBLES", world="E4K_WORLD2", at="20:00")
        self.assertEqual((data["scoreboard_token"], data["minimums"], data["at"]), (token, {"nomad": 1_000_000}, "20:00"))


if __name__ == "__main__":
    unittest.main()
