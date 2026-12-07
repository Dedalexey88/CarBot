"""Загрузка «Истории каптов» ВЗП и публикация новых завершённых матчей."""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import UUID

import discord
from playwright.async_api import Browser, Error as BrowserError, Page, Playwright, async_playwright

SITE_URL = "https://vzp-gta5rp.com"
FAMILY_ID = 112217
PAGE_URL = f"{SITE_URL}/stats/families/{FAMILY_ID}"
HISTORY_PATH = f"/api/stats/organizations/{FAMILY_ID}/history?limit=20&offset=0"
POLL_SECONDS = 30


class VzpSiteError(Exception):
    """Сайт не вернул доступные данные капта."""


class VzpSite:
    """Читает те же JSON-данные, что и публичная страница, из её Chromium-сеанса."""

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
        page = await browser.new_page()
        try:
            response = await page.goto(PAGE_URL, wait_until="commit", timeout=18_000)
            if response is None or not response.ok or not page.url.startswith(f"{SITE_URL}/"):
                status = response.status if response else "нет ответа"
                raise VzpSiteError(f"страница семьи недоступна ({status})")
        except (Exception, asyncio.CancelledError):
            with suppress(BrowserError):
                await page.close()
            raise
        self.page = page
        return page

    async def _json(self, path: str) -> Any:
        page = await self._get_page()
        status, data = await asyncio.wait_for(page.evaluate(
            """async (url) => {
                const response = await fetch(url, {signal: AbortSignal.timeout(14000), redirect: 'error'});
                return [response.status, response.ok ? await response.json() : null];
            }""",
            SITE_URL + path,
        ), timeout=16)
        if not 200 <= status < 300:
            raise VzpSiteError(f"сайт вернул HTTP {status}: {path.split('?')[0]}")
        return data

    async def history(self) -> Any:
        return await self._json(HISTORY_PATH)

    async def capture(self, capture_id: str) -> Any:
        return await self._json(f"/api/events/{capture_id}")


def _completed_ids(history: Any) -> list[str]:
    if not isinstance(history, list):
        raise ValueError("неверный формат истории каптов")
    ids = []
    for entry in history:
        if not isinstance(entry, dict) or "isAttackerWin" not in entry:
            raise ValueError("неверная запись в истории каптов")
        if type(entry["isAttackerWin"]) is bool:
            capture_id = entry.get("eventId")
            if not isinstance(capture_id, str):
                raise ValueError("в истории каптов нет ID события")
            ids.append(str(UUID(capture_id)))
    return list(dict.fromkeys(ids))


def _site_date(value: str) -> str:
    # Оставляем часы и минуты карточки сайта, не переводим на пояс машины.
    if not isinstance(value, str):
        raise ValueError("в карточке капта нет даты")
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%d.%m.%Y %H:%M:%S")


def _name(value: str | None) -> str:
    return (" ".join(value.split()) if isinstance(value, str) else "") or "—"


def _table(players: list[dict[str, Any]]) -> str:
    rows = [["ИГРОК", "K", "SHOTS", "DMG", "HIT%", "HS%"]]
    for player in players:
        rows.append([
            _name(player["charName"]), str(player["kills"]), str(player["shots"]), str(player["damage"]),
            f"{player['hitPercent']:g}%", f"{player['hsPercent']:g}%",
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
    dates = f"{_site_date(event['startedAt'])} → {_site_date(event['endedAt'])}"
    escape = discord.utils.escape_markdown

    def summary(format_name: Callable[[str], str]) -> str:
        return "\n".join((
            result, f"Атака: {format_name(attacker)}", f"Защита: {format_name(defender)}",
            f"Макс. игроков: {event['maxPlayers']}", f"Победитель: {format_name(winner)}", dates,
        ))

    description = [summary(escape)]
    report = [f"{title}\n{summary(str)}"]
    for name, won, stats, players in (
        (attacker, attack_won, event["attackerStats"], event["attackers"]),
        (defender, not attack_won, event["defenderStats"], event["defenders"]),
    ):
        totals = f"Kills: {stats['kills']}\nDamage: {stats['damage']}\nHS: {stats['headshots']}"
        badge = "\nWINNER" if won else ""
        table = _table(players)
        code = table.replace("`", "′")
        description.append(f"**{escape(name)}**{badge}\n{totals}\n```\n{code}\n```")
        report.append(f"{name}{badge}\n{totals}\n{table}")

    body = "\n\n".join(description)
    attachment = None
    if len(body.encode("utf-16-le")) // 2 > 4096:
        body = f"{description[0]}\n\nПолная статистика обеих команд — во вложении."
        attachment = discord.File(io.BytesIO("\n\n".join(report).encode("utf-8")), filename="vzp-capture.txt")
    embed = discord.Embed(title=title[:128], description=body, url=PAGE_URL, color=discord.Color.blurple())
    return embed, attachment


async def _completed_capture(site: VzpSite, capture_id: str) -> dict[str, Any] | None:
    event = await site.capture(capture_id)
    if not isinstance(event, dict) or event.get("eventId") != capture_id:
        raise ValueError("сайт вернул данные другого капта или неполную карточку")
    if type(event.get("isAttackerWin")) is not bool or not event.get("endedAt"):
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
    async with async_playwright() as playwright:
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

    async with _open_site() as site:
        log(f"✅ ВЗП: опрос истории семьи {FAMILY_ID} каждые {POLL_SECONDS} секунд → канал {channel_id}.")
        loop = asyncio.get_running_loop()
        while not client.is_closed():
            started = loop.time()
            try:
                await publisher.poll(site, publish)
            except (BrowserError, VzpSiteError, asyncio.TimeoutError, OSError, ValueError,
                    KeyError, TypeError, discord.HTTPException) as exc:
                log(f"⚠️ Статистика ВЗП: {type(exc).__name__}: {exc}")
            await asyncio.sleep(max(0.0, POLL_SECONDS - (loop.time() - started)))
