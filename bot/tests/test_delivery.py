import asyncio
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST")
os.environ.setdefault("FSOLAR_USERNAME", "test")
os.environ.setdefault("FSOLAR_PASSWORD", "test")
os.environ.setdefault("FSOLAR_DEVICE_SN", "test")
os.environ.setdefault("ALLOWED_CHAT_ID", "123")

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import bot as bot_module  # noqa: E402
from fsolar import parse_snapshot  # noqa: E402
from storage import Storage  # noqa: E402
from telegram.error import Forbidden, RetryAfter  # noqa: E402


@pytest.fixture(autouse=True)
def default_allowed_chats(monkeypatch):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123})))


class FakeTelegramBot:
    def __init__(self, failures: int = 0):
        self.failures = failures
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        if self.failures:
            self.failures -= 1
            raise RuntimeError("temporary Telegram failure")
        self.sent.append((chat_id, text))


class ForbiddenTelegramBot:
    async def send_message(self, chat_id: int, text: str) -> None:
        raise Forbidden("bot was blocked")


class FakeFSolarClient:
    def __init__(self, snapshot):
        self.snapshot = snapshot

    async def get_snapshot(self):
        return self.snapshot


def _context(storage: Storage, telegram_bot):
    return SimpleNamespace(
        application=SimpleNamespace(bot_data={"storage": storage}),
        bot=telegram_bot,
    )


def _queue_notification(storage: Storage) -> None:
    storage.add_subscriber(123)
    storage.record_transition(
        False,
        "gridLost",
        40,
        datetime(2026, 2, 3, tzinfo=timezone.utc),
        "power lost",
    )


def test_delivery_removes_sent_notification(tmp_path):
    storage = Storage(str(tmp_path / "bot.db"))
    _queue_notification(storage)
    telegram_bot = FakeTelegramBot()

    asyncio.run(bot_module.delivery_job(_context(storage, telegram_bot)))

    assert telegram_bot.sent == [(123, "power lost")]
    assert storage.pending_notifications() == []
    storage.close()


def test_failed_delivery_is_retried(tmp_path, monkeypatch):
    storage = Storage(str(tmp_path / "bot.db"))
    _queue_notification(storage)
    telegram_bot = FakeTelegramBot(failures=1)
    context = _context(storage, telegram_bot)

    monkeypatch.setattr(bot_module.time, "time", lambda: 1000)
    asyncio.run(bot_module.delivery_job(context))
    pending = storage.pending_notifications()
    assert pending[0][3] == 1

    monkeypatch.setattr(bot_module.time, "time", lambda: 1030)
    asyncio.run(bot_module.delivery_job(context))
    assert telegram_bot.sent == [(123, "power lost")]
    assert storage.pending_notifications() == []
    storage.close()


def test_forbidden_chat_is_unsubscribed(tmp_path):
    storage = Storage(str(tmp_path / "bot.db"))
    _queue_notification(storage)

    asyncio.run(bot_module.delivery_job(_context(storage, ForbiddenTelegramBot())))

    assert storage.subscribers() == []
    assert storage.pending_notifications() == []
    storage.close()


def test_consumption_statistics_format():
    snapshot = parse_snapshot({
        "totalConsumPower": "1513",
        "eLoadToday": "6.74",
        "eLoadMonth": "38.52",
        "eLoadYear": "147.05",
        "eLoadTotal": "2147.05",
    })

    message = bot_module._fmt_stats(snapshot)

    assert "Зараз: 1.51 кВт" in message
    assert "Сьогодні: 6.74 кВт·год" in message
    assert "Цього місяця: 38.52 кВт·год" in message
    assert "Цього року: 147.05 кВт·год" in message
    assert "За весь час: 2147.05 кВт·год" in message


def test_battery_format_shows_charging_power():
    # A battery can charge from PV even while the grid is absent.
    snapshot = parse_snapshot({"acRInVolt": "0", "emsSoc": "80", "emsPowerTotal": "1530"})

    message = bot_module._fmt_battery(snapshot)

    assert "Заряджання: 1.53 кВт" in message


def test_battery_format_matches_reported_off_grid_discharge():
    # Regression: the user's 17:25 reading was incorrectly labelled charging.
    snapshot = parse_snapshot({
        "acRInVolt": "0", "workModeStr": "Off-Grid Mode", "emsSoc": "83",
        "emsVoltage": "53", "emsCurrent": "-14", "emsPowerTotal": "-742",
        "dataTimeStr": "2026-09-05 17:25:00", "timeZone": "UTC+03:00",
    })
    message = bot_module._fmt_battery(snapshot)
    assert "Розряджання: 742 Вт" in message
    assert "Заряджання:" not in message
    assert "Розряджання: -" not in message


def test_battery_threshold_messages_include_soc_and_power():
    snapshot = parse_snapshot({"emsSoc": "49", "emsPowerTotal": "-850"})

    message = bot_module._fmt_battery_threshold("discharging", 50, snapshot)

    assert "нижче 50%: зараз 49%" in message
    assert "Потужність розряджання: 850 Вт" in message


def test_poll_queues_battery_threshold_once(tmp_path, monkeypatch):
    storage = Storage(str(tmp_path / "bot.db"))
    storage.add_subscriber(123)
    storage.record_battery_state(91, [])
    snapshot = parse_snapshot({
        "acRInVolt": "0",
        "workModeStr": "Battery Mode",
        "emsSoc": "89",
        "emsPowerTotal": "-850",
        "dataTime": int(datetime.now(timezone.utc).timestamp() * 1000),
    })
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(snapshot))
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"storage": storage}))

    asyncio.run(bot_module.poll_job(context))
    first_pending = storage.pending_notifications()
    asyncio.run(bot_module.poll_job(context))

    assert len(first_pending) == 1
    assert "нижче 90%: зараз 89%" in first_pending[0][2]
    assert storage.pending_notifications() == first_pending
    telegram_bot = FakeTelegramBot()
    asyncio.run(bot_module.delivery_job(_context(storage, telegram_bot)))
    assert len(telegram_bot.sent) == 1
    assert "нижче 90%: зараз 89%" in telegram_bot.sent[0][1]
    assert storage.pending_notifications() == []
    storage.close()


def test_telemetry_time_is_consistent_in_messages_and_saved_history(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "TZ", ZoneInfo("Europe/Kyiv"))
    monkeypatch.setattr(bot_module, "_utc_now", lambda: datetime(2026, 9, 4, 15, 34, tzinfo=timezone.utc))
    storage = Storage(str(tmp_path / "bot.db"))
    storage.add_subscriber(123)
    storage.set_last_present(True)
    snapshot = parse_snapshot({
        "acRInVolt": "0",
        "emsSoc": "49",
        "emsPowerTotal": "-850",
        "dataTime": int(datetime(2026, 9, 4, 10, 30, tzinfo=timezone.utc).timestamp() * 1000),
        "dataTimeStr": "2026-09-04 18:30:00",
        "timeZone": "UTC+03:00",
    })
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(snapshot))

    for formatter in (bot_module._fmt_status, bot_module._fmt_battery, bot_module._fmt_stats):
        assert "Оновлено: 18:30:00" in formatter(snapshot)
    assert "Оновлено: 18:30" in bot_module._fmt_battery_threshold("discharging", 50, snapshot)

    asyncio.run(bot_module.poll_job(_context(storage, FakeTelegramBot())))

    assert storage.recent_events() == [("gridLost", "2026-09-04T15:30:00+00:00", 49)]
    assert "о 18:30" in storage.pending_notifications()[0][2]
    assert "2026-09-04 18:30" in bot_module._fmt_history(storage.recent_events())
    storage.close()


def test_missing_telemetry_time_is_not_replaced_with_current_time(tmp_path, monkeypatch):
    storage = Storage(str(tmp_path / "bot.db"))
    storage.add_subscriber(123)
    storage.set_last_present(True)
    storage.record_battery_state(91, [])
    snapshot = parse_snapshot({"acRInVolt": "0", "emsSoc": "20", "emsPowerTotal": "-850"})
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(snapshot))

    assert "Оновлено: невідомо" in bot_module._fmt_status(snapshot)
    asyncio.run(bot_module.poll_job(_context(storage, FakeTelegramBot())))

    assert storage.get_last_present() is True
    assert storage.get_last_battery_soc() == 91
    assert storage.recent_events() == []
    assert storage.pending_notifications() == []
    storage.close()


def test_restoration_message_includes_duration_soc_and_uncertainty():
    from storage import Outage
    when = datetime(2026, 9, 5, 12, 18, tzinfo=timezone.utc)
    snapshot = parse_snapshot({"dataTime": int(when.timestamp() * 1000), "emsSoc": 64})
    outage = Outage(1, int(when.timestamp()) - 8280, None, 100, None, True, False)
    message = bot_module._fmt_transition("gridRestored", snapshot, outage)
    assert "2 год 18 хв" in message
    assert "100% → 64%" in message
    uncertain = Outage(1, outage.started_at, None, 100, None, True, True)
    assert "точна тривалість" in bot_module._fmt_transition("gridRestored", snapshot, uncertain)


def test_chart_and_outage_handlers_deny_unauthorized_chat(monkeypatch):
    monkeypatch.setattr(bot_module, "_allowed", lambda update: False)
    message = SimpleNamespace(reply_text=AsyncMock(), reply_photo=AsyncMock())
    query = SimpleNamespace(answer=AsyncMock(), message=message, data="charts:day")
    update = SimpleNamespace(message=message, callback_query=query)
    context = SimpleNamespace()
    asyncio.run(bot_module.cmd_outages(update, context))
    asyncio.run(bot_module.cmd_charts(update, context))
    asyncio.run(bot_module.on_chart_period(update, context))
    message.reply_text.assert_not_awaited()
    message.reply_photo.assert_not_awaited()
    query.answer.assert_awaited_once()


def test_chart_handler_sends_png_and_period_buttons(tmp_path, monkeypatch):
    now = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(bot_module, "_utc_now", lambda: now)
    storage = Storage(str(tmp_path / "bot.db"))
    storage.add_telemetry(int(now.timestamp()) - 300, 95, 510, True)
    received = []
    async def photo(**kwargs):
        received.append(kwargs["photo"].read(8))
        assert kwargs["reply_markup"].inline_keyboard[0][2].callback_data == "charts:month"
    message = SimpleNamespace(reply_text=AsyncMock(), reply_photo=photo)
    asyncio.run(bot_module._send_charts(message, storage))
    assert received == [b'\x89PNG\r\n\x1a\n']
    message.reply_text.assert_not_awaited()
    storage.close()


def test_chart_handler_explains_empty_history_and_invalid_period(tmp_path):
    storage = Storage(str(tmp_path / "bot.db"))
    message = SimpleNamespace(reply_text=AsyncMock(), reply_photo=AsyncMock())
    asyncio.run(bot_module._send_charts(message, storage, "week"))
    assert "ще немає" in message.reply_text.call_args.args[0]
    asyncio.run(bot_module._send_charts(message, storage, "invalid"))
    assert "/charts day" in message.reply_text.call_args.args[0]
    message.reply_photo.assert_not_awaited()
    storage.close()


def test_poll_api_failure_is_passed_to_health_monitor(tmp_path, monkeypatch):
    now = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(bot_module, "_utc_now", lambda: now)
    monkeypatch.setattr(bot_module, "client", SimpleNamespace(get_snapshot=AsyncMock(side_effect=RuntimeError('offline'))))
    storage = Storage(str(tmp_path / "bot.db"))
    storage.add_subscriber(123)
    storage.set_value("last_valid_at", int(now.timestamp()) - 1000)
    asyncio.run(bot_module.poll_job(_context(storage, FakeTelegramBot())))
    assert len(storage.pending_notifications()) == 1
    assert "Немає свіжих" in storage.pending_notifications()[0][2]
    storage.close()


def test_outage_command_uses_kyiv_calendar_boundaries(tmp_path, monkeypatch):
    now = datetime(2026, 9, 6, 0, 30, tzinfo=ZoneInfo('Europe/Kyiv'))
    monkeypatch.setattr(bot_module, "_utc_now", lambda: now.astimezone(timezone.utc))
    monkeypatch.setattr(bot_module, "TZ", ZoneInfo('Europe/Kyiv'))
    storage = Storage(str(tmp_path / "bot.db"))
    midnight = int(now.replace(hour=0, minute=0).timestamp())
    storage.start_outage(midnight - 600, 100, True)
    storage.end_outage(midnight + 900, 90)
    message = bot_module._fmt_outages(storage)
    assert "Сьогодні: 1 · ≈ 15 хв" in message
    assert "Цього місяця: 1 · ≈ 25 хв" in message
    storage.close()


def _update(chat_id, text=''):
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id) if chat_id is not None else None,
        message=SimpleNamespace(text=text, reply_text=AsyncMock(), reply_photo=AsyncMock()),
    )


@pytest.mark.parametrize('chat_id,expected', [(123, True), (456, True), (-100123, True), (789, False), (None, False)])
def test_access_uses_all_configured_chat_ids(monkeypatch, chat_id, expected):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123, 456, -100123})))
    assert bot_module._allowed(_update(chat_id)) is expected


@pytest.mark.parametrize('handler', ['cmd_device', 'cmd_alarms', 'cmd_charge', 'cmd_dashboard', 'cmd_settings', 'cmd_cost', 'cmd_report', 'cmd_refresh', 'cmd_menu', 'cmd_status', 'cmd_battery', 'cmd_stats', 'cmd_history', 'cmd_outages', 'cmd_charts', 'on_text'])
@pytest.mark.parametrize('allowed_ids,chat_id,expected', [({123, 456}, 456, True), ({123, 456}, 789, False), (set(), 123, False)])
def test_commands_and_menu_respect_allowlist(monkeypatch, handler, allowed_ids, chat_id, expected):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset(allowed_ids)))
    monkeypatch.setattr(bot_module, 'client', FakeFSolarClient(parse_snapshot({'emsSoc': '80'})))
    storage = Storage(':memory:')
    update = _update(chat_id, bot_module.BTN_HISTORY)
    context = _context(storage, FakeTelegramBot())
    context.args = []
    asyncio.run(getattr(bot_module, handler)(update, context))
    assert update.message.reply_text.await_count == int(expected)
    storage.close()


@pytest.mark.parametrize('chat_id,expected', [(456, True), (789, False)])
def test_chart_callbacks_respect_allowlist(monkeypatch, chat_id, expected):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123, 456})))
    render = AsyncMock()
    monkeypatch.setattr(bot_module, '_send_charts', render)
    storage = Storage(':memory:')
    update = _update(chat_id)
    update.callback_query = SimpleNamespace(answer=AsyncMock(), message=update.message, data='charts:week')
    asyncio.run(bot_module.on_chart_period(update, _context(storage, FakeTelegramBot())))
    assert render.await_count == int(expected)
    update.callback_query.answer.assert_awaited_once()
    storage.close()


def test_subscriptions_are_independent_and_delivery_survives_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123, 456})))
    path = str(tmp_path / 'multi.db')
    storage = Storage(path)
    context = _context(storage, FakeTelegramBot())
    for chat_id in (123, 456, 456):
        asyncio.run(bot_module.cmd_start(_update(chat_id), context))
    assert set(storage.subscribers()) == {123, 456}
    storage.queue_messages(['connection lost'])
    storage.record_battery_state(89, ['battery below 90'])
    storage.record_transition(False, 'gridLost', 89, datetime.now(timezone.utc), 'grid lost')
    storage.close()

    storage = Storage(path)
    telegram = FakeTelegramBot()
    context = _context(storage, telegram)
    asyncio.run(bot_module.delivery_job(context))
    assert sorted(telegram.sent) == sorted((chat_id, message) for chat_id in (123, 456) for message in ('connection lost', 'battery below 90', 'grid lost'))
    assert storage.pending_notifications() == []
    storage.queue_messages(['next event'])
    asyncio.run(bot_module.cmd_stop(_update(456), context))
    asyncio.run(bot_module.delivery_job(context))
    assert storage.subscribers() == [123]
    assert telegram.sent[-1] == (123, 'next event')
    assert (456, 'next event') not in telegram.sent
    storage.close()


@pytest.mark.parametrize('allowed_ids', [set(), {123}])
def test_start_does_not_subscribe_unauthorized_chat(monkeypatch, allowed_ids):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset(allowed_ids)))
    storage = Storage(':memory:')
    update = _update(789)
    asyncio.run(bot_module.cmd_start(update, _context(storage, FakeTelegramBot())))
    assert storage.subscribers() == []
    assert '789' in update.message.reply_text.call_args.args[0]
    storage.close()


@pytest.mark.parametrize('allowed_ids,expected', [({123}, [(123, 'queued')]), (set(), [])])
def test_revoked_chat_loses_subscription_and_queued_messages(monkeypatch, allowed_ids, expected):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset(allowed_ids)))
    storage = Storage(':memory:')
    for chat_id in (123, 456):
        storage.add_subscriber(chat_id)
    storage.queue_messages(['queued'])
    telegram = FakeTelegramBot()
    asyncio.run(bot_module.delivery_job(_context(storage, telegram)))
    assert telegram.sent == expected
    assert set(storage.subscribers()) == allowed_ids
    assert storage.pending_notifications() == []
    storage.close()


def test_one_chat_failure_does_not_block_other_chats(monkeypatch):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123, 456})))
    storage = Storage(':memory:')
    for chat_id in (123, 456):
        storage.add_subscriber(chat_id)
    storage.queue_messages(['event'])
    telegram = FakeTelegramBot(failures=1)
    context = _context(storage, telegram)
    monkeypatch.setattr(bot_module.time, "time", lambda: 1000)
    asyncio.run(bot_module.delivery_job(context))
    assert len(telegram.sent) == 1
    pending = storage.pending_notifications()
    assert len(pending) == 1 and pending[0][3] == 1
    monkeypatch.setattr(bot_module.time, "time", lambda: 1030)
    asyncio.run(bot_module.delivery_job(context))
    assert sorted(telegram.sent) == [(123, 'event'), (456, 'event')]
    storage.close()


def test_blocked_chat_receives_no_more_attempts_from_cached_batch(monkeypatch):
    monkeypatch.setattr(bot_module, 'cfg', replace(bot_module.cfg, allowed_chat_ids=frozenset({123, 456})))
    storage = Storage(':memory:')
    for chat_id in (123, 456):
        storage.add_subscriber(chat_id)
    storage.queue_messages(['first', 'second'])
    attempted = []
    async def send(chat_id, message):
        attempted.append((chat_id, message))
        if chat_id == 123:
            raise Forbidden('blocked')
    asyncio.run(bot_module.delivery_job(_context(storage, SimpleNamespace(send_message=send))))
    assert [item for item in attempted if item[0] == 123] == [(123, 'first')]
    assert [item for item in attempted if item[0] == 456] == [(456, 'first'), (456, 'second')]
    assert storage.subscribers() == [456]
    assert storage.pending_notifications() == []
    storage.close()


def teardown_module():
    asyncio.run(bot_module.client.aclose())


def test_fifo_and_retry_after_survive_restart(tmp_path, monkeypatch):
    path = str(tmp_path / "fifo.db")
    db = Storage(path)
    db.add_subscriber(123)
    db.queue_messages(["lost", "restored"])
    send = AsyncMock(side_effect=[RetryAfter(120), None, None])
    telegram = SimpleNamespace(send_message=send)
    monkeypatch.setattr(bot_module.time, "time", lambda: 1000)
    asyncio.run(bot_module.delivery_job(_context(db, telegram)))
    assert send.await_count == 1
    db.close()
    db = Storage(path)
    assert db.ready_notifications(1119) == []
    monkeypatch.setattr(bot_module.time, "time", lambda: 1120)
    asyncio.run(bot_module.delivery_job(_context(db, telegram)))
    assert [call.args[1] for call in send.await_args_list] == ["lost", "lost", "restored"]
    db.close()


def test_failed_archive_releases_next_message(monkeypatch):
    db = Storage(":memory:")
    db.add_subscriber(123)
    db.queue_messages(["old", "new"])
    telegram = FakeTelegramBot(12)
    for attempt in range(12):
        now = 10000 * (attempt + 1)
        monkeypatch.setattr(bot_module.time, "time", lambda: now)
        asyncio.run(bot_module.delivery_job(_context(db, telegram)))
        assert not telegram.sent
        if attempt < 11:
            assert not db.ready_notifications(now + min(3600, 30 * 2**attempt) - 1)
    assert db._db.execute("SELECT last_error FROM pending_notifications WHERE failed_at IS NOT NULL").fetchone() == ("RuntimeError",)
    asyncio.run(bot_module.delivery_job(_context(db, telegram)))
    assert telegram.sent == [(123, "new")]
    db.close()


def test_shared_snapshot_and_fallback(monkeypatch):
    snapshot = parse_snapshot({"acRInVolt": 230, "dataTime": int(datetime.now().timestamp()*1000)})
    api = AsyncMock(side_effect=[snapshot, RuntimeError("private")])
    monkeypatch.setattr(bot_module, "client", SimpleNamespace(get_snapshot=api))
    send = AsyncMock()

    async def scenario():
        cache = bot_module._cache()
        assert await asyncio.gather(cache.read(), cache.read(True)) == [snapshot, snapshot]
        assert await cache.read() is snapshot
        assert api.await_count == 1
        await bot_module._send_snapshot(send, bot_module._fmt_status, force=True)

    asyncio.run(scenario())
    text = send.await_args.args[0]
    assert "кешу" in text and "230" in text and "private" not in text
    assert api.await_count == 2


def test_battery_command_uses_persisted_samples(tmp_path, monkeypatch):
    from config import Limits

    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(bot_module, "_utc_now", lambda: now)
    ts = int(now.timestamp())
    monkeypatch.setattr(bot_module, "cfg", replace(bot_module.cfg, limits=Limits(capacity_wh=5000)))
    db = Storage(str(tmp_path / "history.db"))
    for offset in [900, 600, 300, 0]:
        snap = parse_snapshot({"dataTime": (ts - offset) * 1000, "acRInVolt": 0,
                               "emsSoc": 50, "emsPowerTotal": -500})
        bot_module._process_observation(db, snap)
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(snap))
    update = _update(123)
    asyncio.run(bot_module.cmd_battery(update, _context(db, FakeTelegramBot())))
    text = update.message.reply_text.await_args.args[0]
    assert "резерву 20% ≈ 3 год" in text and "1500 Вт·год" in text
    db.close()


def test_cache_ttl(monkeypatch):
    clock = SimpleNamespace(monotonic=lambda: 100)
    monkeypatch.setattr(bot_module, "time", clock)
    api = AsyncMock(side_effect=["a", "b"])
    cache = bot_module.SnapshotCache(SimpleNamespace(get_snapshot=api))

    async def scenario():
        assert await cache.read() == "a"
        clock.monotonic = lambda: 119
        assert await cache.read() == "a"
        clock.monotonic = lambda: 120
        assert await cache.read() == "b"

    asyncio.run(scenario())


@pytest.mark.parametrize("chat,enabled", [(123, True), (456, False)])
def test_report_buttons(chat, enabled):
    db = Storage(":memory:")
    db.add_subscriber(chat)
    update = _update(chat)
    query = SimpleNamespace(data="report:on", message=SimpleNamespace(text="report"),
                            answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
                            edit_message_text=AsyncMock())
    update.callback_query = query
    context = _context(db, FakeTelegramBot())
    asyncio.run(bot_module.on_report(update, context))
    assert (db.get_value(f"reports_{chat}") == "1") == enabled
    query.data = "report:week"
    asyncio.run(bot_module.on_report(update, context))
    assert query.edit_message_text.await_count == int(enabled)
    query.data = "report:off"
    asyncio.run(bot_module.on_report(update, context))
    assert db.get_value(f"reports_{chat}") != "1"
    db.close()


def panel_update(chat=123, action="auto", mid=81):
    update = _update(chat)
    update.message.message_id = mid
    update.message.reply_text.return_value = SimpleNamespace(message_id=mid)
    update.callback_query = SimpleNamespace(answer=AsyncMock(), data="panel:" + action,
                                            message=update.message)
    return update


def test_panel_reuses_message_and_persists(tmp_path, monkeypatch):
    path = str(tmp_path / "panel.db")
    db = Storage(path)
    db.add_subscriber(123)
    s = parse_snapshot({"dataTime": int(datetime.now().timestamp()*1000), "acRInVolt": 230,
                        "emsSoc": 74, "totalConsumPower": 480, "eLoadToday": 5.25})
    api = AsyncMock(return_value=s)
    monkeypatch.setattr(bot_module, "client", SimpleNamespace(get_snapshot=api))
    telegram = SimpleNamespace(edit_message_text=AsyncMock())
    ctx = _context(db, telegram)
    update = panel_update()
    asyncio.run(bot_module.cmd_dashboard(update, ctx))
    text = update.message.reply_text.await_args.kwargs["text"]
    assert "74%" in text and "480 Вт" in text and "5.25 кВт" in text
    asyncio.run(bot_module.on_panel(update, ctx))
    assert db.get_value("auto_123") == "1"
    assert telegram.edit_message_text.await_args.kwargs["message_id"] == 81
    db.close()
    db = Storage(path)
    ctx = _context(db, telegram)
    asyncio.run(bot_module.panel_job(ctx))
    asyncio.run(bot_module.panel_job(ctx))
    assert telegram.edit_message_text.await_count == 2
    assert api.await_count == 1
    asyncio.run(bot_module.on_panel(panel_update(action="refresh"), ctx))
    assert api.await_count == 2
    asyncio.run(bot_module.on_panel(update, ctx))
    assert db.get_value("auto_123") == "0"
    asyncio.run(bot_module.cmd_dashboard(update, ctx))
    assert update.message.reply_text.await_count == 1
    db.close()


@pytest.mark.parametrize("action,label", [("soc", "battery"), ("grid", "grid"),
                                           ("connection", "connection"), ("alerts", "alerts")])
def test_panel_notification_filters(action, label):
    db = Storage(":memory:")
    for chat in (123, 456):
        db.add_subscriber(chat)
    ctx = _context(db, SimpleNamespace(edit_message_text=AsyncMock()))
    update = panel_update(action=action)
    asyncio.run(bot_module.cmd_settings(update, ctx))
    asyncio.run(bot_module.on_panel(update, ctx))
    db.record_battery_state(50, ["battery"])
    db.record_transition(False, "gridLost", 50, datetime.now(timezone.utc), "grid")
    db.queue_messages(["connection"])
    db.queue_messages(["alerts"], "alerts")
    pending = db.pending_notifications()
    assert [r[1] for r in pending if r[2] == label] == [456]
    assert len(pending) == 7 and not db.get_last_present()
    asyncio.run(bot_module.on_panel(update, ctx))
    assert db.enabled(123, label)
    db.close()


@pytest.mark.parametrize("chat,mid", [(789, 81), (123, 80)])
def test_invalid_panel_callback(chat, mid):
    db = Storage(":memory:")
    db.add_subscriber(chat)
    db.set_value(f"panel_{chat}", 81)
    update = panel_update(chat=chat, mid=mid)
    asyncio.run(bot_module.on_panel(update, _context(db, None)))
    update.callback_query.answer.assert_awaited_once()
    assert db.get_value(f"auto_{chat}") is None
    db.close()


def test_missing_panel_stops_without_resending():
    db = Storage(":memory:")
    db.add_subscriber(123)
    db.set_value("panel_123", 81)
    db.set_value("auto_123", 1)
    telegram = SimpleNamespace(edit_message_text=AsyncMock(
        side_effect=bot_module.BadRequest("Message to edit not found")))
    asyncio.run(bot_module.panel_job(_context(db, telegram)))
    assert db.get_value("auto_123") == "0" and not db.get_value("panel_123")
    assert db.subscribers() == [123]
    db.close()


def test_panel_costs_and_local_energy(monkeypatch):
    db = Storage(":memory:")
    now = datetime(2026, 9, 4, 14, tzinfo=timezone.utc)
    ts = int(now.timestamp())
    monkeypatch.setattr(bot_module, "_utc_now", lambda: now)
    monkeypatch.setattr(bot_module, "cfg", replace(bot_module.cfg, day_rate=4, night_rate=2))
    for minute in [15, 0]:
        s = parse_snapshot({"dataTime": (ts-minute*60)*1000, "acRInVolt": 230, "totalConsumPower": 2000})
        s.grid_import_w = 1000
        bot_module._process_observation(db, s)
    update = panel_update()
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(s))
    asyncio.run(bot_module.cmd_dashboard(update, _context(db, None)))
    text = update.message.reply_text.await_args.kwargs["text"]
    assert text.count("1.00 грн") == 2 and "0.50 кВт·год" in text and "15 хв" in text
    db.close()


@pytest.mark.parametrize("action", ["charts", "battery", "report", "cost"])
def test_panel_details_keep_main_message(action, monkeypatch):
    db = Storage(":memory:")
    db.set_value("panel_123", 81)
    update = panel_update(action=action)
    monkeypatch.setattr(bot_module, "client", FakeFSolarClient(parse_snapshot({"emsSoc": 42})))
    asyncio.run(bot_module.on_panel(update, _context(db, None)))
    update.message.reply_text.assert_awaited_once()
    assert db.get_value("panel_123") == "81"
    db.close()


def test_panel_failure_and_unsubscribe(monkeypatch):
    db = Storage(":memory:")
    db.add_subscriber(123)
    update = panel_update(action="refresh")
    telegram = SimpleNamespace(edit_message_text=AsyncMock())
    ctx = _context(db, telegram)
    api = AsyncMock(side_effect=[parse_snapshot({"emsSoc": 42}), RuntimeError("secret")])
    monkeypatch.setattr(bot_module, "client", SimpleNamespace(get_snapshot=api))
    asyncio.run(bot_module.cmd_dashboard(update, ctx))
    asyncio.run(bot_module.on_panel(update, ctx))
    text = telegram.edit_message_text.await_args.kwargs["text"]
    assert "кеш" in text and "42%" in text and "secret" not in text
    asyncio.run(bot_module.on_panel(panel_update(action="auto"), ctx))
    asyncio.run(bot_module.cmd_stop(update, ctx))
    assert not db.get_value("panel_123") and not db.get_value("auto_123")
    db.close()


def test_dtek_telegram(monkeypatch):
    db = Storage(":memory:")
    update = _update(123)
    ctx = _context(db, None)
    ctx.args = ["4,2"]
    refresh = AsyncMock()
    monkeypatch.setattr(bot_module.dtek, "refresh", refresh)
    asyncio.run(bot_module.cmd_dtek(_update(789), ctx))
    refresh.assert_not_awaited()
    asyncio.run(bot_module.cmd_dtek(update, ctx))
    assert db.get_value("dtek_group_123") == "4.2"
    assert "4.2" in update.message.reply_text.await_args.args[0]
    ctx.args = ["7.1"]
    asyncio.run(bot_module.cmd_dtek(update, ctx))
    refresh.assert_awaited_once()
    db.close()


@pytest.mark.parametrize("fail", [False,True])
def test_dtek_photo_and_text_fallback(monkeypatch, fail):
    import json
    from test_dtek import NOW, page
    db = Storage(":memory:")
    db.set_value("dtek_cache", json.dumps(bot_module.dtek.parse_page(page({1:"no",9:"no"}), NOW)))
    monkeypatch.setattr(bot_module, "_utc_now", lambda: NOW)
    monkeypatch.setattr(bot_module.dtek, "refresh", AsyncMock())
    update = _update(123)
    async def photo(photo,caption):
        assert photo.read(8) == b"\x89PNG\r\n\x1a\n"
        assert "08:00" in caption
        if fail:
            raise RuntimeError
    update.message.reply_photo = AsyncMock(side_effect=photo)
    asyncio.run(bot_module.cmd_dtek(update,_context(db,None)))
    update.message.reply_photo.assert_awaited_once()
    if fail:
        assert "00:00–01:00" in update.message.reply_text.await_args.args[0]
    else:
        update.message.reply_text.assert_not_awaited()
    db.close()

@pytest.mark.parametrize("subscribed", [True, False])
def test_compact_menu(subscribed):
    kb = bot_module._menu_kb(subscribed)
    assert [[button.text for button in row] for row in kb.keyboard] == [
        ["🏠 Панель", "📊 Споживання"],
        ["⚡ Відключення", "🔕 Відписатись" if subscribed else "🔔 Підписатись"],
    ]


def test_outages_button_includes_history(monkeypatch):
    monkeypatch.setattr(bot_module, "cfg", replace(bot_module.cfg, allowed_chat_ids={123}))
    db = Storage(":memory:")
    update = _update(123, bot_module.BTN_OUTAGES)
    asyncio.run(bot_module.on_text(update, _context(db, FakeTelegramBot())))
    update.message.reply_text.assert_awaited_once()
    text = update.message.reply_text.await_args.args[0]
    assert "Статистика відключень" in text
    assert bot_module._fmt_history([]) in text
    db.close()


def test_panel_button_opens_at_bottom(monkeypatch):
    monkeypatch.setattr(bot_module, "cfg", replace(bot_module.cfg, allowed_chat_ids={123}))
    monkeypatch.setattr(bot_module, "_cache", lambda: SimpleNamespace(read=AsyncMock()))
    monkeypatch.setattr(bot_module, "_panel_content", lambda db, chat: {"text": "panel"})
    db = Storage(":memory:")
    db.set_value("panel_123", "42")
    update = _update(123, bot_module.BTN_PANEL)
    update.message.reply_text.return_value = SimpleNamespace(message_id=77)
    asyncio.run(bot_module.on_text(update, _context(db, FakeTelegramBot())))
    assert db.get_value("panel_123") == "77"
    db.close()
