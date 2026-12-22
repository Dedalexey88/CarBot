"""Загрузка «Истории каптов» ВЗП и публикация новых завершённых матчей."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import os
import re
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import urlsplit
from uuid import UUID

import discord
from playwright.async_api import Browser, Error as BrowserError, Page, Playwright, Route, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeout

SITE_URL = "https://vzp-gta5rp.com"
FAMILY_ID = 112217
FAMILY_NAME = "Clan Soprano"
FAMILY_PATH = f"/families/{FAMILY_ID}"
BEST_PATH = f"{FAMILY_PATH}?roster=best"
BEST_PLAYERS_LIMIT = 6
POLL_SECONDS = 60
DRIVER_RETRY_SECONDS = 60
# Обычный User-Agent настольного Chrome: nginx/Cloudflare может отдавать HTTP 403
# на HeadlessChrome или нестандартные заголовки.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
BROWSER_LOCALE = "ru-RU"
BROWSER_EXTRA_HEADERS = {
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}
BROWSER_LAUNCH_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
)
STEALTH_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""
PENDING_LABELS = {"идёт", "идет", "в процессе"}
MVP_LABEL = "СЦИ (Самый ценный игрок)"
# Discord ANSI: жирный цвет текста, без цветного фона.
MVP_NAME_COLOR = "\x1b[1;33m"
TEAM_LEADER_NAME_COLOR = "\x1b[1;35m"
WIN_COLOR = "\x1b[1;32m"
LOSS_COLOR = "\x1b[1;31m"
ANSI_RESET = "\x1b[0m"

# Сайт больше не отдаёт старый JSON API. Используем публичные ссылки и таблицы,
# привязываясь к заголовкам, а не к сгенерированным CSS-классам Next.js.
HISTORY_DOM = """heading => {
    const section = heading.closest('section');
    return section && {
        text: section.innerText,
        cards: Array.from(section.querySelectorAll('a[href^="/vzp/"]'), link => ({
            href: link.getAttribute('href'), text: link.parentElement.innerText,
        })),
    };
}"""

BEST_ROSTER_DOM = """(heading, limit) => {
    const table = heading.closest('section')?.querySelector('table');
    if (!table) return null;
    return {
        columns: Array.from(table.querySelectorAll('thead th'), th => th.innerText.trim()),
        rows: Array.from(table.querySelectorAll('tbody tr')).slice(0, limit).map(row => ({
            cells: Array.from(row.cells, cell => cell.innerText.trim()),
            href: row.querySelector('a[href^="/players/"]')?.getAttribute('href') ?? null,
        })),
    };
}"""

CAPTURE_DOM = """heading => {
    const main = heading.closest('main');
    const rosters = Array.from(main.querySelectorAll('h2'))
        .find(h => h.textContent.trim() === 'Составы')?.closest('section');
    return {
        title: heading.innerText.trim(), text: main.innerText,
        tables: Array.from(rosters?.querySelectorAll('table') ?? [], table => {
            const [team, badge] = (table.parentElement?.innerText ?? '').trim().split('\\n', 2).map(line => line.trim());
            return {
                team, side: badge === 'ATK' ? 'attacker' : badge === 'DEF' ? 'defender' : null,
                columns: Array.from(table.querySelectorAll('thead th'), th => th.innerText.trim()),
                rows: Array.from(table.querySelectorAll('tbody tr'), tr => Array.from(tr.cells, td =>
                    (td.querySelector('a[href^="/players/"]')?.textContent ?? td.innerText).trim())),
            };
        }),
    };
}"""


class VzpSiteError(Exception):
    """Сайт или окружение не позволяют загрузить статистику капта."""


class VzpDriverStartError(VzpSiteError):
    """Драйвер Playwright завершился до подключения браузера."""


class VzpBrowserCrash(VzpSiteError):
    """Chromium не удалось восстановить после падения вкладки или процесса."""


async def _route_page_request(route: Route) -> None:
    request = route.request
    # Статистике нужны документ, скрипты и стили, но не изображения и подгрузка других страниц.
    if request.resource_type in {"image", "media", "font"} or "next-router-prefetch" in request.headers:
        await route.abort()
    else:
        await route.continue_()


def _browser_proxy() -> dict[str, str] | None:
    raw = os.getenv("VZP_PROXY_URL", "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    if not parts.scheme or not parts.hostname:
        return {"server": raw}
    host = parts.hostname
    if ":" in host:
        host = f"[{host}]"
    server = f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")
    proxy: dict[str, str] = {"server": server}
    if parts.username:
        proxy["username"] = parts.username
    if parts.password:
        proxy["password"] = parts.password
    return proxy


class VzpSite:
    """Читает историю семьи и карточки каптов в Chromium."""

    def __init__(self, playwright: Playwright):
        self.playwright = playwright
        self.browser: Browser | None = None
        self.page: Page | None = None
        self._page_crashed = False

    def _mark_crash(self, page: Page) -> None:
        if page is self.page:
            self._page_crashed = True

    async def close(self) -> None:
        browser, self.browser = self.browser, None
        self.page = None
        self._page_crashed = False
        if browser is not None:
            with suppress(BrowserError):
                await browser.close()

    async def _get_page(self) -> Page:
        if self._page_crashed:
            await self.close()
        browser = self.browser
        if browser is None or not browser.is_connected():
            launch_kwargs: dict[str, Any] = {
                "args": list(BROWSER_LAUNCH_ARGS),
                "timeout": 15_000,
            }
            if proxy := _browser_proxy():
                launch_kwargs["proxy"] = proxy
            for channel in ("chrome", "msedge", None):
                try:
                    browser = await self.playwright.chromium.launch(channel=channel, **launch_kwargs)
                    break
                except BrowserError as exc:
                    if channel is None:
                        detail = str(exc).split("\n", 1)[0]
                        raise VzpSiteError(f"не удалось запустить Chromium: {detail}") from exc
            self.browser = browser
            self.page = None
        if self.page is None or self.page.is_closed():
            self.page = await browser.new_page(
                user_agent=BROWSER_USER_AGENT,
                locale=BROWSER_LOCALE,
                extra_http_headers=BROWSER_EXTRA_HEADERS,
                viewport={"width": 1280, "height": 800},
            )
            add_init_script = getattr(self.page, "add_init_script", None)
            if callable(add_init_script):
                result = add_init_script(STEALTH_INIT_SCRIPT)
                if asyncio.iscoroutine(result):
                    await result
            self.page.on("crash", self._mark_crash)
            await self.page.route("**/*", _route_page_request)
        return self.page

    async def _navigate(self, path: str) -> Page:
        page = await self._get_page()
        response = await page.goto(SITE_URL + path, wait_until="commit", timeout=24_000)
        if response is not None and response.status == 403:
            # На некоторых серверах/IP защита может отдать 403 при первом запросе —
            # пробуем переоткрыть чистый браузер с новым профилем и повторить один раз.
            await self.close()
            page = await self._get_page()
            response = await page.goto(SITE_URL + path, wait_until="commit", timeout=24_000)
        if response is None or not response.ok:
            status = f"HTTP {response.status}" if response else "нет ответа"
            raise VzpSiteError(f"сайт ВЗП вернул {status} для {path}")
        if page.url.rstrip("/") != SITE_URL + path:
            raise VzpSiteError(f"сайт ВЗП перенаправил запрос вместо страницы {path}")
        return page

    async def _read_document(self, path: str, read: Callable[[Page], Awaitable[Any]]) -> Any:
        for attempt in (1, 2):
            action = "открыть"
            try:
                page = await self._navigate(path)
                action = "прочитать"
                return await read(page)
            except BrowserError as exc:
                detail = str(exc).split("\n", 1)[0]
                crashed = (self._page_crashed or "crashed" in detail.casefold()
                           or (self.browser is not None and not self.browser.is_connected()))
                if not crashed:
                    raise VzpSiteError(f"не удалось {action} страницу ВЗП ({path}): {detail}") from exc
                await self.close()
                if attempt == 2:
                    raise VzpBrowserCrash(f"Chromium упал при чтении {path}: {detail}") from exc

    async def history(self) -> list[dict[str, Any]]:
        async def read(page: Page) -> Any:
            return await page.get_by_role("heading", name="История каптов", exact=True).evaluate(
                HISTORY_DOM, timeout=12_000,
            )

        return _history_from_page(await self._read_document(FAMILY_PATH, read))

    async def best_players(self) -> list[dict[str, str | None]]:
        async def read(page: Page) -> Any:
            return await page.get_by_role("heading", name="Состав семьи", exact=True).evaluate(
                BEST_ROSTER_DOM, BEST_PLAYERS_LIMIT, timeout=12_000,
            )

        return _best_players_from_page(await self._read_document(BEST_PATH, read))

    async def capture(self, capture_id: str) -> dict[str, Any]:
        capture_id = str(UUID(capture_id))

        async def read(page: Page) -> Any:
            # Страница может дорисовать составы после появления заголовка капта.
            with suppress(BrowserTimeout):
                await page.get_by_role("heading", name="Составы", exact=True).wait_for(timeout=12_000)
            return await page.locator("main h1").first.evaluate(CAPTURE_DOM, timeout=12_000)

        return _capture_from_page(capture_id, await self._read_document(f"/vzp/{capture_id}", read))


def _best_players_from_page(snapshot: Any) -> list[dict[str, str | None]]:
    if (not isinstance(snapshot, dict) or not isinstance(columns := snapshot.get("columns"), list)
            or not isinstance(rows := snapshot.get("rows"), list)):
        raise VzpSiteError("не загрузилась таблица вкладки «Лучшие»")
    if not rows:
        raise VzpSiteError("во вкладке «Лучшие» пока нет игроков")
    fields = {"игрок": "name", "точки": "points", "убийства": "kills", "смерти": "deaths",
              "k/d": "kd", "урон": "damage", "винрейт": "winrate", "последняя точка": "last_point"}
    headers = {" ".join(text.replace("▼", "").replace("▲", "").split()).casefold(): index
               for index, text in enumerate(columns) if isinstance(text, str)}
    if not fields.keys() <= headers.keys():
        raise VzpSiteError("на сайте изменились столбцы таблицы лучших игроков")

    players: list[dict[str, str | None]] = []
    for row in rows[:BEST_PLAYERS_LIMIT]:
        cells = row.get("cells") if isinstance(row, dict) else None
        if not isinstance(cells, list) or len(cells) != len(columns) or not all(isinstance(cell, str) for cell in cells):
            raise VzpSiteError("не удалось прочитать строку рейтинга игроков")
        names = cells[headers["игрок"]].strip().splitlines()
        if not names:
            raise VzpSiteError("в строке рейтинга нет имени игрока")
        player: dict[str, str | None] = {field: cells[headers[label]].strip() or "—"
                                          for label, field in fields.items()}
        player["name"] = _name(names[-1])  # Первая строка ячейки — инициалы аватара.
        href = row.get("href")
        player["profile_url"] = (
            SITE_URL + href if isinstance(href, str) and re.fullmatch(r"/players/[0-9]+/[0-9]+", href) else None
        )
        players.append(player)
    return players


def _history_from_page(snapshot: Any) -> list[dict[str, Any]]:
    if not isinstance(snapshot, dict) or not isinstance(cards := snapshot.get("cards"), list):
        raise VzpSiteError("не удалось прочитать раздел «История каптов»")
    if not cards and "нет каптов" not in snapshot.get("text", "").casefold():
        raise VzpSiteError("в разделе «История каптов» нет ссылок на карточки")
    items = []
    for card in cards:
        capture_id = str(UUID(card["href"].removeprefix("/vzp/")))
        labels = {line.strip().casefold() for line in card["text"].splitlines()}
        completed = not (labels & PENDING_LABELS) and bool(labels & {"vs", "afk", "афк"})
        items.append({"eventId": capture_id, "completed": completed})
    return items


def _completed_ids(history: Any) -> list[str]:
    if not isinstance(history, list):
        raise ValueError("неверный формат истории каптов")
    ids = []
    for entry in history:
        if not isinstance(entry, dict) or type(entry.get("completed")) is not bool:
            raise ValueError("неверная запись в истории каптов")
        if entry["completed"]:
            capture_id = entry.get("eventId")
            if not isinstance(capture_id, str):
                raise ValueError("в истории каптов нет ID события")
            ids.append(str(UUID(capture_id)))
    return list(dict.fromkeys(ids))


def _team_from_lines(lines: list[str], side: str) -> tuple[str, dict[str, str]]:
    index = next((i for i, line in enumerate(lines) if line.casefold().startswith(f"{side} ·")), None)
    if index is None or index == 0:
        raise VzpSiteError(f"в карточке нет команды «{side}»")
    values = lines[index + 1:index + 9:2]
    labels = lines[index + 2:index + 9:2]
    stats = dict(zip((label.casefold() for label in labels), values))
    if not {"убийства", "урон", "hit%", "hs%"} <= stats.keys():
        raise VzpSiteError(f"в карточке нет итоговых показателей команды «{side}»")
    return lines[index - 1], {
        "kills": stats["убийства"], "damage": stats["урон"],
        "hitPercent": stats["hit%"], "hsPercent": stats["hs%"],
    }


def _players_from_table(table: dict[str, Any]) -> list[dict[str, str]]:
    field_names = {"игрок": "charName", "k": "kills", "d": "deaths", "урон": "damage",
                   "hit%": "hitPercent", "hs%": "hsPercent"}
    columns = [column.casefold() for column in table["columns"]]
    if not field_names.keys() <= set(columns):
        raise VzpSiteError("на сайте изменилась таблица состава команды")
    return [
        {field: row[columns.index(column)] for column, field in field_names.items()}
        for row in table["rows"] if len(row) == len(columns)
    ]


def _players_by_side(tables: list[dict[str, Any]], attacker: str, defender: str, *,
                     single_side: str) -> dict[str, list[dict[str, str]]]:
    sides = ("attacker", "defender")
    by_name = {_name(attacker).casefold(): "attacker", _name(defender).casefold(): "defender"}
    rosters: dict[str, list[dict[str, str]]] = {}
    unlabelled = []
    for table in tables:
        players = _players_from_table(table)
        side = table.get("side")
        if side not in sides:
            side = by_name.get(_name(table.get("team")).casefold())
        if side is None:
            unlabelled.append(players)
        else:
            rosters[side] = players

    remaining = [side for side in sides if side not in rosters]
    if len(remaining) == 2 and len(unlabelled) == 1:
        remaining = [single_side]
    rosters.update(zip(remaining, unlabelled))
    return rosters


def _capture_from_page(capture_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    lines = [line.strip() for line in snapshot["text"].splitlines() if line.strip()]
    # Не принимаем имена из таблиц или ленты убийств за заголовки итоговой карточки.
    summary_end = next((i for i, line in enumerate(lines) if line in {"Составы", "Лента убийств"}), len(lines))
    summary = lines[:summary_end]
    labels = {line.casefold() for line in summary}
    if labels & PENDING_LABELS:
        return {"eventId": capture_id, "isAttackerWin": None}
    if "победа атаки" in labels:
        attack_won = True
    elif "победа защиты" in labels:
        attack_won = False
    else:
        raise VzpSiteError("в карточке не найден результат капта")

    played_at = next((line for line in summary if line.endswith(" МСК")), None)
    if not played_at:
        raise VzpSiteError("в карточке не найдено время капта")
    attacker, attack_stats = _team_from_lines(summary, "атака")
    defender, defense_stats = _team_from_lines(summary, "защита")
    winner_side = "attacker" if attack_won else "defender"
    family_side = next((side for side, team in (("attacker", attacker), ("defender", defender))
                        if _name(team).casefold() == FAMILY_NAME.casefold()), None)
    # При AFK единственный состав без подписи принадлежит пришедшей стороне.
    single_side = winner_side if labels & {"afk", "афк"} else (family_side or winner_side)
    rosters = _players_by_side(snapshot.get("tables") or [], attacker, defender, single_side=single_side)
    attackers, defenders = rosters.get("attacker", []), rosters.get("defender", [])
    if family_side is None:
        opponent_afk = not attackers or not defenders
    else:
        opponent_afk = not rosters.get("defender" if family_side == "attacker" else "attacker")
    return {
        "eventId": capture_id, "pointName": snapshot["title"], "isAttackerWin": attack_won,
        "attackerName": attacker, "defenderName": defender, "winnerName": attacker if attack_won else defender,
        "playedAt": played_at,
        "format": next((line for line in summary if line.startswith("Формат:")), None),
        "duration": next((line for line in summary if line.startswith("Длительность:")), None),
        "attackerStats": attack_stats, "defenderStats": defense_stats,
        "attackers": attackers, "defenders": defenders, "opponentAfk": opponent_afk,
    }


def _site_date(value: str) -> str:
    # Оставляем часы и минуты карточки сайта, не переводим на пояс машины.
    if not isinstance(value, str):
        raise ValueError("в карточке капта нет даты")
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M:%S")


def _name(value: str | None) -> str:
    return (" ".join(value.split()) if isinstance(value, str) else "") or "—"


def best_players_post(players: list[dict[str, str | None]]) -> discord.Embed:
    top = players[:BEST_PLAYERS_LIMIT]
    embed = discord.Embed(
        title=f"🏆 Топ-{len(top)} игроков {FAMILY_NAME}",
        description="В порядке рейтинга на вкладке «Лучшие».",
        url=f"{SITE_URL}{BEST_PATH}", color=discord.Color.gold(),
        timestamp=dt.datetime.now(dt.timezone.utc),
    )
    escape = discord.utils.escape_markdown
    for rank, player in enumerate(top, 1):
        metrics = {key: escape(_name(player.get(key))[:80], ignore_links=False)
                   for key in ("points", "kills", "deaths", "kd", "damage", "winrate", "last_point")}
        value = (
            f"Точки: **{metrics['points']}** · Убийства: **{metrics['kills']}** · Смерти: **{metrics['deaths']}**\n"
            f"K/D: **{metrics['kd']}** · Урон: **{metrics['damage']}** · Винрейт: **{metrics['winrate']}**\n"
            f"Последняя точка: {metrics['last_point']}"
        )
        if profile := player.get("profile_url"):
            value += f" · [Профиль]({profile})"
        name = escape(_name(player.get("name"))[:100], ignore_links=False)
        embed.add_field(name=f"{rank}. {name}", value=value, inline=False)
    return embed


@dataclass(frozen=True, slots=True)
class _CaptureMvp:
    player: dict[str, Any]
    kills: int
    damage: int


def _metric_count(value: Any) -> int | None:
    if type(value) is int:
        return value if value >= 0 else None
    if type(value) is float:
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        digits = "".join(value.split())
        if re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", digits):
            return int(digits.replace(",", ""))
    return None


def _metric_percent(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if isinstance(value, str):
        cleaned = "".join(value.split()).removesuffix("%").replace(",", ".")
        if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cleaned):
            return float(cleaned)
    return None


def _player_rank(player: dict[str, Any]) -> tuple[int, int, tuple[int, int], float, float]:
    """Порядок сравнения игроков: урон -> убийства -> смерти (меньше лучше) -> HIT% -> HS%."""
    damage = _metric_count(player.get("damage"))
    kills = _metric_count(player.get("kills"))
    deaths = _metric_count(player.get("deaths"))
    hit_pct = _metric_percent(player.get("hitPercent"))
    hs_pct = _metric_percent(player.get("hsPercent"))
    # Неизвестное значение всегда хуже любого известного (включая 0).
    # Для смертей 0 (не умер) лучше, чем 1, 2 и т.д.
    deaths_rank = (1, -deaths) if deaths is not None else (0, 0)
    return (
        damage if damage is not None else -1,
        kills if kills is not None else -1,
        deaths_rank,
        hit_pct if hit_pct is not None else -1.0,
        hs_pct if hs_pct is not None else -1.0,
    )


def _damage_rank(player: dict[str, Any]) -> tuple[int, int, tuple[int, int], float, float]:
    return _player_rank(player)


def _capture_mvp(event: dict[str, Any]) -> _CaptureMvp | None:
    winner = None
    winner_rank = None
    for side in ("attackers", "defenders"):
        for player in event.get(side, []):
            rank = _player_rank(player)
            damage, kills = rank[0], rank[1]
            if damage < 0 or kills < 0 or not (kills or damage) or _name(player.get("charName")) == "—":
                continue
            if winner is None or rank > winner_rank:
                winner = _CaptureMvp(player, kills, damage)
                winner_rank = rank
    return winner


def _color_player_name(name: str, color: str) -> str:
    return f"{color}{name}{ANSI_RESET}"


def _mvp_section(mvp: _CaptureMvp) -> str:
    name = _name(mvp.player.get("charName")).replace("`", "′").replace("\x1b", "")[:128]
    name = discord.utils.escape_mentions(name)
    damage = f"{mvp.damage:,}".replace(",", " ")
    return f"```ansi\n{_color_player_name(name, MVP_NAME_COLOR)}\n```\nУбийств: **{mvp.kills}** · Урон: **{damage}**"


def _table(players: list[dict[str, Any]], *, current_site: bool = False,
           highlight: dict[str, Any] | None = None, team_leader: dict[str, Any] | None = None) -> str:
    third_column, third_field = ("D", "deaths") if current_site else ("SHOTS", "shots")
    rows = [["ИГРОК", "K", third_column, "DMG", "HIT%", "HS%"]]

    def percent(value: Any) -> str:
        return f"{value:g}%" if isinstance(value, (int, float)) else str(value)

    for player in players:
        cells = (
            _name(player["charName"]), str(player["kills"]), str(player[third_field]), str(player["damage"]),
            percent(player["hitPercent"]), percent(player["hsPercent"]),
        )
        rows.append([cell.replace("\x1b", "") for cell in cells])
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = []
    for index, row in enumerate(rows):
        name = row[0]
        if index and players[index - 1] is highlight:
            name = _color_player_name(name, MVP_NAME_COLOR)
        elif index and players[index - 1] is team_leader:
            name = _color_player_name(name, TEAM_LEADER_NAME_COLOR)
        padded_name = name + " " * (widths[0] - len(row[0]))
        lines.append("  ".join([padded_name, *(cell.rjust(width) for cell, width in zip(row[1:], widths[1:]))]))
    return "\n".join(lines)


def capture_post(event: dict[str, Any], *, show_mvp: bool = False) -> tuple[discord.Embed, discord.File | None]:
    """Карточка капта; длинные таблицы остаются во вложении."""
    mvp = _capture_mvp(event)
    title = _name(event.get("pointName") or event.get("map"))
    attack_won = event["isAttackerWin"]
    from_page = bool(event.get("playedAt"))
    if from_page:
        dates = event["playedAt"]
        mode = event.get("format")
    else:
        dates = f"{_site_date(event['startedAt'])} → {_site_date(event['endedAt'])}"
        size = event["maxPlayers"]
        mode = f"Формат: до {size} на {size}"

    details = [mode, dates]
    duration = (event.get("duration") or "").strip().removeprefix("Длительность:").strip()
    if duration:
        details.append(f"Выебали за {duration}")
    if event.get("opponentAfk"):
        details.append("Команда соперников — АФК")
    summary = "\n".join(line for line in details if line)
    description = [discord.utils.escape_markdown(summary)]
    report = [f"{title}\n{summary}"]
    outcomes = []
    for side, clan, won, players in (
        ("⚔️ АТАКА", event.get("attackerName"), attack_won, event["attackers"]),
        ("🛡️ ЗАЩИТА", event.get("defenderName"), not attack_won, event["defenders"]),
    ):
        outcome, outcome_color = ("ПОБЕДА", WIN_COLOR) if won else ("ПОРАЖЕНИЕ", LOSS_COLOR)
        clan_name = _name(clan).replace("\x1b", "").strip() or "—"
        label = f"{side} - {clan_name}"
        code_label = label.replace("`", "′")
        heading = (
            f"```ansi\n{outcome_color}{code_label}{ANSI_RESET}\n"
            f"{outcome_color}{outcome}{ANSI_RESET}"
        )
        outcomes.append(f"{heading}\n```")
        players = sorted(players, key=_damage_rank, reverse=True)
        table = _table(players, current_site=from_page) if players else "Состав не опубликован на сайте."
        team_leader = next(
            (player for player in players if (_metric_count(player.get("damage")) or 0) > 0
             and _name(player.get("charName")) != "—"),
            None,
        )
        highlight = mvp.player if mvp and any(player is mvp.player for player in players) else None
        code = table
        if highlight is not None or team_leader is not None:
            code = _table(players, current_site=from_page, highlight=highlight, team_leader=team_leader)
        code = code.replace("`", "′")
        description.append(f"{heading}\n{code}\n```")
        report.append(f"{label} — {outcome}\n{table}")

    body = "\n\n".join(description)
    attachment = None
    if len(body.encode("utf-16-le")) // 2 > 4096:
        body = "\n\n".join([description[0], *outcomes, "Полная статистика обеих команд — во вложении."])
        if mvp is not None:
            player_name = _name(mvp.player["charName"]).replace("\x1b", "")
            report.append(f"{MVP_LABEL}: {player_name}\nУбийств: {mvp.kills} · Урон: {mvp.damage}")
        attachment = discord.File(io.BytesIO("\n\n".join(report).encode("utf-8")), filename="vzp-capture.txt")
    embed = discord.Embed(title=title[:128], description=body, url=f"{SITE_URL}/vzp/{event['eventId']}",
                          color=discord.Color.orange() if mvp is not None else discord.Color.blurple())
    if mvp is not None and (show_mvp or attachment is not None):
        embed.add_field(name=f"🟠 {MVP_LABEL}", value=_mvp_section(mvp), inline=False)
    return embed, attachment


async def _completed_capture(site: VzpSite, capture_id: str) -> dict[str, Any] | None:
    event = await site.capture(capture_id)
    if not isinstance(event, dict) or event.get("eventId") != capture_id:
        raise ValueError("сайт вернул данные другого капта или неполную карточку")
    if type(event.get("isAttackerWin")) is not bool or not (event.get("playedAt") or event.get("endedAt")):
        return None
    return event


class CapturePublisher:
    def __init__(self, path: Path, log: Callable[[str], None]):
        self.path = path
        self.log = log
        self.seen: set[str] | None = None
        self.dirty = False

    def _load(self) -> set[str] | None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
            raise ValueError(f"неверный формат {self.path.name}")
        return set(payload)

    def _save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(sorted(self.seen)) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
        self.dirty = False

    async def poll(self, site: VzpSite, publish: Callable[[str, dict[str, Any]], Awaitable[None]]) -> None:
        if self.seen is None:
            self.seen = self._load()
        if self.dirty:
            self._save()
        ids = _completed_ids(await site.history())
        if self.seen is None:
            self.seen = set(ids)
            self.dirty = True
            self._save()
            self.log(f"✅ Статистика ВЗП: сохранена начальная история ({len(self.seen)} каптов), без публикации архива.")
            return

        for capture_id in reversed(ids):  # сайт отдаёт сначала самые новые записи
            if capture_id in self.seen:
                continue
            try:
                event = await _completed_capture(site, capture_id)
                if event is None:
                    continue
                await publish(capture_id, event)
            except VzpBrowserCrash:
                raise
            except (VzpSiteError, ValueError, KeyError, TypeError) as exc:
                self.log(f"⚠️ Статистика ВЗП, капт {capture_id}: {exc}")
                continue
            self.seen.add(capture_id)
            self.dirty = True
            self._save()
            self.log(f"✅ Статистика ВЗП: опубликован капт {capture_id}.")


@asynccontextmanager
async def _open_site() -> AsyncIterator[VzpSite]:
    async with AsyncExitStack() as stack:
        try:
            playwright = await stack.enter_async_context(async_playwright())
        except Exception as exc:
            # Playwright can raise a plain Exception when its driver process exits.
            raise VzpDriverStartError(
                "не запустился драйвер Playwright; пересоберите Linux-контейнер с libatomic1 и Chromium"
            ) from exc
        site = VzpSite(playwright)
        try:
            yield site
        finally:
            await site.close()


class VzpSiteSession:
    """Один браузер на экземпляр бота; навигация по общей вкладке последовательная."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._stack = AsyncExitStack()
        self._site: VzpSite | None = None

    @asynccontextmanager
    async def use(self) -> AsyncIterator[VzpSite]:
        async with self._lock:
            if self._site is None:
                self._site = await self._stack.enter_async_context(_open_site())
            try:
                yield self._site
            except VzpBrowserCrash:
                # Если перезапуск Chromium не помог, следующий запрос получит и новый драйвер.
                with suppress(BrowserError):
                    await self._close()
                raise

    async def _close(self) -> None:
        self._site = None
        await self._stack.aclose()

    async def close(self) -> None:
        async with self._lock:
            await self._close()


bot_site_session = VzpSiteSession()


async def _stats_channel(client: discord.Client, channel_id: int) -> discord.abc.Messageable:
    channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
    if not isinstance(channel, discord.abc.Messageable):
        raise VzpSiteError(f"канал {channel_id} не поддерживает отправку сообщений")
    return channel


async def _send_capture(channel: discord.abc.Messageable, event: dict[str, Any], *,
                        test: bool = False) -> discord.Message:
    embed, attachment = capture_post(event, show_mvp=test)
    kwargs: dict[str, Any] = {"file": attachment} if attachment else {}
    if test:
        # Тест не использует nonce автооповещения и не отмечает капт опубликованным.
        kwargs["content"] = "🧪 **Тестовая статистика ВЗП**"
    else:
        kwargs["nonce"] = UUID(event["eventId"]).hex[:24]
    return await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def send_best_players(client: discord.Client, channel_id: int, *, guild_id: int | None = None,
                            session: VzpSiteSession | None = None, nonce: str | None = None) -> discord.Message:
    channel = await _stats_channel(client, channel_id)
    if guild_id is not None and getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        raise VzpSiteError("команда доступна только на сервере канала статистики ВЗП")
    async with (session.use() if session is not None else _open_site()) as site:
        players = await site.best_players()
    kwargs = {"nonce": nonce} if nonce is not None else {}
    return await channel.send(embed=best_players_post(players), allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def send_latest_capture_test(client: discord.Client, channel_id: int, *, guild_id: int | None,
                                   session: VzpSiteSession | None = None) -> discord.Message | None:
    channel = await _stats_channel(client, channel_id)
    if guild_id is None or getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        raise VzpSiteError("команда доступна только на сервере канала статистики ВЗП")
    async with (session.use() if session is not None else _open_site()) as site:
        for capture_id in _completed_ids(await site.history()):
            event = await _completed_capture(site, capture_id)
            if event is not None:
                break
        else:
            return None
    return await _send_capture(channel, event, test=True)


async def watch_vzp_captures(client: discord.Client, channel_id: int, state_path: Path,
                             log: Callable[[str], None], *, session: VzpSiteSession | None = None) -> None:
    await client.wait_until_ready()
    publisher = CapturePublisher(state_path, log)
    session = session if session is not None else VzpSiteSession()
    pending_mvp: dict[str, tuple[discord.Message, str]] = {}

    async def publish(capture_id: str, event: dict[str, Any]) -> None:
        channel = await _stats_channel(client, channel_id)
        if capture_id not in pending_mvp:
            mvp = _capture_mvp(event)
            report = await _send_capture(channel, event)
            if mvp is None:
                return
            # Если уведомление не отправится, на следующем опросе повторим только его.
            pending_mvp[capture_id] = report, _mvp_section(mvp)

        report, section = pending_mvp[capture_id]
        await channel.send(
            f"{MVP_LABEL}\n{section}",
            reference=report.to_reference(fail_if_not_exists=False),
            nonce=f"vzp-mvp-{UUID(capture_id).hex[:16]}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        del pending_mvp[capture_id]

    loop = asyncio.get_running_loop()
    announced = False
    try:
        while not client.is_closed():
            started = loop.time()
            try:
                async with session.use() as site:
                    if not announced:
                        log(f"✅ ВЗП: опрос истории семьи {FAMILY_ID} каждые {POLL_SECONDS} секунд → канал {channel_id}.")
                        announced = True
                    await publisher.poll(site, publish)
            except VzpDriverStartError as exc:
                log(f"⚠️ Статистика ВЗП: {exc} ({exc.__cause__}). Повтор через {DRIVER_RETRY_SECONDS} сек.")
                await asyncio.sleep(DRIVER_RETRY_SECONDS)
                continue
            except (BrowserError, VzpSiteError, asyncio.TimeoutError, OSError, ValueError,
                    KeyError, TypeError, discord.HTTPException) as exc:
                log(f"⚠️ Статистика ВЗП: {type(exc).__name__}: {exc}")
            await asyncio.sleep(max(0.0, POLL_SECONDS - (loop.time() - started)))
    finally:
        await session.close()
