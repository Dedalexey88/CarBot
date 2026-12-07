"""Загрузка «Истории каптов» ВЗП и публикация новых завершённых матчей."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import os
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import UUID

import discord
from playwright.async_api import Browser, Error as BrowserError, Page, Playwright, async_playwright
from playwright.async_api import TimeoutError as BrowserTimeout

SITE_URL = "https://vzp-gta5rp.com"
FAMILY_ID = 112217
FAMILY_PATH = f"/families/{FAMILY_ID}"
POLL_SECONDS = 30
DRIVER_RETRY_SECONDS = 60
PENDING_LABELS = {"идёт", "идет", "в процессе"}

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

CAPTURE_DOM = """heading => {
    const main = heading.closest('main');
    const rosters = Array.from(main.querySelectorAll('h2'))
        .find(h => h.textContent.trim() === 'Составы')?.closest('section');
    return {
        title: heading.innerText.trim(), text: main.innerText,
        tables: Array.from(rosters?.querySelectorAll('table') ?? [], table => ({
            columns: Array.from(table.querySelectorAll('thead th'), th => th.innerText.trim()),
            rows: Array.from(table.querySelectorAll('tbody tr'), tr => Array.from(tr.cells, td =>
                (td.querySelector('a[href^="/players/"]')?.textContent ?? td.innerText).trim())),
        })),
    };
}"""


class VzpSiteError(Exception):
    """Сайт или окружение не позволяют загрузить статистику капта."""


class VzpDriverStartError(VzpSiteError):
    """Драйвер Playwright завершился до подключения браузера."""


class VzpSite:
    """Читает историю семьи и карточки каптов в Chromium."""

    def __init__(self, playwright: Playwright):
        self.playwright = playwright
        self.browser: Browser | None = None
        self.page: Page | None = None

    async def _get_page(self) -> Page:
        if self.page is not None and not self.page.is_closed():
            return self.page
        browser = self.browser
        if browser is None or not browser.is_connected():
            for channel in ("chrome", "msedge", None):
                try:
                    browser = await self.playwright.chromium.launch(channel=channel, timeout=15_000)
                    break
                except BrowserError as exc:
                    if channel is None:
                        raise VzpSiteError(
                            "не удалось запустить браузер: нужен Chrome, Edge или `python -m playwright install chromium`"
                        ) from exc
            self.browser = browser
        self.page = await browser.new_page()
        return self.page

    async def _navigate(self, path: str) -> Page:
        page = await self._get_page()
        try:
            response = await page.goto(SITE_URL + path, wait_until="commit", timeout=24_000)
        except BrowserError as exc:
            raise VzpSiteError(f"не удалось открыть страницу ВЗП ({path})") from exc
        if response is None or not response.ok:
            status = f"HTTP {response.status}" if response else "нет ответа"
            raise VzpSiteError(f"сайт ВЗП вернул {status} для {path}")
        if page.url.rstrip("/") != SITE_URL + path:
            raise VzpSiteError(f"сайт ВЗП перенаправил запрос вместо страницы {path}")
        return page

    async def history(self) -> list[dict[str, Any]]:
        page = await self._navigate(FAMILY_PATH)
        try:
            snapshot = await page.get_by_role("heading", name="История каптов", exact=True).evaluate(
                HISTORY_DOM, timeout=12_000,
            )
        except BrowserTimeout as exc:
            raise VzpSiteError("на странице семьи не появился раздел «История каптов»") from exc
        return _history_from_page(snapshot)

    async def capture(self, capture_id: str) -> dict[str, Any]:
        capture_id = str(UUID(capture_id))
        page = await self._navigate(f"/vzp/{capture_id}")
        # Страница может дорисовать составы после появления заголовка капта.
        with suppress(BrowserTimeout):
            await page.get_by_role("heading", name="Составы", exact=True).wait_for(timeout=12_000)
        try:
            snapshot = await page.locator("main h1").first.evaluate(CAPTURE_DOM, timeout=12_000)
        except BrowserTimeout as exc:
            raise VzpSiteError("не появилась публичная карточка капта") from exc
        return _capture_from_page(capture_id, snapshot)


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
    tables = snapshot["tables"]
    if tables and len(tables) != 2:
        raise VzpSiteError("на сайте не загрузились таблицы обеих команд")
    attackers, defenders = map(_players_from_table, tables) if tables else ([], [])
    return {
        "eventId": capture_id, "pointName": snapshot["title"], "isAttackerWin": attack_won,
        "attackerName": attacker, "defenderName": defender, "winnerName": attacker if attack_won else defender,
        "playedAt": played_at,
        "format": next((line for line in summary if line.startswith("Формат:")), None),
        "duration": next((line for line in summary if line.startswith("Длительность:")), None),
        "attackerStats": attack_stats, "defenderStats": defense_stats,
        "attackers": attackers, "defenders": defenders,
    }


def _site_date(value: str) -> str:
    # Оставляем часы и минуты карточки сайта, не переводим на пояс машины.
    if not isinstance(value, str):
        raise ValueError("в карточке капта нет даты")
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M:%S")


def _name(value: str | None) -> str:
    return (" ".join(value.split()) if isinstance(value, str) else "") or "—"


def _table(players: list[dict[str, Any]], *, current_site: bool = False) -> str:
    third_column, third_field = ("D", "deaths") if current_site else ("SHOTS", "shots")
    rows = [["ИГРОК", "K", third_column, "DMG", "HIT%", "HS%"]]

    def percent(value: Any) -> str:
        return f"{value:g}%" if isinstance(value, (int, float)) else str(value)

    for player in players:
        rows.append([
            _name(player["charName"]), str(player["kills"]), str(player[third_field]), str(player["damage"]),
            percent(player["hitPercent"]), percent(player["hsPercent"]),
        ])
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join(
        "  ".join([row[0].ljust(widths[0]), *(cell.rjust(width) for cell, width in zip(row[1:], widths[1:]))])
        for row in rows
    )


def capture_post(event: dict[str, Any]) -> tuple[discord.Embed, discord.File | None]:
    """Одна карточка на капт; если таблицы не помещаются, полный отчёт — во вложении."""
    title = _name(event.get("pointName") or event.get("map"))
    attacker, defender = _name(event["attackerName"]), _name(event["defenderName"])
    attack_won = event["isAttackerWin"]
    result = "Победа атакующих" if attack_won else "Победа защитников"
    winner = _name(event["winnerName"] or (attacker if attack_won else defender))
    from_page = bool(event.get("playedAt"))
    dates = event["playedAt"] if from_page else f"{_site_date(event['startedAt'])} → {_site_date(event['endedAt'])}"
    mode = event.get("format") if from_page else f"Макс. игроков: {event['maxPlayers']}"
    escape = discord.utils.escape_markdown

    def summary(format_name: Callable[[str], str]) -> str:
        parts = [result, f"Атака: {format_name(attacker)}", f"Защита: {format_name(defender)}"]
        if mode:
            parts.append(mode)
        parts.extend((f"Победитель: {format_name(winner)}", dates))
        if duration := event.get("duration"):
            parts.append(duration)
        return "\n".join(parts)

    description = [summary(escape)]
    report = [f"{title}\n{summary(str)}"]
    for name, won, stats, players in (
        (attacker, attack_won, event["attackerStats"], event["attackers"]),
        (defender, not attack_won, event["defenderStats"], event["defenders"]),
    ):
        totals = f"Kills: {stats['kills']}\nDamage: {stats['damage']}"
        if from_page:
            totals += f"\nHIT%: {stats['hitPercent']}\nHS%: {stats['hsPercent']}"
        else:
            totals += f"\nHS: {stats['headshots']}"
        badge = "\nWINNER" if won else ""
        table = _table(players, current_site=from_page) if players else "Состав не опубликован на сайте."
        code = table.replace("`", "′")
        description.append(f"**{escape(name)}**{badge}\n{totals}\n```\n{code}\n```")
        report.append(f"{name}{badge}\n{totals}\n{table}")

    body = "\n\n".join(description)
    attachment = None
    if len(body.encode("utf-16-le")) // 2 > 4096:
        body = f"{description[0]}\n\nПолная статистика обеих команд — во вложении."
        attachment = discord.File(io.BytesIO("\n\n".join(report).encode("utf-8")), filename="vzp-capture.txt")
    embed = discord.Embed(title=title[:128], description=body, url=f"{SITE_URL}/vzp/{event['eventId']}",
                          color=discord.Color.blurple())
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
            if site.browser is not None:
                with suppress(BrowserError):
                    await site.browser.close()


async def _stats_channel(client: discord.Client, channel_id: int) -> discord.abc.Messageable:
    channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
    if not isinstance(channel, discord.abc.Messageable):
        raise VzpSiteError(f"канал {channel_id} не поддерживает отправку сообщений")
    return channel


async def _send_capture(channel: discord.abc.Messageable, event: dict[str, Any], *,
                        test: bool = False) -> discord.Message:
    embed, attachment = capture_post(event)
    kwargs: dict[str, Any] = {"file": attachment} if attachment else {}
    if test:
        # Тест не использует nonce автооповещения и не отмечает капт опубликованным.
        kwargs["content"] = "🧪 **Тестовая статистика ВЗП**"
    else:
        kwargs["nonce"] = UUID(event["eventId"]).hex[:24]
    return await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none(), **kwargs)


async def send_latest_capture_test(client: discord.Client, channel_id: int, *,
                                   guild_id: int | None) -> discord.Message | None:
    channel = await _stats_channel(client, channel_id)
    if guild_id is None or getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        raise VzpSiteError("команда доступна только на сервере канала статистики ВЗП")
    async with _open_site() as site:
        for capture_id in _completed_ids(await site.history()):
            event = await _completed_capture(site, capture_id)
            if event is not None:
                return await _send_capture(channel, event, test=True)
    return None


async def watch_vzp_captures(client: discord.Client, channel_id: int, state_path: Path,
                             log: Callable[[str], None]) -> None:
    await client.wait_until_ready()
    publisher = CapturePublisher(state_path, log)

    async def publish(capture_id: str, event: dict[str, Any]) -> None:
        await _send_capture(await _stats_channel(client, channel_id), event)

    loop = asyncio.get_running_loop()
    while not client.is_closed():
        try:
            async with _open_site() as site:
                log(f"✅ ВЗП: опрос истории семьи {FAMILY_ID} каждые {POLL_SECONDS} секунд → канал {channel_id}.")
                while not client.is_closed():
                    started = loop.time()
                    try:
                        await publisher.poll(site, publish)
                    except (BrowserError, VzpSiteError, asyncio.TimeoutError, OSError, ValueError,
                            KeyError, TypeError, discord.HTTPException) as exc:
                        log(f"⚠️ Статистика ВЗП: {type(exc).__name__}: {exc}")
                    await asyncio.sleep(max(0.0, POLL_SECONDS - (loop.time() - started)))
        except VzpDriverStartError as exc:
            log(f"⚠️ Статистика ВЗП: {exc} ({exc.__cause__}). Повтор через {DRIVER_RETRY_SECONDS} сек.")
            await asyncio.sleep(DRIVER_RETRY_SECONDS)
        else:
            return
