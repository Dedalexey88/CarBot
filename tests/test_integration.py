# -*- coding: utf-8 -*-
"""Интеграционные офлайн-проверки: реальные функции бота с поддельным Discord."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="carbot-int-"))
os.environ["CARS_FILE"] = str(TMP / "cars_data.json")
os.environ.pop("DISCORD_TOKEN", None)

import main as bot  # noqa: E402


class FakeUser:
    def __init__(self, name="Тестер"):
        self.id = 500 + len(name)
        self.display_name = name


class FakeMessage:
    _next = 10

    def __init__(self):
        FakeMessage._next += 1
        self.id = FakeMessage._next
        self.pinned = False
        self.created_at = bot.now_utc()
        self.author = type("Author", (), {"id": 999})()
        self.edits = []
        self.components = []
        self.deleted = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        return self

    async def delete(self):
        self.deleted = True

    async def pin(self, *, reason=None):
        self.pinned = True


class FakeChannel(bot.discord.abc.Messageable):
    def __init__(self):
        self.id = 777
        self.sent = []
        self.history_calls = 0

    async def send(self, content=None, **kwargs):
        message = FakeMessage()
        if view := kwargs.get("view"):
            message.components = [mock.Mock(children=view.children)]
        self.sent.append({"content": content, **kwargs, "message": message})
        return message

    async def fetch_message(self, message_id):
        for payload in self.sent:
            message = payload["message"]
            if message.id == message_id and not message.deleted:
                return message
        response = mock.Mock(status=404, reason="Not Found")
        raise bot.discord.NotFound(response, "message not found")

    def history(self, limit=50):
        self.history_calls += 1

        async def iterator():
            messages = [entry["message"] for entry in reversed(self.sent) if not entry["message"].deleted]
            for message in messages[:limit]:
                yield message

        return iterator()


class FakeContractChannel(FakeChannel, bot.discord.TextChannel):
    """Подменяет ввод-вывод Discord, но использует настоящий TextChannel.purge."""

    def __init__(self):
        super().__init__()
        self.guild = mock.Mock(me=mock.Mock(id=999))
        self.permissions = bot.discord.Permissions(view_channel=True, read_message_history=True, manage_messages=True)
        self.bulk_deleted = set()

    def permissions_for(self, member):
        return self.permissions

    async def send(self, content=None, *, age_days=0, author_id=999, **kwargs):
        message = await super().send(content, **kwargs)
        message.created_at -= bot.dt.timedelta(days=age_days)
        message.id += bot.discord.utils.time_snowflake(message.created_at)
        message.author.id = author_id
        message.type = bot.discord.MessageType.default
        message.embeds = [kwargs["embed"]] if "embed" in kwargs else []
        return message

    def history(self, *, limit=50, **kwargs):
        return super().history(limit=limit)

    async def delete_messages(self, messages, *, reason=None):
        for message in messages:
            self.bulk_deleted.add(message.id)
            message.deleted = True


def rows_of(view):
    return [len(row["components"]) for row in view.to_components()]


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = FakeChannel()
        self.patches = [
            mock.patch.object(bot.client, "get_channel", lambda channel_id: self.channel),
            mock.patch.object(bot, "CAR_CHANNEL_ID", self.channel.id),
            mock.patch.object(bot, "CONTRACT_CHANNEL_ID", self.channel.id),
            mock.patch.object(bot, "LOG_CHANNEL_ID", 0),
        ]
        for patcher in self.patches:
            patcher.start()

    async def asyncTearDown(self):
        for contract in list(bot.contracts.values()):
            task = contract.get("timer_task")
            if task is not None:
                task.cancel()
        bot.contracts.clear()
        for patcher in self.patches:
            patcher.stop()

    async def test_update_car_panel_sends_valid_view(self):
        await bot.update_car_panel()
        self.assertEqual(len(self.channel.sent), 1)
        payload = self.channel.sent[0]
        view = payload["view"]
        rows = rows_of(view)
        self.assertTrue(all(count <= 5 for count in rows), rows)
        self.assertLessEqual(len(view.children), 25)
        self.assertIn("Список машин", payload["content"])

    async def test_contract_lifecycle(self):
        author = FakeUser("Автор")
        contract_id = await bot.create_contract(author, "Тестовый контракт")
        self.assertIsNotNone(contract_id)
        self.assertIn(contract_id, bot.contracts)
        self.assertIsNotNone(bot.contracts[contract_id]["message_id"])

        contract = bot.contracts[contract_id]
        contract["members"]["1"] = {"name": "Боец 1", "skill": "🔹 Слабые"}
        contract["members"]["2"] = {"name": "Боец 2", "skill": "🔺 Сильные"}
        await bot.update_contract_message(contract_id)
        await bot.finish_contract(contract_id, timed_out=True)
        self.assertNotIn(contract_id, bot.contracts)
        # Последнее сообщение — успешный итог с участниками
        last = self.channel.sent[-1]
        embed = last["embed"]
        self.assertIn("сформирован", embed.title)
        self.assertIn("Боец 1", embed.fields[-1].value)

    async def test_contract_panel_reuses_its_message_on_restart(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(bot, "CONTRACT_PANEL_FILE", Path(temp) / "panel.txt"), \
                mock.patch.object(bot.client._connection, "user", mock.Mock(id=999)):
            await bot.ensure_contract_panel()
            panel = self.channel.sent[0]
            panel_id = panel["message"].id
            self.assertTrue(panel["message"].pinned)
            self.assertTrue(panel["view"].is_persistent())
            self.assertEqual(panel["view"].children[0].label, "Начать сбор на контракт")
            self.assertEqual(int(bot.CONTRACT_PANEL_FILE.read_text(encoding="ascii")), panel_id)

            await bot.ensure_contract_panel()
            self.assertEqual(len(self.channel.sent), 1)
            self.assertEqual(self.channel.history_calls, 1)

            await panel["message"].delete()
            await bot.ensure_contract_panel()
            self.assertEqual(len(self.channel.sent), 2)
            self.assertNotEqual(int(bot.CONTRACT_PANEL_FILE.read_text(encoding="ascii")), panel_id)

    async def test_unpinned_contract_panel_survives_channel_cleanup(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(bot, "CONTRACT_PANEL_FILE", Path(temp) / "panel.txt"), \
                mock.patch.object(bot.client._connection, "user", mock.Mock(id=999)):
            error = bot.discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), "no pins permission")
            with mock.patch.object(FakeMessage, "pin", side_effect=error):
                await bot.ensure_contract_panel()
            panel = self.channel.sent[0]["message"]
            self.assertFalse(panel.pinned)
            old_result = await self.channel.send("старый итог")
            latest_result = await self.channel.send("новый итог")
            with mock.patch.object(bot.asyncio, "sleep", new_callable=mock.AsyncMock):
                await bot.cleanup_channel(self.channel.id, keep_last=1)
            self.assertFalse(panel.deleted)
            self.assertTrue(old_result.deleted)
            self.assertFalse(latest_result.deleted)

    async def test_contract_button_starts_same_collection_as_text_command(self):
        user = FakeUser("Автор")
        interaction = mock.Mock(channel_id=self.channel.id, user=user)
        interaction.response.send_modal = mock.AsyncMock()
        view = bot.ContractStartView()
        await view.children[0].callback(interaction)
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, bot.ContractStartModal)
        self.assertFalse(bot.contracts)
        modal.contract_name._value = " Доставка "
        interaction.response.defer = mock.AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = mock.AsyncMock()
        await modal.on_submit(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()

        command_message = mock.Mock(content="!контракт Доставка", author=user, delete=mock.AsyncMock())
        await bot.contract_message_handler(command_message)
        command_message.delete.assert_awaited_once()
        self.assertEqual(len(bot.contracts), 2)
        self.assertEqual([data["name"] for data in bot.contracts.values()], ["Доставка", "Доставка"])
        self.assertTrue(all(data["timer_task"] for data in bot.contracts.values()))
        self.assertEqual(self.channel.sent[0]["content"], self.channel.sent[1]["content"])
        self.assertEqual(
            [button.label for button in self.channel.sent[0]["view"].children],
            [button.label for button in self.channel.sent[1]["view"].children],
        )

        await bot.contr_command.callback(interaction, " Доставка ")
        self.assertEqual([data["name"] for data in bot.contracts.values()], ["Доставка"] * 3)
        self.assertEqual(self.channel.sent[2]["content"], self.channel.sent[0]["content"])

    async def test_vzp_slash_command_calls_the_recruitment_flow(self):
        interaction = mock.Mock(channel_id=bot.VZP_CHANNEL_ID)
        with (
            mock.patch.object(bot, "VZP_RECRUITMENT_ENABLED", True),
            mock.patch.object(bot.vzp_recruitment, "start", new_callable=mock.AsyncMock) as start,
        ):
            await bot.vzpgo_command.callback(interaction)
        start.assert_awaited_once_with(interaction)

    async def test_vzp_slash_command_rejects_when_recruitment_disabled(self):
        interaction = mock.Mock(channel_id=bot.VZP_CHANNEL_ID)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = mock.AsyncMock()
        with (
            mock.patch.object(bot, "VZP_RECRUITMENT_ENABLED", False),
            mock.patch.object(bot.vzp_recruitment, "start", new_callable=mock.AsyncMock) as start,
        ):
            await bot.vzpgo_command.callback(interaction)
        start.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs["ephemeral"])

    async def test_vzp_maps_works_in_category_channels_and_threads(self):
        category_id = 1523340894949081238
        text = mock.Mock(spec=bot.discord.TextChannel, id=21, category_id=category_id)
        forum = mock.Mock(spec=bot.discord.ForumChannel, id=22, category_id=category_id)
        thread = mock.Mock(spec=bot.discord.Thread, id=23, parent_id=forum.id)
        thread.parent = forum
        recruitment = mock.Mock(spec=bot.discord.TextChannel, id=bot.VZP_CHANNEL_ID, category_id=category_id)
        maps = [{"name": "Порт", "path": "port.png"}]

        with mock.patch.object(bot, "get_vzp_maps", return_value=maps):
            for channel, ephemeral in ((text, False), (thread, False), (recruitment, True)):
                with self.subTest(channel=channel.id):
                    interaction = mock.Mock(guild_id=123, channel_id=channel.id, channel=channel)
                    interaction.response.send_message = mock.AsyncMock()
                    await bot.vzp_maps_command.callback(interaction)

                    interaction.response.send_message.assert_awaited_once()
                    reply = interaction.response.send_message.await_args.kwargs
                    self.assertEqual(reply["ephemeral"], ephemeral)
                    self.assertEqual(reply["embed"].title, "🗺️ Карты VZP")
                    self.assertEqual([button.label for button in reply["view"].children], ["Порт"])

    async def test_vzp_maps_button_uploads_selected_map_in_private_reply(self):
        data = b"\x89PNG\r\n\x1a\nmap fixture"
        interaction = mock.Mock()
        interaction.response.defer = mock.AsyncMock()
        interaction.edit_original_response = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Порт Баз.PNG"
            path.write_bytes(data)
            view = bot.VzpMapsView([{"name": path.stem, "path": str(path)}])
            button = view.children[0]
            await button.callback(interaction)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.edit_original_response.assert_awaited_once()
        payload = interaction.edit_original_response.await_args.kwargs
        file, = payload["attachments"]
        try:
            self.assertEqual(payload["embed"].title, "🗺️ Карта: Порт Баз")
            self.assertEqual(file.filename, f"{button.custom_id}.png")
            self.assertEqual(payload["embed"].image.url, f"attachment://{file.filename}")
            self.assertEqual(file.fp.read(), data)
        finally:
            file.close()

    async def test_vzp_maps_button_reports_missing_file_in_private_reply(self):
        interaction = mock.Mock()
        interaction.response.defer = mock.AsyncMock()
        interaction.edit_original_response = mock.AsyncMock()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(bot, "log"):
            path = Path(directory) / "Порт.png"
            await bot.VzpMapButton("Порт", str(path)).callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.edit_original_response.assert_awaited_once_with(content="❌ Не удалось загрузить карту Порт.")

    async def test_vzp_maps_redirects_other_categories(self):
        channel = mock.Mock(spec=bot.discord.TextChannel, id=27, category_id=999)
        interaction = mock.Mock(guild_id=123, channel_id=channel.id, channel=channel)
        interaction.response.is_done.return_value = False
        interaction.response.send_message = mock.AsyncMock()
        with mock.patch.object(bot, "get_vzp_maps") as maps:
            await bot.vzp_maps_command.callback(interaction)
        maps.assert_not_called()
        interaction.response.send_message.assert_awaited_once()
        reply = interaction.response.send_message.await_args
        self.assertIn("<#1523340894949081238>", reply.args[0])
        self.assertTrue(reply.kwargs["ephemeral"])

    async def test_vzp_cleanup_handler_targets_only_its_own_channel(self):
        user = mock.Mock(bot=False)
        channel_id = 1538899458157318165
        managed = mock.Mock(author=user, channel=mock.Mock(id=channel_id))
        elsewhere = mock.Mock(author=user, channel=mock.Mock(id=bot.VZP_STATS_CHANNEL_ID))
        with (
            mock.patch.object(bot, "VZP_RECRUITMENT_ENABLED", True),
            mock.patch.object(bot, "VZP_CHANNEL_ID", channel_id),
            mock.patch.object(bot.vzp_recruitment, "delete_extra", new_callable=mock.AsyncMock) as delete,
        ):
            await bot.on_message(elsewhere)
            await bot.on_message(managed)
        delete.assert_awaited_once_with(managed)

    async def test_ready_starts_one_vzp_panel_watch_across_reconnects(self):
        stop = asyncio.Event()

        async def worker():
            await stop.wait()

        first = None
        watch = mock.AsyncMock(side_effect=worker)
        start_best = mock.Mock()
        register_calls = mock.Mock(side_effect=lambda: self.assertTrue(bot.checker_started))
        with (
            mock.patch.multiple(
                bot, checker_started=False, vzp_panel_task=None, VZP_RECRUITMENT_ENABLED=True,
                VZP_CHANNEL_ID=self.channel.id,
                CONTRACT_CHANNEL_ID=0, CAR_CHANNEL_ID=0, start_vzp_stats=mock.Mock(), start_vzp_best=start_best,
                register_vzp_call_views=register_calls, print_startup_diagnostics=mock.Mock(),
                log=mock.Mock(), sync_commands=mock.AsyncMock(), notification_loop=mock.AsyncMock(),
                send_log=mock.AsyncMock(),
            ),
            mock.patch.object(bot.client, "add_view") as add_view,
            mock.patch.object(bot.cars_store, "restore_timers", new_callable=mock.AsyncMock),
            mock.patch.object(bot.vzp_recruitment, "initialize", new_callable=mock.AsyncMock),
            mock.patch.object(bot.vzp_recruitment, "watch_panel", watch),
        ):
            try:
                await bot.on_ready()
                start_best.assert_called_once_with()
                first = bot.vzp_panel_task
                self.assertIsInstance(first, asyncio.Task)
                await bot.on_ready()
                self.assertIs(bot.vzp_panel_task, first)
            finally:
                stop.set()
                if first is not None:
                    await first
        register_calls.assert_called_once_with()
        watch.assert_awaited_once_with()
        add_view.assert_called_once()
        self.assertIsInstance(add_view.call_args.args[0], bot.VzpStartView)

    async def test_vzp_raw_delete_handlers_forward_only_vzp_channel_ids(self):
        channel_id = self.channel.id
        with mock.patch.object(bot, "VZP_RECRUITMENT_ENABLED", True), \
                mock.patch.object(bot, "VZP_CHANNEL_ID", channel_id), \
                mock.patch.object(bot.vzp_recruitment, "panel_deleted", new_callable=mock.AsyncMock) as deleted:
            await bot.on_raw_message_delete(mock.Mock(channel_id=channel_id + 1, message_id=10))
            await bot.on_raw_bulk_message_delete(mock.Mock(channel_id=channel_id + 1, message_ids={10, 11}))
            deleted.assert_not_awaited()
            await bot.on_raw_message_delete(mock.Mock(channel_id=channel_id, message_id=10))
            await bot.on_raw_bulk_message_delete(mock.Mock(channel_id=channel_id, message_ids={10, 11}))
        self.assertEqual(deleted.await_args_list, [mock.call(channel_id, {10}), mock.call(channel_id, {10, 11})])

    async def test_respond_uses_followup_after_response_done(self):
        interaction = mock.Mock()
        interaction.response.is_done.return_value = True

        async def followup(message=None, **kwargs):
            followup.called = message

        interaction.followup.send = followup
        await bot.respond(interaction, "текст")
        self.assertEqual(followup.called, "текст")

    async def test_vzp_stat_test_command_defers_and_links_channel_post(self):
        stats_channel_id = 1563215036233682975
        interaction = mock.Mock(guild_id=123)
        interaction.response.defer = mock.AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = mock.AsyncMock()
        jump_url = f"https://discord.com/channels/123/{stats_channel_id}/456"
        with mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", stats_channel_id), \
                mock.patch("vzp_stats.send_latest_capture_test", return_value=mock.Mock(jump_url=jump_url)) as send:
            await bot.vzp_stat_test_command.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        from vzp_stats import bot_site_session

        send.assert_awaited_once_with(bot.client, stats_channel_id, guild_id=123, session=bot_site_session)
        confirmation = interaction.followup.send.await_args
        self.assertIn(jump_url, confirmation.args[0])
        self.assertTrue(confirmation.kwargs["ephemeral"])

    async def test_vzp_best_is_guild_only_defers_and_links_published_top(self):
        from vzp_stats import bot_site_session

        channel_id = 1563215036233682975
        guild_id = 123
        command = bot.vzp_best_command
        self.assertEqual(command.name, "vzp_best")
        self.assertTrue(command.guild_only)
        interaction = mock.Mock(guild_id=guild_id)
        interaction.response.defer = mock.AsyncMock()
        interaction.response.is_done.return_value = True
        interaction.followup.send = mock.AsyncMock()
        jump_url = f"https://discord.com/channels/{guild_id}/{channel_id}/456"

        async def publish(*args, **kwargs):
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            return mock.Mock(jump_url=jump_url)

        with (
            mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", channel_id),
            mock.patch("vzp_stats.send_best_players", side_effect=publish) as send,
        ):
            await command.callback(interaction)
        send.assert_awaited_once_with(bot.client, channel_id, guild_id=guild_id, session=bot_site_session, nonce=None)
        interaction.followup.send.assert_awaited_once()
        confirmation = interaction.followup.send.await_args
        self.assertIn(jump_url, confirmation.args[0])
        self.assertIs(confirmation.kwargs.get("ephemeral"), True)

    async def test_vzp_best_does_not_publish_in_dm_or_when_disabled(self):
        with mock.patch("vzp_stats.send_best_players") as send:
            for guild_id, channel_id in ((None, 1563215036233682975), (123, 0)):
                with self.subTest(guild_id=guild_id, channel_id=channel_id):
                    interaction = mock.Mock(guild_id=guild_id)
                    interaction.response.is_done.return_value = False
                    interaction.response.defer = mock.AsyncMock()
                    interaction.response.send_message = mock.AsyncMock()
                    with mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", channel_id):
                        await bot.vzp_best_command.callback(interaction)
                    interaction.response.defer.assert_not_awaited()
                    interaction.response.send_message.assert_awaited_once()
                    self.assertIs(interaction.response.send_message.await_args.kwargs.get("ephemeral"), True)
            with (
                mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", 0),
                mock.patch.object(bot.client, "wait_until_ready", new_callable=mock.AsyncMock) as ready,
            ):
                await bot.vzp_best_loop.coro()
            ready.assert_not_awaited()
        send.assert_not_awaited()

    async def test_vzp_best_loop_runs_at_moscow_slots_and_uses_slot_nonce(self):
        from vzp_stats import bot_site_session

        channel_id = 1563215036233682975
        self.assertEqual(bot.vzp_best_loop.time, [bot.dt.time(hour, tzinfo=bot.MOSCOW_TZ) for hour in (14, 23)])
        afternoon = bot.dt.datetime(2026, 12, 7, 14, tzinfo=bot.MOSCOW_TZ)
        evening = afternoon.replace(hour=23)
        tomorrow = afternoon + bot.dt.timedelta(days=1)
        runs = [
            (afternoon, afternoon),
            (afternoon.replace(minute=4), afternoon),
            (evening, evening),
            (tomorrow.replace(hour=2), evening),
            (tomorrow, tomorrow),
        ]
        clock = mock.Mock(side_effect=[now for now, _ in runs])

        async def wait_for_ready():
            self.assertEqual(clock.call_count, ready.await_count)

        ready = mock.AsyncMock(side_effect=wait_for_ready)

        async def publish(*args, **kwargs):
            self.assertEqual(ready.await_count, send.await_count)

        with (
            mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", channel_id),
            mock.patch.object(bot, "now_msk", clock),
            mock.patch.object(bot.client, "wait_until_ready", ready),
            mock.patch.object(bot, "log"),
            mock.patch.object(bot.asyncio, "sleep", new_callable=mock.AsyncMock) as sleep,
            mock.patch("vzp_stats.send_best_players", side_effect=publish) as send,
        ):
            for _ in runs:
                await bot.vzp_best_loop.coro()
        self.assertEqual(ready.await_count, len(runs))
        sleep.assert_not_awaited()
        self.assertEqual(send.await_args_list, [
            mock.call(bot.client, channel_id, guild_id=None, session=bot_site_session, nonce=f"vzp-best-{slot:%Y%m%d%H%M}")
            for _, slot in runs
        ])

    async def test_vzp_best_loop_retries_once_after_minute_with_same_nonce(self):
        from vzp_stats import bot_site_session

        channel_id = 1563215036233682975
        slot = bot.dt.datetime(2026, 12, 7, 23, tzinfo=bot.MOSCOW_TZ)
        temporary = bot.discord.HTTPException(mock.Mock(status=503, reason="Unavailable"), "test")
        for second_attempt in (mock.Mock(), temporary):
            with (
                self.subTest(recovered=second_attempt is not temporary),
                mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", channel_id),
                mock.patch.object(bot, "now_msk", return_value=slot),
                mock.patch.object(bot.client, "wait_until_ready", new_callable=mock.AsyncMock) as ready,
                mock.patch.object(bot, "log"),
                mock.patch.object(bot.asyncio, "sleep", new_callable=mock.AsyncMock) as sleep,
                mock.patch("vzp_stats.send_best_players", side_effect=[temporary, second_attempt]) as send,
            ):
                await bot.vzp_best_loop.coro()
                ready.assert_awaited_once_with()
                sleep.assert_awaited_once_with(60)
                self.assertEqual(send.await_args_list, [
                    mock.call(bot.client, channel_id, guild_id=None, session=bot_site_session, nonce="vzp-best-202612072300"),
                ] * 2)

    def test_start_vzp_best_is_singleton_and_zero_disables_it(self):
        loop = mock.Mock(is_running=mock.Mock(return_value=False))
        with mock.patch.object(bot, "vzp_best_loop", loop), mock.patch.object(bot, "log"):
            with mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", 0):
                bot.start_vzp_best()
            loop.start.assert_not_called()

            with mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", 1563215036233682975):
                bot.start_vzp_best()
                loop.is_running.return_value = True
                bot.start_vzp_best()
            loop.start.assert_called_once_with()

    async def test_vzp_stats_start_only_once(self):
        from vzp_stats import bot_site_session

        stop = asyncio.Event()
        channel_id = 1563215036233682975
        with mock.patch("vzp_stats.watch_vzp_captures", side_effect=lambda *_: None) as watch, \
                mock.patch.object(bot, "vzp_stats_task", None), \
                mock.patch.object(bot, "VZP_STATS_CHANNEL_ID", channel_id):
            async def fake_worker(*_, **__):
                await stop.wait()

            watch.side_effect = fake_worker
            bot.start_vzp_stats()
            first = bot.vzp_stats_task
            bot.start_vzp_stats()
            self.assertIs(first, bot.vzp_stats_task)
            stop.set()
            await first
            watch.assert_awaited_once_with(bot.client, channel_id, bot.VZP_STATS_FILE, bot.log, session=bot_site_session)


class VzpCallTests(unittest.IsolatedAsyncioTestCase):
    channel_id = 1580957993732677683

    def interaction(self, *, channel_id=None, **kwargs):
        interaction = mock.Mock(guild_id=123, channel_id=self.channel_id if channel_id is None else channel_id, **kwargs)
        interaction.response.is_done.return_value = False

        async def mark_done(*args, **kwargs):
            interaction.response.is_done.return_value = True

        interaction.response.send_message = mock.AsyncMock(side_effect=mark_done)
        interaction.response.defer = mock.AsyncMock(side_effect=mark_done)
        interaction.response.edit_message = mock.AsyncMock()
        interaction.followup.send = mock.AsyncMock()
        interaction.edit_original_response = mock.AsyncMock()
        return interaction

    @staticmethod
    def sample_calls(atk, defense):
        return {
            side: [(f"{side} {i:02d}", Path(side) / f"Схема{i:02d}.PNG") for i in range(1, count + 1)]
            for side, count in (("atk", atk), ("def", defense))
        }

    @staticmethod
    def expected_pages(calls):
        return [(side, entries[start:start + 25])
                for side, entries in calls.items() for start in range(0, len(entries), 25)]

    def assert_call_view(self, view, side, entries):
        self.assertIsInstance(view, bot.VzpCallsView)
        self.assertIsNone(view.timeout)
        self.assertTrue(view.is_persistent())
        self.assertLessEqual(len(rows_of(view)), 5)
        self.assertTrue(all(count <= 5 for count in rows_of(view)))
        self.assertEqual([button.label for button in view.children], [label for label, _ in entries])
        self.assertEqual([(button.side, button.file_path) for button in view.children],
                         [(side, path) for _, path in entries])

    def test_get_vzp_calls_filters_files_and_preserves_duplicate_stems_per_side(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attack = root / "vzp_maps" / "atk"
            defense = root / "vzp_maps" / "def"
            attack.mkdir(parents=True)
            defense.mkdir()
            for folder, names in (
                (attack, ("Байкерка1.JPG", "Байкерка1.png", "Завод.PnG", "Список.txt")),
                (defense, ("Байкерка1.png", "Парковка.JpG")),
            ):
                for name in names:
                    (folder / name).write_bytes(b"test fixture")
            (attack / "Подпапка.PNG").mkdir()
            (attack / "Подпапка.PNG" / "Скрытая.jpg").write_bytes(b"test fixture")
            (root / "vzp_maps" / "Общая карта.png").write_bytes(b"test fixture")
            with mock.patch.object(bot, "BASE_DIR", root):
                attack_calls = bot.get_vzp_calls("atk")
                defense_calls = bot.get_vzp_calls("def")

        self.assertCountEqual(attack_calls, [
            ("Байкерка1.JPG", attack / "Байкерка1.JPG"),
            ("Байкерка1.png", attack / "Байкерка1.png"),
            ("Завод", attack / "Завод.PnG"),
        ])
        self.assertCountEqual(defense_calls, [
            ("Байкерка1", defense / "Байкерка1.png"), ("Парковка", defense / "Парковка.JpG"),
        ])

    async def test_command_publishes_separate_public_menus_and_paginates_at_twenty_five(self):
        command = bot.vzp_call_command
        self.assertEqual(command.name, "vzp_call")
        self.assertTrue(command.guild_only)
        if "VZP_CALL_CHANNEL_ID" not in os.environ:
            self.assertEqual(bot.VZP_CALL_CHANNEL_ID, self.channel_id)
        for attacks, defenses in ((16, 18), (27, 26)):
            with self.subTest(attacks=attacks, defenses=defenses):
                calls = self.sample_calls(attacks, defenses)
                pages = self.expected_pages(calls)
                interaction = self.interaction()

                async def followup(*args, **kwargs):
                    interaction.response.send_message.assert_awaited_once()

                interaction.followup.send.side_effect = followup
                with (
                    mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", self.channel_id),
                    mock.patch.object(bot, "VZP_CALL_ENABLED", True),
                    mock.patch.object(bot, "get_vzp_calls", side_effect=calls.__getitem__),
                ):
                    await command.callback(interaction)

                interaction.response.send_message.assert_awaited_once()
                self.assertEqual(interaction.followup.send.await_count, len(pages) - 1)
                menus = [interaction.response.send_message.await_args, *interaction.followup.send.await_args_list]
                ids = []
                for (side, entries), menu in zip(pages, menus):
                    self.assertIs(menu.kwargs.get("ephemeral"), False)
                    heading = menu.kwargs.get("content", menu.args[0] if menu.args else "")
                    if embed := menu.kwargs.get("embed"):
                        heading = embed.title
                    self.assertIn("Атака" if side == "atk" else "Деф", heading)
                    view = menu.kwargs["view"]
                    self.assert_call_view(view, side, entries)
                    ids.extend(button.custom_id for button in view.children)
                self.assertEqual(len(ids), attacks + defenses)
                self.assertEqual(len(set(ids)), len(ids))

    async def test_command_and_old_buttons_reject_wrong_channel_even_in_thread_and_zero_disables(self):
        thread = mock.Mock(spec=bot.discord.Thread, id=self.channel_id + 1, parent_id=self.channel_id)
        button = bot.VzpCallButton("atk", Path("unused.png"), label="Устаревшее меню")
        actions = (bot.vzp_call_command.callback, button.callback)
        with mock.patch.object(bot, "get_vzp_calls") as load:
            for action in actions:
                for configured, channel in ((self.channel_id, thread), (0, mock.Mock(id=self.channel_id))):
                    with self.subTest(action=action.__name__, channel=channel.id, enabled=bool(configured)):
                        interaction = self.interaction(channel_id=channel.id, channel=channel)
                        with (
                            mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", configured),
                            mock.patch.object(bot, "VZP_CALL_ENABLED", True),
                        ):
                            await action(interaction)
                        interaction.response.send_message.assert_awaited_once()
                        reply = interaction.response.send_message.await_args
                        self.assertIs(reply.kwargs.get("ephemeral"), True)
                        self.assertIsNone(reply.kwargs.get("view"))
                        if configured:
                            self.assertIn(f"<#{self.channel_id}>", reply.args[0])
                        interaction.response.defer.assert_not_awaited()
                        interaction.followup.send.assert_not_awaited()
                        interaction.edit_original_response.assert_not_awaited()
        load.assert_not_called()

    async def test_call_disabled_by_default_and_toggled_by_vzp_start_and_vzp_off(self):
        self.assertFalse(bot.VZP_CALL_ENABLED)
        manager = mock.Mock(roles=[mock.Mock(id=1, name="High VZP", is_default=lambda: False)])
        regular = mock.Mock(roles=[mock.Mock(id=2, name="Member", is_default=lambda: False)])
        button = bot.VzpCallButton("atk", Path("unused.png"), label="Завод")
        with (
            mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", self.channel_id),
            mock.patch.object(bot, "VZP_CALL_ENABLED", False),
            mock.patch.object(bot, "get_vzp_calls") as load,
        ):
            for action in (bot.vzp_call_command.callback, button.callback):
                interaction = self.interaction(user=manager)
                await action(interaction)
                interaction.response.send_message.assert_awaited_once()
                self.assertIn("/vzp_start", interaction.response.send_message.await_args.args[0])
            load.assert_not_called()

            denied = self.interaction(user=regular)
            await bot.vzp_start_command.callback(denied)
            self.assertFalse(bot.VZP_CALL_ENABLED)

            enable = self.interaction(user=manager)
            await bot.vzp_start_command.callback(enable)
            self.assertTrue(bot.VZP_CALL_ENABLED)

            disable = self.interaction(user=manager)
            await bot.vzp_off_command.callback(disable)
            self.assertFalse(bot.VZP_CALL_ENABLED)

    async def test_empty_call_folders_send_private_notice_without_menus(self):
        interaction = self.interaction()
        with (
            mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", self.channel_id),
            mock.patch.object(bot, "VZP_CALL_ENABLED", True),
            mock.patch.object(bot, "get_vzp_calls", return_value=[]),
        ):
            await bot.vzp_call_command.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        self.assertIs(interaction.response.send_message.await_args.kwargs.get("ephemeral"), True)
        self.assertIsNone(interaction.response.send_message.await_args.kwargs.get("view"))
        interaction.followup.send.assert_not_awaited()

    async def test_call_button_uploads_public_attachment_without_editing_menu(self):
        data = b"\xff\xd8\xffcall fixture\xff\xd9"
        menu = FakeMessage()
        interaction = self.interaction(message=menu)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Байкерка1.JPG"
            path.write_bytes(data)
            view = bot.VzpCallsView("def", [(path.stem, path)])
            menu.components = view.to_components()
            button, = view.children
            with (
                mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", self.channel_id),
                mock.patch.object(bot, "VZP_CALL_ENABLED", True),
            ):
                await button.callback(interaction)

            interaction.response.defer.assert_awaited_once_with(ephemeral=False, thinking=True)
            interaction.edit_original_response.assert_awaited_once()
            payload = interaction.edit_original_response.await_args.kwargs
            file, = payload["attachments"]
            try:
                embed = payload["embed"]
                self.assertIsInstance(file, bot.discord.File)
                self.assertIn("Деф", embed.title)
                self.assertIn(path.stem, embed.title)
                self.assertTrue(file.filename.endswith(".jpg"))
                self.assertEqual(embed.image.url, f"attachment://{file.filename}")
                self.assertEqual(file.fp.read(), data)
            finally:
                file.close()
        self.assertEqual(menu.edits, [])
        self.assertEqual(menu.components, view.to_components())
        self.assertFalse(menu.deleted)
        interaction.response.edit_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

    async def test_call_button_id_depends_on_side_and_filename_not_label_or_row(self):
        label = "Байкерка1"
        path = Path("before") / "Байкерка1.JPG"
        first = bot.VzpCallButton("atk", path, label=label, row=0)
        restarted = bot.VzpCallButton("atk", Path("after") / path.name, label="Новое имя", row=4)
        same_stem = bot.VzpCallButton("atk", path.with_suffix(".png"), label=label)
        other_side = bot.VzpCallButton("def", path, label=label)
        self.assertEqual(first.custom_id, restarted.custom_id)
        self.assertEqual(len({first.custom_id, same_stem.custom_id, other_side.custom_id}), 3)

    async def test_register_vzp_call_views_adds_persistent_view_for_each_page(self):
        calls = self.sample_calls(27, 26)
        pages = self.expected_pages(calls)
        with (
            mock.patch.object(bot, "get_vzp_calls", side_effect=calls.__getitem__),
            mock.patch.object(bot.client, "add_view") as register,
        ):
            with mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", 0):
                bot.register_vzp_call_views()
                register.assert_not_called()
            with mock.patch.object(bot, "VZP_CALL_CHANNEL_ID", self.channel_id):
                bot.register_vzp_call_views()

        self.assertEqual(register.call_count, len(pages))
        for (side, entries), registration in zip(pages, register.call_args_list):
            view = registration.args[0]
            self.assert_call_view(view, side, entries)
            recreated = bot.VzpCallsView(side, entries)
            self.assertEqual([item.custom_id for item in view.children], [item.custom_id for item in recreated.children])


class ContractCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = FakeContractChannel()
        self.channel.guild.id = 123
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for patcher in (
            mock.patch.object(bot.client, "get_channel", return_value=self.channel),
            mock.patch.object(bot.client._connection, "user", mock.Mock(id=999)),
            mock.patch.object(bot, "GUILD_ID", self.channel.guild.id),
            mock.patch.object(bot, "CONTRACT_CHANNEL_ID", self.channel.id),
            mock.patch.object(bot, "CONTRACT_PANEL_FILE", Path(temp.name) / "panel.txt"),
            mock.patch.object(bot, "contracts", {}),
            mock.patch.object(bot, "contracts_lock", asyncio.Lock()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        timers = [contract["timer_task"] for contract in bot.contracts.values() if contract["timer_task"]]
        for timer in timers:
            timer.cancel()
        await asyncio.gather(*timers, return_exceptions=True)

    async def test_cleanup_keeps_only_canonical_panel_and_latest_success_after_restart(self):
        panel = await self.channel.send(view=bot.ContractStartView(), age_days=40)
        bot.CONTRACT_PANEL_FILE.write_text(f"{panel.id}\n", encoding="ascii")
        legacy_result = bot.discord.Embed(title="✅ Контракт сформирован!")
        legacy_result.add_field(name="👥 Участники (2 человек)", value="Боец 1, Боец 2")
        await self.channel.send(embed=legacy_result, age_days=29)
        result = await self.channel.send(embed=legacy_result, age_days=21)
        old_user_message = await self.channel.send("Чужое старое сообщение", age_days=17, author_id=1)
        old_user_message.pinned = True
        await self.channel.send(embed=legacy_result, author_id=2)  # Чужая копия успешного embed.
        await self.channel.send(view=bot.ContractStartView())  # Дубликат панели не защищён.
        await self.channel.send(embed=bot.discord.Embed(title="📋 Контракт"))
        await self.channel.send("Сбор на контракт провалился!")
        await self.channel.send("⏰ Осталось 5 минут!")
        for i in range(51):
            await self.channel.send(f"Новое сообщение {i}", author_id=3)

        forbidden = bot.discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), "no pins permission")
        with mock.patch.object(panel, "pin", side_effect=forbidden), \
                mock.patch.object(self.channel, "purge", wraps=self.channel.purge) as purge:
            await bot.cleanup_contract_channel()

        purge.assert_awaited_once()
        self.assertIsNone(purge.await_args.kwargs["limit"])
        self.assertTrue(purge.await_args.kwargs["reason"])
        self.assertFalse(panel.pinned)
        self.assertEqual([p["message"] for p in self.channel.sent if not p["message"].deleted], [panel, result])
        self.assertTrue(old_user_message.deleted)
        self.assertNotIn(old_user_message.id, self.channel.bulk_deleted)
        self.assertTrue(self.channel.bulk_deleted)

    async def test_cleanup_recovers_old_panel_when_no_result_or_saved_id(self):
        panel = await self.channel.send(view=bot.ContractStartView(), age_days=42)
        for _ in range(51):
            await self.channel.send("Постороннее сообщение", author_id=3)

        await bot.cleanup_contract_channel()

        self.assertEqual(len(self.channel.sent), 52)
        self.assertEqual([p["message"] for p in self.channel.sent if not p["message"].deleted], [panel])
        self.assertEqual(int(bot.CONTRACT_PANEL_FILE.read_text(encoding="ascii")), panel.id)

    async def test_cleanup_skips_when_permissions_are_missing(self):
        with mock.patch.object(self.channel, "purge") as purge:
            for missing in ("view_channel", "read_message_history", "manage_messages"):
                with self.subTest(missing=missing):
                    flags = dict(view_channel=True, read_message_history=True, manage_messages=True)
                    flags[missing] = False
                    with mock.patch.object(self.channel, "permissions", bot.discord.Permissions(**flags)):
                        await bot.cleanup_contract_channel()
            purge.assert_not_awaited()
            self.assertEqual(self.channel.history_calls, 0)
            self.assertFalse(self.channel.sent)

    async def test_cleanup_skips_unexpected_guild(self):
        with mock.patch.object(bot, "GUILD_ID", self.channel.guild.id + 1), \
                mock.patch.object(self.channel, "purge") as purge:
            await bot.cleanup_contract_channel()
        purge.assert_not_awaited()
        self.assertEqual(self.channel.history_calls, 0)
        self.assertFalse(self.channel.sent)

    async def test_cleanup_skips_when_protected_history_cannot_be_verified(self):
        result = await self.channel.send(embed=bot.discord.Embed(title="✅ Контракт сформирован!"))
        panel = await bot.ensure_contract_panel()

        async def interrupted_history(*, limit):
            yield panel
            raise bot.discord.Forbidden(mock.Mock(status=403, reason="Forbidden"), "history unavailable")

        with mock.patch.object(self.channel, "purge") as purge:
            with mock.patch.object(self.channel, "history", interrupted_history):
                await bot.cleanup_contract_channel()
            empty_history = self.channel.history(limit=0)
            with mock.patch.object(self.channel, "history", return_value=empty_history):
                await bot.cleanup_contract_channel()
            purge.assert_not_awaited()
        self.assertFalse(panel.deleted)
        self.assertFalse(result.deleted)

    async def test_cleanup_retries_after_purge_http_error(self):
        panel = await bot.ensure_contract_panel()
        result = await self.channel.send(embed=bot.discord.Embed(title="✅ Контракт сформирован!"))
        junk = await self.channel.send("Чужое сообщение", author_id=1)
        error = bot.discord.HTTPException(mock.Mock(status=503, reason="Unavailable"), "purge temporarily unavailable")
        with mock.patch.object(self.channel, "purge", side_effect=error) as purge:
            await bot.cleanup_contract_channel()
        purge.assert_awaited_once()
        self.assertFalse(junk.deleted)

        await bot.cleanup_contract_channel()
        self.assertTrue(junk.deleted)
        self.assertFalse(panel.deleted)
        self.assertFalse(result.deleted)

    async def test_cleanup_skips_active_and_finishing_contracts(self):
        first = await bot.create_contract(FakeUser(), "Первый")
        second = await bot.create_contract(FakeUser(), "Второй")
        announcement = await self.channel.fetch_message(bot.contracts[second]["message_id"])
        await bot.send_contract_notification(second, 5)
        reminder = await self.channel.fetch_message(bot.contracts[second]["notifications"][0])
        for contract_id in (first, second):
            bot.contracts[contract_id]["members"] = {str(i): {"name": f"Боец {i}"} for i in range(2)}

        publishing = asyncio.Event()
        release = asyncio.Event()
        send = self.channel.send

        async def paused_send(*args, **kwargs):
            publishing.set()
            await release.wait()
            return await send(*args, **kwargs)

        with mock.patch.object(self.channel, "purge") as purge, \
                mock.patch.object(bot, "cleanup_channel") as generic_cleanup:
            await bot.cleanup_contract_channel()
            await bot.finish_contract(first)
            generic_cleanup.assert_not_awaited()
            self.assertFalse(announcement.deleted)
            self.assertFalse(reminder.deleted)

            with mock.patch.object(self.channel, "send", side_effect=paused_send):
                finishing = asyncio.create_task(bot.finish_contract(second, timed_out=True))
                try:
                    await asyncio.wait_for(publishing.wait(), timeout=2)
                    await bot.cleanup_contract_channel()
                    purge.assert_not_awaited()
                finally:
                    release.set()
                    await asyncio.wait_for(finishing, timeout=2)
        self.assertFalse(bot.contracts)

    async def test_create_waits_for_in_progress_purge(self):
        await bot.ensure_contract_panel()
        purging = asyncio.Event()
        trying_to_start = asyncio.Event()
        release = asyncio.Event()
        purge = self.channel.purge

        async def paused_purge(**kwargs):
            purging.set()
            await release.wait()
            return await purge(**kwargs)

        async def start_contract():
            trying_to_start.set()
            return await bot.create_contract(FakeUser(), "Старт после очистки")

        with mock.patch.object(self.channel, "purge", side_effect=paused_purge):
            cleaning = asyncio.create_task(bot.cleanup_contract_channel())
            starting = None
            try:
                await asyncio.wait_for(purging.wait(), timeout=2)
                starting = asyncio.create_task(start_contract())
                await asyncio.wait_for(trying_to_start.wait(), timeout=2)
                self.assertFalse(starting.done())
                self.assertFalse(bot.contracts)
                self.assertEqual(len(self.channel.sent), 1)
            finally:
                release.set()
                await asyncio.wait_for(cleaning, timeout=2)
                if starting is not None:
                    contract_id = await asyncio.wait_for(starting, timeout=2)
        self.assertIn(contract_id, bot.contracts)
        self.assertFalse(self.channel.sent[-1]["message"].deleted)

    async def test_cleanup_loop_waits_an_hour_before_first_pass(self):
        with mock.patch.object(bot.client, "is_closed", side_effect=[False, False, True]), \
                mock.patch.object(bot.asyncio, "sleep") as sleep, \
                mock.patch.object(bot, "cleanup_contract_channel") as cleanup:
            await bot.contract_cleanup_loop()
        sleep.assert_awaited_once_with(3600)
        cleanup.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main(verbosity=2)
