"""Офлайн-тесты истории каптов и отправки в Discord."""
import asyncio
import json
import re
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch
from uuid import uuid4

import discord

import vzp_stats as stats


STATS_CHANNEL_ID = 1563215036233682975
PLAYED_AT = "6 декабря 2026 г. в 21:19 МСК"
CLAN = "Clan Soprano"
RIVAL = "Команда А"
AFK_LABEL = "Команда соперников — АФК"
ROSTER_PLAYERS = {CLAN: "Soprano_Player", RIVAL: "Rival_Player"}
MVP_LABEL = "СЦИ (Самый ценный игрок)"
MVP_FIELD = f"🟠 {MVP_LABEL}"
MVP_NAME_COLOR = "\x1b[1;33m"
TEAM_LEADER_NAME_COLOR = "\x1b[1;35m"
ANSI_RESET = "\x1b[0m"
WIN_COLOR = "\x1b[1;32m"
LOSS_COLOR = "\x1b[1;31m"
WIN_STATUS = f"{WIN_COLOR}ПОБЕДА{ANSI_RESET}"
LOSS_STATUS = f"{LOSS_COLOR}ПОРАЖЕНИЕ{ANSI_RESET}"
ATTACK_HEADING = "⚔️ АТАКА"
DEFENSE_HEADING = "🛡️ ЗАЩИТА"
OLD_REPORT_LABELS = (
    "Победа атакующих", "Победа защитников", "Атака:", "Защита:", "Победитель:", "Макс. игроков:",
    "WINNER", "Kills:", "Damage:", "HIT%:", "HS%:", "HS:", "Длительность:",
    f"**{ATTACK_HEADING}**", f"**{DEFENSE_HEADING}**", "**АТАКА**", "**ЗАЩИТА**",
)


def section_prefix(heading, team, won):
    color, status = (WIN_COLOR, WIN_STATUS) if won else (LOSS_COLOR, LOSS_STATUS)
    return f"```ansi\n{color}{heading} - {team}{ANSI_RESET}\n{status}\n"


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def plain_table_text(text):
    return " ".join(strip_ansi(text).split())


def colored_names(text, color):
    names = re.findall(re.escape(color) + r"([^\x1b]*)" + re.escape(ANSI_RESET), text)
    return [name.strip() for name in names]


def fake_message():
    message = Mock(spec=discord.Message)
    message.to_reference.return_value = Mock(spec=discord.MessageReference)
    return message


BEST_ROSTER_URL = "https://vzp-gta5rp.com/families/112217?roster=best"


def best_roster_snapshot():
    columns = ["#", "ИГРОК", "ТОЧКИ\n▼", "УБИЙСТВА", "СМЕРТИ", "K/D", "УРОН", "ВИНРЕЙТ", "ПОСЛЕДНЯЯ ТОЧКА"]
    rows = [
        {"cells": ["1", "DT\nDanil Triger", "67", "54", "45", "1.20", "16\u00a0663", "35.8%", "27 сентября 2026 г."],
         "href": "/players/1/849034"},
        *(
            {"cells": [str(rank), f"PL\nPlayer Rank {rank}", "70" if rank > 6 else "26", "15", "8", "1.88",
                       "4 041", "59.0%", "28 сентября 2026 г."], "href": f"/players/1/{849040 + rank}"}
            for rank in range(2, 9)
        ),
    ]
    return {"columns": columns, "rows": rows}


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


def roster_snapshot(*, clan_attacks=False, teams=(), table_key="team"):
    attacker, defender = (CLAN, RIVAL) if clan_attacks else (RIVAL, CLAN)
    attackers_score, defenders_score = (8, 1) if clan_attacks else (1, 8)
    verdict = "ПОБЕДА АТАКИ" if clan_attacks else "ПОБЕДА ЗАЩИТЫ"
    side = {attacker: "attacker", defender: "defender"}
    return {
        "title": "Ресторан KOI",
        "text": (
            f"Downtown\nРесторан KOI\n{PLAYED_AT}\nДлительность: 3 мин\nФормат: до 8 на 8\n"
            f"AT\n{attacker}\nАТАКА · 8 ИГРОКОВ\n"
            f"{attackers_score}\nУБИЙСТВА\n1 140\nУРОН\n16.2%\nHIT%\n6.4%\nHS%\n"
            f"{attackers_score}\n:\n{defenders_score}\n{verdict}\nсчёт по убийствам\n"
            f"DF\n{defender}\nЗАЩИТА · 8 ИГРОКОВ\n"
            f"{defenders_score}\nУБИЙСТВА\n1 772\nУРОН\n21.5%\nHIT%\n11.9%\nHS%\n"
            + ("Составы\n" if teams else "") + "Лента убийств"
        ),
        "tables": [
            {
                "team": team if table_key == "team" else None,
                "side": side[team] if table_key == "side" else None,
                "columns": ["Игрок", "K", "D", "Урон", "HIT%", "HS%"],
                "rows": [[ROSTER_PLAYERS[team], "1", "0", "210", "19%", "7.9%"]],
            }
            for team in teams
        ],
    }


class VzpPageTests(unittest.TestCase):
    def test_history_selects_finished_cards_in_site_order_and_deduplicates(self):
        ongoing, latest, partial, previous, afk = (str(uuid4()) for _ in range(5))
        snapshot = {"cards": [
            {"href": f"/vzp/{ongoing}", "text": "14:27\nАТАКА\nидёт\nЗАЩИТА"},
            {"href": f"/vzp/{latest}", "text": "21:19\nАТАКА\nVS\n3 мин\nЗАЩИТА"},
            {"href": f"/vzp/{partial}", "text": "21:10\nАТАКА\nAFK\nЗАЩИТА"},
            {"href": f"/vzp/{previous}", "text": "20:56\nАТАКА\nVS\n2 мин\nЗАЩИТА"},
            {"href": f"/vzp/{afk}", "text": "20:35\nАТАКА\nАФК\nЗАЩИТА"},
            {"href": f"/vzp/{latest}", "text": "21:19\nАТАКА\nVS\n3 мин\nЗАЩИТА"},
        ]}
        self.assertEqual(stats._completed_ids(stats._history_from_page(snapshot)), [latest, partial, previous, afk])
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
        self.assertIs(event["opponentAfk"], False)
        self.assertEqual(event["winnerName"], "Clan Soprano")
        self.assertEqual([member["charName"] for member in event["attackers"]], ["Боец 1"])
        self.assertEqual([member["charName"] for member in event["defenders"]], ["Боец 2"])
        self.assertEqual(event["attackerStats"]["damage"], "1\u00a0140")
        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        self.assertNotIn(AFK_LABEL, embed.description)
        self.assertEqual(embed.url, f"{stats.SITE_URL}/vzp/{capture_id}")
        self.assertCountEqual(embed.description.partition("\n\n")[0].splitlines(), [
            "Формат: до 8 на 8", PLAYED_AT, "Выебали за 3 мин",
        ])
        self.assertIn(section_prefix(ATTACK_HEADING, "Команда A", False) + "ИГРОК", embed.description)
        self.assertIn(section_prefix(DEFENSE_HEADING, CLAN, True) + "ИГРОК", embed.description)
        self.assertEqual(embed.description.count("Команда A"), 1)
        self.assertEqual(embed.description.count(CLAN), 1)
        for label in OLD_REPORT_LABELS:
            self.assertNotIn(label, embed.description)
        plain = plain_table_text(embed.description)
        self.assertIn("ИГРОК K D DMG HIT% HS%", plain)
        self.assertIn("Боец 2 2 0 294 19% 7.9%", plain)
        self.assertEqual(colored_names(embed.description, MVP_NAME_COLOR), ["Боец 2"])
        self.assertEqual(colored_names(embed.description, TEAM_LEADER_NAME_COLOR), ["Боец 1"])
        self.assertNotIn("SHOTS", embed.description)

        snapshot["text"] = snapshot["text"].replace("ПОБЕДА ЗАЩИТЫ", "В ПРОЦЕССЕ")
        self.assertIsNone(stats._capture_from_page(capture_id, snapshot)["isAttackerWin"])


    def test_one_table_stays_on_its_side_and_only_missing_rival_is_afk(self):
        for clan_attacks in (False, True):
            attacker, defender = (CLAN, RIVAL) if clan_attacks else (RIVAL, CLAN)
            for table_key in ("team", "side"):
                for present_team in (CLAN, RIVAL):
                    with self.subTest(clan_attacks=clan_attacks, table_key=table_key, present_team=present_team):
                        snapshot = roster_snapshot(clan_attacks=clan_attacks, teams=(present_team,), table_key=table_key)
                        event = stats._capture_from_page(str(uuid4()), snapshot)
                        self.assertEqual((event["attackerName"], event["defenderName"]), (attacker, defender))
                        self.assertIs(event["isAttackerWin"], clan_attacks)
                        for team, key in ((attacker, "attackers"), (defender, "defenders")):
                            players = [ROSTER_PLAYERS[team]] if team == present_team else []
                            self.assertEqual([member["charName"] for member in event[key]], players)

                        rival_is_missing = present_team == CLAN
                        self.assertIs(event["opponentAfk"], rival_is_missing)
                        embed, attachment = stats.capture_post(event)
                        self.assertIsNone(attachment)
                        self.assertEqual(embed.description.count(AFK_LABEL), int(rival_is_missing))
                        self.assertIn(ROSTER_PLAYERS[present_team], embed.description)

    def test_finished_capture_without_tables_retains_result_and_date_and_marks_afk(self):
        for clan_attacks in (False, True):
            with self.subTest(clan_attacks=clan_attacks):
                event = stats._capture_from_page(str(uuid4()), roster_snapshot(clan_attacks=clan_attacks))
                self.assertIs(event["isAttackerWin"], clan_attacks)
                self.assertEqual(event["winnerName"], CLAN)
                self.assertEqual(event["playedAt"], PLAYED_AT)
                self.assertEqual((event["attackers"], event["defenders"]), ([], []))
                self.assertIs(event["opponentAfk"], True)
                embed, attachment = stats.capture_post(event)
                self.assertIsNone(attachment)
                self.assertCountEqual(embed.description.partition("\n\n")[0].splitlines(), [
                    "Формат: до 8 на 8", PLAYED_AT, "Выебали за 3 мин", AFK_LABEL,
                ])
                attacker, defender = (CLAN, RIVAL) if clan_attacks else (RIVAL, CLAN)
                for heading, team, won in (
                    (ATTACK_HEADING, attacker, clan_attacks), (DEFENSE_HEADING, defender, not clan_attacks),
                ):
                    expected = section_prefix(heading, team, won) + "Состав не опубликован на сайте.\n```"
                    self.assertIn(expected, embed.description)
                self.assertEqual(embed.description.count(AFK_LABEL), 1)


class BestRosterTests(unittest.TestCase):
    def test_best_roster_preserves_site_order_and_strips_avatar_initials(self):
        players = stats._best_players_from_page(best_roster_snapshot())
        self.assertEqual(stats.BEST_PLAYERS_LIMIT, 6)
        self.assertEqual([player["name"] for player in players], ["Danil Triger", *[f"Player Rank {i}" for i in range(2, 7)]])
        first = {**players[0], "damage": players[0]["damage"].replace("\u00a0", " ")}
        self.assertEqual(first, {
            "name": "Danil Triger", "points": "67", "kills": "54", "deaths": "45", "kd": "1.20",
            "damage": "16 663", "winrate": "35.8%", "last_point": "27 сентября 2026 г.",
            "profile_url": "https://vzp-gta5rp.com/players/1/849034",
        })

    def test_empty_or_invalid_best_roster_is_reported_as_site_error(self):
        snapshot = best_roster_snapshot()
        bad_snapshots = {
            "missing table": None,
            "empty rows": {**snapshot, "rows": []},
            "missing column": {**snapshot, "columns": snapshot["columns"][:-1]},
            "incomplete row": {**snapshot, "rows": [{"cells": ["1"], "href": "/players/1/849034"}]},
        }
        for label, bad in bad_snapshots.items():
            with self.subTest(label=label), self.assertRaises(stats.VzpSiteError):
                stats._best_players_from_page(bad)

    def test_best_roster_embed_links_tab_and_shows_one_field_per_rank(self):
        players = stats._best_players_from_page(best_roster_snapshot())
        embed = stats.best_players_post(players)
        self.assertIsInstance(embed, discord.Embed)
        self.assertEqual(embed.url, BEST_ROSTER_URL)
        self.assertEqual(len(embed.fields), 6)
        for entry, field in zip(players, embed.fields):
            self.assertIn(entry["name"], field.name)
        first = embed.fields[0].value.replace("\u00a0", " ")
        for visible in ("67", "54", "45", "1.20", "16 663", "35.8%", "27 сентября 2026 г.", players[0]["profile_url"]):
            self.assertIn(visible, first)


class VzpNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_best_players_opens_best_tab_and_evaluates_roster_dom(self):
        page = Mock(url=BEST_ROSTER_URL, goto=AsyncMock(return_value=SimpleNamespace(ok=True, status=200)))
        heading = page.get_by_role.return_value
        heading.wait_for = AsyncMock()
        heading.evaluate = AsyncMock(return_value=best_roster_snapshot())
        site = stats.VzpSite(Mock())
        with patch.object(site, "_get_page", AsyncMock(return_value=page)):
            players = await site.best_players()
        self.assertEqual(stats.BEST_PATH, stats.FAMILY_PATH + "?roster=best")
        page.goto.assert_awaited_once_with(BEST_ROSTER_URL, wait_until="commit", timeout=24000)
        page.get_by_role.assert_any_call("heading", name="Состав семьи", exact=True)
        heading.evaluate.assert_awaited_once()
        self.assertEqual(heading.evaluate.await_args.args[0], stats.BEST_ROSTER_DOM)
        self.assertEqual(len(players), 6)
        self.assertEqual(players[0]["name"], "Danil Triger")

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


class CaptureMvpTests(unittest.TestCase):
    def test_mvp_prioritizes_damage_then_kills_deaths_hit_hs_then_site_order(self):
        more_kills = player("More_Kills", 100, 0, 1233, 50, 50)
        tied_damage = player("Tied_Damage", 11, 0, 1234, 50, 50)
        died = {**player("Died", 12, 0, 1234, 50, 50), "deaths": 1}
        low_hit = {**player("Low_Hit", 12, 0, 1234, "20%", "50%"), "deaths": 0}
        low_hs = {**player("Low_HS", 12, 0, 1234, "25.5%", "10%"), "deaths": 0}
        first = {**player("First_MVP", 12, 0, 1234, "25.5%", "12.5%"), "deaths": 0}
        second = {**player("Second_MVP", 12, 0, 1234, "25.5%", "12.5%"), "deaths": 0}
        mvp = stats._capture_mvp({
            "attackers": [more_kills, tied_damage, died, low_hit, low_hs],
            "defenders": [first, second],
        })
        self.assertIs(mvp.player, first)
        self.assertEqual((mvp.kills, mvp.damage), (12, 1234))
        with self.assertRaises(AttributeError):
            mvp.damage = 0

        reverse = stats._capture_mvp({"attackers": [second], "defenders": [first]})
        self.assertIs(reverse.player, second)

    def test_mvp_parses_formatted_integer_metrics(self):
        for raw in ("1 234", "1\u00a0234", "1,234"):
            with self.subTest(raw=raw):
                member = player("Formatted", raw, 0, raw, 0, 0)
                mvp = stats._capture_mvp({"attackers": [member], "defenders": []})
                self.assertIs(mvp.player, member)
                self.assertEqual((mvp.kills, mvp.damage), (1234, 1234))
                self.assertIs(type(mvp.kills), int)
                self.assertIs(type(mvp.damage), int)

    def test_mvp_is_absent_for_no_roster_zeroes_or_missing_metrics(self):
        for roster in (
            [], [player("Zero", "0", 0, 0, 0, 0)],
            [player("No_Data", "—", 0, "—", 0, 0)],
            [player("No_Kills", "—", 0, 200, 0, 0), player("No_Damage", 5, 0, "—", 0, 0)],
        ):
            with self.subTest(roster=roster):
                self.assertIsNone(stats._capture_mvp({"attackers": [], "defenders": roster}))


class CapturePostTests(unittest.TestCase):
    def test_legacy_card_uses_compact_sections_and_highlights_mvp_and_opposite_leader(self):
        embed, attachment = stats.capture_post(detail(str(uuid4())))
        self.assertIsNone(attachment)
        self.assertEqual(embed.title, "Стройка Alta")
        self.assertEqual(embed.color, discord.Color.orange())
        self.assertNotIn(AFK_LABEL, embed.description)
        self.assertCountEqual(embed.description.partition("\n\n")[0].splitlines(), [
            "Формат: до 5 на 5", "30.11.2026 22:51:32 → 30.11.2026 23:14:57",
        ])
        attack = section_prefix(ATTACK_HEADING, "Decepticons", False) + "ИГРОК"
        defense = section_prefix(DEFENSE_HEADING, CLAN, True) + "ИГРОК"
        self.assertIn(attack, embed.description)
        self.assertIn(defense, embed.description)
        self.assertLess(embed.description.index(attack), embed.description.index(defense))
        self.assertEqual(embed.description.count("Decepticons"), 1)
        self.assertEqual(embed.description.count(CLAN), 1)
        for label in OLD_REPORT_LABELS:
            self.assertNotIn(label, embed.description)
        self.assertEqual(colored_names(embed.description, MVP_NAME_COLOR), ["Lesha_Krug"])
        self.assertEqual(colored_names(embed.description, TEAM_LEADER_NAME_COLOR), ["Timur_Decepticonez"])
        self.assertEqual(embed.description.count("\x1b"), 12)
        plain = plain_table_text(embed.description)
        self.assertIn("ИГРОК K SHOTS DMG HIT% HS%", plain)
        self.assertIn("Timur_Decepticonez 0 63 97 22.2% 3.2%", plain)
        self.assertIn("Grisha_Decepticonov 0 0 0 0% 0%", plain)
        self.assertIn("Lesha_Krug 2 152 313 27% 6.6%", plain)

    def test_rosters_sort_by_deaths_hit_and_hs_on_equal_damage_and_kills(self):
        event = detail(str(uuid4()))
        event["playedAt"] = PLAYED_AT
        event["attackers"] = [
            {"charName": "Died_HighPct", "kills": "2", "deaths": "1", "damage": "500", "hitPercent": "50%", "hsPercent": "50%"},
            {"charName": "Alive_LowHit", "kills": "2", "deaths": "0", "damage": "500", "hitPercent": "20%", "hsPercent": "90%"},
            {"charName": "Alive_HighHit_LowHS", "kills": "2", "deaths": "0", "damage": "500", "hitPercent": "30.5%", "hsPercent": "10%"},
            {"charName": "Alive_Best", "kills": "2", "deaths": "0", "damage": "500", "hitPercent": "30.5%", "hsPercent": "15.2%"},
            {"charName": "Unknown_Deaths", "kills": "2", "deaths": "—", "damage": "500", "hitPercent": "99%", "hsPercent": "99%"},
        ]
        event["defenders"] = []
        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        tables = [block.splitlines() for block in re.findall(r"```ansi\n(.*?)\n```", strip_ansi(embed.description), re.DOTALL)]
        ordered = [row.split()[0] for row in tables[0][3:]]
        self.assertEqual(ordered, [
            "Alive_Best", "Alive_HighHit_LowHS", "Alive_LowHit", "Died_HighPct", "Unknown_Deaths",
        ])
        self.assertEqual(colored_names(embed.description, MVP_NAME_COLOR), ["Alive_Best"])

    def test_both_rosters_sort_damage_then_kills_then_site_order_without_editing_event(self):
        event = detail(str(uuid4()))
        unsorted = [
            ("Unknown", "99", "—"), ("First_Tie", "9", "1,234"), ("Small", "99", "90"),
            ("More_Kills", "12", "1\u00a0234"), ("Second_Tie", "9", "1 234"), ("Zero", 99, 0),
        ]
        event["attackers"] = [player(f"Atk_{name}", kills, 0, damage, 0, 0)
                              for name, kills, damage in [*unsorted, ("Highest", 1, "2 005")]]
        event["defenders"] = [player(f"Def_{name}", kills, 0, damage, 0, 0) for name, kills, damage in unsorted]
        original = deepcopy(event)

        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        self.assertEqual(event, original)
        tables = [block.splitlines() for block in re.findall(r"```ansi\n(.*?)\n```", strip_ansi(embed.description), re.DOTALL)]
        self.assertEqual([rows[:2] for rows in tables], [
            [f"{ATTACK_HEADING} - Decepticons", "ПОРАЖЕНИЕ"], [f"{DEFENSE_HEADING} - {CLAN}", "ПОБЕДА"],
        ])
        ordered_rows = [[row.split()[0] for row in rows[3:]] for rows in tables]
        ranks = ["More_Kills", "First_Tie", "Second_Tie", "Small", "Zero", "Unknown"]
        self.assertEqual(ordered_rows, [
            ["Atk_Highest", *[f"Atk_{rank}" for rank in ranks]],
            [f"Def_{rank}" for rank in ranks],
        ])
        self.assertEqual(colored_names(embed.description, MVP_NAME_COLOR), ["Atk_Highest"])
        self.assertEqual(colored_names(embed.description, TEAM_LEADER_NAME_COLOR), ["Def_More_Kills"])
        self.assertEqual(embed.description.count("\x1b"), 12)

    def test_team_leader_can_lack_kills_but_must_have_positive_known_damage(self):
        for with_mvp in (False, True):
            with self.subTest(with_mvp=with_mvp):
                event = detail(str(uuid4()))
                event["attackers"] = [player("Damage_Only", "—", 0, "1 100", 0, 0)]
                event["defenders"] = []
                if with_mvp:
                    event["attackers"].append(player("Eligible_MVP", 4, 0, 130, 0, 0))
                    event["defenders"] = [player("Zero_Damage", 0, 0, 0, 0, 0),
                                          player("Unknown_Damage", 0, 0, "—", 0, 0)]
                embed, attachment = stats.capture_post(event)
                self.assertIsNone(attachment)
                self.assertEqual(colored_names(embed.description, TEAM_LEADER_NAME_COLOR), ["Damage_Only"])
                self.assertEqual(colored_names(embed.description, MVP_NAME_COLOR), ["Eligible_MVP"] if with_mvp else [])

    def test_attacking_win_reverses_exact_colored_statuses(self):
        event = detail(str(uuid4()))
        event["isAttackerWin"] = True  # Статус определяется флагом, не старым полем winnerName.
        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        self.assertIn(section_prefix(ATTACK_HEADING, "Decepticons", True) + "ИГРОК", embed.description)
        self.assertIn(section_prefix(DEFENSE_HEADING, CLAN, False) + "ИГРОК", embed.description)
        self.assertEqual(embed.description.count(WIN_STATUS), 1)
        self.assertEqual(embed.description.count(LOSS_STATUS), 1)

    def test_team_heading_replaces_blank_names_and_sanitizes_ansi_and_backticks(self):
        event = detail(str(uuid4()))
        event.update(attackerName=" \x1b ", defenderName="Клан\x1b ```Север```")
        embed, attachment = stats.capture_post(event)
        self.assertIsNone(attachment)
        self.assertIn(section_prefix(ATTACK_HEADING, "—", False) + "ИГРОК", embed.description)
        self.assertIn(section_prefix(DEFENSE_HEADING, "Клан ′′′Север′′′", True) + "ИГРОК", embed.description)
        self.assertNotIn("```Север```", embed.description)
        self.assertEqual(embed.description.count("\x1b"), 12)

    def test_long_tables_keep_color_statuses_and_clean_sorted_txt(self):
        event = detail(str(uuid4()))
        event["attackers"].reverse()
        event["defenders"] = [player(f"Player_{i:03d}", 1, 10, 20, 30, 0) for i in range(180)]
        event["defenders"][-1]["damage"] = "90"
        embed, attachment = stats.capture_post(event)
        self.assertIsNotNone(attachment)
        try:
            report = attachment.fp.getvalue().decode("utf-8")
        finally:
            attachment.close()
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("во вложении", embed.description)
        self.assertIn(section_prefix(ATTACK_HEADING, "Decepticons", False) + "```", embed.description)
        self.assertIn(section_prefix(DEFENSE_HEADING, CLAN, True) + "```", embed.description)
        self.assertNotIn("ИГРОК", embed.description)
        attack_header = f"{ATTACK_HEADING} - Decepticons — ПОРАЖЕНИЕ\nИГРОК"
        defense_header = f"{DEFENSE_HEADING} - {CLAN} — ПОБЕДА\nИГРОК"
        self.assertLess(report.index(attack_header), report.index("Timur_Decepticonez"))
        self.assertLess(report.index("Grisha_Decepticonov"), report.index(defense_header))
        self.assertLess(report.index(defense_header), report.index("Player_179"))
        self.assertEqual(report.count("Decepticons"), 1)
        self.assertEqual(report.count(CLAN), 1)
        for label in OLD_REPORT_LABELS:
            self.assertNotIn(label, report)
        self.assertLess(report.index("Timur_Decepticonez"), report.index("Grisha_Decepticonov"))
        self.assertLess(report.index("Player_179"), report.index("Player_000"))
        self.assertLess(report.index("Player_000"), report.index("Player_001"))
        self.assertNotIn("\x1b", report)
        self.assertEqual(report.count("СЦИ"), 1)
        self.assertEqual(report.count("Player_179"), 1)
        self.assertIn("Timur_Decepticonez", report.partition("СЦИ")[2])
        self.assertEqual(embed.color, discord.Color.orange())
        self.assertEqual([field.name for field in embed.fields], [MVP_FIELD])
        field = embed.fields[0]
        self.assertEqual(colored_names(field.value, MVP_NAME_COLOR), ["Timur_Decepticonez"])
        self.assertNotIn(TEAM_LEADER_NAME_COLOR, field.value)
        self.assertIn("Убийств: **0** · Урон: **97**", field.value)


class BestRosterPublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_best_players_reuses_site_and_only_adds_nonce_for_auto(self):
        players = stats._best_players_from_page(best_roster_snapshot())
        site = SimpleNamespace(best_players=AsyncMock(return_value=players), close=AsyncMock())
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123), send=AsyncMock())
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        session = stats.VzpSiteSession()
        self.addAsyncCleanup(session.close)
        nonce = "vzp-best-20261207-14"
        with (
            patch.object(stats, "async_playwright", return_value=MagicMock()) as driver,
            patch.object(stats, "VzpSite", return_value=site),
        ):
            manual = await stats.send_best_players(client, STATS_CHANNEL_ID, guild_id=123, session=session)
            automatic = await stats.send_best_players(client, STATS_CHANNEL_ID, session=session, nonce=nonce)

        self.assertIs(manual, channel.send.return_value)
        self.assertIs(automatic, channel.send.return_value)
        driver.assert_called_once_with()
        self.assertEqual(site.best_players.await_count, 2)
        client.get_channel.assert_any_call(STATS_CHANNEL_ID)
        manual_payload, auto_payload = [send.kwargs for send in channel.send.await_args_list]
        self.assertNotIn("nonce", manual_payload)
        self.assertEqual(auto_payload["nonce"], nonce)
        for payload in (manual_payload, auto_payload):
            self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
            self.assertEqual(payload["embed"].url, BEST_ROSTER_URL)
            self.assertEqual(len(payload["embed"].fields), 6)

    async def test_send_best_players_rejects_another_guild_before_opening_site(self):
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123), send=AsyncMock())
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        with patch.object(stats, "async_playwright") as driver:
            with self.assertRaises(stats.VzpSiteError):
                await stats.send_best_players(client, STATS_CHANNEL_ID, guild_id=987)
        driver.assert_not_called()
        channel.send.assert_not_awaited()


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

    async def test_pending_capture_is_sent_only_after_result_and_date_arrive(self):
        pending = str(uuid4())
        self.site.history.return_value = [match(pending, None)]
        await self.publisher.poll(self.site, self.publish)
        self.site.capture.assert_not_awaited()

        self.site.history.return_value = [match(pending, False)]
        self.site.capture.side_effect = None
        for absent in ("isAttackerWin", "endedAt"):
            with self.subTest(absent=absent):
                self.site.capture.return_value = {**detail(pending), absent: None}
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

    def assert_mvp_reply(self, sent, *, capture_id, report, name, kills, damage):
        self.assertEqual(sent.args, (
            f"{MVP_LABEL}\n```ansi\n{MVP_NAME_COLOR}{name}{ANSI_RESET}\n```\n"
            f"Убийств: **{kills}** · Урон: **{damage}**",
        ))
        self.assertNotIn("embed", sent.kwargs)
        self.assertIs(sent.kwargs["reference"], report.to_reference.return_value)
        self.assertEqual(sent.kwargs["nonce"], f"vzp-mvp-{capture_id.replace('-', '')[:16]}")
        self.assertEqual(sent.kwargs["allowed_mentions"].to_dict(), {"parse": []})

    async def test_worker_sends_report_without_mentions_then_mvp_reply(self):
        self.path.write_text("[]", encoding="utf-8")
        new = str(uuid4())
        self.site.history.return_value = [match(new)]
        report = fake_message()
        channel = Mock(spec=discord.TextChannel, send=AsyncMock(side_effect=[report, fake_message()]))
        client = SimpleNamespace(wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, True]),
                                 get_channel=Mock(return_value=None), fetch_channel=AsyncMock(return_value=channel))
        with patch.object(stats, "async_playwright", return_value=MagicMock()), \
                patch.object(stats, "VzpSite", return_value=self.site), patch.object(stats, "POLL_SECONDS", 0):
            await stats.watch_vzp_captures(client, STATS_CHANNEL_ID, self.path, self.log)
        client.fetch_channel.assert_awaited_once_with(STATS_CHANNEL_ID)
        primary, reply = channel.send.await_args_list
        self.assertEqual(primary.args, ())
        self.assertNotIn("content", primary.kwargs)
        self.assertEqual(primary.kwargs["embed"].title, "Стройка Alta")
        self.assertEqual(primary.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertEqual(primary.kwargs["nonce"], new.replace("-", "")[:24])
        self.assert_mvp_reply(reply, capture_id=new, report=report, name="Lesha_Krug", kills=2, damage=313)
        report.to_reference.assert_called_once_with(fail_if_not_exists=False)

    async def test_worker_posts_new_partial_captures_once_to_the_stats_channel(self):
        old, one_table, no_tables = (str(uuid4()) for _ in range(3))
        current = [match(no_tables, True), match(one_table), match(old), match(one_table)]
        self.site.history.side_effect = [[match(old)], current, current]
        events = {
            one_table: stats._capture_from_page(one_table, roster_snapshot(teams=(CLAN,))),
            no_tables: stats._capture_from_page(no_tables, roster_snapshot(clan_attacks=True)),
        }
        self.site.capture.side_effect = events.__getitem__
        report = fake_message()
        empty_report = fake_message()
        channel = Mock(spec=discord.TextChannel, send=AsyncMock(side_effect=[report, fake_message(), empty_report]))
        client = SimpleNamespace(
            wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, False, True]),
            get_channel=Mock(return_value=channel), fetch_channel=AsyncMock(),
        )
        with (
            patch.object(stats, "async_playwright", return_value=MagicMock()),
            patch.object(stats, "VzpSite", return_value=self.site),
            patch.object(stats.asyncio, "sleep", new_callable=AsyncMock),
        ):
            await stats.watch_vzp_captures(client, STATS_CHANNEL_ID, self.path, self.log)

        self.assertEqual(self.site.history.await_count, 3)
        self.assertEqual(self.site.capture.await_args_list, [call(one_table), call(no_tables)])
        self.assertEqual({lookup.args[0] for lookup in client.get_channel.call_args_list}, {STATS_CHANNEL_ID})
        partial, reply, empty = channel.send.await_args_list
        for capture_id, sent in ((one_table, partial), (no_tables, empty)):
            with self.subTest(capture_id=capture_id):
                payload = sent.kwargs
                self.assertEqual(payload["embed"].url, f"{stats.SITE_URL}/vzp/{capture_id}")
                self.assertEqual(payload["embed"].description.count(AFK_LABEL), 1)
                self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
                self.assertEqual(payload["nonce"], capture_id.replace("-", "")[:24])
        self.assert_mvp_reply(reply, capture_id=one_table, report=report, name=ROSTER_PLAYERS[CLAN], kills=1, damage=210)
        report.to_reference.assert_called_once_with(fail_if_not_exists=False)
        empty_report.to_reference.assert_not_called()
        empty_embed = empty.kwargs["embed"]
        self.assertIn(section_prefix(ATTACK_HEADING, CLAN, True), empty_embed.description)
        self.assertIn(section_prefix(DEFENSE_HEADING, RIVAL, False), empty_embed.description)
        self.assertEqual(empty_embed.description.count("\x1b"), 8)
        self.assertNotIn(MVP_FIELD, [field.name for field in empty_embed.fields])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), sorted([old, one_table, no_tables]))

    async def test_worker_retries_only_mvp_reply_with_original_winner_reference_and_nonce(self):
        self.path.write_text("[]", encoding="utf-8")
        capture_id = str(uuid4())
        self.site.history.return_value = [match(capture_id)]
        changed = detail(capture_id)
        changed["defenders"] = [player("Recalculated_Player", 18, 65, 9999, 35, 15)]
        self.site.capture.side_effect = [detail(capture_id), changed]
        report = fake_message()
        failure = discord.HTTPException(SimpleNamespace(status=503, reason="Unavailable"), "MVP reply failed")
        channel = Mock(spec=discord.TextChannel, send=AsyncMock(side_effect=[report, failure, fake_message()]))
        client = SimpleNamespace(
            wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, False, True]),
            get_channel=Mock(return_value=channel), fetch_channel=AsyncMock(),
        )
        with (
            patch.object(stats, "async_playwright", return_value=MagicMock()),
            patch.object(stats, "VzpSite", return_value=self.site),
            patch.object(stats.asyncio, "sleep", new_callable=AsyncMock),
        ):
            await stats.watch_vzp_captures(client, STATS_CHANNEL_ID, self.path, self.log)

        primary, failed, retried = channel.send.await_args_list
        self.assertEqual(primary.kwargs["embed"].url, f"{stats.SITE_URL}/vzp/{capture_id}")
        self.assertEqual(primary.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        for reply in (failed, retried):
            self.assert_mvp_reply(reply, capture_id=capture_id, report=report, name="Lesha_Krug", kills=2, damage=313)
        report.to_reference.assert_called_with(fail_if_not_exists=False)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [capture_id])

    async def test_worker_counts_poll_time_towards_the_minute_and_clamps_overrun(self):
        client = SimpleNamespace(
            wait_until_ready=AsyncMock(), is_closed=Mock(side_effect=[False, False, False, True]),
            get_channel=Mock(), fetch_channel=AsyncMock(),
        )
        session = stats.VzpSiteSession()
        # Опросы заняли 0, 7 и 65 секунд. Реальные часы и sleep не используются.
        clock = Mock(side_effect=[0.0, 0.0, 60.0, 67.0, 120.0, 185.0])
        timer = SimpleNamespace(get_running_loop=lambda: SimpleNamespace(time=clock),
                                sleep=AsyncMock(), TimeoutError=asyncio.TimeoutError)
        with (
            patch.object(stats, "async_playwright", return_value=MagicMock()),
            patch.object(stats, "VzpSite", return_value=self.site),
            patch.object(stats, "asyncio", timer),
        ):
            await stats.watch_vzp_captures(client, STATS_CHANNEL_ID, self.path, self.log, session=session)

        self.assertEqual(timer.sleep.await_args_list, [call(60), call(53), call(0)])
        self.assertEqual(self.site.history.await_count, 3)
        client.get_channel.assert_not_called()
        client.fetch_channel.assert_not_awaited()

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

    async def test_manual_test_uses_latest_completed_partial_capture_without_dedupe(self):
        pending, incomplete, latest, older = (str(uuid4()) for _ in range(4))
        self.site.history.return_value = [match(pending, None), match(incomplete), match(latest), match(older)]
        captures = {
            incomplete: {**detail(incomplete), "endedAt": None},
            latest: stats._capture_from_page(latest, roster_snapshot(teams=(CLAN,))),
            older: detail(older),
        }
        self.site.capture.side_effect = captures.__getitem__
        channel = Mock(spec=discord.TextChannel, guild=SimpleNamespace(id=123), send=AsyncMock(return_value=fake_message()))
        client = SimpleNamespace(get_channel=Mock(return_value=channel))
        with patch.object(stats, "async_playwright", return_value=MagicMock()), \
                patch.object(stats, "VzpSite", return_value=self.site):
            for _ in range(2):
                message = await stats.send_latest_capture_test(client, STATS_CHANNEL_ID, guild_id=123)
                self.assertIs(message, channel.send.return_value)
        self.assertEqual(self.site.capture.await_args_list, [call(incomplete), call(latest)] * 2)
        self.assertEqual(channel.send.await_count, 2)
        for sent in channel.send.await_args_list:
            payload = sent.kwargs
            self.assertEqual(payload["content"], "🧪 **Тестовая статистика ВЗП**")
            self.assertEqual(payload["embed"].url, f"{stats.SITE_URL}/vzp/{latest}")
            self.assertIn(AFK_LABEL, payload["embed"].description)
            self.assertEqual([field.name for field in payload["embed"].fields], [MVP_FIELD])
            field = payload["embed"].fields[0]
            self.assertEqual(colored_names(field.value, MVP_NAME_COLOR), [ROSTER_PLAYERS[CLAN]])
            self.assertNotIn(TEAM_LEADER_NAME_COLOR, field.value)
            self.assertIn("Убийств: **1** · Урон: **210**", field.value)
            self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})
            self.assertNotIn("nonce", payload)
        channel.send.return_value.to_reference.assert_not_called()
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
