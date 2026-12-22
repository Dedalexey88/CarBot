# -*- coding: utf-8 -*-
"""Офлайн-тесты исправленного CarBot (без подключения к Discord)."""

import datetime as dt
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

TMP = Path(tempfile.mkdtemp(prefix="carbot-test-"))
os.environ["CARS_FILE"] = str(TMP / "cars_data.json")
os.environ.pop("DISCORD_TOKEN", None)

import main as bot  # noqa: E402


class FakeUser:
    _next = 100

    def __init__(self, name="Тестер"):
        FakeUser._next += 1
        self.id = FakeUser._next
        self.display_name = name


def rows_of(view):
    """Строки компонентов так, как их увидит Discord."""
    return [len(row["components"]) for row in view.to_components()]


class CarStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = TMP / f"cars-{id(self)}.json"
        self.store = bot.CarStore(self.path)
        self.store.load()
        self.expired = []

        async def on_expired(name, record):
            self.expired.append((name, record))

        self.store.on_expired = on_expired

    async def test_take_persists_datetime_as_iso(self):
        user = FakeUser("Алексей")
        ok, message = await self.store.take("Karin Rebel TS701VCA", user, 30)
        self.assertTrue(ok, message)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        record = raw["Karin Rebel TS701VCA"]
        self.assertEqual(record["status"], bot.BUSY)
        self.assertIsInstance(record["end_time"], str)
        self.assertIsNotNone(dt.datetime.fromisoformat(record["end_time"]).tzinfo)
        # Перезагрузка «после рестарта»
        reloaded = bot.CarStore(self.path)
        reloaded.load()
        data = reloaded.get("Karin Rebel TS701VCA")
        self.assertEqual(data["status"], bot.BUSY)
        self.assertEqual(data["user_id"], user.id)
        self.assertIsNotNone(data["end_time"].tzinfo)
        self.assertGreater(data["end_time"], bot.now_utc())

    async def test_failed_save_keeps_previous_file_intact(self):
        before = self.path.read_text(encoding="utf-8")
        with mock.patch.object(bot.json, "dumps", side_effect=TypeError("boom")):
            ok = self.store.save()
        self.assertFalse(ok)
        self.assertEqual(before, self.path.read_text(encoding="utf-8"))
        self.assertFalse((self.path.parent / (self.path.name + ".tmp")).exists())

    async def test_other_user_cannot_free(self):
        owner, stranger = FakeUser("Владелец"), FakeUser("Чужой")
        await self.store.take("Karin Rebel TS701VCA", owner, 30)
        ok, message = await self.store.release("Karin Rebel TS701VCA", user=stranger)
        self.assertFalse(ok)
        self.assertIn("только он", message)
        self.assertTrue(self.store.is_busy("Karin Rebel TS701VCA"))

    async def test_stale_timer_does_not_free_new_rental(self):
        first, second = FakeUser("Первый"), FakeUser("Второй")
        name = "Karin Rebel TS701VCA"
        await self.store.take(name, first, 30)
        old_token = self.store._tokens[name]
        await self.store.release(name, user=first)
        await self.store.take(name, second, 60)
        await self.store._expire(name, old_token, 0)
        self.assertTrue(self.store.is_busy(name), "старый таймер не должен освобождать новую аренду")
        self.assertEqual(self.expired, [])

    async def test_timer_expires_and_calls_handler(self):
        user = FakeUser("Занявший")
        name = "Karin Rebel TS701VCA"
        await self.store.take(name, user, 15)
        token = self.store._tokens[name]
        self.store.get(name)["end_time"] = bot.now_utc() - dt.timedelta(seconds=1)
        await self.store._expire(name, token, 0)
        self.assertFalse(self.store.is_busy(name))
        self.assertEqual(len(self.expired), 1)
        self.assertEqual(self.expired[0][0], name)
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(raw[name]["status"], bot.FREE)
        self.assertIsNone(raw[name]["end_time"])

    async def test_restore_timers_frees_expired_rental(self):
        user = FakeUser("Старый")
        name = "Karin Rebel TS701VCA"
        await self.store.take(name, user, 15)
        self.store.get(name)["end_time"] = bot.now_utc() - dt.timedelta(minutes=1)
        self.store.save()
        await self.store.restore_timers()
        self.assertFalse(self.store.is_busy(name))
        self.assertEqual(len(self.expired), 1)

    def test_legacy_naive_end_time_becomes_moscow_aware(self):
        data = {
            "Старая машина": {"status": "Занята", "user": "Вася", "end_time": "2026-01-01T10:00:00"},
            "Без срока": {"status": "Занята", "user": "Петя", "end_time": None},
        }
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        store = bot.CarStore(self.path)
        store.load()
        legacy = store.get("Старая машина")
        self.assertEqual(legacy["status"], bot.BUSY)
        self.assertEqual(legacy["end_time"].utcoffset(), dt.timedelta(hours=3))
        # Аренда без срока не должна «висеть» занятой
        self.assertEqual(store.get("Без срока")["status"], bot.FREE)

    async def test_take_validates_minutes(self):
        ok, _ = await self.store.take("Karin Rebel TS701VCA", FakeUser(), 0)
        self.assertFalse(ok)
        ok, _ = await self.store.take("Karin Rebel TS701VCA", FakeUser(), 121)
        self.assertFalse(ok)


class UiLimitTests(unittest.TestCase):
    def _store(self, count):
        store = bot.CarStore(TMP / f"ui-{count}.json")
        store.cars = {
            f"Машина с довольно длинным названием номер {index}": {
                "status": bot.FREE, "user": None, "user_id": None, "end_time": None,
            }
            for index in range(count)
        }
        return store

    def test_car_panel_respects_discord_limits(self):
        store = self._store(9)
        view = bot.CarPanelView(store, 0)
        rows = rows_of(view)
        self.assertLessEqual(len(view.children), 25)
        self.assertLessEqual(len(rows), 5)
        self.assertTrue(all(count <= 5 for count in rows), rows)
        self.assertEqual(sum(rows), len(view.children))
        # Вторая страница содержит остаток машин и не дублирует кнопки
        page2 = bot.CarPanelView(store, 1)
        self.assertLessEqual(len(page2.children), 25)
        self.assertTrue(all(count <= 5 for count in rows_of(page2)))

    def test_car_panel_pagination_for_large_fleet(self):
        store = self._store(37)
        view = bot.CarPanelView(store, 7)
        self.assertEqual(view.pages, 8)
        self.assertEqual(len(view.children), 7)  # 2 «взять» + 2 «освободить» + 3 навигации
        self.assertTrue(all(count <= 5 for count in rows_of(view)))

    def test_time_buttons_fit_rows(self):
        view = bot.TimeButtonsView(self._store(1), "Машина с довольно длинным названием номер 0")
        rows = rows_of(view)
        self.assertLessEqual(len(rows), 5)
        self.assertTrue(all(count <= 5 for count in rows), rows)

    def test_maps_view_rows(self):
        maps = [{"name": f"Карта {index}", "path": str(TMP / f"{index}.png")} for index in range(17)]
        view = bot.VzpMapsView(maps)
        rows = rows_of(view)
        self.assertLessEqual(len(rows), 5)
        self.assertTrue(all(count <= 5 for count in rows), rows)

    def test_contract_embed_clipping(self):
        contract = {
            "name": "Контракт", "author": "Автор", "created_at": bot.now_utc(),
            "members": {
                str(index): {"name": "Очень длинное имя участника номер " + str(index), "skill": "🔺 Сильные"}
                for index in range(3)
            },
        }
        embed = bot.build_contract_embed(contract)
        for field in embed.fields:
            self.assertLessEqual(len(str(field.value)), 1024)


class NotificationTests(unittest.TestCase):
    def test_dedupe_within_same_minute(self):
        data = {"enabled": True, "last_key": None}
        moment = dt.datetime(2026, 10, 30, 8, 30, tzinfo=bot.MOSCOW_TZ)
        self.assertTrue(bot.check_notification(data, bot.GW_TIMES, moment))
        data["last_key"] = bot.minute_key(moment)
        self.assertFalse(bot.check_notification(data, bot.GW_TIMES, moment))
        next_slot = moment + dt.timedelta(minutes=5)  # 08:35 — другое окно
        self.assertTrue(bot.check_notification(data, bot.GW_TIMES, next_slot))
        between = moment + dt.timedelta(minutes=1)  # 08:31 — не время оповещения
        self.assertFalse(bot.check_notification(data, bot.GW_TIMES, between))

    def test_disabled_never_fires(self):
        data = {"enabled": False, "last_key": None}
        moment = dt.datetime(2026, 10, 30, 8, 30, tzinfo=bot.MOSCOW_TZ)
        self.assertFalse(bot.check_notification(data, bot.GW_TIMES, moment))

    def test_streetwars_only_schedule_days(self):
        bot.streetwars_data.update({"enabled": True, "last_key": None})
        monday = dt.datetime(2026, 11, 2, 21, 0, tzinfo=bot.MOSCOW_TZ)  # понедельник
        tuesday = dt.datetime(2026, 11, 3, 21, 0, tzinfo=bot.MOSCOW_TZ)
        self.assertTrue(bot.should_send_streetwars(monday))
        self.assertFalse(bot.should_send_streetwars(tuesday))
        bot.streetwars_data.update({"enabled": False, "last_key": None})

    def test_ostrov_schedule_reminder_and_event_days(self):
        bot.ostrov_data.update({"enabled": True, "last_key": None})
        try:
            # Среда 20:20 и Суббота 20:20 — напоминание на завтра
            wednesday = dt.datetime(2026, 11, 4, 20, 20, tzinfo=bot.MOSCOW_TZ)
            saturday = dt.datetime(2026, 11, 7, 20, 20, tzinfo=bot.MOSCOW_TZ)
            wednesday_wrong = dt.datetime(2026, 11, 4, 20, 0, tzinfo=bot.MOSCOW_TZ)
            self.assertTrue(bot.should_send_ostrov(wednesday))
            self.assertTrue(bot.should_send_ostrov(saturday))
            self.assertFalse(bot.should_send_ostrov(wednesday_wrong))

            # Четверг и Воскресенье: 20:00, 20:20, 20:45, 21:00
            for day in (5, 8):  # 2026-11-05 чт, 2026-11-08 вс
                for hour, minute in ((20, 0), (20, 20), (20, 45), (21, 0)):
                    moment = dt.datetime(2026, 11, day, hour, minute, tzinfo=bot.MOSCOW_TZ)
                    self.assertTrue(bot.should_send_ostrov(moment))
                wrong = dt.datetime(2026, 11, day, 20, 30, tzinfo=bot.MOSCOW_TZ)
                self.assertFalse(bot.should_send_ostrov(wrong))

            # Пятница — не день оповещений
            friday = dt.datetime(2026, 11, 6, 20, 20, tzinfo=bot.MOSCOW_TZ)
            self.assertFalse(bot.should_send_ostrov(friday))

            # Защита от повтора в ту же минуту
            bot.ostrov_data["last_key"] = bot.minute_key(wednesday)
            self.assertFalse(bot.should_send_ostrov(wednesday))
        finally:
            bot.ostrov_data.update({"enabled": False, "last_key": None})


class ConfigTests(unittest.TestCase):
    def test_env_int_rejects_garbage(self):
        with mock.patch.dict(os.environ, {"BAD_ID": "не число"}):
            with self.assertRaises(SystemExit):
                bot.env_int("BAD_ID")

    def test_env_int_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MISSING_ID", None)
            self.assertEqual(bot.env_int("MISSING_ID", 7), 7)
    def test_env_role_ids_accepts_numbers_separated_by_commas(self):
        with mock.patch.dict(os.environ, {"TEST_ROLE_IDS": " 1563215036233682975, 1538899458157318165 "}):
            self.assertEqual(bot.env_role_ids("TEST_ROLE_IDS"), {1563215036233682975, 1538899458157318165})
        with mock.patch.dict(os.environ, {"TEST_ROLE_IDS": " "}):
            self.assertFalse(bot.env_role_ids("TEST_ROLE_IDS"))

    def test_env_role_ids_rejects_invalid_input(self):
        for invalid in ("High VZP", "123,", "-123", "0", "123,х"):
            with self.subTest(invalid=invalid), mock.patch.dict(os.environ, {"TEST_ROLE_IDS": invalid}):
                with self.assertRaises(SystemExit):
                    bot.env_role_ids("TEST_ROLE_IDS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
