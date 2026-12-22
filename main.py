#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CarBot — Discord-бот учёта машин, контрактов, ВЗП и игровых оповещений.

Исправленная версия main.py. Ключевые отличия от исходника:
  * состояние машин сохраняется в JSON атомарно (дата аренды — ISO-строка);
  * таймеры аренды привязаны к «поколению» и не освобождают чужую аренду;
  * панель машин не превышает лимиты Discord (5 кнопок в ряд, до 25 компонентов);
  * ВЗП: сбор реакций с подтверждением и публикацией списка руководством;
  * фоновый цикл оповещений запускается один раз и не дублируется при реконнекте;
  * ошибки взаимодействий перехватываются и не «вешают» кнопки.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import math
import os
import sys
import uuid
from collections import Counter
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks
from discord.ui import Button, Modal, Select, TextInput, View

from vzp_recruitment import DEFAULT_VOICE_CHANNEL_ID, StartView as VzpStartView, VzpRecruitment, can_manage as vzp_can_manage

# ---------------------------------------------------------------------------
# Консоль и пути
# ---------------------------------------------------------------------------

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover - зависит от терминала
        pass

BASE_DIR = Path(__file__).resolve().parent
MOSCOW_TZ = ZoneInfo("Europe/Moscow")


def load_dotenv(path: Path) -> None:
    """Минимальный аналог python-dotenv: KEY=VALUE из .env, не перетирая окружение."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        print(f"⚠️ Не удалось прочитать {path.name}: {exc}", file=sys.stderr)
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_dotenv(BASE_DIR / ".env")

DEFAULT_CARS = [
    "Karin Rebel TS701VCA",
    "Benefactor Ml63 2010 ST530MFA",
    "Annis Jook Nizmo RS 2013 JZ738CKY",
    "Emperor IC-F 2012 BU363YHX",
    "Benefactor G-series 63 ASG 6x6 LY699IEB",
    "Vapid Bronzo Predator 2022 GC643UFN",
    "Karin Thunder 2021 SY108SFL",
    "Ubermacht 760I J70 2022",
]

CAR_PAGE_SIZE = 5  # 5 кнопок «взять» + 5 «освободить» + навигация
CAR_MAX_MINUTES = 120
CONTRACT_DURATION = 10 * 60
CONTRACT_NOTIFICATIONS = ((150, 7, 30), (300, 5, 0), (450, 2, 30))
CONTRACT_MIN_MEMBERS = 2
CONTRACT_MAX_MEMBERS = 3

CARS_FILE = Path(os.getenv("CARS_FILE") or (BASE_DIR / "cars_data.json"))


def env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit(f"❌ Переменная {name} должна содержать число (Discord ID), получено: {raw!r}") from exc
    if value < 0:
        raise SystemExit(f"❌ Переменная {name} не может быть отрицательной")
    return value


def env_role_ids(name: str) -> frozenset[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return frozenset()
    parts = [part.strip() for part in raw.split(",")]
    if any(not part.isascii() or not part.isdecimal() or int(part) == 0 for part in parts):
        raise SystemExit(f"❌ В {name} укажите числовые ID ролей через запятую.")
    return frozenset(map(int, parts))


GUILD_ID = env_int("GUILD_ID")
CONTRACT_CHANNEL_ID = env_int("CONTRACT_CHANNEL_ID", 1514230445825593424)
CAR_CHANNEL_ID = env_int("CAR_CHANNEL_ID", 1525982684281704599)
LOG_CHANNEL_ID = env_int("LOG_CHANNEL_ID")

# Каналы игровых событий. Можно переопределить через переменные окружения.
FRACTION = env_int("FRACTION", 1584940664494227538)  # Фракционное и семейное объявление
GW_CHANNEL_ID = env_int("GW_CHANNEL_ID", FRACTION)
STREETWARS_CHANNEL_ID = env_int("STREETWARS_CHANNEL_ID", 1544246587918782504)
CHR_CHANNEL_ID = env_int("CHR_CHANNEL_ID", 1544246587918782504)
DROP_CHANNEL_ID = env_int("DROP_CHANNEL_ID", FRACTION)
VZH_CHANNEL_ID = env_int("VZH_CHANNEL_ID", FRACTION)
OSTROV_CHANNEL_ID = env_int("OSTROV_CHANNEL_ID", FRACTION)

VZP_CHANNEL_ID = env_int("VZP_CHANNEL_ID", 0)
VZP_MAPS_CATEGORY_ID = 1523340894949081238
VZP_MANAGER_ROLE_IDS = env_role_ids("VZP_MANAGER_ROLE_IDS")
VZP_VOICE_CHANNEL_ID = env_int("VZP_VOICE_CHANNEL_ID", DEFAULT_VOICE_CHANNEL_ID)
VZP_STATS_CHANNEL_ID = env_int("VZP_STATS_CHANNEL_ID", 1563215036233682975)
VZP_CALL_CHANNEL_ID = env_int("VZP_CALL_CHANNEL_ID", 1580957993732677684)
VZP_CALL_ENABLED = False
VZP_RECRUITMENT_ENABLED = False
COLLECTION_CHANNELS = (VZP_CHANNEL_ID, CONTRACT_CHANNEL_ID)
for collection_id in COLLECTION_CHANNELS:
    if collection_id and (COLLECTION_CHANNELS.count(collection_id) > 1
                          or collection_id in (VZP_STATS_CHANNEL_ID, VZP_CALL_CHANNEL_ID, CAR_CHANNEL_ID)):
        raise SystemExit("❌ Для сборов ВЗП, контрактов, статистики, колов и машин укажите разные каналы.")


def log(message: str) -> None:
    print(message, flush=True)


# ---------------------------------------------------------------------------
# Время
# ---------------------------------------------------------------------------


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def now_msk() -> dt.datetime:
    return now_utc().astimezone(MOSCOW_TZ)


def fmt_msk(value: Optional[dt.datetime]) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=MOSCOW_TZ)
    return value.astimezone(MOSCOW_TZ).strftime("%d.%m.%Y %H:%M")


def parse_datetime(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    if isinstance(value, dt.datetime):
        result = value
    else:
        try:
            result = dt.datetime.fromisoformat(str(value).strip())
        except ValueError:
            return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=MOSCOW_TZ)
    return result


def minute_key(moment: Optional[dt.datetime] = None) -> str:
    moment = moment or now_msk()
    return moment.strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Хранилище машин
# ---------------------------------------------------------------------------

FREE = "Свободна"
BUSY = "Занята"


class CarStore:
    """Машины с сохранением на диск и безопасными таймерами аренды."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.cars: dict[str, dict[str, Any]] = {}
        self.on_expired: Optional[Callable[[str, dict[str, Any]], Any]] = None
        self._lock = asyncio.Lock()
        self._tokens: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    # --- загрузка / сохранение -------------------------------------------------
    def load(self) -> None:
        data: dict[str, Any] = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
                else:
                    log(f"⚠️ {self.path.name}: ожидался объект, получен {type(raw).__name__}. Использую значения по умолчанию.")
            except (OSError, json.JSONDecodeError) as exc:
                log(f"⚠️ Не удалось прочитать {self.path.name}: {exc}. Создаю новый файл.")
        if not data:
            data = {name: {"status": FREE, "user": None, "user_id": None, "end_time": None} for name in DEFAULT_CARS}

        cars: dict[str, dict[str, Any]] = {}
        for raw_name, record in data.items():
            name = str(raw_name).strip()
            if not name or not isinstance(record, dict):
                continue
            status = record.get("status")
            user_name = record.get("user") or None
            user_id = record.get("user_id")
            if not isinstance(user_id, int):
                user_id = None
            end_time = parse_datetime(record.get("end_time"))
            if status not in (FREE, BUSY):
                status = BUSY if (user_name or user_id) else FREE
            if status == BUSY and not (user_name or user_id):
                status = FREE
            if status == BUSY and end_time is None:
                # Аренда без срока не может истечь — освобождаем, чтобы не «висела».
                status, user_name, user_id = FREE, None, None
            cars[name] = {
                "status": status,
                "user": user_name,
                "user_id": user_id,
                "end_time": end_time,
            }
        self.cars = cars
        self.save()

    def _payload(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, data in self.cars.items():
            end_time = data.get("end_time")
            result[name] = {
                "status": data["status"],
                "user": data.get("user"),
                "user_id": data.get("user_id"),
                "end_time": end_time.isoformat() if isinstance(end_time, dt.datetime) else None,
            }
        return result

    def save(self) -> bool:
        """Атомарная запись: при сбое старый файл остаётся целым."""
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._payload(), ensure_ascii=False, indent=4), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except (OSError, TypeError, ValueError) as exc:
            log(f"❌ Ошибка сохранения {self.path.name}: {exc}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # --- состояние -------------------------------------------------------------
    def get(self, name: str) -> Optional[dict[str, Any]]:
        return self.cars.get(name)

    def is_busy(self, name: str) -> bool:
        data = self.cars.get(name)
        return bool(data and data["status"] == BUSY)

    def status_line(self, name: str) -> str:
        data = self.cars.get(name) or {"status": FREE}
        if data["status"] != BUSY:
            return f"🟢 **{name}**: {FREE}"
        owner = data.get("user") or "неизвестно"
        end_time = data.get("end_time")
        if not end_time:
            return f"🔴 **{name}**: {BUSY} (взял: {owner})"
        remaining = (end_time - now_utc()).total_seconds()
        if remaining > 0:
            minutes = int(remaining // 60)
            seconds = int(remaining % 60)
            return f"🔴 **{name}**: {BUSY} (взял: {owner}, осталось {minutes} мин {seconds} сек, до {fmt_msk(end_time)})"
        return f"🔴 **{name}**: {BUSY} (взял: {owner}) ⏰ ВРЕМЯ ВЫШЛО"

    def list_text(self) -> str:
        lines = ["**🚗 Список машин:**"]
        lines.extend(self.status_line(name) for name in self.cars)
        return "\n".join(lines)

    # --- аренда ----------------------------------------------------------------
    async def take(self, name: str, user: discord.abc.User, minutes: int) -> tuple[bool, str]:
        try:
            minutes = int(minutes)
        except (TypeError, ValueError):
            return False, "Время должно быть числом минут."
        if not 1 <= minutes <= CAR_MAX_MINUTES:
            return False, f"Время должно быть от 1 до {CAR_MAX_MINUTES} минут."

        async with self._lock:
            data = self.cars.get(name)
            if data is None:
                return False, f"Машина «{name}» не найдена."
            if data["status"] == BUSY:
                owner = data.get("user") or "другой участник"
                return False, f"Машина «{name}» уже занята ({owner})."
            end_time = now_utc() + dt.timedelta(minutes=minutes)
            data.update(status=BUSY, user=user.display_name, user_id=user.id, end_time=end_time)
            self.save()
            self._schedule(name)

        return True, (
            f"Машина «{name}» взята на {minutes} мин. "
            f"Освободится автоматически в {fmt_msk(end_time)} (МСК)."
        )

    async def release(
        self,
        name: str,
        *,
        user: Optional[discord.abc.User] = None,
        force: bool = False,
    ) -> tuple[bool, Any]:
        async with self._lock:
            data = self.cars.get(name)
            if data is None:
                return False, f"Машина «{name}» не найдена."
            if data["status"] != BUSY:
                return False, f"Машина «{name}» уже свободна."
            if not force:
                if user is None:
                    return False, "Не указан пользователь."
                owner_id = data.get("user_id")
                if owner_id is not None and owner_id != user.id:
                    return False, f"Эту машину взял {data.get('user') or 'другой участник'}, освободить может только он."
                if owner_id is None and data.get("user") != user.display_name:
                    return False, f"Эту машину взял {data.get('user') or 'другой участник'}, освободить может только он."
            record = dict(data)
            data.update(status=FREE, user=None, user_id=None, end_time=None)
            self._cancel_timer(name)
            self.save()
        return True, record

    # --- таймеры ---------------------------------------------------------------
    def _cancel_timer(self, name: str) -> None:
        self._tokens.pop(name, None)
        task = self._tasks.pop(name, None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _schedule(self, name: str) -> None:
        data = self.cars.get(name)
        if not data or data["status"] != BUSY or not data.get("end_time"):
            return
        self._cancel_timer(name)
        token = uuid.uuid4().hex
        self._tokens[name] = token
        delay = max(0.0, (data["end_time"] - now_utc()).total_seconds())
        self._tasks[name] = asyncio.create_task(self._expire(name, token, delay))

    async def _expire(self, name: str, token: str, delay: float) -> None:
        try:
            while True:
                await asyncio.sleep(max(0.0, delay))
                if self._tokens.get(name) != token:
                    return
                data = self.cars.get(name)
                if not data or data["status"] != BUSY:
                    return
                end_time = data.get("end_time")
                if end_time is None:
                    return
                left = (end_time - now_utc()).total_seconds()
                if left > 0:  # системное время/сон могли сдвинуть таймер
                    delay = left
                    continue
                break
        except asyncio.CancelledError:
            raise

        async with self._lock:
            if self._tokens.get(name) != token:
                return
            data = self.cars.get(name)
            if not data or data["status"] != BUSY:
                return
            record = dict(data)
            data.update(status=FREE, user=None, user_id=None, end_time=None)
            self._tokens.pop(name, None)
            self._tasks.pop(name, None)
            self.save()

        if self.on_expired is not None:
            try:
                await self.on_expired(name, record)
            except Exception as exc:  # уведомление не должно ломать таймер
                log(f"❌ Ошибка обработчика истечения аренды {name}: {type(exc).__name__}: {exc}")

    async def restore_timers(self) -> None:
        """Восстанавливает таймеры после перезапуска бота."""
        for name, data in list(self.cars.items()):
            if data["status"] != BUSY:
                continue
            end_time = data.get("end_time")
            if end_time is None or end_time <= now_utc():
                ok, record = await self.release(name, force=True)
                if ok and self.on_expired is not None:
                    try:
                        await self.on_expired(name, record)
                    except Exception as exc:
                        log(f"❌ Ошибка обработчика аренды {name}: {exc}")
            else:
                self._schedule(name)

    def cancel_all_timers(self) -> None:
        for name in list(self._tasks):
            self._cancel_timer(name)


# ---------------------------------------------------------------------------
# Discord-клиент и общие помощники
# ---------------------------------------------------------------------------

intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.voice_states = True
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

cars_store = CarStore(CARS_FILE)
cars_store.load()

GW_TIMES = [
    (8, 30), (8, 35), (10, 30), (10, 35), (12, 30), (12, 35),
    (14, 30), (14, 35), (16, 30), (16, 35), (18, 30), (18, 35),
    (20, 30), (20, 35), (22, 30), (22, 35), (0, 30), (0, 35),
    (2, 30), (2, 35), (4, 30), (4, 35), (6, 30), (6, 35),
]
CHR_TIMES = [(19, 40), (19, 45), (19, 50), (19, 55), (20, 0)]
DROP_TIMES = [
    (1, 45), (2, 0), (4, 45), (5, 0), (7, 45), (8, 0), (10, 45), (11, 0),
    (13, 45), (14, 0), (16, 45), (17, 0), (19, 45), (20, 0), (22, 45), (23, 0),
]
VZH_TIMES = [(18, 10), (18, 50), (19, 0)]
VZH_DAYS = {
    0: "Общий", 1: "Мафии", 2: "Банды", 3: "Общий", 4: "Мафии", 5: "Банды", 6: "Общий",
}
STREETWARS_DAYS = {
    0: {"day": "Понедельник", "graffiti": "№11", "file": "11.png"},
    3: {"day": "Четверг", "graffiti": "№38", "file": "38.png"},
    5: {"day": "Суббота", "graffiti": "№46", "file": "46.png"},
}

OSTROV_REMINDER_DAYS = {2: "Среда", 5: "Суббота"}
OSTROV_REMINDER_TIME = (20, 20)
OSTROV_EVENT_DAYS = {3: "Четверг", 6: "Воскресенье"}
OSTROV_EVENT_TIMES = [(20, 0), (20, 20), (20, 45), (21, 0)]

gw_data = {"enabled": False, "last_key": None}
streetwars_data = {"enabled": False, "last_key": None}
chr_data = {"enabled": False, "last_key": None}
drop_data = {"enabled": False, "last_key": None}
vzh_data = {"enabled": False, "last_key": None}
ostrov_data = {"enabled": False, "last_key": None}


async def respond(interaction: discord.Interaction, message: str, *, ephemeral: bool = True) -> None:
    """Ответ на взаимодействие с учётом уже отправленного ответа."""
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=ephemeral)
    else:
        await interaction.response.send_message(message, ephemeral=ephemeral)


class SafeView(View):
    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        log(f"❌ Ошибка кнопки: {type(error).__name__}: {error}")
        try:
            await respond(interaction, "❌ Не удалось выполнить действие. Попробуйте ещё раз.")
        except Exception:
            pass


class SafeModal(Modal):
    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log(f"❌ Ошибка формы: {type(error).__name__}: {error}")
        try:
            await respond(interaction, "❌ Не удалось обработать форму. Попробуйте ещё раз.")
        except Exception:
            pass


def short_name(name: str, limit: int = 20) -> str:
    return name if len(name) <= limit else name[: limit - 1] + "…"


def stable_id(name: str) -> str:
    return hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]


def clip_lines(lines: Iterable[str], limit: int = 1024) -> str:
    """Обрезает список строк так, чтобы значение поля embed помещалось в лимит."""
    lines = list(lines)
    if not lines:
        return "—"
    out: list[str] = []
    used = 0
    for line in lines:
        extra = len(line) + (1 if out else 0)
        if used + extra > limit - 40:
            break
        out.append(line)
        used += extra
    remaining = len(lines) - len(out)
    if remaining > 0:
        out.append(f"…и ещё {remaining}")
    return "\n".join(out) if out else (lines[0][: limit - 1] + "…")


# ---------------------------------------------------------------------------
# Логи и очистка каналов
# ---------------------------------------------------------------------------


async def send_log(message: str, embed: Optional[discord.Embed] = None) -> None:
    if not LOG_CHANNEL_ID:
        return
    channel = client.get_channel(LOG_CHANNEL_ID)
    if channel is None:
        return
    try:
        if embed is not None:
            await channel.send(message, embed=embed)
        else:
            await channel.send(message)
    except discord.HTTPException as exc:
        log(f"⚠️ Не удалось отправить лог: {exc}")


async def cleanup_channel(channel_id: int, keep_last: int = 10, exclude_ids: Optional[list[int]] = None) -> None:
    """Удаляет старые сообщения только самого бота, сохраняя последние keep_last."""
    exclude = set(exclude_ids or [])
    channel = client.get_channel(channel_id)
    if channel is None:
        return
    try:
        messages = [msg async for msg in channel.history(limit=50)]
        candidates = [
            msg for msg in messages
            if msg.id not in exclude and not msg.pinned and client.user and msg.author.id == client.user.id
            and (channel_id != CONTRACT_CHANNEL_ID or not is_contract_panel(msg))
        ]
        if len(candidates) <= keep_last:
            return
        candidates.sort(key=lambda m: (m.created_at, m.id))
        for msg in candidates[:-keep_last]:
            try:
                await msg.delete()
                await asyncio.sleep(0.3)
            except discord.HTTPException:
                pass
    except discord.HTTPException as exc:
        log(f"⚠️ Ошибка очистки канала {channel_id}: {exc}")


# ---------------------------------------------------------------------------
# Кнопки времени и панель машин
# ---------------------------------------------------------------------------


class TimeInputModal(SafeModal):
    def __init__(self, store: CarStore, car_name: str):
        super().__init__(title=f"Взять машину: {short_name(car_name, 30)}")
        self.store = store
        self.car_name = car_name
        self.time_input = TextInput(
            label=f"Время в минутах (1-{CAR_MAX_MINUTES})",
            placeholder=f"Введите число от 1 до {CAR_MAX_MINUTES}",
            min_length=1,
            max_length=3,
            required=True,
        )
        self.add_item(self.time_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            minutes = int(self.time_input.value.strip())
        except ValueError:
            await respond(interaction, "❌ Введите целое число минут.")
            return
        ok, message = await self.store.take(self.car_name, interaction.user, minutes)
        await respond(interaction, ("✅ " if ok else "❌ ") + message, ephemeral=not ok)
        if ok:
            await send_log(f"🚗 **{interaction.user.display_name}** взял **{self.car_name}** на {minutes} мин.")
            await update_car_panel()


class TimeButtonsView(SafeView):
    def __init__(self, store: CarStore, car_name: str):
        super().__init__(timeout=120)
        self.store = store
        self.car_name = car_name
        for index, minutes in enumerate((15, 30, 45, 60, 90, 120)):
            button = Button(
                label=f"{minutes} мин",
                style=discord.ButtonStyle.primary,
                row=index // 5,
                custom_id=f"cbt:{stable_id(car_name)}:{minutes}",
            )
            button.callback = partial(self._take, minutes=minutes)
            self.add_item(button)
        custom = Button(label="✏️ Своё время", style=discord.ButtonStyle.secondary, row=1,
                        custom_id=f"cbt:{stable_id(car_name)}:custom")
        custom.callback = self._custom
        self.add_item(custom)

    async def _custom(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TimeInputModal(self.store, self.car_name))

    async def _take(self, interaction: discord.Interaction, *, minutes: int) -> None:
        ok, message = await self.store.take(self.car_name, interaction.user, minutes)
        await respond(interaction, ("✅ " if ok else "❌ ") + message, ephemeral=not ok)
        if ok:
            await send_log(f"🚗 **{interaction.user.display_name}** взял **{self.car_name}** на {minutes} мин.")
            await update_car_panel()


class CarPanelView(SafeView):
    """Панель машин: 5 машин на страницу, ряды по 5 кнопок (лимит Discord соблюдён)."""

    def __init__(self, store: CarStore, page: int = 0):
        super().__init__(timeout=None)
        self.store = store
        names = list(store.cars)
        pages = max(1, math.ceil(len(names) / CAR_PAGE_SIZE))
        page = max(0, min(page, pages - 1))
        self.page = page
        self.pages = pages
        chunk = names[page * CAR_PAGE_SIZE: (page + 1) * CAR_PAGE_SIZE]

        for name in chunk:
            button = Button(
                label=f"🟢 {short_name(name)}",
                style=discord.ButtonStyle.success,
                row=0,
                custom_id=f"cp:t:{stable_id(name)}:{page}",
            )
            button.callback = partial(self._take, name=name)
            self.add_item(button)

        for name in chunk:
            button = Button(
                label=f"🔴 {short_name(name)}",
                style=discord.ButtonStyle.danger,
                row=1,
                custom_id=f"cp:f:{stable_id(name)}:{page}",
            )
            button.callback = partial(self._free, name=name)
            self.add_item(button)

        if pages > 1:
            prev = Button(label="◀", style=discord.ButtonStyle.secondary, row=2,
                          disabled=page == 0, custom_id=f"cp:p:{page}")
            prev.callback = partial(self._nav, page=page - 1)
            self.add_item(prev)

            counter = Button(label=f"{page + 1}/{pages}", style=discord.ButtonStyle.secondary,
                             row=2, disabled=True, custom_id=f"cp:n:{page}")
            self.add_item(counter)

            nxt = Button(label="▶", style=discord.ButtonStyle.secondary, row=2,
                         disabled=page >= pages - 1, custom_id=f"cp:x:{page}")
            nxt.callback = partial(self._nav, page=page + 1)
            self.add_item(nxt)

    def _text(self) -> str:
        text = (
            f"{self.store.list_text()}\n\n"
            f"**Кнопки:**\n"
            f"🟢 первая строка — взять машину\n"
            f"🔴 вторая строка — освободить машину"
        )
        if self.pages > 1:
            text += f"\n\n📄 Страница {self.page + 1}/{self.pages}"
        return text

    async def _take(self, interaction: discord.Interaction, *, name: str) -> None:
        data = self.store.get(name)
        if data is None:
            await respond(interaction, f"❌ Машина «{name}» больше не существует.")
            return
        if data["status"] == BUSY:
            await respond(interaction, f"❌ Машина «{name}» уже занята ({data.get('user') or 'другой участник'}).")
            return
        await interaction.response.send_message(
            f"🚗 **{name}**\nВыберите время (1-{CAR_MAX_MINUTES} мин):",
            view=TimeButtonsView(self.store, name),
            ephemeral=True,
        )

    async def _free(self, interaction: discord.Interaction, *, name: str) -> None:
        ok, message = await self.store.release(name, user=interaction.user)
        if not ok:
            await respond(interaction, f"❌ {message}")
            return
        await respond(interaction, f"✅ Машина «{name}» освобождена!", ephemeral=False)
        await send_log(f"✅ **{interaction.user.display_name}** освободил **{name}**")
        await update_car_panel()

    async def _nav(self, interaction: discord.Interaction, *, page: int) -> None:
        view = CarPanelView(self.store, page)
        await interaction.response.edit_message(content=view._text(), view=view)


panel_lock = asyncio.Lock()


async def update_car_panel() -> None:
    if not CAR_CHANNEL_ID:
        return
    async with panel_lock:
        channel = client.get_channel(CAR_CHANNEL_ID)
        if channel is None:
            log(f"❌ Канал машин не найден! ID: {CAR_CHANNEL_ID}")
            return
        view = CarPanelView(cars_store, 0)
        try:
            message = await channel.send(view._text(), view=view)
        except discord.HTTPException as exc:
            log(f"❌ Не удалось отправить панель машин: {exc}")
            return
        await cleanup_channel(CAR_CHANNEL_ID, keep_last=2, exclude_ids=[message.id])


async def handle_car_expired(name: str, record: dict[str, Any]) -> None:
    embed = discord.Embed(
        title="⏰ Машина автоматически освобождена",
        description=f"**{name}**",
        color=discord.Color.orange(),
    )
    embed.add_field(name="Кто брал", value=str(record.get("user") or "—"), inline=True)
    embed.set_footer(text=fmt_msk(now_utc()))
    await send_log(f"⏰ Время аренды **{name}** истекло — машина освобождена.", embed=embed)
    await update_car_panel()


cars_store.on_expired = handle_car_expired


# ---------------------------------------------------------------------------
# Контракты
# ---------------------------------------------------------------------------

CONTRACT_SUCCESS_TITLE = "✅ Контракт сформирован!"
CONTRACT_CLEANUP_INTERVAL = 60 * 60

contracts: dict[str, dict[str, Any]] = {}
contracts_lock = asyncio.Lock()


def contract_remaining_text(contract: dict[str, Any]) -> str:
    remaining = CONTRACT_DURATION - (now_utc() - contract["created_at"]).total_seconds()
    remaining = max(0, int(remaining))
    return f"{remaining // 60} мин {remaining % 60} сек"


def build_contract_embed(contract: dict[str, Any], *, status: str = "⏳ Набор участников") -> discord.Embed:
    members = contract["members"]
    member_lines = [
        f"• {item['name']} — {item.get('skill', 'Не указаны')}" for item in members.values()
    ]
    embed = discord.Embed(title="📋 Контракт", description=f"**{contract['name']}**", color=discord.Color.blue())
    embed.add_field(name="Создал", value=contract["author"], inline=True)
    embed.add_field(name="Статус", value=f"{status} ({len(members)}/{CONTRACT_MAX_MEMBERS})", inline=True)
    embed.add_field(name="Осталось времени", value=contract_remaining_text(contract), inline=True)
    embed.add_field(name="Минимум", value=f"{CONTRACT_MIN_MEMBERS} человека", inline=True)
    embed.add_field(
        name=f"👥 Участники ({len(members)} человек)",
        value=clip_lines(member_lines) if member_lines else "🔴 Нет участников",
        inline=False,
    )
    embed.set_footer(text="Нажмите кнопку ниже, чтобы записаться или отказаться")
    return embed


def build_contract_view(contract_id: str) -> View:
    view = View(timeout=None)
    view.add_item(ContractJoinButton(contract_id))
    view.add_item(CancelContractButton(contract_id))
    return view


async def create_contract(author: discord.abc.User, name: str) -> Optional[str]:
    name = name.strip()
    if not name:
        return None
    if len(name) > 100:
        name = name[:100]
    channel = client.get_channel(CONTRACT_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал контрактов не найден! ID: {CONTRACT_CHANNEL_ID}")
        return None

    contract_id = f"{author.id}-{uuid.uuid4().hex[:8]}"
    async with contracts_lock:
        contracts[contract_id] = {
            "id": contract_id,
            "name": name,
            "author": getattr(author, "display_name", str(author)),
            "author_id": author.id,
            "members": {},
            "created_at": now_utc(),
            "message_id": None,
            "notifications": [],
            "timer_task": None,
            "finished": False,
        }
        contract = contracts[contract_id]

    try:
        message = await channel.send(
            content="@Контракт @everyone",
            embed=build_contract_embed(contract),
            view=build_contract_view(contract_id),
        )
        contract["message_id"] = message.id
        contract["timer_task"] = asyncio.create_task(contract_timer(contract_id))
        return contract_id
    except discord.HTTPException as exc:
        log(f"❌ Не удалось отправить контракт: {exc}")
        return None
    finally:
        if contract["timer_task"] is None:
            async with contracts_lock:
                contracts.pop(contract_id, None)


async def update_contract_message(contract_id: str) -> None:
    contract = contracts.get(contract_id)
    if contract is None or contract.get("finished"):
        return
    channel = client.get_channel(CONTRACT_CHANNEL_ID)
    if channel is None:
        return
    embed = build_contract_embed(contract)
    view = build_contract_view(contract_id)
    message_id = contract.get("message_id")
    if message_id:
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(content="@Контракт @everyone", embed=embed, view=view)
            return
        except discord.HTTPException:
            contract["message_id"] = None
    async with contracts_lock:
        if contracts.get(contract_id) is not contract or contract.get("finished"):
            return
        try:
            message = await channel.send(content="@Контракт @everyone", embed=embed, view=view)
        except discord.HTTPException as exc:
            log(f"❌ Не удалось обновить контракт: {exc}")
            return
        contract["message_id"] = message.id


class SkillSelectView(SafeView):
    def __init__(self, contract_id: str):
        super().__init__(timeout=60)
        self.contract_id = contract_id
        self.select = Select(
            placeholder="Выберите уровень навыков",
            options=[
                discord.SelectOption(label="🔹 Слабые", value="weak", description="Базовый уровень"),
                discord.SelectOption(label="🔸 Средние", value="medium", description="Средний уровень"),
                discord.SelectOption(label="🔺 Сильные", value="strong", description="Высокий уровень"),
            ],
            min_values=1,
            max_values=1,
        )
        self.select.callback = self._select
        self.add_item(self.select)

    async def _select(self, interaction: discord.Interaction) -> None:
        contract = contracts.get(self.contract_id)
        if contract is None or contract.get("finished"):
            await respond(interaction, "❌ Контракт уже завершён!")
            return
        user_id = str(interaction.user.id)
        if user_id in contract["members"]:
            await respond(interaction, "❌ Вы уже записаны!")
            return
        if len(contract["members"]) >= CONTRACT_MAX_MEMBERS:
            await respond(interaction, "❌ Контракт уже укомплектован (3 человека)!")
            return
        skills = {"weak": "🔹 Слабые", "medium": "🔸 Средние", "strong": "🔺 Сильные"}
        skill = skills.get(self.select.values[0], "Не указаны")
        contract["members"][user_id] = {"name": interaction.user.display_name, "skill": skill}
        await respond(interaction, f"✅ Вы записались на контракт с навыками: **{skill}**!")
        await update_contract_message(self.contract_id)
        if len(contract["members"]) >= CONTRACT_MAX_MEMBERS:
            await finish_contract(self.contract_id)


class ContractJoinButton(Button):
    def __init__(self, contract_id: str):
        super().__init__(label="✅ Вступить на выполнение контракта", style=discord.ButtonStyle.success,
                         custom_id=f"contract_join_{contract_id}")
        self.contract_id = contract_id

    async def callback(self, interaction: discord.Interaction) -> None:
        contract = contracts.get(self.contract_id)
        if contract is None or contract.get("finished"):
            await respond(interaction, "❌ Контракт уже завершён или не существует!")
            return
        if str(interaction.user.id) in contract["members"]:
            await respond(interaction, "❌ Вы уже записаны на этот контракт!")
            return
        if len(contract["members"]) >= CONTRACT_MAX_MEMBERS:
            await respond(interaction, "❌ Контракт уже укомплектован!")
            return
        await interaction.response.send_message(
            "📝 **Выберите уровень ваших навыков:**",
            view=SkillSelectView(self.contract_id),
            ephemeral=True,
        )


class CancelContractButton(Button):
    def __init__(self, contract_id: str):
        super().__init__(label="❌ Отказаться от выполнения", style=discord.ButtonStyle.danger,
                         custom_id=f"cancel_contract_{contract_id}")
        self.contract_id = contract_id

    async def callback(self, interaction: discord.Interaction) -> None:
        contract = contracts.get(self.contract_id)
        if contract is None or contract.get("finished"):
            await respond(interaction, "❌ Контракт уже завершён!")
            return
        user_id = str(interaction.user.id)
        if user_id not in contract["members"]:
            await respond(interaction, "❌ Вы не записаны на этот контракт!")
            return
        del contract["members"][user_id]
        await respond(interaction, "❌ Вы отказались от выполнения контракта!")
        await update_contract_message(self.contract_id)


async def send_contract_notification(contract_id: str, minutes: int, seconds: int = 0) -> None:
    contract = contracts.get(contract_id)
    if contract is None or contract.get("finished"):
        return
    if len(contract["members"]) >= CONTRACT_MAX_MEMBERS:
        return
    channel = client.get_channel(CONTRACT_CHANNEL_ID)
    if channel is None:
        return
    needed = CONTRACT_MAX_MEMBERS - len(contract["members"])
    time_text = f"{minutes} мин {seconds} сек" if seconds else f"{minutes} минут"
    try:
        message = await channel.send(
            f"@Контракт @everyone\n⏰ **Осталось {time_text}!**\n"
            f"Скорее записывайтесь в контракт **{contract['name']}**!\n"
            f"Нужно ещё **{needed}** человек."
        )
    except discord.HTTPException as exc:
        log(f"⚠️ Не удалось отправить напоминание по контракту: {exc}")
        return
    contract["notifications"].append(message.id)


async def contract_timer(contract_id: str) -> None:
    try:
        for at, minutes, seconds in CONTRACT_NOTIFICATIONS:
            delay = at - (now_utc() - contracts[contract_id]["created_at"]).total_seconds()
            await asyncio.sleep(max(0.0, delay))
            await send_contract_notification(contract_id, minutes, seconds)
        delay = CONTRACT_DURATION - (now_utc() - contracts[contract_id]["created_at"]).total_seconds()
        await asyncio.sleep(max(0.0, delay))
        await finish_contract(contract_id, timed_out=True)
    except asyncio.CancelledError:
        raise
    except KeyError:
        return
    except Exception as exc:
        log(f"❌ Ошибка таймера контракта {contract_id}: {type(exc).__name__}: {exc}")


async def finish_contract(contract_id: str, *, timed_out: bool = False) -> None:
    async with contracts_lock:
        contract = contracts.get(contract_id)
        if contract is None or contract.get("finished"):
            return
        contract["finished"] = True

    task = contract.get("timer_task")
    if task is not None and task is not asyncio.current_task():
        task.cancel()

    try:
        channel = client.get_channel(CONTRACT_CHANNEL_ID)
        if channel is None:
            return

        message_ids = list(contract.get("notifications", []))
        if message_id := contract.get("message_id"):
            message_ids.append(message_id)
        for message_id in message_ids:
            try:
                msg = await channel.fetch_message(message_id)
                await msg.delete()
            except discord.HTTPException:
                pass

        members = contract["members"]
        if len(members) >= CONTRACT_MIN_MEMBERS:
            embed = discord.Embed(title=CONTRACT_SUCCESS_TITLE, description=f"**{contract['name']}**",
                                  color=discord.Color.green())
            embed.add_field(name="Создал", value=contract["author"], inline=True)
            lines = [f"**{item['name']}**\n  📊 Навыки: {item.get('skill', 'Не указаны')}" for item in members.values()]
            embed.add_field(name=f"👥 Участники ({len(members)} человек)",
                            value=clip_lines(lines), inline=False)
            embed.set_footer(text="Удачи в выполнении контракта! 🍀")
            await channel.send(content="@Контракт @everyone", embed=embed)
        else:
            lines = [f"• {item['name']}" for item in members.values()] or ["🔴 Никто не записался"]
            await channel.send(
                f"❌ **Сбор на контракт «{contract['name']}» провалился!**\n"
                f"**Создал:** {contract['author']}\n"
                f"**Записалось:** {len(members)} человек\n"
                f"**Список записавшихся:**\n{clip_lines(lines)}"
            )
    except discord.HTTPException as exc:
        log(f"⚠️ Не удалось опубликовать итог контракта: {exc}")
    finally:
        # Очистка пропускает также контракт, итог которого ещё публикуется.
        async with contracts_lock:
            contracts.pop(contract_id, None)


CONTRACT_START_BUTTON_ID = "carbot:contract:start"
CONTRACT_PANEL_FILE = BASE_DIR / "contract_panel_id.txt"


def is_contract_panel(message: discord.Message) -> bool:
    return any(
        getattr(button, "custom_id", None) == CONTRACT_START_BUTTON_ID
        for row in message.components for button in getattr(row, "children", ())
    )


async def create_contract_from_interaction(interaction: discord.Interaction, name: str) -> None:
    if not CONTRACT_CHANNEL_ID or interaction.channel_id != CONTRACT_CHANNEL_ID:
        await respond(interaction, f"❌ Сбор можно начать только в канале <#{CONTRACT_CHANNEL_ID}>.")
        return
    name = name.strip()[:100]
    if not name:
        await respond(interaction, "❌ Введите название контракта.")
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    if await create_contract(interaction.user, name) is None:
        await respond(interaction, "❌ Не удалось создать контракт (проверьте канал и права бота).")
        return
    await respond(interaction, f"✅ Контракт **{discord.utils.escape_markdown(name)}** успешно создан!")


class ContractStartModal(SafeModal):
    def __init__(self):
        super().__init__(title="Начать сбор на контракт", timeout=300)
        self.contract_name = TextInput(label="Название контракта", required=True, max_length=100)
        self.add_item(self.contract_name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await create_contract_from_interaction(interaction, self.contract_name.value)


class ContractStartView(SafeView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Начать сбор на контракт", style=discord.ButtonStyle.success,
                       custom_id=CONTRACT_START_BUTTON_ID, emoji="📋")
    async def start_contract(self, interaction: discord.Interaction, button: Button) -> None:
        if not CONTRACT_CHANNEL_ID or interaction.channel_id != CONTRACT_CHANNEL_ID:
            await respond(interaction, f"❌ Сбор можно начать только в канале <#{CONTRACT_CHANNEL_ID}>.")
            return
        await interaction.response.send_modal(ContractStartModal())


async def ensure_contract_panel(
    *, channel: Optional[discord.abc.Messageable] = None, require_history: bool = False,
) -> Optional[discord.Message]:
    """Возвращает существующую постоянную панель или публикует её."""
    if not CONTRACT_CHANNEL_ID or client.user is None:
        return None
    bot_id = client.user.id
    try:
        if channel is None:
            channel = client.get_channel(CONTRACT_CHANNEL_ID) or await client.fetch_channel(CONTRACT_CHANNEL_ID)
        if not isinstance(channel, discord.abc.Messageable):
            log(f"⚠️ Канал {CONTRACT_CHANNEL_ID} не поддерживает публикацию панели контрактов.")
            return None

        saved_id = None
        try:
            saved_id = int(CONTRACT_PANEL_FILE.read_text(encoding="ascii"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            log(f"⚠️ Не удалось прочитать ID панели контрактов: {exc}")

        panel = None
        if saved_id and saved_id > 0:
            try:
                message = await channel.fetch_message(saved_id)
                if message.author.id == bot_id and is_contract_panel(message):
                    panel = message
            except discord.NotFound:
                pass

        if panel is None:
            try:
                async for message in channel.history(limit=None):
                    if message.author.id == bot_id and is_contract_panel(message):
                        panel = message
                        break
            except discord.Forbidden:
                if require_history:
                    raise
                # При запуске панель можно опубликовать и без права читать историю.
        if panel is None:
            panel = await channel.send(
                "📋 **Сбор на контракт**\nНажмите кнопку и введите название контракта.",
                view=ContractStartView(), allowed_mentions=discord.AllowedMentions.none(),
            )
    except discord.HTTPException as exc:
        log(f"⚠️ Не удалось открыть панель контрактов в канале {CONTRACT_CHANNEL_ID}: {exc}")
        return None

    if saved_id != panel.id:
        try:
            tmp = CONTRACT_PANEL_FILE.with_suffix(".tmp")
            tmp.write_text(f"{panel.id}\n", encoding="ascii")
            tmp.replace(CONTRACT_PANEL_FILE)
        except OSError as exc:
            log(f"⚠️ Не удалось сохранить ID панели контрактов: {exc}")
    if not panel.pinned:
        try:
            await panel.pin(reason="Постоянная панель сбора на контракт CarBot")
        except discord.HTTPException as exc:
            log(f"⚠️ Панель контрактов доступна, но не закреплена: {exc}")
    return panel


async def cleanup_contract_channel() -> None:
    if not CONTRACT_CHANNEL_ID or client.user is None:
        return
    bot_id = client.user.id
    async with contracts_lock:
        if contracts:
            return
        try:
            channel = client.get_channel(CONTRACT_CHANNEL_ID) or await client.fetch_channel(CONTRACT_CHANNEL_ID)
            if not isinstance(channel, discord.TextChannel) or (GUILD_ID and channel.guild.id != GUILD_ID):
                log(f"⚠️ Очистка контрактов пропущена: {CONTRACT_CHANNEL_ID} должен быть текстовым каналом настроенного сервера.")
                return

            me = channel.guild.me
            permissions = channel.permissions_for(me) if me is not None else None
            if not (permissions and permissions.view_channel and permissions.read_message_history
                    and permissions.manage_messages):
                log(f"⚠️ Очистка контрактов пропущена: нет прав на чтение или удаление в {CONTRACT_CHANNEL_ID}.")
                return

            panel = await ensure_contract_panel(channel=channel, require_history=True)
            if panel is None:
                return

            latest_result_id = None
            panel_found = False
            # Discord возвращает историю от новых сообщений к старым. Без найденного
            # итога просматриваем её до конца, чтобы не принять старый итог за отсутствующий.
            async for message in channel.history(limit=None):
                if message.author.id != bot_id:
                    continue
                if message.id == panel.id and is_contract_panel(message):
                    panel_found = True
                if latest_result_id is None and any(embed.title == CONTRACT_SUCCESS_TITLE for embed in message.embeds):
                    latest_result_id = message.id
                if panel_found and latest_result_id is not None:
                    break

            if not panel_found:
                log(f"⚠️ Очистка контрактов пропущена: постоянная панель не подтверждена по истории {CONTRACT_CHANNEL_ID}.")
                return

            protected_ids = {panel.id, latest_result_id}
            await channel.purge(
                limit=None, check=lambda message: message.id not in protected_ids,
                reason="Плановая очистка канала контрактов CarBot",
            )
        except discord.HTTPException as exc:
            log(f"⚠️ Ошибка очистки контрактов в {CONTRACT_CHANNEL_ID}: {exc}")


async def contract_cleanup_loop() -> None:
    while not client.is_closed():
        await asyncio.sleep(CONTRACT_CLEANUP_INTERVAL)
        if client.is_closed():
            return
        try:
            await cleanup_contract_channel()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"❌ Ошибка в цикле очистки контрактов: {type(exc).__name__}: {exc}")


async def contract_message_handler(message: discord.Message) -> None:
    content = message.content.strip()
    prefix = None
    lowered = content.lower()
    if lowered.startswith("/contr"):
        prefix = content[:6]
    elif lowered.startswith("!контракт"):
        prefix = content[:9]
    if prefix is None:
        return
    name = content[len(prefix):].strip()
    if not name:
        return
    await create_contract(message.author, name)
    try:
        await message.delete()
    except discord.HTTPException:
        pass


# ---------------------------------------------------------------------------
# ВЗП
# ---------------------------------------------------------------------------


vzp_recruitment = VzpRecruitment(
    client, VZP_CHANNEL_ID if VZP_RECRUITMENT_ENABLED else 0, log,
    guild_id=GUILD_ID, manager_role_ids=VZP_MANAGER_ROLE_IDS, voice_channel_id=VZP_VOICE_CHANNEL_ID,
)


VZP_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VZP_CALL_SIDES = {"atk": "Атака", "def": "Деф"}
VZP_BUTTONS_PER_MESSAGE = 25


def _vzp_images(folder: Path) -> list[Path]:
    try:
        if folder.is_dir():
            return sorted(
                (path for path in folder.iterdir() if path.suffix.lower() in VZP_IMAGE_SUFFIXES and path.is_file()),
                key=lambda path: (path.name.casefold(), path.name),
            )
    except OSError as exc:
        log(f"❌ Не удалось прочитать папку {folder}: {exc}")
    return []


def get_vzp_maps() -> list[dict[str, str]]:
    return [{"name": path.stem, "path": str(path)} for path in _vzp_images(BASE_DIR / "vzp_maps")]


def get_vzp_calls(side: str) -> list[tuple[str, Path]]:
    if side not in VZP_CALL_SIDES:
        return []
    paths = _vzp_images(BASE_DIR / "vzp_maps" / side)
    names = Counter(path.stem.casefold() for path in paths)
    return [(path.name if names[path.stem.casefold()] > 1 else path.stem, path) for path in paths]


async def _send_vzp_image(interaction: discord.Interaction, file_path: Path, *, attachment_id: str | None,
                          title: str, footer: str, error_message: str, ephemeral: bool) -> None:
    # Подтверждаем клик до отправки изображения, которое весит несколько МБ.
    await interaction.response.defer(ephemeral=ephemeral, thinking=True)
    suffix = file_path.suffix.lower() or ".png"
    filename = f"{attachment_id}{suffix}"
    try:
        data = file_path.read_bytes()
    except OSError as exc:
        log(f"❌ Не удалось прочитать изображение {file_path.name}: {exc}")
        await interaction.edit_original_response(content=error_message)
        return
    file = discord.File(fp=io.BytesIO(data), filename=filename)
    embed = discord.Embed(title=short_name(title, 256), color=discord.Color.blue())
    embed.set_image(url=f"attachment://{filename}")
    embed.set_footer(text=footer)
    await interaction.edit_original_response(embed=embed, attachments=[file])


class VzpMapButton(Button):
    def __init__(self, map_name: str, file_path: str, *, row: int = 0):
        super().__init__(label=short_name(map_name, 80), style=discord.ButtonStyle.primary,
                         custom_id=f"vzp_map_{stable_id(file_path)}", row=row)
        self.map_name = map_name
        self.file_path = Path(file_path)

    async def callback(self, interaction: discord.Interaction) -> None:
        await _send_vzp_image(
            interaction, self.file_path, attachment_id=self.custom_id, title=f"🗺️ Карта: {self.map_name}",
            footer="VZP Карта", error_message=f"❌ Не удалось загрузить карту {self.map_name}.", ephemeral=True,
        )


class VzpMapsView(SafeView):
    def __init__(self, maps: list[dict[str, str]]):
        super().__init__(timeout=None)
        for index, item in enumerate(maps[:VZP_BUTTONS_PER_MESSAGE]):
            self.add_item(VzpMapButton(item["name"], item["path"], row=index // 5))


async def _vzp_call_channel_allowed(interaction: discord.Interaction) -> bool:
    if not VZP_CALL_CHANNEL_ID:
        await respond(interaction, "❌ Канал колов ВЗП отключён.")
        return False
    if interaction.channel_id != VZP_CALL_CHANNEL_ID:
        await respond(interaction, f"❌ Используйте колы ВЗП в канале <#{VZP_CALL_CHANNEL_ID}>.")
        return False
    if not VZP_CALL_ENABLED:
        await respond(interaction, "❌ Колы ВЗП сейчас отключены. Включить: `/vzp_start`.")
        return False
    return True


class VzpCallButton(Button):
    def __init__(self, side: str, file_path: Path, *, label: str, row: int = 0):
        style = discord.ButtonStyle.danger if side == "atk" else discord.ButtonStyle.primary
        super().__init__(label=short_name(label, 80), style=style,
                         custom_id=f"vzp_call_{side}_{stable_id(file_path.name)}", row=row)
        self.side = side
        self.file_path = file_path
        self.call_name = label

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await _vzp_call_channel_allowed(interaction):
            return
        title = f"📣 Кол ВЗП — {VZP_CALL_SIDES[self.side]}: {self.call_name}"
        await _send_vzp_image(
            interaction, self.file_path, attachment_id=self.custom_id, title=title, footer="Колы ВЗП",
            error_message=f"❌ Не удалось загрузить кол «{self.call_name}».", ephemeral=False,
        )


class VzpCallsView(SafeView):
    def __init__(self, side: str, calls: list[tuple[str, Path]]):
        super().__init__(timeout=None)
        for index, (label, path) in enumerate(calls):
            self.add_item(VzpCallButton(side, path, label=label, row=index // 5))


def _vzp_call_pages() -> Iterable[tuple[str, int, int, list[tuple[str, Path]]]]:
    limit = VZP_BUTTONS_PER_MESSAGE
    for side in VZP_CALL_SIDES:
        calls = get_vzp_calls(side)
        total = (len(calls) + limit - 1) // limit
        for start in range(0, len(calls), limit):
            yield side, start // limit + 1, total, calls[start:start + limit]


def register_vzp_call_views() -> None:
    if VZP_CALL_CHANNEL_ID:
        # Discord сохраняет ID кнопок в сообщениях; после перезапуска восстанавливаем обработчики.
        for side, _, _, calls in _vzp_call_pages():
            client.add_view(VzpCallsView(side, calls))


# ---------------------------------------------------------------------------
# Оповещения
# ---------------------------------------------------------------------------


def check_notification(data: dict[str, Any], times: list[tuple[int, int]], moment: Optional[dt.datetime] = None) -> bool:
    if not data.get("enabled"):
        return False
    moment = moment or now_msk()
    key = minute_key(moment)
    if data.get("last_key") == key:
        return False
    return (moment.hour, moment.minute) in times


async def _send_with_optional_file(channel: discord.abc.Messageable, content: str, path: Path,
                                   filename: str) -> None:
    if path.is_file():
        try:
            await channel.send(content, file=discord.File(str(path), filename=filename))
            return
        except (discord.HTTPException, OSError) as exc:
            log(f"⚠️ Не удалось отправить файл {path.name}: {exc}")
    else:
        log(f"⚠️ Файл {path} не найден — отправляю текст")
    await channel.send(content)


async def send_gw_notification() -> None:
    if not gw_data["enabled"]:
        return
    channel = client.get_channel(GW_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал GW не найден! ID: {GW_CHANNEL_ID}")
        return
    now = now_msk()
    if now.minute not in (30, 35):
        return
    interval = f"{now.hour:02d}:30 — {now.hour:02d}:59"
    await channel.send(
        "@everyone\n"
        "🎨 **Граффити Вар!**\n"
        f"⏰ Время: **{interval}** (по МСК)\n"
        "🏃 **ВЗЯЛИ БАЛОНЫ В РУКИ И ВЫЕХАЛИ КРАСИТЬ ГЕТТО!**"
    )
    gw_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение GW отправлено в {now:%H:%M}")


def should_send_streetwars(moment: Optional[dt.datetime] = None) -> bool:
    if not streetwars_data.get("enabled"):
        return False
    moment = moment or now_msk()
    if (moment.hour, moment.minute) != (21, 0):
        return False
    if moment.weekday() not in STREETWARS_DAYS:
        return False
    return streetwars_data.get("last_key") != minute_key(moment)


async def send_streetwars_notification() -> None:
    if not streetwars_data.get("enabled"):
        return
    channel = client.get_channel(STREETWARS_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал Street Wars не найден! ID: {STREETWARS_CHANNEL_ID}")
        return
    now = now_msk()
    day_info = STREETWARS_DAYS.get(now.weekday())
    if day_info is None:
        return
    message = (
        "@everyone\n"
        "🏁 **Street Wars!**\n"
        f"📅 День: **{day_info['day']}**\n"
        "⏰ Время: **21:00 - 21:30** (по МСК)\n"
        f"🎨 Графитка: **{day_info['graffiti']}**\n"
        "🏃 **Все заряжаемся / групп на мероприятие Street Wars!**"
    )
    await _send_with_optional_file(channel, message, BASE_DIR / "graffiti" / day_info["file"], day_info["file"])
    streetwars_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение Street Wars отправлено в {now:%H:%M}")


async def send_chr_notification() -> None:
    if not chr_data.get("enabled"):
        return
    channel = client.get_channel(CHR_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал Чёрного рынка не найден! ID: {CHR_CHANNEL_ID}")
        return
    now = now_msk()
    message = (
        "@everyone\n"
        "🖤 **Чёрный рынок!**\n"
        "⏰ Время: **19:40 - 20:00** (по МСК)\n"
        "🏃 **Все заряжаемся / групп на мероприятие \"Чёрный рынок\"!**"
    )
    await _send_with_optional_file(channel, message, BASE_DIR / "foto" / "blackmarket.png", "blackmarket.png")
    chr_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение Чёрного рынка отправлено в {now:%H:%M}")


async def send_drop_notification() -> None:
    if not drop_data.get("enabled"):
        return
    channel = client.get_channel(DROP_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал ДРОП не найден! ID: {DROP_CHANNEL_ID}")
        return
    now = now_msk()
    message = (
        "@everyone\n"
        "📦 **ДРОП - Воздушный Груз!**\n"
        f"⏰ Время: **{now:%H:%M}** (по МСК)\n"
        "🏃 **Все заряжаемся / групп на ДРОП!**"
    )
    await _send_with_optional_file(channel, message, BASE_DIR / "foto" / "airdrop.jpg", "airdrop.jpg")
    drop_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение ДРОП отправлено в {now:%H:%M}")


async def send_vzh_notification() -> None:
    if not vzh_data.get("enabled"):
        return
    channel = client.get_channel(VZH_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал ВЗХ не найден! ID: {VZH_CHANNEL_ID}")
        return
    now = now_msk()
    if (now.hour, now.minute) == (18, 10):
        action, time_text = "🏗️ **Первое объявление — делаем строй!**", "18:10"
    elif (now.hour, now.minute) == (18, 50):
        action, time_text = "📢 **Объявление на Прок терры!**", "18:50"
    elif (now.hour, now.minute) == (19, 0):
        action, time_text = "🚨 **НАЧАЛО СОБЫТИЯ!**", "19:00"
    else:
        return
    day_type = VZH_DAYS.get(now.weekday(), "Общий")
    message = (
        "@everyone\n"
        "🔨 **ВЗХ - Война за Хаммеры!**\n"
        f"📅 День: **{day_type}**\n"
        f"⏰ Время: **{time_text}** (по МСК)\n"
        f"{action}\n"
        "🏃 **Все на ВЗХ - Войну за Хаммеры!**"
    )
    await _send_with_optional_file(channel, message, BASE_DIR / "foto" / "hammer.png", "hammer.png")
    vzh_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение ВЗХ отправлено в {now:%H:%M} ({day_type})")


def should_send_ostrov(moment: Optional[dt.datetime] = None) -> bool:
    if not ostrov_data.get("enabled"):
        return False
    moment = moment or now_msk()
    if ostrov_data.get("last_key") == minute_key(moment):
        return False
    slot = (moment.hour, moment.minute)
    if moment.weekday() in OSTROV_REMINDER_DAYS and slot == OSTROV_REMINDER_TIME:
        return True
    if moment.weekday() in OSTROV_EVENT_DAYS and slot in OSTROV_EVENT_TIMES:
        return True
    return False


async def send_ostrov_notification() -> None:
    if not ostrov_data.get("enabled"):
        return
    channel = client.get_channel(OSTROV_CHANNEL_ID)
    if channel is None:
        log(f"❌ Канал Войны за Кайо-Перико не найден! ID: {OSTROV_CHANNEL_ID}")
        return
    now = now_msk()
    slot = (now.hour, now.minute)
    if now.weekday() in OSTROV_REMINDER_DAYS and slot == OSTROV_REMINDER_TIME:
        message = (
            "@everyone\n"
            "🏝️ **Война за Кайо-Перико!**\n"
            "📅 Напоминаю, что **завтра** состоится контент **Война за Кайо-Перико** в **21:00** (по МСК)!\n"
            "🎒 Готовимся заранее!"
        )
    elif now.weekday() in OSTROV_EVENT_DAYS and slot in OSTROV_EVENT_TIMES:
        if slot == (20, 0):
            action = "📢 **До начала Войны за Кайо-Перико остался 1 час!**"
        elif slot == (20, 20):
            action = "⏰ **До начала Войны за Кайо-Перико осталось 40 минут! Готовимся и собираемся!**"
        elif slot == (20, 45):
            action = "🏃 **До начала Войны за Кайо-Перико осталось 15 минут! Финальный сбор!**"
        else:
            action = "🚨 **НАЧАЛО СОБЫТИЯ — Война за Кайо-Перико!**"
        message = (
            "@everyone\n"
            "🏝️ **Война за Кайо-Перико!**\n"
            f"📅 День: **{OSTROV_EVENT_DAYS[now.weekday()]}**\n"
            f"⏰ Время: **{now:%H:%M}** (по МСК)\n"
            f"{action}"
        )
    else:
        return
    await _send_with_optional_file(channel, message, BASE_DIR / "foto" / "ostrov.png", "ostrov.png")
    ostrov_data["last_key"] = minute_key(now)
    log(f"✅ Оповещение Войны за Кайо-Перико отправлено в {now:%H:%M}")


async def notification_loop() -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            if check_notification(gw_data, GW_TIMES):
                await send_gw_notification()
            if check_notification(chr_data, CHR_TIMES):
                await send_chr_notification()
            if check_notification(drop_data, DROP_TIMES):
                await send_drop_notification()
            if check_notification(vzh_data, VZH_TIMES):
                await send_vzh_notification()
            if should_send_streetwars():
                await send_streetwars_notification()
            if should_send_ostrov():
                await send_ostrov_notification()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"❌ Ошибка в цикле оповещений: {type(exc).__name__}: {exc}")
        await asyncio.sleep(10)


# ---------------------------------------------------------------------------
# События клиента
# ---------------------------------------------------------------------------

checker_started = False
VZP_STATS_FILE = BASE_DIR / "vzp_capture_state.json"
vzp_stats_task: asyncio.Task[None] | None = None
vzp_panel_task: asyncio.Task[None] | None = None


def start_vzp_stats() -> None:
    global vzp_stats_task
    if not VZP_STATS_CHANNEL_ID or (vzp_stats_task is not None and not vzp_stats_task.done()):
        return

    try:
        from vzp_stats import bot_site_session, watch_vzp_captures
    except ImportError as exc:
        log(f"⚠️ Не запущена статистика ВЗП: установите зависимости из requirements.txt ({exc}).")
        return

    vzp_stats_task = asyncio.create_task(
        watch_vzp_captures(client, VZP_STATS_CHANNEL_ID, VZP_STATS_FILE, log, session=bot_site_session),
        name="vzp-capture-stats",
    )


async def _send_vzp_best_report(*, guild_id: int | None = None, nonce: str | None = None) -> discord.Message:
    from vzp_stats import bot_site_session, send_best_players

    return await send_best_players(
        client, VZP_STATS_CHANNEL_ID, guild_id=guild_id, session=bot_site_session, nonce=nonce,
    )


VZP_BEST_HOURS = (14, 23)


def _vzp_best_slot(moment: dt.datetime) -> dt.datetime:
    hour = next((hour for hour in reversed(VZP_BEST_HOURS) if hour <= moment.hour), None)
    if hour is None:
        moment -= dt.timedelta(days=1)
        hour = VZP_BEST_HOURS[-1]
    return moment.replace(hour=hour, minute=0, second=0, microsecond=0)


@tasks.loop(time=[dt.time(hour, tzinfo=MOSCOW_TZ) for hour in VZP_BEST_HOURS])
async def vzp_best_loop() -> None:
    if not VZP_STATS_CHANNEL_ID:
        return
    nonce = f"vzp-best-{_vzp_best_slot(now_msk()):%Y%m%d%H%M}"
    await client.wait_until_ready()
    for attempt in (1, 2):
        try:
            await _send_vzp_best_report(nonce=nonce)
        except Exception as exc:
            log(f"⚠️ Топ-6 ВЗП, попытка {attempt}/2: {type(exc).__name__}: {exc}")
            if attempt == 1:
                await asyncio.sleep(60)
        else:
            log(f"✅ Топ-6 ВЗП отправлен в канал {VZP_STATS_CHANNEL_ID}.")
            return


def start_vzp_best() -> None:
    if VZP_STATS_CHANNEL_ID and not vzp_best_loop.is_running():
        vzp_best_loop.start()
        log(f"✅ ВЗП: топ-6 в 14:00 и 23:00 МСК → канал {VZP_STATS_CHANNEL_ID}.")


def start_vzp_panel_watch() -> None:
    global vzp_panel_task
    if not VZP_RECRUITMENT_ENABLED or not VZP_CHANNEL_ID or (vzp_panel_task is not None and not vzp_panel_task.done()):
        return
    client.add_view(VzpStartView(vzp_recruitment))
    vzp_panel_task = asyncio.create_task(vzp_recruitment.watch_panel(), name="vzp-panel-watch")


def guild_object() -> Optional[discord.Object]:
    return discord.Object(id=GUILD_ID) if GUILD_ID else None


async def sync_commands() -> None:
    guild = guild_object()
    try:
        if guild is not None:
            synced = await tree.sync(guild=guild)
        else:
            synced = await tree.sync()
        log(f"✅ Команды синхронизированы: {[cmd.name for cmd in synced]}")
    except Exception as exc:
        log(f"❌ Ошибка синхронизации команд: {type(exc).__name__}: {exc}")


def print_startup_diagnostics() -> None:
    log(f"📁 Текущая директория: {os.getcwd()}")
    log(f"📁 Файл машин: {CARS_FILE}")
    log(f"📁 Загружено машин: {len(cars_store.cars)}")
    if not GUILD_ID:
        log("⚠️ GUILD_ID не задан — команды будут глобальными (синхронизация может занять до часа).")
    for channel_id, name in [
        (VZP_CHANNEL_ID, "Сбор реакций на ВЗП"), (VZP_STATS_CHANNEL_ID, "Статистика ВЗП"),
        (VZP_CALL_CHANNEL_ID, "Колы ВЗП"),
        (FRACTION, "Фракционное и семейное объявление"),
        (GW_CHANNEL_ID, "GW"), (STREETWARS_CHANNEL_ID, "Street Wars"), (CHR_CHANNEL_ID, "Чёрный рынок"),
        (DROP_CHANNEL_ID, "ДРОП"), (VZH_CHANNEL_ID, "ВЗХ"), (OSTROV_CHANNEL_ID, "Война за Кайо-Перико"),
        (CONTRACT_CHANNEL_ID, "Контракты"),
        (CAR_CHANNEL_ID, "Машины"), (LOG_CHANNEL_ID, "Логи"),
    ]:
        if not channel_id:
            continue
        channel = client.get_channel(channel_id)
        log(f"{'✅' if channel else '❌'} Канал {name}: {getattr(channel, 'name', channel_id)}")
    for folder in ("graffiti", "foto", "vzp_maps"):
        log(f"{'✅' if (BASE_DIR / folder).is_dir() else '❌'} Папка {folder}")


@client.event
async def on_ready() -> None:
    global checker_started
    log(f"✅ Бот {client.user} готов к работе!")
    start_vzp_panel_watch()
    start_vzp_stats()
    start_vzp_best()

    if checker_started:
        log("🔄 Переподключение — фоновые задачи уже запущены.")
        return
    checker_started = True

    register_vzp_call_views()
    print_startup_diagnostics()
    if CONTRACT_CHANNEL_ID:
        client.add_view(ContractStartView())
        await ensure_contract_panel()
        asyncio.create_task(contract_cleanup_loop(), name="contract-channel-cleanup")
    await cars_store.restore_timers()

    if CAR_CHANNEL_ID:
        await update_car_panel()

    await sync_commands()
    asyncio.create_task(notification_loop())
    await send_log(f"✅ Бот **{client.user}** запущен!")


@client.event
async def on_message(message: discord.Message) -> None:
    if VZP_RECRUITMENT_ENABLED and VZP_CHANNEL_ID and message.channel.id == VZP_CHANNEL_ID:
        await vzp_recruitment.delete_extra(message)
        return
    if message.author == client.user or message.author.bot:
        return
    if not CONTRACT_CHANNEL_ID or message.channel.id != CONTRACT_CHANNEL_ID:
        return
    await contract_message_handler(message)


@client.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
    if VZP_RECRUITMENT_ENABLED and VZP_CHANNEL_ID and payload.channel_id == VZP_CHANNEL_ID:
        await vzp_recruitment.panel_deleted(payload.channel_id, {payload.message_id})


@client.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent) -> None:
    if VZP_RECRUITMENT_ENABLED and VZP_CHANNEL_ID and payload.channel_id == VZP_CHANNEL_ID:
        await vzp_recruitment.panel_deleted(payload.channel_id, payload.message_ids)


@client.event
async def on_disconnect() -> None:
    log("⚠️ Соединение с Discord потеряно, переподключаюсь…")


# ---------------------------------------------------------------------------
# Слэш-команды
# ---------------------------------------------------------------------------


def command(*, name: str, description: str):
    return tree.command(name=name, description=description, guild=guild_object())


@command(name="contr", description="Создать новый контракт")
@app_commands.describe(name="Название контракта")
async def contr_command(interaction: discord.Interaction, name: str) -> None:
    await create_contract_from_interaction(interaction, name)


@contr_command.autocomplete("name")
async def contr_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return [
        app_commands.Choice(name=short_name(item["name"], 100), value=item["name"])
        for item in list(contracts.values())[:25]
        if current.lower() in item["name"].lower()
    ]


@command(name="vzpgo", description="Объявить сбор реакций на ВЗП (для High VZP и Dep.High VZP)")
@app_commands.guild_only()
async def vzpgo_command(interaction: discord.Interaction) -> None:
    if not VZP_RECRUITMENT_ENABLED:
        await respond(interaction, "❌ Сбор реакций на ВЗП временно отключён.")
        return
    await vzp_recruitment.start(interaction)


vzp_stat_test_lock = asyncio.Lock()


@command(name="vzp_stat_test", description="Отправить тестовую статистику последнего завершённого капта")
@app_commands.guild_only()
async def vzp_stat_test_command(interaction: discord.Interaction) -> None:
    if not VZP_STATS_CHANNEL_ID:
        await respond(interaction, "❌ Канал статистики ВЗП отключён.")
        return
    if vzp_stat_test_lock.locked():
        await respond(interaction, "⏳ Тест ВЗП уже выполняется. Попробуйте чуть позже.")
        return
    try:
        from vzp_stats import BrowserError, VzpSiteError, bot_site_session, send_latest_capture_test
    except ImportError as exc:
        log(f"⚠️ Тест ВЗП: не установлены зависимости: {exc}")
        await respond(interaction, "❌ Не установлены зависимости для загрузки статистики ВЗП.")
        return

    async with vzp_stat_test_lock:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            message = await send_latest_capture_test(
                client, VZP_STATS_CHANNEL_ID, guild_id=interaction.guild_id, session=bot_site_session,
            )
        except VzpSiteError as exc:
            log(f"⚠️ Тест ВЗП: {exc}")
            await respond(interaction, f"❌ Тест ВЗП не выполнен: {exc}.")
            return
        except (discord.Forbidden, discord.NotFound) as exc:
            log(f"⚠️ Тест ВЗП: нет доступа к каналу {VZP_STATS_CHANNEL_ID}: {exc}")
            await respond(interaction, f"❌ Проверьте, что бот может отправлять карточки в <#{VZP_STATS_CHANNEL_ID}>.")
            return
        except (BrowserError, asyncio.TimeoutError, OSError, ValueError, KeyError, TypeError,
                discord.HTTPException) as exc:
            log(f"⚠️ Тест ВЗП: {type(exc).__name__}: {exc}")
            await respond(interaction, "❌ Не удалось загрузить или отправить статистику ВЗП. Попробуйте позже.")
            return

    if message is None:
        await respond(interaction, "ℹ️ На сайте нет завершённых каптов со статистикой.")
        return
    await respond(interaction, f"✅ [Тестовое сообщение]({message.jump_url}) отправлено в <#{VZP_STATS_CHANNEL_ID}>.")


vzp_best_lock = asyncio.Lock()


@command(name="vzp_best", description="Отправить статистику топ-6 игроков семьи ВЗП")
@app_commands.guild_only()
async def vzp_best_command(interaction: discord.Interaction) -> None:
    if not VZP_STATS_CHANNEL_ID:
        await respond(interaction, "❌ Канал статистики ВЗП отключён.")
        return
    if interaction.guild_id is None:
        await respond(interaction, "❌ Команда доступна только на сервере канала статистики ВЗП.")
        return
    if vzp_best_lock.locked():
        await respond(interaction, "⏳ Уже загружаю топ-6 ВЗП. Попробуйте чуть позже.")
        return

    async with vzp_best_lock:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            message = await _send_vzp_best_report(guild_id=interaction.guild_id)
        except (discord.Forbidden, discord.NotFound) as exc:
            log(f"⚠️ Топ-6 ВЗП: нет доступа к каналу {VZP_STATS_CHANNEL_ID}: {exc}")
            await respond(interaction, f"❌ Проверьте, что бот может отправлять карточки в <#{VZP_STATS_CHANNEL_ID}>.")
            return
        except Exception as exc:
            log(f"⚠️ Топ-6 ВЗП: {type(exc).__name__}: {exc}")
            await respond(interaction, "❌ Не удалось загрузить или отправить топ-6 ВЗП. Попробуйте позже.")
            return
    await respond(interaction, f"✅ [Топ-6 игроков]({message.jump_url}) отправлен в <#{VZP_STATS_CHANNEL_ID}>.")


def is_vzp_maps_channel(interaction: discord.Interaction) -> bool:
    if interaction.guild_id is None:
        return False
    channel = interaction.channel
    if interaction.channel_id == VZP_MAPS_CATEGORY_ID:
        return True
    if isinstance(channel, discord.Thread):
        if channel.parent_id == VZP_MAPS_CATEGORY_ID:
            return True
        channel = channel.parent
    return getattr(channel, "category_id", None) == VZP_MAPS_CATEGORY_ID


@command(name="vzp_maps", description="Показать все карты VZP")
@app_commands.guild_only()
async def vzp_maps_command(interaction: discord.Interaction) -> None:
    if not is_vzp_maps_channel(interaction):
        await respond(interaction, f"❌ Используйте `/vzp_maps` в канале категории <#{VZP_MAPS_CATEGORY_ID}>.")
        return
    maps = get_vzp_maps()
    if not maps:
        await respond(interaction, "❌ **Карты не найдены!**\nУбедитесь, что папка `vzp_maps` существует.")
        return
    embed = discord.Embed(
        title="🗺️ Карты VZP",
        description=f"**Найдено карт: {len(maps)}**\n\nНажмите на кнопку с названием карты, чтобы увидеть её.",
        color=discord.Color.blue(),
    )
    embed.add_field(name="📋 Список карт:", value=clip_lines([f"• {item['name']}" for item in maps]), inline=False)
    embed.set_footer(text="Нажмите на кнопку ниже, чтобы посмотреть карту")
    await interaction.response.send_message(
        embed=embed, view=VzpMapsView(maps), ephemeral=interaction.channel_id in COLLECTION_CHANNELS,
    )


@command(name="vzp_start", description="Включить работу колов ВЗП в канале колов")
@app_commands.guild_only()
async def vzp_start_command(interaction: discord.Interaction) -> None:
    global VZP_CALL_ENABLED
    if not VZP_CALL_CHANNEL_ID:
        await respond(interaction, "❌ Канал колов ВЗП отключён.")
        return
    if not vzp_can_manage(interaction.user, VZP_MANAGER_ROLE_IDS):
        await respond(interaction, "❌ Нужна одна из ролей: High VZP или Dep.High VZP.")
        return
    if VZP_CALL_ENABLED:
        await respond(interaction, f"✅ Колы ВЗП уже включены в канале <#{VZP_CALL_CHANNEL_ID}>.")
        return
    VZP_CALL_ENABLED = True
    await respond(interaction, f"✅ Колы ВЗП включены в канале <#{VZP_CALL_CHANNEL_ID}>.")


@command(name="vzp_off", description="Отключить работу колов ВЗП в канале колов")
@app_commands.guild_only()
async def vzp_off_command(interaction: discord.Interaction) -> None:
    global VZP_CALL_ENABLED
    if not VZP_CALL_CHANNEL_ID:
        await respond(interaction, "❌ Канал колов ВЗП отключён.")
        return
    if not vzp_can_manage(interaction.user, VZP_MANAGER_ROLE_IDS):
        await respond(interaction, "❌ Нужна одна из ролей: High VZP или Dep.High VZP.")
        return
    if not VZP_CALL_ENABLED:
        await respond(interaction, f"🔕 Колы ВЗП уже отключены в канале <#{VZP_CALL_CHANNEL_ID}>.")
        return
    VZP_CALL_ENABLED = False
    await respond(interaction, f"🔕 Колы ВЗП отключены в канале <#{VZP_CALL_CHANNEL_ID}>.")


@command(name="vzp_call", description="Показать заготовки колов ВЗП на атаку и деф")
@app_commands.guild_only()
async def vzp_call_command(interaction: discord.Interaction) -> None:
    if not await _vzp_call_channel_allowed(interaction):
        return
    pages = list(_vzp_call_pages())
    if not pages:
        await respond(interaction, "❌ Заготовки колов не найдены в `vzp_maps/atk` и `vzp_maps/def`.")
        return
    for index, (side, page, total, calls) in enumerate(pages):
        title = f"📣 Колы ВЗП — {VZP_CALL_SIDES[side]}"
        if total > 1:
            title += f" ({page}/{total})"
        embed = discord.Embed(
            title=title, description="Нажмите на кнопку, чтобы отправить картинку в этот чат.",
            color=discord.Color.red() if side == "atk" else discord.Color.blue(),
        )
        send = interaction.response.send_message if index == 0 else interaction.followup.send
        await send(embed=embed, view=VzpCallsView(side, calls), ephemeral=False)


def notify_toggle_command(name: str, description: str, data: dict[str, Any], *, enable: bool,
                          on_text: str, off_text: str, already_on: str, already_off: str):
    async def handler(interaction: discord.Interaction) -> None:
        if data.get("enabled") is enable:
            await respond(interaction, already_on if enable else already_off)
            return
        data["enabled"] = enable
        data["last_key"] = None
        await respond(interaction, on_text if enable else off_text)

    return command(name=name, description=description)(handler)


gw_on_command = notify_toggle_command(
    "gw_on", "Включить оповещения о Граффити Вар", gw_data, enable=True,
    on_text=f"🔔 **Оповещения о Граффити Вар включены!**\n📢 Канал: <#{GW_CHANNEL_ID}>\n⏰ Оповещения в :30 и :35 каждого часа",
    off_text="", already_on="🔔 **Оповещения о Граффити Вар уже включены!**", already_off="",
)
gw_off_command = notify_toggle_command(
    "gw_off", "Отключить оповещения о Граффити Вар", gw_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о Граффити Вар отключены!**",
    already_on="", already_off="🔕 **Оповещения о Граффити Вар уже отключены!**",
)
streetwar_on_command = notify_toggle_command(
    "streetwar_on", "Включить оповещения о Street Wars", streetwars_data, enable=True,
    on_text="🔔 **Оповещения о Street Wars включены!**\n📅 Дни: Понедельник, Четверг, Суббота\n⏰ Время: 21:00 (по МСК)",
    off_text="", already_on="🔔 **Оповещения о Street Wars уже включены!**", already_off="",
)
streetwar_off_command = notify_toggle_command(
    "streetwar_off", "Отключить оповещения о Street Wars", streetwars_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о Street Wars отключены!**",
    already_on="", already_off="🔕 **Оповещения о Street Wars уже отключены!**",
)
chr_on_command = notify_toggle_command(
    "chr_on", "Включить оповещения о Чёрном рынке", chr_data, enable=True,
    on_text="🔔 **Оповещения о Чёрном рынке включены!**\n⏰ Время: 19:40, 19:45, 19:50, 19:55, 20:00 (МСК)",
    off_text="", already_on="🔔 **Оповещения о Чёрном рынке уже включены!**", already_off="",
)
chr_off_command = notify_toggle_command(
    "chr_off", "Отключить оповещения о Чёрном рынке", chr_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о Чёрном рынке отключены!**",
    already_on="", already_off="🔕 **Оповещения о Чёрном рынке уже отключены!**",
)
drop_on_command = notify_toggle_command(
    "drop_on", "Включить оповещения о ДРОП - Воздушный Груз", drop_data, enable=True,
    on_text=(
        "🔔 **Оповещения о ДРОП включены!**\n"
        f"📢 Канал: <#{DROP_CHANNEL_ID}>\n⏰ 01:45, 02:00, 04:45, 05:00, 07:45, 08:00, 10:45, 11:00,\n"
        "13:45, 14:00, 16:45, 17:00, 19:45, 20:00, 22:45, 23:00 (МСК)"
    ),
    off_text="", already_on="🔔 **Оповещения о ДРОП уже включены!**", already_off="",
)
drop_off_command = notify_toggle_command(
    "drop_off", "Отключить оповещения о ДРОП - Воздушный Груз", drop_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о ДРОП отключены!**",
    already_on="", already_off="🔕 **Оповещения о ДРОП уже отключены!**",
)
vzh_on_command = notify_toggle_command(
    "vzh_on", "Включить оповещения о ВЗХ - Война за Хаммеры", vzh_data, enable=True,
    on_text=(
        "🔔 **Оповещения о ВЗХ включены!**\n"
        f"📢 Канал: <#{VZH_CHANNEL_ID}>\n⏰ 18:10 — строй, 18:50 — Прок терры, 19:00 — начало события (МСК)"
    ),
    off_text="", already_on="🔔 **Оповещения о ВЗХ уже включены!**", already_off="",
)
vzh_off_command = notify_toggle_command(
    "vzh_off", "Отключить оповещения о ВЗХ - Война за Хаммеры", vzh_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о ВЗХ отключены!**",
    already_on="", already_off="🔕 **Оповещения о ВЗХ уже отключены!**",
)
ostrov_on_command = notify_toggle_command(
    "ostrov_on", "Включить оповещения о Войне за Кайо-Перико", ostrov_data, enable=True,
    on_text=(
        "🔔 **Оповещения о Войне за Кайо-Перико включены!**\n"
        f"📢 Канал: <#{OSTROV_CHANNEL_ID}>\n"
        "📅 Напоминание (Среда, Суббота): **20:20** (МСК)\n"
        "⏰ В день события (Четверг, Воскресенье): **20:00, 20:20, 20:45, 21:00** (МСК)"
    ),
    off_text="", already_on="🔔 **Оповещения о Войне за Кайо-Перико уже включены!**", already_off="",
)
ostrov_off_command = notify_toggle_command(
    "ostrov_off", "Отключить оповещения о Войне за Кайо-Перико", ostrov_data, enable=False,
    on_text="", off_text="🔕 **Оповещения о Войне за Кайо-Перико отключены!**",
    already_on="", already_off="🔕 **Оповещения о Войне за Кайо-Перико уже отключены!**",
)


@command(name="streetwar_test", description="Показать информацию о Street Wars")
async def streetwar_test_command(interaction: discord.Interaction) -> None:
    embed = discord.Embed(title="🏁 Street Wars - Информация", description="Оповещения приходят в **21:00**",
                          color=discord.Color.blue())
    for data in STREETWARS_DAYS.values():
        exists = (BASE_DIR / "graffiti" / data["file"]).is_file()
        embed.add_field(
            name=f"📅 {data['day']}",
            value=f"🖼️ Графитка: **{data['graffiti']}**\n📁 Файл: {'✅ Найден' if exists else '❌ Не найден'}",
            inline=True,
        )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@command(name="cars", description="Обновить список машин")
async def cars_command(interaction: discord.Interaction) -> None:
    if interaction.channel_id != CAR_CHANNEL_ID:
        await respond(interaction, f"❌ Команда доступна только в канале <#{CAR_CHANNEL_ID}>!")
        return
    await respond(interaction, "🔄 Обновляю список машин...")
    await update_car_panel()


@command(name="add_car", description="Добавить новую машину")
@app_commands.describe(car_name="Название новой машины")
async def add_car_command(interaction: discord.Interaction, car_name: str) -> None:
    car_name = car_name.strip()
    if not car_name:
        await respond(interaction, "❌ Название машины не может быть пустым!")
        return
    if car_name in cars_store.cars:
        await respond(interaction, f"❌ Машина «{car_name}» уже существует!")
        return
    if len(cars_store.cars) >= 100:
        await respond(interaction, "❌ Достигнут лимит в 100 машин.")
        return
    cars_store.cars[car_name] = {"status": FREE, "user": None, "user_id": None, "end_time": None}
    cars_store.save()
    await send_log(f"➕ **{interaction.user.display_name}** добавил машину: **{car_name}**")
    await respond(interaction, f"✅ Машина «{car_name}» успешно добавлена!", ephemeral=False)
    await update_car_panel()


@command(name="remove_car", description="Удалить машину")
@app_commands.describe(car_name="Название машины для удаления")
async def remove_car_command(interaction: discord.Interaction, car_name: str) -> None:
    if car_name not in cars_store.cars:
        await respond(interaction, f"❌ Машина «{car_name}» не найдена!")
        return
    if cars_store.is_busy(car_name):
        await respond(interaction, f"❌ Нельзя удалить машину «{car_name}» — она занята!")
        return
    del cars_store.cars[car_name]
    cars_store.save()
    await send_log(f"❌ **{interaction.user.display_name}** удалил машину: **{car_name}**")
    await respond(interaction, f"✅ Машина «{car_name}» успешно удалена!", ephemeral=False)
    await update_car_panel()


@command(name="rename_car", description="Переименовать машину")
@app_commands.describe(old_name="Текущее название машины", new_name="Новое название машины")
async def rename_car_command(interaction: discord.Interaction, old_name: str, new_name: str) -> None:
    old_name, new_name = old_name.strip(), new_name.strip()
    if not old_name or not new_name:
        await respond(interaction, "❌ Название не может быть пустым!")
        return
    if old_name not in cars_store.cars:
        await respond(interaction, f"❌ Машина «{old_name}» не найдена!")
        return
    if cars_store.is_busy(old_name):
        await respond(interaction, f"❌ Нельзя переименовать машину «{old_name}» — она занята!")
        return
    if new_name in cars_store.cars:
        await respond(interaction, f"❌ Машина «{new_name}» уже существует!")
        return
    cars_store.cars[new_name] = cars_store.cars.pop(old_name)
    cars_store.save()
    await send_log(f"✏️ **{interaction.user.display_name}** переименовал машину: **{old_name}** → **{new_name}**")
    await respond(interaction, f"✅ Машина «{old_name}» переименована в «{new_name}»!", ephemeral=False)
    await update_car_panel()


@command(name="list_cars", description="Показать список машин без кнопок")
async def list_cars_command(interaction: discord.Interaction) -> None:
    await respond(interaction, cars_store.list_text())


async def car_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    current = current.lower()
    return [
        app_commands.Choice(name=short_name(name, 100), value=name)
        for name in list(cars_store.cars)[:25]
        if current in name.lower()
    ]


@command(name="take", description="Взять машину")
@app_commands.describe(car_name="Название машины", minutes="Время в минутах (от 1 до 120)")
async def take_command(interaction: discord.Interaction, car_name: str,
                       minutes: app_commands.Range[int, 1, CAR_MAX_MINUTES]) -> None:
    ok, message = await cars_store.take(car_name, interaction.user, minutes)
    await respond(interaction, ("✅ " if ok else "❌ ") + message, ephemeral=not ok)
    if ok:
        await send_log(f"🚗 **{interaction.user.display_name}** взял **{car_name}** на {minutes} мин.")
        await update_car_panel()


@take_command.autocomplete("car_name")
async def take_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return await car_autocomplete(interaction, current)


@command(name="free", description="Освободить машину")
@app_commands.describe(car_name="Название машины")
async def free_command(interaction: discord.Interaction, car_name: str) -> None:
    ok, result = await cars_store.release(car_name, user=interaction.user)
    if not ok:
        await respond(interaction, f"❌ {result}")
        return
    await respond(interaction, f"✅ Машина «{car_name}» освобождена!", ephemeral=False)
    await send_log(f"✅ **{interaction.user.display_name}** освободил **{car_name}**")
    await update_car_panel()


@free_command.autocomplete("car_name")
async def free_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    return await car_autocomplete(interaction, current)


# ---------------------------------------------------------------------------
# Запуск
# ---------------------------------------------------------------------------


def run_bot() -> int:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        log("❌ ОШИБКА: DISCORD_TOKEN не найден в переменных окружения!")
        log("   Windows PowerShell:  $env:DISCORD_TOKEN='ваш_токен'; python main.py")
        log("   Linux/macOS:         DISCORD_TOKEN='ваш_токен' python main.py")
        return 1
    if not GUILD_ID:
        log("⚠️ GUILD_ID не задан: команды будут глобальными и появятся не сразу.")
    try:
        client.run(token)
    except discord.LoginFailure:
        log("❌ Неверный DISCORD_TOKEN — Discord отклонил вход.")
        return 1
    except discord.PrivilegedIntentsRequired:
        log("❌ Включите SERVER MEMBERS INTENT и MESSAGE CONTENT INTENT в Developer Portal.")
        return 1
    except KeyboardInterrupt:
        log("👋 Бот остановлен.")
    finally:
        try:
            cars_store.cancel_all_timers()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(run_bot())
