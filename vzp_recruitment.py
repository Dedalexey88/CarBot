"""Сбор реакций в выделенном канале ВЗП."""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Callable, Iterable

import discord
from discord.ui import Button, View

ROLE_NAMES = {"high vzp", "dep.high vzp"}
START_BUTTON_ID = "carbot:vzp:start"
VOICE_BUTTON_ID = "carbot:vzp:voice:last"
DEFAULT_VOICE_CHANNEL_ID = 1578832208653848596
ANNOUNCEMENT_TITLE = "Объявлен сбор реакций на ВЗП"
ANNOUNCEMENT_TEXT = f"@everyone {ANNOUNCEMENT_TITLE}!"
RESULT_TITLE = "📋 Список участников в теру"
REJECTION_TEXT = "сорян бро вас не взяли в теру"
COOLDOWN_SECONDS = 5 * 60
MAX_MEMBERS = 20
REVIEW_PAGE_SIZE = 4  # Четыре строки игроков и пятая для управления списком.
NO_MENTIONS = discord.AllowedMentions.none()
ANNOUNCEMENT_MENTIONS = discord.AllowedMentions(everyone=True, users=False, roles=False, replied_user=False)


def normalize_role_name(name: str) -> str:
    # Discord позволяет небуквенные пробелы, невидимые символы и стилизованные буквы.
    text = unicodedata.normalize("NFKC", name)
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    return " ".join(text.casefold().split()).replace(" .", ".").replace(". ", ".")


def can_manage(user: discord.Member | discord.User, role_ids: frozenset[int] = frozenset()) -> bool:
    roles = getattr(user, "roles", ())
    if role_ids:
        return any(role.id in role_ids and not role.is_default() for role in roles)
    return any(normalize_role_name(role.name) in ROLE_NAMES for role in roles)


def has_button(message: discord.Message, custom_id: str) -> bool:
    return any(getattr(button, "custom_id", None) == custom_id
               for row in message.components for button in getattr(row, "children", ()))


def is_result(message: discord.Message) -> bool:
    # Поддержка итогов старой команды /vzpgo при обновлении бота.
    return not message.components and any((embed.title or "").replace("ё", "е") in {
        RESULT_TITLE, "⚔️ Сбор на ВЗП успешно завершен!", "🛡️ Сбор на ВЗП успешно завершен!",
    } for embed in message.embeds)


def published_member_ids(message: discord.Message) -> tuple[int, ...]:
    for embed in message.embeds:
        if embed.title == RESULT_TITLE:
            ids = re.findall(r"(?m)^• <@!?([0-9]{1,20})>$", embed.description or "")
            # Лимит записи не применяется к уже опубликованным составам.
            return tuple(dict.fromkeys(map(int, ids)))
    return ()


async def tell(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


@dataclass
class Applicant:
    name: str
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    approved: bool = False


@dataclass
class Session:
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    message_id: int | None = None
    members: dict[int, Applicant] = field(default_factory=dict)

    def button_id(self, action: str) -> str:
        return f"carbot:vzp:{self.token}:{action}"

    def approved_ids(self) -> tuple[int, ...]:
        return tuple(uid for uid, item in self.members.items() if item.approved)


def member_lines(ids: Iterable[int]) -> str:
    return "\n".join(f"• <@{user_id}>" for user_id in ids) or "—"


def build_announcement(session: Session) -> discord.Embed:
    embed = discord.Embed(
        title=ANNOUNCEMENT_TITLE, description=f"Записались: **{len(session.members)}/{MAX_MEMBERS}**",
        color=discord.Color.blue(),
    )
    embed.add_field(name="⏳ Ожидают подтверждения", inline=False,
                    value=member_lines(uid for uid, item in session.members.items() if not item.approved))
    embed.add_field(name="✅ Подтверждены", inline=False,
                    value=member_lines(uid for uid, item in session.members.items() if item.approved))
    return embed


class RecruitmentView(View):
    def __init__(self, recruitment: VzpRecruitment, *, timeout: float | None):
        super().__init__(timeout=timeout)
        self.recruitment = recruitment

    def add_button(self, callback=None, **kwargs) -> None:
        button = Button(**kwargs)
        if callback is not None:
            button.callback = callback
        self.add_item(button)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        self.recruitment.log(f"⚠️ Ошибка кнопки ВЗП: {type(error).__name__}: {error}")
        with suppress(discord.HTTPException):
            await tell(interaction, "❌ Не удалось выполнить действие. Попробуйте ещё раз.")


class StartView(RecruitmentView):
    def __init__(self, recruitment: VzpRecruitment):
        super().__init__(recruitment, timeout=None)
        self.add_button(partial(recruitment.start, from_panel=True), label="Начать сбор реакций",
                        style=discord.ButtonStyle.success, custom_id=START_BUTTON_ID)
        self.add_button(partial(recruitment.move_to_voice, None), label="В Войс",
                        style=discord.ButtonStyle.secondary, custom_id=VOICE_BUTTON_ID)


class SignupView(RecruitmentView):
    def __init__(self, recruitment: VzpRecruitment, session: Session):
        super().__init__(recruitment, timeout=None)
        self.add_button(partial(recruitment.signup, session.token, True), label="Дать реаку",
                        style=discord.ButtonStyle.success, custom_id=session.button_id("join"))
        self.add_button(partial(recruitment.signup, session.token, False), label="Отказаться",
                        style=discord.ButtonStyle.danger, custom_id=session.button_id("leave"))
        self.add_button(partial(recruitment.show_review, session.token, 0), label="Управление сбором",
                        style=discord.ButtonStyle.secondary, custom_id=session.button_id("review"))


class ReviewView(RecruitmentView):
    def __init__(self, recruitment: VzpRecruitment, session: Session, page: int):
        super().__init__(recruitment, timeout=10 * 60)
        members = list(session.members.items())
        self.pages = max(1, (len(members) + REVIEW_PAGE_SIZE - 1) // REVIEW_PAGE_SIZE)
        self.page = max(0, min(page, self.pages - 1))
        start = self.page * REVIEW_PAGE_SIZE
        for row, (user_id, item) in enumerate(members[start:start + REVIEW_PAGE_SIZE]):
            status = "✅" if item.approved else "⏳"
            name = " ".join(item.name.split())[:65] or str(user_id)
            self.add_button(label=f"{status} {start + row + 1}. {name}", row=row, disabled=True)
            self.add_button(partial(recruitment.decide, session.token, user_id, item.token, True, self.page),
                            emoji="✅", style=discord.ButtonStyle.success, row=row, disabled=item.approved)
            self.add_button(partial(recruitment.decide, session.token, user_id, item.token, False, self.page),
                            emoji="❌", style=discord.ButtonStyle.danger, row=row)

        for label, target, disabled in (
            ("◀", self.page - 1, self.page == 0),
            ("Обновить", self.page, False),
            ("▶", self.page + 1, self.page >= self.pages - 1),
        ):
            self.add_button(partial(recruitment.show_review, session.token, target, edit=True),
                            label=label, row=4, disabled=disabled)
        self.add_button(partial(recruitment.publish, session.token), label="Выкатить список",
                        style=discord.ButtonStyle.primary, row=4)
        self.add_button(partial(recruitment.move_to_voice, session.token), label="В Войс",
                        style=discord.ButtonStyle.secondary, row=4)


class VzpRecruitment:
    def __init__(self, client: discord.Client, channel_id: int, state_file: Path,
                 log: Callable[[str], None], *, guild_id: int = 0, manager_role_ids: frozenset[int] = frozenset(),
                 voice_channel_id: int = DEFAULT_VOICE_CHANNEL_ID):
        self.client = client
        self.channel_id = channel_id
        self.guild_id = guild_id
        self.manager_role_ids = manager_role_ids
        self.voice_channel_id = voice_channel_id
        self.state_file = state_file
        self.log = log
        self.lock = asyncio.Lock()
        self.ready = False
        self.channel: discord.TextChannel | None = None
        self.panel_id: int | None = None
        self.last_result_id: int | None = None
        self.last_approved_ids: tuple[int, ...] = ()
        self.session: Session | None = None
        self.blocked_until: dict[int, float] = {}

    def _load(self) -> None:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        if data.get("channel_id", self.channel_id) != self.channel_id:
            return
        raw = data.get("session")
        session = None if raw is None else Session(
            token=uuid.UUID(hex=raw["token"]).hex, message_id=int(raw["message_id"]),
            members={int(uid): Applicant(**item) for uid, item in raw["members"].items()},
        )
        now = time.time()
        self.blocked_until = {int(uid): float(until) for uid, until in data.get("blocked_until", {}).items()
                              if float(until) > now}
        self.session = session

    def _save(self) -> None:
        now = time.time()
        self.blocked_until = {uid: until for uid, until in self.blocked_until.items() if until > now}
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        try:
            tmp.write_text(json.dumps({
                "channel_id": self.channel_id,
                "session": asdict(self.session) if self.session else None,
                "blocked_until": self.blocked_until,
            }, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.state_file)
        except OSError as exc:
            self.log(f"⚠️ Не удалось сохранить состояние сбора ВЗП: {exc}")

    async def initialize(self) -> None:
        """Переиспользовать панель и итог, восстановить активный сбор и прибрать канал."""
        if not self.channel_id or self.client.user is None:
            return
        async with self.lock:
            if self.ready:
                return
            try:
                channel = self.client.get_channel(self.channel_id) or await self.client.fetch_channel(self.channel_id)
                if not isinstance(channel, discord.TextChannel) or (self.guild_id and channel.guild.id != self.guild_id):
                    self.log(f"⚠️ ВЗП: {self.channel_id} должен быть текстовым каналом настроенного сервера.")
                    return
                member = channel.guild.me
                permissions = channel.permissions_for(member) if member else None
                if not (permissions and permissions.view_channel and permissions.read_message_history):
                    self.log(f"⚠️ Не удалось открыть канал ВЗП {self.channel_id}: нет доступа к истории сообщений.")
                    return
                self.channel = channel
                self._load()
                self.panel_id = self.last_result_id = None
                self.last_approved_ids = ()
                bot_id = self.client.user.id
                async for message in channel.history(limit=None):
                    if message.author.id != bot_id:
                        continue
                    if self.last_result_id is None and is_result(message):
                        self.last_result_id = message.id
                        self.last_approved_ids = published_member_ids(message)
                    if self.panel_id is None and has_button(message, START_BUTTON_ID):
                        self.panel_id = message.id
                    if self.last_result_id is not None and (self.panel_id is not None or self.session):
                        break

                if self.session:
                    message = None
                    with suppress(discord.NotFound):
                        message = await channel.fetch_message(self.session.message_id)
                    if message is not None and message.author.id == bot_id and is_result(message):
                        # Сбой между публикацией результата и записью закрытого состояния на диск.
                        self.session = None
                        self._save()
                    elif (message is None or message.author.id != bot_id
                          or not has_button(message, self.session.button_id("join"))):
                        self.session.message_id = None
                    if self.session:
                        await self._render_announcement(channel, self.session)
                if self.session is None:
                    await self._ensure_panel(channel)
                else:
                    self.panel_id = None  # Старая панель не нужна, пока идёт восстановленный сбор.
            except (discord.HTTPException, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                self.log(f"⚠️ Не удалось подготовить канал ВЗП {self.channel_id}: {exc}")
                return  # Не удаляем историю, если не смогли найти сообщения для сохранения.
            self.ready = True
            await self._purge(channel)

    def _protected_ids(self) -> set[int]:
        live_id = self.session.message_id if self.session else self.panel_id
        return {message_id for message_id in (live_id, self.last_result_id) if message_id is not None}

    def _is_archived_result(self, message: discord.Message) -> bool:
        bot = self.client.user
        return bot is not None and message.author.id == bot.id and is_result(message)

    async def _purge(self, channel: discord.TextChannel) -> None:
        keep = self._protected_ids()
        try:
            await channel.purge(limit=None, check=lambda msg: msg.id not in keep and not self._is_archived_result(msg),
                                reason="Выделенный канал сбора реакций на ВЗП")
        except discord.HTTPException as exc:
            self.log(f"⚠️ Не удалось очистить канал ВЗП {channel.id}: {exc}")

    async def delete_extra(self, message: discord.Message) -> None:
        if not self.channel_id or message.channel.id != self.channel_id or not self.ready:
            return
        async with self.lock:
            if self.ready and message.id not in self._protected_ids() and not self._is_archived_result(message):
                await self._delete(message)

    async def _delete(self, message: discord.Message) -> None:
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            self.log(f"⚠️ Не удалось удалить сообщение ВЗП {message.id}: {exc}")

    async def _ensure_panel(self, channel: discord.TextChannel) -> None:
        payload = {
            "content": "**Сбор реакций на ВЗП**\nНачать сбор и перенести состав могут роли High VZP и Dep.High VZP.",
            "view": StartView(self), "allowed_mentions": NO_MENTIONS,
        }
        if self.panel_id is not None and (self.last_result_id is None or self.panel_id > self.last_result_id):
            with suppress(discord.NotFound):
                await channel.get_partial_message(self.panel_id).edit(**payload)
                return
        self.panel_id = (await channel.send(**payload)).id

    async def _render_announcement(self, channel: discord.TextChannel, session: Session, *, announce: bool = False) -> None:
        payload = {"embed": build_announcement(session), "view": SignupView(self, session),
                   "allowed_mentions": NO_MENTIONS}
        if session.message_id:
            try:
                message = await channel.fetch_message(session.message_id)
                if message.content != ANNOUNCEMENT_TEXT:  # Восстановление объявления старого формата без пинга.
                    await message.edit(content=ANNOUNCEMENT_TEXT, **payload)
                else:
                    await message.edit(**payload)
                return
            except discord.NotFound:
                pass
        if announce:
            payload["allowed_mentions"] = ANNOUNCEMENT_MENTIONS
        session.message_id = (await channel.send(ANNOUNCEMENT_TEXT, **payload)).id
        self._save()

    async def _check(self, interaction: discord.Interaction, *, moderator: bool = False) -> bool:
        if not self.channel_id or interaction.channel_id != self.channel_id:
            text = (f"❌ Сбор реакций доступен только в <#{self.channel_id}>."
                    if self.channel_id else "❌ Сбор реакций на ВЗП отключён.")
        elif moderator and not can_manage(interaction.user, self.manager_role_ids):
            text = "❌ Нужна одна из ролей: High VZP или Dep.High VZP."
        elif not self.ready:
            text = "❌ Панель ВЗП ещё недоступна. Проверьте права бота в канале."
        else:
            return True
        await tell(interaction, text)
        return False

    def _active(self, token: str) -> Session | None:
        return self.session if self.session and self.session.token == token else None

    async def start(self, interaction: discord.Interaction, *, from_panel: bool = False) -> None:
        if not await self._check(interaction, moderator=True):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            channel = self.channel
            if self.session:
                text = "❌ Сбор реакций на ВЗП уже идёт."
            elif from_panel and getattr(interaction.message, "id", None) != self.panel_id:
                text = "❌ Эта кнопка устарела. Используйте текущую панель сбора."
            else:
                self.session = Session()
                try:
                    await self._render_announcement(channel, self.session, announce=True)
                except discord.HTTPException as exc:
                    self.session = None
                    self.log(f"⚠️ Не удалось объявить сбор ВЗП: {exc}")
                    text = "❌ Не удалось объявить сбор. Проверьте права бота."
                else:
                    panel_id, self.panel_id = self.panel_id, None
                    if panel_id:
                        await self._delete(channel.get_partial_message(panel_id))
                    text = "✅ Объявлен сбор реакций на ВЗП."
        await tell(interaction, text)

    async def signup(self, token: str, join: bool, interaction: discord.Interaction) -> None:
        if not await self._check(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            session = self._active(token)
            user_id = interaction.user.id
            if join and self.blocked_until.get(user_id, 0) > time.time():
                text = REJECTION_TEXT
            elif session is None:
                text = "❌ Сбор уже завершён."
            elif join and user_id in session.members:
                text = "❌ Вы уже дали реаку."
            elif join and len(session.members) >= MAX_MEMBERS:
                text = f"❌ Список заполнен ({MAX_MEMBERS} участников)."
            elif not join and user_id not in session.members:
                text = "❌ Вы не записаны на этот сбор."
            else:
                if join:
                    session.members[user_id] = Applicant(interaction.user.display_name)
                    text = "✅ Реака принята. Ожидайте подтверждения."
                else:
                    del session.members[user_id]
                    text = "✅ Вы отказались от участия."
                await self._update_signup(session)
        await tell(interaction, text)

    async def _update_signup(self, session: Session) -> None:
        self._save()
        try:
            await self._render_announcement(self.channel, session)
        except discord.HTTPException as exc:
            self.log(f"⚠️ Не удалось обновить объявление ВЗП: {exc}")

    def _review_payload(self, session: Session | None, page: int, notice: str | None = None) -> dict:
        if session is None:
            return {"content": "Сбор уже завершён.", "embed": None, "view": None}
        view = ReviewView(self, session, page)
        start = view.page * REVIEW_PAGE_SIZE
        visible = list(session.members)[start:start + REVIEW_PAGE_SIZE]
        embed = discord.Embed(title="Управление сбором ВЗП", color=discord.Color.blue(),
                              description=member_lines(visible) if visible else "Пока никто не записался.")
        embed.set_footer(text=f"Страница {view.page + 1}/{view.pages} · В итог попадут только подтверждённые.")
        return {"content": notice, "embed": embed, "view": view, "allowed_mentions": NO_MENTIONS}

    async def show_review(self, token: str, page: int, interaction: discord.Interaction, *, edit: bool = False) -> None:
        if not await self._check(interaction, moderator=True):
            return
        if edit:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            payload = self._review_payload(self._active(token), page)
        await interaction.edit_original_response(**payload)

    async def decide(self, token: str, user_id: int, entry_token: str, approve: bool,
                     page: int, interaction: discord.Interaction) -> None:
        if not await self._check(interaction, moderator=True):
            return
        await interaction.response.defer()
        rejected = False
        async with self.lock:
            session = self._active(token)
            item = session.members.get(user_id) if session else None
            if item is None or item.token != entry_token:
                notice = "Игрок уже вышел из списка или записался заново."
            else:
                if approve:
                    item.approved = True
                    notice = "✅ Игрок подтверждён."
                else:
                    del session.members[user_id]
                    self.blocked_until[user_id] = time.time() + COOLDOWN_SECONDS
                    rejected = True
                    notice = "❌ Игрок исключён, повторная запись заблокирована на 5 минут."
                await self._update_signup(session)
            payload = self._review_payload(session, page, notice)
        try:
            await interaction.edit_original_response(**payload)
        finally:
            if rejected:
                await self._notify_rejected(user_id)

    async def _notify_rejected(self, user_id: int) -> None:
        try:
            user = self.channel.guild.get_member(user_id) or self.client.get_user(user_id)
            if user is None:
                user = await self.client.fetch_user(user_id)
            await user.send(REJECTION_TEXT, allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.NotFound):
            pass  # При закрытых ЛС покажем ту же фразу при попытке записи.
        except discord.HTTPException as exc:
            self.log(f"⚠️ Не удалось отправить уведомление об отказе ВЗП: {exc}")

    async def move_to_voice(self, token: str | None, interaction: discord.Interaction) -> None:
        if not await self._check(interaction, moderator=True):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if token is None:
                current_panel = (not self.session and self.panel_id is not None
                                 and getattr(interaction.message, "id", None) == self.panel_id)
                approved = self.last_approved_ids if current_panel else None
            else:
                session = self._active(token)
                approved = session.approved_ids() if session else None

            if approved is None:
                text = "❌ Эта кнопка устарела. Используйте панель текущего сбора или кнопку под последним списком."
            else:
                text = await self._move_confirmed(approved)
        await tell(interaction, text)

    async def _move_confirmed(self, approved: tuple[int, ...]) -> str:
        if not self.voice_channel_id:
            return "❌ Перенос в войс отключён."
        if not approved:
            return "ℹ️ Нет подтверждённых участников для переноса."

        guild = self.channel.guild
        destination = guild.get_channel(self.voice_channel_id)
        if not isinstance(destination, discord.VoiceChannel) or destination.guild.id != guild.id:
            return f"❌ Голосовой канал <#{self.voice_channel_id}> не найден на этом сервере."
        bot_member = guild.me
        permissions = destination.permissions_for(bot_member) if bot_member else None
        if not (permissions and permissions.view_channel and permissions.connect and permissions.move_members):
            return "❌ В голосовом канале боту нужны права: Просмотр канала, Подключаться и Перемещать участников."

        moved = already = offline = failed = 0
        for user_id in approved:
            member = guild.get_member(user_id)
            voice_state = member.voice if member else None
            source = voice_state.channel if voice_state else None
            if source is None:
                offline += 1
            elif source.id == destination.id:
                already += 1
            else:
                try:
                    await member.move_to(destination, reason="Подтверждённый сбор реакций на ВЗП")
                except discord.HTTPException as exc:
                    failed += 1
                    self.log(f"⚠️ ВЗП: не удалось перенести участника {user_id} в {destination.id}: {exc}")
                else:
                    moved += 1
        return (f"🎙️ <#{destination.id}>: перенесено **{moved}**, уже в канале **{already}**, "
                f"не в голосе **{offline}**, не удалось **{failed}**.")

    async def publish(self, token: str, interaction: discord.Interaction) -> None:
        if not await self._check(interaction, moderator=True):
            return
        await interaction.response.defer()
        async with self.lock:
            session = self._active(token)
            if session is None:
                text = "Сбор уже завершён."
            else:
                channel = self.channel
                approved = session.approved_ids()
                embed = discord.Embed(
                    title=RESULT_TITLE, color=discord.Color.green(),
                    description=member_lines(approved) if approved else "Нет подтверждённых участников.",
                )
                embed.set_footer(text=f"Идут в теру: {len(approved)}")
                try:
                    try:
                        message = await channel.fetch_message(session.message_id)
                        await message.edit(content=None, embed=embed, view=None, allowed_mentions=NO_MENTIONS)
                    except discord.NotFound:
                        message = await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
                except discord.HTTPException as exc:
                    self.log(f"⚠️ Не удалось выкатить список ВЗП: {exc}")
                    await tell(interaction, "❌ Список не опубликован. Сбор остаётся открытым.")
                    return

                self.last_result_id = message.id
                self.last_approved_ids = approved
                self.session = None
                self._save()
                text = "✅ Список участников в теру опубликован."
                try:
                    await self._ensure_panel(channel)
                except discord.HTTPException as exc:
                    self.ready = False  # При следующем подключении заново поднимем панель.
                    self.log(f"⚠️ Не удалось вернуть панель ВЗП: {exc}")
                    text += " Не удалось вернуть кнопку начала сбора — проверьте права бота."
                else:
                    await self._purge(channel)
        await interaction.edit_original_response(content=text, embed=None, view=None)
