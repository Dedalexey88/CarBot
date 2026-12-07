"""Кнопки сборов ВЗП и очистка выделенного канала без Discord-соединения."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import discord

import vzp_recruitment as vzp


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

    @property
    def components(self):
        return [SimpleNamespace(children=self.view.children)] if self.view else []

    @property
    def embeds(self):
        return [self.embed] if self.embed else []

    async def edit(self, **kwargs):
        for name in {"content", "embed", "view"} & kwargs.keys():
            setattr(self, name, kwargs[name])
        return self

    async def delete(self):
        self.deleted = True


class FakeChannel(discord.TextChannel):
    def __init__(self, channel_id):
        self.id = channel_id
        self.guild = SimpleNamespace(id=987, me=SimpleNamespace(id=1), get_member=mock.Mock(return_value=None))
        self.permissions = discord.Permissions(view_channel=True, read_message_history=True, manage_messages=True)
        self.posts = []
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
    return next(item for item in view.children if item.label == label)


class VzpRecruitmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_file = Path(tmp.name) / "state.json"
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

    def new_recruitment(self, *, guild_id=987):
        return vzp.VzpRecruitment(self.client, self.channel.id, self.state_file, self.log, guild_id=guild_id)

    async def click(self, member, view, label, *, message=None):
        click = interaction(member, self.channel.id, message)
        await button(view, label).callback(click)
        return click

    async def start(self):
        panel = await self.channel.fetch_message(self.recruitment.panel_id)
        await self.click(self.high, panel.view, "Начать сбор реакций", message=panel)
        self.assertTrue(panel.deleted)
        return await self.channel.fetch_message(self.recruitment.session.message_id)

    async def review(self, moderator, announcement):
        opened = await self.click(moderator, announcement.view, "Управление сбором")
        opened.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return opened.edit_original_response.await_args.kwargs["view"]

    async def test_initialize_keeps_only_own_latest_result_and_panel(self):
        old = self.channel.post(embed=discord.Embed(title="⚔️ Сбор на ВЗП успешно завершён!"))
        result = self.channel.post(embed=discord.Embed(title=vzp.RESULT_TITLE))
        panel = self.channel.post(view=vzp.StartView(self.recruitment))
        forgery = self.channel.post(123, embed=discord.Embed(title=vzp.RESULT_TITLE), pinned=True)
        duplicate = self.channel.post(view=vzp.StartView(self.recruitment))
        other_channel = FakeChannel(123)
        other = other_channel.post(456)
        await self.recruitment.initialize()
        await self.recruitment.delete_extra(other)
        self.assertEqual(self.channel.live, [result, duplicate])
        self.assertTrue(old.deleted)
        self.assertTrue(forgery.deleted)
        self.assertTrue(panel.deleted)
        self.assertFalse(other.deleted)
        self.assertIsNone(self.channel.last_purge_limit)
        self.assertTrue(duplicate.view.is_persistent())
        await self.recruitment.initialize()  # Повторный on_ready не создаёт дубликаты.
        self.assertEqual(self.channel.purges, 1)

    async def test_wrong_guild_or_unreadable_history_does_not_purge(self):
        old = self.channel.post(123)
        await self.new_recruitment(guild_id=123).initialize()
        self.assertEqual(self.channel.live, [old])
        with mock.patch.object(self.channel, "history", side_effect=http_error(discord.Forbidden, 403)):
            await self.recruitment.initialize()
        self.assertEqual(self.channel.purges, 0)
        self.assertFalse(self.recruitment.ready)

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
        clicks = await asyncio.gather(*(self.click(moderator, panel.view, "Начать сбор реакций", message=panel)
                                        for moderator in (self.high, self.dep)))
        self.assertEqual(len(self.channel.live), 1)
        self.assertEqual(self.channel.live[0].embed.title, vzp.ANNOUNCEMENT_TITLE)
        self.assertEqual(sum("уже идёт" in click.followup.send.await_args.args[0] for click in clicks), 1)
        self.assertTrue(self.channel.live[0].view.is_persistent())

    async def test_role_name_accepts_formatting_but_not_substrings(self):
        for name in ("Dep. High VZP", "Dep . High\u00a0VZP", "\u200bHigh  VZP", "𝐇𝐢𝐠𝐡 VZP"):
            with self.subTest(name=name):
                self.assertTrue(vzp.can_manage(user(42, "Игрок", name)))
        self.assertFalse(vzp.can_manage(user(42, "Игрок", "Former High VZP")))

    async def test_roles_by_id_allow_renamed_role_and_reject_name_match(self):
        self.recruitment = vzp.VzpRecruitment(
            self.client, self.channel.id, self.state_file, self.log,
            guild_id=987, manager_role_ids=frozenset({500, 501, 987}),
        )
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
        previous = self.channel.post(embed=discord.Embed(title=vzp.RESULT_TITLE))
        await self.recruitment.initialize()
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
        self.assertTrue(extra.deleted)
        self.assertEqual(self.channel.live, [previous, announcement])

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
        self.assertTrue(previous.deleted)
        self.assertEqual(len(self.channel.live), 2)
        self.assertIsNone(announcement.view)
        self.assertEqual(announcement.embed.title, vzp.RESULT_TITLE)
        self.assertEqual(announcement.embed.description, f"• <@{approved.id}>")
        self.assertEqual(self.channel.live[-1].view.children[0].label, "Начать сбор реакций")

        newest = await self.start()
        stale = await self.click(approved, signup, "Дать реаку")
        self.assertIn("завершён", stale.followup.send.await_args.args[0])
        with mock.patch.object(vzp.time, "time", return_value=now + 299):
            retry = await self.click(kicked, newest.view, "Дать реаку")
        retry.followup.send.assert_awaited_once_with(vzp.REJECTION_TEXT, ephemeral=True)
        with mock.patch.object(vzp.time, "time", return_value=now + 300):
            await self.click(kicked, newest.view, "Дать реаку")
        self.assertIn(kicked.id, self.recruitment.session.members)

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

    async def test_active_collection_and_cooldown_restored(self):
        await self.recruitment.initialize()
        announcement = await self.start()
        await self.click(self.player, announcement.view, "Дать реаку")
        session = self.recruitment.session
        session.members[self.player.id].approved = True
        self.recruitment.blocked_until[55] = vzp.time.time() + 60
        self.recruitment._save()
        restored = self.new_recruitment()
        await restored.initialize()
        self.assertEqual(self.channel.live, [announcement])
        self.assertEqual(restored.session, session)
        self.assertTrue(restored.session.members[self.player.id].approved)
        self.assertIn(55, restored.blocked_until)
        retry = await self.click(user(55, "Блокировка"), announcement.view, "Дать реаку")
        retry.followup.send.assert_awaited_once_with(vzp.REJECTION_TEXT, ephemeral=True)

    async def test_review_pages_fit_discord_and_show_last_player(self):
        await self.recruitment.initialize()
        announcement = await self.start()
        for uid in range(100, 100 + vzp.MAX_MEMBERS):
            self.recruitment.session.members[uid] = vzp.Applicant(f"Игрок {uid}")
        view = await self.review(self.high, announcement)
        self.assertEqual(view.pages, 7)
        self.assertEqual(len(view.to_components()), 5)
        self.assertTrue(all(len(row["components"]) <= 5 for row in view.to_components()))
        for _ in range(view.pages - 1):
            next_page = await self.click(self.high, view, "▶")
            view = next_page.edit_original_response.await_args.kwargs["view"]
        self.assertIn("Игрок 124", view.children[0].label)
        self.assertEqual(view.children[0].row, view.children[1].row)
        self.assertEqual(view.children[1].emoji.name, "✅")
        self.assertEqual(view.children[2].emoji.name, "❌")
        self.assertTrue(button(view, "▶").disabled)

    async def test_failed_publish_does_not_close_or_purge(self):
        previous = self.channel.post(embed=discord.Embed(title=vzp.RESULT_TITLE))
        await self.recruitment.initialize()
        announcement = await self.start()
        review = await self.review(self.dep, announcement)
        with mock.patch.object(announcement, "edit", side_effect=http_error(discord.Forbidden, 403)):
            click = await self.click(self.dep, review, "Выкатить список")
        self.assertIsNotNone(self.recruitment.session)
        self.assertEqual(self.channel.live, [previous, announcement])
        self.assertEqual(self.channel.purges, 1)
        self.assertIn("остаётся открытым", click.followup.send.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
