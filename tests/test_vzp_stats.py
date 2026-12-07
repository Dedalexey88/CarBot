"""Офлайн-тесты истории каптов и отправки в Discord."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import discord

import vzp_stats as stats


def match(capture_id, winner=False):
    return {"eventId": capture_id, "completed": type(winner) is bool, "isAttackerWin": winner}


def player(name, kills, shots, damage, hit, hs):
    return {"charName": name, "kills": kills, "shots": shots, "damage": damage, "hitPercent": hit, "hsPercent": hs}


def detail(capture_id):
    return {
        **match(capture_id),
        "pointName": "Стройка Alta", "map": None, "maxPlayers": 5,
        "attackerName": "Decepticons", "defenderName": "Clan Soprano", "winnerName": "Clan Soprano",
        "startedAt": "2026-11-30T22:51:32.000Z", "endedAt": "2026-11-30T23:14:57.000Z",
        "attackerStats": {"kills": 0, "damage": 260, "headshots": 3},
        "defenderStats": {"kills": 4, "damage": 728, "headshots": 11},
        "attackers": [player("Timur_Decepticonez", 0, 63, 97, 22.2, 3.2),
                      player("Grisha_Decepticonov", 0, 0, 0, 0, 0)],
        "defenders": [player("Lesha_Krug", 2, 152, 313, 27, 6.6)],
    }


class VzpPageTests(unittest.TestCase):
    def test_history_selects_finished_cards_in_site_order_and_deduplicates(self):
        ongoing, latest, previous = (str(uuid4()) for _ in range(3))
        snapshot = {"cards": [
            {"href": f"/vzp/{ongoing}", "text": "14:27\nАТАКА\nидёт\nЗАЩИТА"},
            {"href": f"/vzp/{latest}", "text": "21:19\nАТАКА\nVS\n3 мин\nЗАЩИТА"},
            {"href": f"/vzp/{previous}", "text": "20:56\nАТАКА\nVS\n2 мин\nЗАЩИТА"},
            {"href": f"/vzp/{latest}", "text": "21:19\nАТАКА\nVS\n3 мин\nЗАЩИТА"},
        ]}
        self.assertEqual(stats._completed_ids(stats._history_from_page(snapshot)), [latest, previous])
        with self.assertRaises(stats.VzpSiteError):
            stats._history_from_page({"cards": [], "text": "Загрузка"})
        self.assertEqual(stats._history_from_page({"cards": [], "text": "История каптов\nНет каптов"}), [])

    def test_public_capture_uses_visible_time_score_and_players(self):
        capture_id = str(uuid4())
        columns = ["Игрок", "K", "D", "Урон", "HIT%", "HS%"]
        snapshot = {
            "title": "Ресторан KOI",
            "text": ("Downtown\nРесторан KOI\n6 декабря 2026 г. в 21:19 МСК\n"
                     "Длительность: 3 мин\nФормат: до 8 на 8\nAT\nКоманда A\nАТАКА · 8 ИГРОКОВ\n"
                     "1\nУБИЙСТВА\n1\u00a0140\nУРОН\n16.2%\nHIT%\n6.4%\nHS%\n"
                     "1\n:\n8\nПОБЕДА ЗАЩИТЫ\nсчёт по убийствам\nCS\nClan Soprano\nЗАЩИТА · 8 ИГРОКОВ\n"
                     "8\nУБИЙСТВА\n1\u00a0772\nУРОН\n21.5%\nHIT%\n11.9%\nHS%\nСоставы\nЛента убийств"),
            "tables": [
                {"columns": columns, "rows": [["Боец 1", "1", "1", "210", "—", "—"]]},
                {"columns": columns, "rows": [["Боец 2", "2", "0", "294", "19%", "7.9%"]]},
            ],
        }
        event = stats._capture_from_page(capture_id, snapshot)
        self.assertFalse(event["isAttackerWin"])
        self.assertEqual(event["winnerName"], "Clan Soprano")
        self.assertEqual(event["attackerStats"]["damage"], "1\u00a0140")
        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        self.assertEqual(embed.url, f"{stats.SITE_URL}/vzp/{capture_id}")
        self.assertIn("6 декабря 2026 г. в 21:19 МСК", embed.description)
        self.assertIn("Длительность: 3 мин", embed.description)
        self.assertIn("Формат: до 8 на 8", embed.description)
        self.assertIn("ИГРОК K D DMG HIT% HS%", " ".join(embed.description.split()))
        self.assertIn("Боец 2 2 0 294 19% 7.9%", " ".join(embed.description.split()))
        self.assertNotIn("SHOTS", embed.description)

        snapshot["text"] = snapshot["text"].replace("ПОБЕДА ЗАЩИТЫ", "В ПРОЦЕССЕ")
        self.assertIsNone(stats._capture_from_page(capture_id, snapshot)["isAttackerWin"])


class VzpNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_opens_new_family_page_and_waits_for_section(self):
        page = Mock(url=f"{stats.SITE_URL}/families/{stats.FAMILY_ID}")
        page.goto = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
        heading = page.get_by_role.return_value
        heading.evaluate = AsyncMock(return_value={"cards": [], "text": "Нет каптов"})
        site = stats.VzpSite(Mock())
        with patch.object(site, "_get_page", AsyncMock(return_value=page)):
            self.assertEqual(await site.history(), [])
        page.goto.assert_awaited_once_with(page.url, wait_until="commit", timeout=24000)
        page.get_by_role.assert_called_once_with("heading", name="История каптов", exact=True)
        heading.evaluate.assert_awaited_once()

    async def test_history_reports_an_http_failure_before_parsing(self):
        page = Mock()
        page.goto = AsyncMock(return_value=SimpleNamespace(ok=False, status=404))
        site = stats.VzpSite(Mock())
        with patch.object(site, "_get_page", AsyncMock(return_value=page)):
            with self.assertRaisesRegex(stats.VzpSiteError, "404.*families/112217"):
                await site.history()
        page.get_by_role.assert_not_called()


    def _launch_mock(self, *failures):
        browsers = []
        for failure in failures:
            page = Mock(url=stats.SITE_URL + stats.FAMILY_PATH, is_closed=Mock(return_value=False))
            page.goto = AsyncMock(return_value=SimpleNamespace(ok=True, status=200))
            page.route = AsyncMock()
            page.get_by_role.return_value.evaluate = AsyncMock(
                side_effect=failure, return_value={"cards": [], "text": "Нет каптов"},
            )
            browser = Mock(new_page=AsyncMock(return_value=page), close=AsyncMock(),
                           is_connected=Mock(return_value=True))
            browsers.append(browser)
        launch = AsyncMock(side_effect=browsers)
        site = stats.VzpSite(SimpleNamespace(chromium=SimpleNamespace(launch=launch)))
        self.addAsyncCleanup(site.close)
        return site, launch, browsers

    async def test_history_retries_on_fresh_chromium_when_target_crashes(self):
        site, launch, (failed, active) = self._launch_mock(stats.BrowserError("Locator.evaluate: Target crashed"), None)
        self.assertEqual(await site.history(), [])
        self.assertEqual(launch.await_count, 2)
        failed.close.assert_awaited_once()
        active.close.assert_not_awaited()
        self.assertIs(site.page, active.new_page.return_value)
        active.new_page.return_value.route.assert_awaited_once_with("**/*", stats._route_page_request)

    async def test_second_crash_clears_browser_and_reports_cause(self):
        failure = stats.BrowserError("Locator.evaluate: Target crashed")
        site, launch, browsers = self._launch_mock(failure, failure)
        with self.assertRaisesRegex(stats.VzpBrowserCrash, "families/112217: .*Target crashed"):
            await site.history()
        self.assertEqual(launch.await_count, 2)
        self.assertIsNone(site.page)
        self.assertIsNone(site.browser)
        for browser in browsers:
            browser.close.assert_awaited_once()

    async def test_navigation_error_preserves_cause_without_restarting(self):
        page = Mock(goto=AsyncMock(side_effect=stats.BrowserError("Page.goto: net::ERR_NAME_NOT_RESOLVED")))
        site = stats.VzpSite(Mock())
        with patch.object(site, "_get_page", AsyncMock(return_value=page)):
            with self.assertRaisesRegex(stats.VzpSiteError, "ERR_NAME_NOT_RESOLVED"):
                await site.history()
        page.goto.assert_awaited_once()


class CapturePostTests(unittest.TestCase):
    def test_card_matches_the_website(self):
        embed, attachment = stats.capture_post(detail(str(uuid4())))
        self.assertIsNone(attachment)
        self.assertEqual(embed.title, "Стройка Alta")
        expected = (
            "Победа защитников\nАтака: Decepticons\nЗащита: Clan Soprano\nМакс. игроков: 5\n"
            "Победитель: Clan Soprano\n30.11.2026 22:51:32 → 30.11.2026 23:14:57"
        )
        self.assertTrue(embed.description.startswith(expected))
        self.assertIn("**Decepticons**\nKills: 0\nDamage: 260\nHS: 3", embed.description)
        self.assertIn("**Clan Soprano**\nWINNER\nKills: 4\nDamage: 728\nHS: 11", embed.description)
        self.assertIn("ИГРОК K SHOTS DMG HIT% HS%", " ".join(embed.description.split()))
        self.assertIn("Timur_Decepticonez 0 63 97 22.2% 3.2%", " ".join(embed.description.split()))
        self.assertIn("Grisha_Decepticonov 0 0 0 0% 0%", " ".join(embed.description.split()))
        self.assertIn("Lesha_Krug 2 152 313 27% 6.6%", " ".join(embed.description.split()))

    def test_attacking_team_can_win(self):
        event = detail(str(uuid4()))
        event.update(isAttackerWin=True, winnerName="Decepticons")
        embed, _ = stats.capture_post(event)
        self.assertIn("Победа атакующих", embed.description)
        self.assertIn("**Decepticons**\nWINNER", embed.description)
        self.assertEqual(embed.description.count("WINNER"), 1)

    def test_long_tables_are_preserved_in_an_attachment(self):
        event = detail(str(uuid4()))
        event["defenders"] = [player(f"Player_{i:03d}", 1, 10, 20, 30, 0) for i in range(180)]
        embed, attachment = stats.capture_post(event)
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("во вложении", embed.description)
        self.assertIn("Timur_Decepticonez", attachment.fp.getvalue().decode("utf-8"))
        self.assertIn("Player_179", attachment.fp.getvalue().decode("utf-8"))
        attachment.close()


class CapturePublisherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        self.log = Mock()
        self.publisher = stats.CapturePublisher(self.path, self.log)
        self.site = SimpleNamespace(history=AsyncMock(return_value=[]), capture=AsyncMock(side_effect=detail),
                                    close=AsyncMock())
        self.publish = AsyncMock()

    async def test_first_poll_skips_archive_and_next_poll_publishes_once_after_restart(self):
        old, older_new, latest = (str(uuid4()) for _ in range(3))
        self.site.history.return_value = [match(old)]
        await self.publisher.poll(self.site, self.publish)
        self.publish.assert_not_awaited()
        self.site.capture.assert_not_awaited()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [old])

        self.site.history.return_value = [match(latest), match(older_new), match(old), match(latest)]
        restarted = stats.CapturePublisher(self.path, self.log)
        await restarted.poll(self.site, self.publish)
        self.assertEqual([call.args[0] for call in self.publish.await_args_list], [older_new, latest])

        restarted = stats.CapturePublisher(self.path, self.log)
        await restarted.poll(self.site, self.publish)
        self.assertEqual(self.publish.await_count, 2)

    async def test_pending_capture_is_sent_only_after_full_details_arrive(self):
        pending = str(uuid4())
        self.site.history.return_value = [match(pending, None)]
        await self.publisher.poll(self.site, self.publish)
        self.site.capture.assert_not_awaited()

        self.site.history.return_value = [match(pending, False)]
        self.site.capture.side_effect = None
        self.site.capture.return_value = {**detail(pending), "endedAt": None}
        await self.publisher.poll(self.site, self.publish)
        self.publish.assert_not_awaited()
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [])

        self.site.capture.return_value = detail(pending)
        await self.publisher.poll(self.site, self.publish)
        self.publish.assert_awaited_once_with(pending, detail(pending))

    async def test_discord_send_failure_leaves_capture_for_retry(self):
        await self.publisher.poll(self.site, self.publish)
        new = str(uuid4())
        self.site.history.return_value = [match(new)]
        error = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "test")
        self.publish.side_effect = error
        with self.assertRaises(discord.HTTPException):
            await self.publisher.poll(self.site, self.publish)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [])
        self.publish.side_effect = None
        await self.publisher.poll(self.site, self.publish)
        self.assertEqual(self.publish.await_count, 2)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [new])

    async def test_invalid_history_does_not_initialize_state(self):
        self.site.history.return_value = {"error": "Недоступно"}
        with self.assertRaises(ValueError):
            await self.publisher.poll(self.site, self.publish)
        self.assertFalse(self.path.exists())

    async def test_worker_sends_embeds_to_requested_channel_without_mentions(self):
        self.path.write_text("[]", encoding="utf-8")
        new = str(uuid4())
        self.site.history.return_value = [match(new)]
        channel_id = 1563215036233682975
        channel = Mock(spec=discord.TextChannel)
        channel.send = AsyncMock()
        client = SimpleNamespace(wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, True]),
                                 get_channel=Mock(return_value=None), fetch_channel=AsyncMock(return_value=channel))
        with patch.object(stats, "async_playwright", return_value=MagicMock()), \
                patch.object(stats, "VzpSite", return_value=self.site), patch.object(stats, "POLL_SECONDS", 0):
            await stats.watch_vzp_captures(client, channel_id, self.path, self.log)
        client.fetch_channel.assert_awaited_once_with(channel_id)
        channel.send.assert_awaited_once()
        payload = channel.send.await_args.kwargs
        self.assertEqual(payload["embed"].title, "Стройка Alta")
        self.assertEqual(payload["allowed_mentions"].to_dict()["parse"], [])
        self.assertEqual(payload["nonce"], new.replace("-", "")[:24])

    async def test_worker_retries_after_driver_dies_on_startup(self):
        failed_driver = MagicMock()
        failed_driver.__aenter__.side_effect = Exception("Connection closed while reading from the driver")
        client = SimpleNamespace(wait_until_ready=AsyncMock(),
                                 is_closed=Mock(side_effect=[False, False, True]))
        with patch.object(stats, "async_playwright", side_effect=[failed_driver, MagicMock()]) as start, \
                patch.object(stats, "VzpSite", return_value=self.site), \
                patch.object(stats.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            await stats.watch_vzp_captures(client, 456, self.path, self.log)
        self.assertEqual(start.call_count, 2)
        sleep.assert_any_await(stats.DRIVER_RETRY_SECONDS)
        self.site.history.assert_awaited_once()
        self.assertTrue(any("libatomic1" in call.args[0] for call in self.log.call_args_list))

    async def test_manual_command_waits_for_shared_browser_and_reuses_driver(self):
        capture_id = str(uuid4())
        self.site.history.return_value = [match(capture_id)]
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123), send=AsyncMock())
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        session = stats.VzpSiteSession()
        self.addAsyncCleanup(session.close)
        entered = asyncio.Event()

        async def manual():
            entered.set()
            return await stats.send_latest_capture_test(client, 456, guild_id=123, session=session)

        with patch.object(stats, "async_playwright", return_value=MagicMock()) as start, \
                patch.object(stats, "VzpSite", return_value=self.site):
            async with session.use() as site:
                self.assertIs(site, self.site)
                task = asyncio.create_task(manual())
                await entered.wait()
                self.site.history.assert_not_awaited()
                channel.send.assert_not_awaited()
            self.assertIs(await task, channel.send.return_value)
        start.assert_called_once()
        self.site.history.assert_awaited_once()
        channel.send.assert_awaited_once()

    async def test_manual_test_reports_driver_failure_without_sending(self):
        failed_driver = MagicMock()
        failure = Exception("Connection closed while reading from the driver")
        failed_driver.__aenter__.side_effect = failure
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123))
        channel.send = AsyncMock()
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        with patch.object(stats, "async_playwright", return_value=failed_driver):
            with self.assertRaisesRegex(stats.VzpSiteError, "libatomic1") as caught:
                await stats.send_latest_capture_test(client, 456, guild_id=123)
        self.assertIs(caught.exception.__cause__, failure)
        channel.send.assert_not_awaited()

    async def test_manual_test_uses_latest_completed_capture_without_dedupe(self):
        pending, incomplete, latest, older = (str(uuid4()) for _ in range(4))
        self.site.history.return_value = [match(pending, None), match(incomplete), match(latest), match(older)]
        self.site.capture.side_effect = lambda capture_id: (
            {**detail(capture_id), "endedAt": None} if capture_id == incomplete else detail(capture_id)
        )
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123))
        channel.send = AsyncMock()
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        with patch.object(stats, "async_playwright", return_value=MagicMock()), \
                patch.object(stats, "VzpSite", return_value=self.site):
            for _ in range(2):
                self.assertIs(await stats.send_latest_capture_test(client, 456, guild_id=123), channel.send.return_value)
        self.assertEqual([call.args[0] for call in self.site.capture.await_args_list], [incomplete, latest] * 2)
        self.assertEqual(channel.send.await_count, 2)
        payload = channel.send.await_args.kwargs
        self.assertIn("Тестовая статистика ВЗП", payload["content"])
        self.assertEqual(payload["embed"].title, "Стройка Alta")
        self.assertNotIn("nonce", payload)
        self.assertFalse(self.path.exists())

    async def test_manual_test_cannot_send_to_another_guild(self):
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123))
        channel.send = AsyncMock()
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        with patch.object(stats, "async_playwright") as browser:
            with self.assertRaises(stats.VzpSiteError):
                await stats.send_latest_capture_test(client, 456, guild_id=789)
        browser.assert_not_called()
        channel.send.assert_not_awaited()
