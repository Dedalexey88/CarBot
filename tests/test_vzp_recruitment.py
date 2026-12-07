"""Кнопки, история сборов и перенос в голос без Discord-соединения."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

import vzp_recruitment as vzp


ANNOUNCEMENT_CONTENT = "@everyone Объявлен сбор реакций на ВЗП!"
DEFAULT_VOICE_CHANNEL_ID = 1578832208653848596
MOVE_REASON = "Подтверждённый сбор реакций на ВЗП"


def http_error(exception, status):
    return exception(SimpleNamespace(status=status, reason="test"), "test")


class FakeMessage:
    def __init__(self, channel, message_id, author_id, *, content=None, embed=None, view=None, pinned=False, **_):
        self.channel = channel
        self.id = message_id
        self.author = SimpleNamespace(id=author_id)
        self.pinned = pinned
        self.deleted = False
        self.content = content
        self.embed = embed
        self.view = view
        self.edits = []

    @property
    def components(self):
        return [SimpleNamespace(children=self.view.children)] if self.view else []

    @property
    def embeds(self):
        return [self.embed] if self.embed else []

    async def edit(self, **kwargs):
        if self.deleted:
            raise http_error(discord.NotFound, 404)
        self.edits.append(kwargs)
        for name in {"content", "embed", "view"} & kwargs.keys():
            setattr(self, name, kwargs[name])
        return self

    async def delete(self):
        self.deleted = True


class FakeChannel(discord.TextChannel):
    def __init__(self, channel_id):
        self.id = channel_id
        self.guild = SimpleNamespace(
            id=987, me=SimpleNamespace(id=1),
            get_channel=mock.Mock(return_value=None), get_member=mock.Mock(return_value=None),
        )
        self.permissions = discord.Permissions(view_channel=True, read_message_history=True, manage_messages=True)
        self.posts = []
        self.sends = []
        self.purges = 0

    def permissions_for(self, member):
        return self.permissions

    @property
    def live(self):
        return [message for message in self.posts if not message.deleted]

    def post(self, author_id=1, **kwargs):
        message = FakeMessage(self, len(self.posts) + 1, author_id, **kwargs)
        self.posts.append(message)
        return message

    async def send(self, content=None, **kwargs):
        self.sends.append({"content": content, **kwargs})
        return self.post(content=content, **kwargs)

    async def fetch_message(self, message_id):
        try:
            return next(message for message in self.live if message.id == message_id)
        except StopIteration:
            raise http_error(discord.NotFound, 404) from None

    def get_partial_message(self, message_id):
        return self.posts[message_id - 1]

    async def history(self, *, limit):
        for message in list(reversed(self.live))[:limit]:
            yield message

    async def purge(self, *, limit, check, reason):
        self.purges += 1
        self.last_purge_limit = limit
        for message in self.live:
            if check(message):
                await message.delete()


def user(user_id, name, *roles):
    return SimpleNamespace(
        id=user_id, display_name=name,
        roles=[role if not isinstance(role, str) else fake_role(index, role) for index, role in enumerate(roles, 100)],
        send=mock.AsyncMock(),
    )


def fake_role(role_id, name, *, default=False):
    return SimpleNamespace(id=role_id, name=name, is_default=lambda: default)


def voice_member(user_id, name, channel):
    member = user(user_id, name)
    member.voice = SimpleNamespace(channel=channel) if channel is not None else None
    member.move_to = mock.AsyncMock()
    return member


def interaction(member, channel_id, message=None):
    response = mock.Mock()
    response.is_done.return_value = False

    async def done(*args, **kwargs):
        response.is_done.return_value = True

    response.defer = mock.AsyncMock(side_effect=done)
    response.send_message = mock.AsyncMock(side_effect=done)
    return SimpleNamespace(user=member, channel_id=channel_id, message=message, response=response,
                           followup=SimpleNamespace(send=mock.AsyncMock()), edit_original_response=mock.AsyncMock())


def button(view, label):
    for item in view.children:
        if item.label == label:
            return item
    raise AssertionError(f"В {type(view).__name__} нет кнопки {label!r}")


class VzpRecruitmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = FakeChannel(1538899458157318165)
        self.client = mock.Mock(user=SimpleNamespace(id=1))
        self.client.get_channel.return_value = self.channel
        self.client.get_user.return_value = None
        self.client.fetch_user = mock.AsyncMock()
        self.log = mock.Mock()
        self.high = user(42, "Высокий", "High VZP")
        self.dep = user(43, "Зам", "Dep.High VZP")
        self.player = user(44, "Игрок")
        self.recruitment = self.new_recruitment()

    def new_recruitment(self, *, guild_id=987, **kwargs):
        return vzp.VzpRecruitment(self.client, self.channel.id, self.log, guild_id=guild_id, **kwargs)

    def post_result(self, *member_ids, author_id=1, view=None):
        description = "\n".join(f"• <@{uid}>" for uid in member_ids)
        return self.channel.post(author_id, embed=discord.Embed(title=vzp.RESULT_TITLE, description=description),
                                 view=view)

    def voice_channel(self, channel_id=DEFAULT_VOICE_CHANNEL_ID, **overrides):
        permissions = dict(view_channel=True, connect=True, move_members=True)
        permissions.update(overrides)
        channel = mock.Mock(spec=discord.VoiceChannel, id=channel_id, guild=self.channel.guild)
        channel.permissions_for.return_value = discord.Permissions(**permissions)
        return channel

    def cache_members(self, *members):
        self.channel.guild.get_member.side_effect = {member.id: member for member in members}.get

    def assert_one_announcement_ping(self, before):
        self.assertEqual(len(self.channel.sends), before + 1)
        self.assertEqual(self.channel.sends[before]["content"], ANNOUNCEMENT_CONTENT)
        self.assertEqual(self.channel.sends[before]["allowed_mentions"].to_dict(), {"parse": ["everyone"]})

    def assert_no_mentions(self, payload):
        self.assertEqual(payload["allowed_mentions"].to_dict(), {"parse": []})

    def assert_ephemeral_notice(self, click):
        replies = [reply.await_args for reply in (click.response.send_message, click.followup.send)
                   if reply.await_count]
        self.assertEqual(len(replies), 1)
        self.assertIs(replies[0].kwargs.get("ephemeral"), True)

    def assert_voice_counts(self, click, *, moved, already=0, offline=0, failed=0):
        click.followup.send.assert_awaited_once()
        args, kwargs = click.followup.send.await_args
        self.assertIs(kwargs.get("ephemeral"), True)
        for label, count in (("перенесено", moved), ("уже в канале", already),
                             ("не в голосе", offline), ("не удалось", failed)):
            self.assertRegex(args[0].casefold(), rf"{label}[:\s*]+{count}\b")

    def assert_start_controls(self, message):
        self.assertIsInstance(message.view, vzp.StartView)
        self.assertEqual([item.label for item in message.view.children], ["Начать сбор реакций", "В Войс"])
        self.assertTrue(message.view.is_persistent())

    async def canonical_panel(self, recruitment):
        panel = await self.channel.fetch_message(recruitment.panel_id)
        self.assert_start_controls(panel)
        return panel

    async def click(self, member, view, label, *, message=None):
        click = interaction(member, self.channel.id, message)
        await button(view, label).callback(click)
        return click

    async def start(self, *, message=None):
        panel = await self.canonical_panel(self.recruitment)
        source = panel if message is None else message
        await self.click(self.high, source.view, "Начать сбор реакций", message=source)
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        return await self.channel.fetch_message(self.recruitment.session.message_id)

    async def review(self, moderator, announcement):
        opened = await self.click(moderator, announcement.view, "Управление сбором")
        opened.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return opened.edit_original_response.await_args.kwargs["view"]

    async def test_cleanup_keeps_own_panels_and_all_own_results(self):
        legacy = [self.channel.post(embed=discord.Embed(title=f"{icon} Сбор на ВЗП успешно {ending}!"))
                  for icon in ("⚔️", "🛡️") for ending in ("завершён", "завершен")]
        previous = self.post_result(50)
        stored_panels = [self.channel.post(view=vzp.StartView(self.recruitment)) for _ in range(2)]
        result = self.post_result(51, view=vzp.StartView(self.recruitment))
        forged_result = self.channel.post(123, embed=discord.Embed(title=vzp.RESULT_TITLE), pinned=True)
        forged_panel = self.channel.post(123, view=vzp.StartView(self.recruitment))
        other = FakeChannel(123).post(456)

        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        self.assertIn(panel, stored_panels)
        self.assert_start_controls(result)
        self.assertTrue(forged_result.deleted)
        self.assertTrue(forged_panel.deleted)
        self.assertEqual(self.channel.sends, [])

        new_own_panel = self.channel.post(view=vzp.StartView(self.recruitment))
        new_forgery = self.channel.post(123, view=vzp.StartView(self.recruitment))
        kept = [*legacy, previous, *stored_panels, result, new_own_panel]
        for message in [*kept, new_forgery, other]:
            await self.recruitment.delete_extra(message)
        self.assertTrue(new_forgery.deleted)
        self.assertFalse(other.deleted)
        self.assertEqual(self.channel.live, kept)
        self.assertIsNone(self.channel.last_purge_limit)
        await self.recruitment.initialize()  # Повторный on_ready не отправляет новую панель.
        self.assertEqual(self.channel.purges, 1)
        self.assertEqual(self.channel.live, kept)

    async def test_wrong_guild_does_not_publish_or_purge(self):
        old = self.channel.post(123)
        wrong_guild = self.new_recruitment(guild_id=123)
        await wrong_guild.initialize()
        self.assertFalse(wrong_guild.ready)
        self.assertEqual(self.channel.live, [old])
        self.assertEqual(self.channel.sends, [])
        self.assertEqual(self.channel.purges, 0)

    async def test_initialize_without_history_permission_still_publishes_panel(self):
        result = self.post_result(50)
        old = self.channel.post(123)
        self.channel.permissions.read_message_history = False
        with mock.patch.object(self.channel, "fetch_message", wraps=self.channel.fetch_message) as fetch:
            await self.recruitment.initialize()
            await self.recruitment.check_panel()
        fetch.assert_not_awaited()
        self.assertTrue(self.recruitment.ready)
        panel = await self.canonical_panel(self.recruitment)
        self.assertEqual(self.channel.live, [result, old, panel])
        self.assertEqual(self.channel.purges, 0)
        self.assertEqual(len(self.channel.sends), 1)
        self.assert_no_mentions(self.channel.sends[0])

        self.channel.permissions.read_message_history = True
        await self.recruitment.check_panel()
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        self.assertEqual(self.recruitment.last_approved_ids, (50,))
        self.assertEqual(self.channel.live, [result, panel])
        self.assertEqual(self.channel.purges, 1)

    async def test_check_panel_recovers_history_after_interrupted_startup_scan(self):
        old_panel = self.channel.post(view=vzp.StartView(self.recruitment))
        result = self.post_result(50, 51, view=vzp.StartView(self.recruitment))
        junk = self.channel.post(123)

        async def interrupted_history(*, limit):
            yield junk
            raise http_error(discord.HTTPException, 503)

        with mock.patch.object(self.channel, "history", interrupted_history):
            await self.recruitment.initialize()
        self.assertTrue(self.recruitment.ready)
        panel = await self.canonical_panel(self.recruitment)
        self.assertEqual(self.channel.live, [old_panel, result, junk, panel])
        self.assertEqual(self.channel.purges, 0)
        self.assertEqual(len(self.channel.sends), 1)
        self.assert_no_mentions(self.channel.sends[0])

        await self.recruitment.check_panel()
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        self.assertEqual(self.recruitment.last_result_id, result.id)
        self.assertEqual(self.recruitment.last_approved_ids, (50, 51))
        self.assertEqual(self.channel.live, [old_panel, result, panel])
        self.assertEqual(self.channel.purges, 1)
        await self.recruitment.check_panel()
        self.assertEqual(self.channel.purges, 1)
        self.assertEqual(len(self.channel.sends), 1)

    async def test_watch_panel_waits_for_ready_and_checks_every_thirty_seconds(self):
        calls = mock.Mock(wait_ready=mock.AsyncMock(), check=mock.AsyncMock(), sleep=mock.AsyncMock())
        with (
            mock.patch.object(self.client, "is_closed", side_effect=[False, False, True]),
            mock.patch.object(self.client, "wait_until_ready", calls.wait_ready),
            mock.patch.object(self.recruitment, "check_panel", calls.check),
            mock.patch.object(vzp.asyncio, "sleep", calls.sleep),
        ):
            await self.recruitment.watch_panel()
        self.assertEqual(calls.mock_calls, [mock.call.wait_ready(), mock.call.check(), mock.call.sleep(30)] * 2)
        for action in (calls.wait_ready, calls.check, calls.sleep):
            self.assertEqual(action.await_count, 2)

    async def test_check_panel_retries_initialize_after_failed_send(self):
        result = self.post_result(50)
        junk = self.channel.post(123)
        temporary = http_error(discord.HTTPException, 503)
        with mock.patch.object(self.channel, "send", side_effect=temporary) as send:
            await self.recruitment.initialize()
        send.assert_awaited_once()
        self.assertFalse(self.recruitment.ready)
        self.assertEqual(self.channel.live, [result, junk])
        self.assertEqual(self.channel.purges, 0)

        await self.recruitment.check_panel()
        self.assertTrue(self.recruitment.ready)
        panel = await self.canonical_panel(self.recruitment)
        self.assertEqual(self.channel.live, [result, panel])
        self.assertEqual(len(self.channel.sends), 1)
        self.assert_no_mentions(self.channel.sends[0])

    async def test_check_panel_recreates_only_after_not_found(self):
        await self.recruitment.initialize()
        original = await self.canonical_panel(self.recruitment)
        before = len(self.channel.sends)
        temporary = http_error(discord.HTTPException, 503)
        with mock.patch.object(self.channel, "fetch_message", side_effect=temporary) as fetch:
            await self.recruitment.check_panel()
        fetch.assert_awaited_once_with(original.id)
        self.assertIs(await self.canonical_panel(self.recruitment), original)
        self.assertEqual(len(self.channel.sends), before)

        await original.delete()
        await self.recruitment.check_panel()  # FakeChannel.fetch_message поднимает Discord NotFound.
        replacement = await self.canonical_panel(self.recruitment)
        self.assertNotEqual(replacement.id, original.id)
        self.assertEqual(self.channel.live, [replacement])
        self.assert_no_mentions(self.channel.sends[-1])
        edits_before = len(replacement.edits)
        await self.recruitment.check_panel()
        self.assertIs(await self.canonical_panel(self.recruitment), replacement)
        self.assertEqual(len(replacement.edits), edits_before)
        self.assertEqual(len(self.channel.sends), before + 1)

    async def test_check_panel_restores_missing_components_on_same_message(self):
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        before = len(self.channel.sends)
        for missing in ("В Войс", None):
            with self.subTest(missing=missing):
                if missing is None:
                    panel.view = None
                else:
                    panel.view.remove_item(button(panel.view, missing))
                edits_before = len(panel.edits)
                await self.recruitment.check_panel()
                self.assertIs(await self.canonical_panel(self.recruitment), panel)
                self.assertGreater(len(panel.edits), edits_before)
                self.assert_no_mentions(panel.edits[-1])
        self.assertEqual(self.channel.live, [panel])
        self.assertEqual(len(self.channel.sends), before)

    async def test_panel_deleted_restores_only_current_id_and_preserves_active_collection(self):
        result = self.post_result(50)
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        announcement = await self.start()
        await self.click(self.player, announcement.view, "Дать реаку")
        session = self.recruitment.session
        session.members[self.player.id].approved = True
        deadline = vzp.time.time() + 60
        self.recruitment.blocked_until[45] = deadline
        before = len(self.channel.sends)

        await self.recruitment.panel_deleted(self.channel.id + 1, {panel.id})
        await self.recruitment.panel_deleted(self.channel.id, {result.id, announcement.id})
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        self.assertEqual(len(self.channel.sends), before)

        await panel.delete()
        ids = {panel.id, 999}
        await self.recruitment.panel_deleted(self.channel.id, ids)
        replacement = await self.canonical_panel(self.recruitment)
        self.assertNotEqual(replacement.id, panel.id)
        self.assertEqual(self.channel.live, [result, announcement, replacement])
        self.assertIs(self.recruitment.session, session)
        self.assertTrue(session.members[self.player.id].approved)
        self.assertEqual(self.recruitment.blocked_until, {45: deadline})
        self.assert_no_mentions(self.channel.sends[-1])

        await self.recruitment.panel_deleted(self.channel.id, ids)
        self.assertIs(await self.canonical_panel(self.recruitment), replacement)
        self.assertEqual(len(self.channel.sends), before + 1)

    async def test_check_panel_retries_failed_recovery_from_delete_event(self):
        await self.recruitment.initialize()
        original = await self.canonical_panel(self.recruitment)
        original_id = original.id
        await original.delete()
        temporary = http_error(discord.HTTPException, 503)
        with mock.patch.object(self.channel, "send", side_effect=temporary) as send:
            await self.recruitment.panel_deleted(self.channel.id, {original_id})
        send.assert_awaited_once()
        self.assertEqual(self.channel.live, [])

        await self.recruitment.check_panel()
        replacement = await self.canonical_panel(self.recruitment)
        self.assertNotEqual(replacement.id, original_id)
        self.assertEqual(self.channel.live, [replacement])
        self.assertEqual(len(self.channel.sends), 2)
        self.assert_no_mentions(self.channel.sends[-1])

    async def test_only_roles_and_one_concurrent_start(self):
        await self.recruitment.initialize()
        panel = await self.channel.fetch_message(self.recruitment.panel_id)
        rejected = await self.click(self.player, panel.view, "Начать сбор реакций", message=panel)
        self.assertIn("High VZP", rejected.response.send_message.await_args.args[0])
        self.assertIsNone(self.recruitment.session)
        elsewhere = interaction(self.high, 123)
        await self.recruitment.start(elsewhere)
        elsewhere.response.send_message.assert_awaited_once()
        self.assertIsNone(self.recruitment.session)
        sent_before = len(self.channel.sends)
        command = interaction(self.dep, self.channel.id)
        panel_click, _ = await asyncio.gather(
            self.click(self.high, panel.view, "Начать сбор реакций", message=panel),
            self.recruitment.start(command),  # Тот же вход, который вызывает /vzpgo.
        )
        self.assert_one_announcement_ping(sent_before)
        announcement = await self.channel.fetch_message(self.recruitment.session.message_id)
        self.assertEqual(self.channel.live, [panel, announcement])
        self.assert_start_controls(panel)
        self.assertEqual(announcement.embed.title, vzp.ANNOUNCEMENT_TITLE)
        self.assertEqual(sum("уже идёт" in click.followup.send.await_args.args[0]
                             for click in (panel_click, command)), 1)
        self.assertTrue(announcement.view.is_persistent())

    async def test_command_entrypoint_also_sends_the_one_announcement_ping(self):
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        sent_before = len(self.channel.sends)
        await self.recruitment.start(interaction(self.dep, self.channel.id))
        self.assert_one_announcement_ping(sent_before)
        announcement = await self.channel.fetch_message(self.recruitment.session.message_id)
        self.assertEqual(self.channel.live, [panel, announcement])
        self.assertEqual(announcement.embed.title, vzp.ANNOUNCEMENT_TITLE)

    async def test_role_name_accepts_formatting_but_not_substrings(self):
        for name in ("Dep. High VZP", "Dep . High\u00a0VZP", "\u200bHigh  VZP", "𝐇𝐢𝐠𝐡 VZP"):
            with self.subTest(name=name):
                self.assertTrue(vzp.can_manage(user(42, "Игрок", name)))
        self.assertFalse(vzp.can_manage(user(42, "Игрок", "Former High VZP")))

    async def test_roles_by_id_allow_renamed_role_and_reject_name_match(self):
        self.recruitment = self.new_recruitment(manager_role_ids=frozenset({500, 501, 987}))
        await self.recruitment.initialize()
        panel = await self.channel.fetch_message(self.recruitment.panel_id)
        renamed = user(45, "Командир", fake_role(500, "👑 Штаб"))
        deputy = user(46, "Заместитель", fake_role(501, "Заместитель ВЗП"))
        other = user(47, "Игрок", fake_role(502, "High VZP"), fake_role(987, "@everyone", default=True))
        denied = await self.click(other, panel.view, "Начать сбор реакций", message=panel)
        denied.response.send_message.assert_awaited_once()
        self.assertIsNone(self.recruitment.session)

        await self.click(renamed, panel.view, "Начать сбор реакций", message=panel)
        announcement = await self.channel.fetch_message(self.recruitment.session.message_id)
        denied = await self.click(other, announcement.view, "Управление сбором")
        denied.response.send_message.assert_awaited_once()
        await self.review(deputy, announcement)

    async def test_signup_moderation_and_publication(self):
        legacy = self.channel.post(embed=discord.Embed(title="🛡️ Сбор на ВЗП успешно завершён!"))
        previous = self.post_result(50)
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        announcement = await self.start()
        signup = announcement.view
        approved = self.player
        kicked, left, pending = user(45, "Исключён"), user(46, "Передумал"), user(47, "Ожидает")
        self.client.get_user.return_value = kicked
        for member in (approved, kicked, left, pending):
            await self.click(member, announcement.view, "Дать реаку")
        duplicate = await self.click(approved, announcement.view, "Дать реаку")
        self.assertIn("уже дали", duplicate.followup.send.await_args.args[0])
        await self.click(left, announcement.view, "Отказаться")
        self.assertNotIn(left.id, self.recruitment.session.members)
        self.assertIn(f"<@{approved.id}>", announcement.embed.fields[0].value)

        extra = self.channel.post(321, pinned=True)
        await self.recruitment.delete_extra(extra)
        await self.recruitment.delete_extra(panel)
        await self.recruitment.delete_extra(announcement)
        self.assertTrue(extra.deleted)
        self.assertEqual(self.channel.live, [legacy, previous, panel, announcement])

        blocked = await self.click(approved, announcement.view, "Управление сбором")
        blocked.response.send_message.assert_awaited_once()
        blocked.edit_original_response.assert_not_awaited()
        review = await self.review(self.dep, announcement)
        unauthorized_publish = await self.click(approved, review, "Выкатить список")
        unauthorized_publish.response.send_message.assert_awaited_once()
        self.assertIsNotNone(self.recruitment.session)
        approve_button = next(b for b in review.children if b.row == 0 and b.emoji and b.emoji.name == "✅")
        untrusted = interaction(approved, self.channel.id)
        await approve_button.callback(untrusted)
        self.assertFalse(self.recruitment.session.members[approved.id].approved)

        approval = interaction(self.dep, self.channel.id)
        await approve_button.callback(approval)
        self.assertTrue(self.recruitment.session.members[approved.id].approved)
        review = approval.edit_original_response.await_args.kwargs["view"]
        reject_button = next(b for b in review.children if b.row == 1 and b.emoji and b.emoji.name == "❌")
        rejection = interaction(self.high, self.channel.id)
        now = vzp.time.time()
        with mock.patch.object(vzp.time, "time", return_value=now):
            await reject_button.callback(rejection)
        self.assertEqual(self.recruitment.blocked_until[kicked.id], now + 300)
        self.assertNotIn(kicked.id, self.recruitment.session.members)
        kicked.send.assert_awaited_once_with(vzp.REJECTION_TEXT, allowed_mentions=vzp.NO_MENTIONS)
        retry = await self.click(kicked, announcement.view, "Дать реаку")
        retry.followup.send.assert_awaited_once_with(vzp.REJECTION_TEXT, ephemeral=True)

        publish = rejection.edit_original_response.await_args.kwargs["view"]
        await self.click(self.dep, publish, "Выкатить список")
        self.assertIsNone(self.recruitment.session)
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        self.assertEqual(self.channel.live, [legacy, previous, panel, announcement])
        self.assertFalse(announcement.content)
        self.assert_start_controls(announcement)
        self.assertEqual(len(announcement.embeds), 1)
        self.assertIsInstance(announcement.embed, discord.Embed)
        self.assertEqual(announcement.embed.title, vzp.RESULT_TITLE)
        self.assertEqual(announcement.embed.description, f"• <@{approved.id}>")
        self.assert_no_mentions(announcement.edits[-1])

        newest = await self.start()
        stale = await self.click(approved, signup, "Дать реаку")
        self.assertIn("завершён", stale.followup.send.await_args.args[0])
        with mock.patch.object(vzp.time, "time", return_value=now + 299):
            retry = await self.click(kicked, newest.view, "Дать реаку")
        retry.followup.send.assert_awaited_once_with(vzp.REJECTION_TEXT, ephemeral=True)
        with mock.patch.object(vzp.time, "time", return_value=now + 300):
            await self.click(kicked, newest.view, "Дать реаку")
        self.assertIn(kicked.id, self.recruitment.session.members)

    async def test_only_latest_result_buttons_are_usable_and_panel_survives_two_publications(self):
        destination, source = self.voice_channel(), self.voice_channel(80)
        self.channel.guild.get_channel.return_value = destination
        historical = voice_member(50, "Первый состав", source)
        current = voice_member(51, "Следующий состав", source)
        self.cache_members(historical, current)
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)

        async def publish(announcement):
            review = await self.review(self.dep, announcement)
            await self.click(self.dep, review, "Выкатить список")
            self.assertIsNone(self.recruitment.session)
            self.assert_start_controls(announcement)

        first = await self.start()
        self.recruitment.session.members[historical.id] = vzp.Applicant(historical.display_name, approved=True)
        await publish(first)
        first_view = first.view
        first_content, first_embed = first.content, first.embed.to_dict()
        sent_before = len(self.channel.sends)
        second = await self.start(message=first)
        self.assert_one_announcement_ping(sent_before)
        self.recruitment.session.members[current.id] = vzp.Applicant(current.display_name, approved=True)

        denied = await self.click(self.high, first_view, "В Войс", message=first)
        self.assert_ephemeral_notice(denied)
        self.channel.guild.get_channel.assert_not_called()
        moving = await self.click(self.high, panel.view, "В Войс", message=panel)
        self.assert_voice_counts(moving, moved=1)
        current.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        historical.move_to.assert_not_awaited()
        current.move_to.reset_mock()
        self.channel.guild.get_channel.reset_mock()

        await publish(second)
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        self.assertEqual(self.channel.live, [panel, first, second])
        self.assertEqual((first.content, first.embed.to_dict()), (first_content, first_embed))
        self.assertEqual(first.components, [])
        for label in ("Начать сбор реакций", "В Войс"):
            with self.subTest(label=label):
                stale = await self.click(self.high, first_view, label, message=first)
                self.assert_ephemeral_notice(stale)
        self.assertIsNone(self.recruitment.session)
        self.assert_one_announcement_ping(sent_before)
        self.channel.guild.get_channel.assert_not_called()

        moving = await self.click(self.high, second.view, "В Войс", message=second)
        self.assert_voice_counts(moving, moved=1)
        current.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        historical.move_to.assert_not_awaited()

    async def test_stale_review_button_does_not_reject_new_application(self):
        await self.recruitment.initialize()
        announcement = await self.start()
        await self.click(self.player, announcement.view, "Дать реаку")
        old_review = await self.review(self.dep, announcement)
        await self.click(self.player, announcement.view, "Отказаться")
        await self.click(self.player, announcement.view, "Дать реаку")
        old_reject = next(b for b in old_review.children if b.emoji and b.emoji.name == "❌")
        rejected = interaction(self.dep, self.channel.id)
        await old_reject.callback(rejected)
        self.assertIn(self.player.id, self.recruitment.session.members)
        self.assertNotIn(self.player.id, self.recruitment.blocked_until)

    async def test_restart_clears_collection_and_cooldown_but_keeps_panel_and_rosters(self):
        destination, source = self.voice_channel(), self.voice_channel(80)
        self.channel.guild.get_channel.return_value = destination
        published = voice_member(51, "Участник опубликованного состава", source)
        self.cache_members(published)
        previous = self.post_result(50)
        panel = self.channel.post(view=vzp.StartView(self.recruitment))
        latest = self.post_result(published.id, view=vzp.StartView(self.recruitment))
        await self.recruitment.initialize()
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        before_start = len(self.channel.sends)
        announcement = await self.start()
        await self.click(self.player, announcement.view, "Дать реаку")
        self.assertTrue(announcement.edits)
        for edit in announcement.edits:
            self.assert_no_mentions(edit)
        session = self.recruitment.session
        session.members[self.player.id].approved = True
        blocked = user(55, "Заблокирован")
        self.recruitment.blocked_until[blocked.id] = vzp.time.time() + 60

        await self.recruitment.initialize()  # Повторный on_ready, не перезапуск процесса.
        self.assertIs(self.recruitment.session, session)
        self.assertTrue(self.recruitment.session.members[self.player.id].approved)
        self.assertEqual(self.channel.live, [previous, panel, latest, announcement])
        retry = await self.click(blocked, announcement.view, "Дать реаку")
        retry.followup.send.assert_awaited_once_with(vzp.REJECTION_TEXT, ephemeral=True)

        panel_edits_before_restart = len(panel.edits)
        restarted = self.new_recruitment()
        await restarted.initialize()
        self.assertIsNone(restarted.session)
        self.assertEqual(restarted.blocked_until, {})
        self.assertIs(await self.canonical_panel(restarted), panel)
        self.assert_start_controls(latest)
        self.assertTrue(announcement.deleted)
        self.assertEqual(self.channel.live, [previous, panel, latest])
        self.assert_one_announcement_ping(before_start)
        for edit in panel.edits[panel_edits_before_restart:]:
            self.assert_no_mentions(edit)

        # Старое сообщение Discord остаётся, но persistent callback после рестарта привязан к новому экземпляру.
        view = vzp.StartView(restarted)
        move = await self.click(self.dep, view, "В Войс", message=latest)
        published.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        self.assert_voice_counts(move, moved=1)
        await self.click(self.dep, view, "Начать сбор реакций", message=latest)
        self.assertIsNotNone(restarted.session)
        self.assertNotEqual(restarted.session.token, session.token)
        fresh = await self.channel.fetch_message(restarted.session.message_id)
        self.assertEqual(restarted.session.members, {})
        stale = interaction(self.player, self.channel.id, announcement)
        await restarted.signup(session.token, True, stale)
        self.assert_ephemeral_notice(stale)
        self.assertNotIn(self.player.id, restarted.session.members)
        await self.click(blocked, fresh.view, "Дать реаку")
        self.assertIn(blocked.id, restarted.session.members)

    async def test_missing_announcement_is_recreated_without_ping_in_same_process(self):
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        before_start = len(self.channel.sends)
        announcement = await self.start()
        self.assert_one_announcement_ping(before_start)
        await self.click(self.player, announcement.view, "Дать реаку")
        session = self.recruitment.session
        signup = announcement.view
        await announcement.delete()

        joined = user(45, "Новый участник")
        await self.click(joined, signup, "Дать реаку", message=announcement)
        replacement = await self.channel.fetch_message(session.message_id)
        self.assertEqual(self.channel.live, [panel, replacement])
        self.assertNotEqual(replacement.id, announcement.id)
        self.assertEqual(replacement.embed.title, vzp.ANNOUNCEMENT_TITLE)
        self.assertIs(self.recruitment.session, session)
        self.assertEqual(set(session.members), {self.player.id, joined.id})
        self.assertEqual(len(self.channel.sends), before_start + 2)
        self.assert_no_mentions(self.channel.sends[-1])

    async def test_signup_caps_at_twenty_and_reopens_after_withdrawal(self):
        await self.recruitment.initialize()
        announcement = await self.start()
        players = [user(uid, f"Игрок {uid}") for uid in range(100, 121)]
        for player in players[:20]:
            await self.click(player, announcement.view, "Дать реаку")
        self.assertIn("20/20", announcement.embed.description)

        extra = players[-1]
        denied = await self.click(extra, announcement.view, "Дать реаку")
        denied.followup.send.assert_awaited_once_with("❌ Список заполнен (20 участников).", ephemeral=True)
        self.assertNotIn(extra.id, self.recruitment.session.members)

        await self.click(players[0], announcement.view, "Отказаться")
        await self.click(extra, announcement.view, "Дать реаку")
        self.assertIn(extra.id, self.recruitment.session.members)
        self.assertEqual(len(self.recruitment.session.members), 20)

    async def test_old_published_roster_is_not_trimmed_to_new_signup_limit(self):
        ids = tuple(range(100, 125))
        self.post_result(*ids)
        await self.recruitment.initialize()
        self.assertEqual(self.recruitment.last_approved_ids, ids)

    async def test_review_pages_fit_discord_and_show_last_player(self):
        await self.recruitment.initialize()
        announcement = await self.start()
        for uid in range(100, 100 + vzp.MAX_MEMBERS):
            self.recruitment.session.members[uid] = vzp.Applicant(f"Игрок {uid}")
        view = await self.review(self.high, announcement)
        self.assertEqual(view.pages, 5)
        self.assertEqual(len(view.to_components()), 5)
        self.assertTrue(all(len(row["components"]) <= 5 for row in view.to_components()))
        for _ in range(view.pages - 1):
            next_page = await self.click(self.high, view, "▶")
            view = next_page.edit_original_response.await_args.kwargs["view"]
        last_row = [item for item in view.children if item.row == 3]
        self.assertIn("Игрок 119", last_row[0].label)
        self.assertEqual(last_row[1].emoji.name, "✅")
        self.assertEqual(last_row[2].emoji.name, "❌")
        self.assertTrue(button(view, "▶").disabled)

    async def test_active_voice_button_moves_only_current_approved_and_reports_outcomes(self):
        destination, source = self.voice_channel(), self.voice_channel(80)
        self.channel.guild.get_channel.return_value = destination
        moved = voice_member(50, "Подтверждён", source)
        pending = voice_member(51, "Ожидает", source)
        already = voice_member(52, "Уже в канале", destination)
        offline = voice_member(53, "Не в голосе", None)
        disconnected = voice_member(54, "Отключился", None)
        disconnected.voice = SimpleNamespace(channel=None)
        failed = voice_member(55, "Не удалось перенести", source)
        failed.move_to.side_effect = http_error(discord.Forbidden, 403)
        historical = voice_member(56, "Из предыдущего сбора", source)
        self.cache_members(moved, pending, already, offline, disconnected, failed, historical)
        self.post_result(historical.id)
        await self.recruitment.initialize()
        announcement = await self.start()
        session = self.recruitment.session
        session.members.update({member.id: vzp.Applicant(member.display_name, approved=True)
                                for member in (failed, moved, already, offline, disconnected)})
        session.members[pending.id] = vzp.Applicant(pending.display_name)
        session.members[57] = vzp.Applicant("Нет в кэше сервера", approved=True)

        review = await self.review(self.high, announcement)
        self.assertIsInstance(review, vzp.ReviewView)
        move, publish = (button(review, label) for label in ("В Войс", "Выкатить список"))
        self.assertEqual((move.row, publish.row), (4, 4))
        self.assertEqual(abs(review.children.index(move) - review.children.index(publish)), 1)
        self.assertFalse(move.disabled)

        denied = await self.click(self.player, review, "В Войс")
        self.assert_ephemeral_notice(denied)
        stale = interaction(self.dep, self.channel.id)
        await self.recruitment.move_to_voice("stale-token", stale)
        self.assert_ephemeral_notice(stale)
        self.channel.guild.get_channel.assert_not_called()

        click = await self.click(self.dep, review, "В Войс")
        self.channel.guild.get_channel.assert_called_once_with(DEFAULT_VOICE_CHANNEL_ID)
        destination.permissions_for.assert_called_once_with(self.channel.guild.me)
        self.channel.guild.get_member.assert_any_call(moved.id)
        moved.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        failed.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        for member in (pending, already, offline, disconnected, historical):
            member.move_to.assert_not_awaited()
        self.assert_voice_counts(click, moved=1, already=1, offline=3, failed=1)

    async def test_panel_voice_after_restart_uses_latest_own_embed_without_buttons(self):
        destination, source = self.voice_channel(), self.voice_channel(80)
        self.channel.guild.get_channel.return_value = destination
        historical = voice_member(50, "Из предыдущего итога", source)
        approved = voice_member(51, "Из последнего итога", source)
        already = voice_member(52, "Уже в канале", destination)
        offline = voice_member(53, "Не подключён", None)
        forged = voice_member(54, "Из чужого сообщения", source)
        self.cache_members(historical, approved, already, offline, forged)
        old_view = discord.ui.View(timeout=None)
        old_view.add_item(discord.ui.Button(label="Начать сбор реакций", custom_id=vzp.START_BUTTON_ID))
        old_panel = self.channel.post(view=old_view)
        older = self.post_result(historical.id)
        latest = self.post_result(approved.id, already.id, offline.id)
        self.post_result(forged.id, author_id=123)

        restored = self.new_recruitment()
        await restored.initialize()
        self.assertIsNone(restored.session)
        panel = await self.canonical_panel(restored)
        self.assertIs(panel, old_panel)
        self.assertEqual(self.channel.live, [panel, older, latest])
        self.assertEqual(self.channel.sends, [])
        for payload in panel.edits:
            self.assert_no_mentions(payload)

        denied = await self.click(self.player, panel.view, "В Войс", message=panel)
        self.assert_ephemeral_notice(denied)
        for wrong_message in (None, older, latest):
            with self.subTest(message=wrong_message):
                stale = await self.click(self.high, panel.view, "В Войс", message=wrong_message)
                self.assert_ephemeral_notice(stale)
        self.channel.guild.get_channel.assert_not_called()

        same_id = FakeMessage(self.channel, panel.id, panel.author.id)
        click = await self.click(self.high, panel.view, "В Войс", message=same_id)
        self.channel.guild.get_channel.assert_called_once_with(DEFAULT_VOICE_CHANNEL_ID)
        approved.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
        for member in (historical, already, offline, forged):
            member.move_to.assert_not_awaited()
        self.assert_voice_counts(click, moved=1, already=1, offline=1)

    async def test_both_voice_buttons_enforce_strict_manager_role_ids(self):
        channel_id = 1578832208653848597
        self.recruitment = self.new_recruitment(voice_channel_id=channel_id, manager_role_ids=frozenset({500, 987}))
        destination, source = self.voice_channel(channel_id), self.voice_channel(80)
        self.channel.guild.get_channel.return_value = destination
        eligible = voice_member(50, "Подтверждён", source)
        historical = voice_member(51, "Из предыдущего итога", source)
        self.cache_members(eligible, historical)
        self.post_result(historical.id)
        manager = user(46, "Командир", fake_role(500, "Переименованный штаб"))
        wrong = user(47, "Игрок", fake_role(502, "High VZP"), fake_role(987, "@everyone", default=True))
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)

        async def check_roles(view, message=None):
            self.channel.guild.get_channel.reset_mock()
            eligible.move_to.reset_mock()
            denied = await self.click(wrong, view, "В Войс", message=message)
            self.assert_ephemeral_notice(denied)
            eligible.move_to.assert_not_awaited()
            self.channel.guild.get_channel.assert_not_called()
            allowed = await self.click(manager, view, "В Войс", message=message)
            self.channel.guild.get_channel.assert_called_once_with(channel_id)
            eligible.move_to.assert_awaited_once_with(destination, reason=MOVE_REASON)
            historical.move_to.assert_not_awaited()
            self.assert_voice_counts(allowed, moved=1)

        await self.click(manager, panel.view, "Начать сбор реакций", message=panel)
        announcement = await self.channel.fetch_message(self.recruitment.session.message_id)
        self.recruitment.session.members[eligible.id] = vzp.Applicant(eligible.display_name, approved=True)
        review = await self.review(manager, announcement)
        await check_roles(review)

        await self.click(manager, review, "Выкатить список")
        self.assertIsNone(self.recruitment.session)
        self.assertIs(await self.canonical_panel(self.recruitment), panel)
        await check_roles(panel.view, panel)
        self.assert_start_controls(announcement)
        await check_roles(announcement.view, announcement)

    async def test_voice_refuses_wrong_channel_or_missing_bot_permissions(self):
        destination = self.voice_channel()
        eligible = voice_member(50, "Подтверждён", self.voice_channel(80))
        self.cache_members(eligible)
        self.post_result(eligible.id)
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)

        stage = mock.Mock(spec=discord.StageChannel, id=destination.id, guild=self.channel.guild)
        stage.permissions_for.return_value = destination.permissions_for.return_value
        wrong_guild = self.voice_channel()
        wrong_guild.guild = SimpleNamespace(id=self.channel.guild.id + 1)
        cases = [("отсутствует", None), ("не VoiceChannel", stage), ("другой сервер", wrong_guild)]
        cases.extend((permission, self.voice_channel(**{permission: False}))
                     for permission in ("view_channel", "connect", "move_members"))
        for name, channel in cases:
            with self.subTest(name=name):
                self.channel.guild.get_channel.reset_mock()
                self.channel.guild.get_channel.return_value = channel
                click = await self.click(self.high, panel.view, "В Войс", message=panel)
                self.assert_ephemeral_notice(click)
                self.channel.guild.get_channel.assert_called_once_with(DEFAULT_VOICE_CHANNEL_ID)
                eligible.move_to.assert_not_awaited()

    async def test_failed_publish_does_not_close_or_purge(self):
        previous = self.post_result(50, view=vzp.StartView(self.recruitment))
        await self.recruitment.initialize()
        panel = await self.canonical_panel(self.recruitment)
        announcement = await self.start()
        review = await self.review(self.dep, announcement)
        with mock.patch.object(announcement, "edit", side_effect=http_error(discord.Forbidden, 403)):
            click = await self.click(self.dep, review, "Выкатить список")
        self.assertIsNotNone(self.recruitment.session)
        self.assertEqual(self.channel.live, [previous, panel, announcement])
        self.assert_start_controls(previous)
        self.assertEqual(self.channel.purges, 1)
        self.assertIn("остаётся открытым", click.followup.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
