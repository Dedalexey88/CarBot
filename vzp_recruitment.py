"""Сбор реакций в выделенном канале ВЗП."""
from __future__ import annotations

import asyncio
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from functools import partial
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
PANEL_CHECK_SECONDS = 30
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
    legacy_titles = {"⚔️ Сбор на ВЗП успешно завершен!", "🛡️ Сбор на ВЗП успешно завершен!"}
    return any(embed.title == RESULT_TITLE or (
        not message.components and (embed.title or "").replace("ё", "е") in legacy_titles
    ) for embed in message.embeds)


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
    def __init__(self, client: discord.Client, channel_id: int, log: Callable[[str], None], *, guild_id: int = 0,
                 manager_role_ids: frozenset[int] = frozenset(), voice_channel_id: int = DEFAULT_VOICE_CHANNEL_ID):
        self.client = client
        self.channel_id = channel_id
        self.guild_id = guild_id
        self.manager_role_ids = manager_role_ids
        self.voice_channel_id = voice_channel_id
        self.log = log
        self.lock = asyncio.Lock()
        self.ready = False
        self._history_ready = False
        self._last_delete_repair: float | None = None
        self.channel: discord.TextChannel | None = None
        self.panel_id: int | None = None
        self.last_result_id: int | None = None
        self.last_approved_ids: tuple[int, ...] = ()
        # Новый процесс начинает без активного сбора и без старых блокировок.
        self.session: Session | None = None
        self.blocked_until: dict[int, float] = {}

    @staticmethod
    def _can_read_history(channel: discord.TextChannel) -> bool:
        member = channel.guild.me
        permissions = channel.permissions_for(member) if member else None
        return bool(permissions and permissions.view_channel and permissions.read_message_history)

    async def _read_history(self, channel: discord.TextChannel) -> bool:
        if not self._can_read_history(channel):
            self.log(f"⚠️ ВЗП: нет права читать историю канала {channel.id}; стартовую очистку пропускаю.")
            return False

        panel_id = self.panel_id
        latest_result = None
        try:
            async for message in channel.history(limit=None):
                if latest_result is None and self._is_archived_result(message):
                    latest_result = message
                elif panel_id is None and self._is_own_panel(message):
                    panel_id = message.id
                if panel_id is not None and latest_result is not None:
                    break
        except (discord.HTTPException, OSError, asyncio.TimeoutError) as exc:
            self.panel_id = panel_id
            self.log(f"⚠️ ВЗП: не удалось прочитать историю канала {channel.id}; стартовую очистку пропускаю: {exc}")
            return False

        self.panel_id = panel_id
        self.last_result_id = latest_result.id if latest_result is not None else None
        self.last_approved_ids = published_member_ids(latest_result) if latest_result is not None else ()
        return True

    async def initialize(self) -> None:
        """Подготовить панель даже тогда, когда чтение старых сообщений временно недоступно."""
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
                self.channel = channel
                history_ready = await self._read_history(channel)
                await self._ensure_panel(channel)
            except (discord.HTTPException, OSError, asyncio.TimeoutError) as exc:
                self._log_panel_error(exc)
                return
            self.ready = True
            self._history_ready = history_ready
            if history_ready:
                await self._purge(channel)

    def _log_panel_error(self, exc: Exception) -> None:
        self.log(f"⚠️ ВЗП: не удалось подготовить панель в канале {self.channel_id}: {exc}. "
                 f"Повтор через {PANEL_CHECK_SECONDS} сек.")

    async def watch_panel(self) -> None:
        while not self.client.is_closed():
            await self.client.wait_until_ready()
            await self.check_panel()
            await asyncio.sleep(PANEL_CHECK_SECONDS)

    async def check_panel(self) -> None:
        if not self.ready:
            await self.initialize()
            return
        async with self.lock:
            channel = self.channel
            if channel is None:
                return
            can_read = self._can_read_history(channel)
            try:
                repair = self.panel_id is None
                if not repair and can_read:
                    try:
                        message = await channel.fetch_message(self.panel_id)
                    except discord.NotFound:
                        self.panel_id = None
                        repair = True
                    else:
                        repair = not self._is_own_panel(message) or not has_button(message, VOICE_BUTTON_ID)
                if repair:
                    await self._ensure_panel(channel)
                if not self._history_ready and can_read and await self._read_history(channel):
                    self._history_ready = True
                    await self._purge(channel)
            except (discord.HTTPException, OSError, asyncio.TimeoutError) as exc:
                self._log_panel_error(exc)

    async def panel_deleted(self, channel_id: int, message_ids: Iterable[int]) -> None:
        if not self.channel_id or channel_id != self.channel_id:
            return
        async with self.lock:
            if not self.ready or self.panel_id is None or self.panel_id not in message_ids:
                return
            self.panel_id = None
            now = time.monotonic()
            if self._last_delete_repair is not None and now - self._last_delete_repair < PANEL_CHECK_SECONDS:
                self.log("⚠️ ВЗП: панель повторно удалена; восстановлю её при следующей проверке.")
                return
            self._last_delete_repair = now
            try:
                await self._ensure_panel(self.channel)
            except (discord.HTTPException, OSError, asyncio.TimeoutError) as exc:
                self._log_panel_error(exc)

    def _protected_ids(self) -> set[int]:
        active_id = self.session.message_id if self.session else None
        return {message_id for message_id in (self.panel_id, self.last_result_id, active_id) if message_id is not None}

    def _is_archived_result(self, message: discord.Message) -> bool:
        bot = self.client.user
        return bot is not None and message.author.id == bot.id and is_result(message)

    def _is_own_panel(self, message: discord.Message) -> bool:
        bot = self.client.user
        return (bot is not None and message.author.id == bot.id
                and has_button(message, START_BUTTON_ID) and not is_result(message))

    def _keep_message(self, message: discord.Message, keep: set[int]) -> bool:
        return message.id in keep or self._is_archived_result(message) or self._is_own_panel(message)

    async def _purge(self, channel: discord.TextChannel) -> None:
        if not self._history_ready:
            return
        keep = self._protected_ids()
        try:
            await channel.purge(limit=None, check=lambda message: not self._keep_message(message, keep),
                                reason="Выделенный канал сбора реакций на ВЗП")
        except discord.HTTPException as exc:
            self.log(f"⚠️ Не удалось очистить канал ВЗП {channel.id}: {exc}")

    async def delete_extra(self, message: discord.Message) -> None:
        if not self.channel_id or message.channel.id != self.channel_id or not self.ready:
            return
        async with self.lock:
            if self.ready and not self._keep_message(message, self._protected_ids()):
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
        if self.panel_id is not None:
            try:
                await channel.get_partial_message(self.panel_id).edit(**payload)
            except discord.NotFound:
                self.panel_id = None
        if self.panel_id is None:
            self.panel_id = (await channel.send(**payload)).id
        self.log(f"✅ ВЗП: панель {self.panel_id} готова в канале {channel.id}.")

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

    def _is_control_message(self, message: discord.Message | None) -> bool:
        return message is not None and (
            message.id == self.panel_id or self._is_own_panel(message)
            or (message.id == self.last_result_id and has_button(message, START_BUTTON_ID))
        )

    async def start(self, interaction: discord.Interaction, *, from_panel: bool = False) -> None:
        if not await self._check(interaction, moderator=True):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if from_panel and not self._is_control_message(interaction.message):
                text = "❌ Эта кнопка устарела. Используйте текущую панель сбора."
            elif self.session:
                text = "❌ Сбор реакций на ВЗП уже идёт."
            else:
                self.session = Session()
                try:
                    await self._render_announcement(self.channel, self.session, announce=True)
                except discord.HTTPException as exc:
                    self.session = None
                    self.log(f"⚠️ Не удалось объявить сбор ВЗП: {exc}")
                    text = "❌ Не удалось объявить сбор. Проверьте права бота."
                else:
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
        now = time.time()
        self.blocked_until = {uid: until for uid, until in self.blocked_until.items() if until > now}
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
                message = interaction.message
                if not self._is_control_message(message) or (self.session and message.id == self.last_result_id):
                    approved = None
                else:
                    approved = self.session.approved_ids() if self.session else self.last_approved_ids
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
                payload = {"embed": embed, "view": StartView(self), "allowed_mentions": NO_MENTIONS}
                try:
                    try:
                        message = await channel.fetch_message(session.message_id)
                        await message.edit(content=None, **payload)
                    except discord.NotFound:
                        message = await channel.send(**payload)
                except discord.HTTPException as exc:
                    self.log(f"⚠️ Не удалось выкатить список ВЗП: {exc}")
                    await tell(interaction, "❌ Список не опубликован. Сбор остаётся открытым.")
                    return

                previous_result_id = self.last_result_id
                self.last_result_id = message.id
                self.last_approved_ids = approved
                self.session = None
                text = "✅ Список участников в теру опубликован."
                if previous_result_id is not None and previous_result_id != message.id:
                    try:
                        await channel.get_partial_message(previous_result_id).edit(view=None, allowed_mentions=NO_MENTIONS)
                    except discord.NotFound:
                        pass
                    except discord.HTTPException as exc:
                        self.log(f"⚠️ Не удалось убрать кнопки с предыдущего списка ВЗП: {exc}")
                await self._purge(channel)
        await interaction.edit_original_response(content=text, embed=None, view=None)
