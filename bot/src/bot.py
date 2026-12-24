"""Telegram-бот моніторингу електромережі через FSolar для дозволених чатів."""
from __future__ import annotations

import asyncio
import logging
import time
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import charge
import dtek
import dtek_chart
import diagnostics
import panel
from billing import costs, integrate
from config import Config, load_config
from charts import PERIODS, render_chart
from detector import battery_direction
from fsolar import FSolarClient, Snapshot
from insights import forecast, history_runtime
from monitoring import format_duration, is_fresh, process_observation
from reports import report, queue_reports
from storage import Outage, Storage

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("gridbot")
logging.getLogger("httpx").setLevel(logging.WARNING)  # Telegram URLs contain the bot token.

cfg: Config = load_config()

try:
    TZ = ZoneInfo(cfg.timezone)
except Exception:  # noqa: BLE001 — невідома назва поясу → UTC
    log.warning("Невідомий TIMEZONE=%s, використовую UTC", cfg.timezone)
    TZ = ZoneInfo("UTC")

def make_source():
    cloud = None
    if cfg.source != "local":
        cloud = FSolarClient(cfg.fsolar_username, cfg.fsolar_password, cfg.device_sn,
                            cfg.device_type, device_timezone=TZ, import_field=cfg.import_field)
    if cfg.source == "cloud":
        return cloud
    from local_source import LocalSource
    return LocalSource(cfg, cloud)


client = make_source()


def _local_time(dt: datetime | None, fmt: str = "%H:%M:%S") -> str:
    return dt.astimezone(TZ).strftime(fmt) if dt is not None else "невідомо"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _freshness_warning(s: Snapshot) -> str:
    if is_fresh(s.timestamp, _utc_now(), cfg.stale_after_minutes):
        return ""
    return (
        "\n⚠️ Немає актуальної телеметрії. Це останні отримані показники; "
        "стан зараз невідомий.\n"
        f"Час даних: {_local_time(s.timestamp, '%d.%m.%Y %H:%M')}"
    )


# --- доступ / стан ---

def _allowed(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.id in cfg.allowed_chat_ids


def _storage(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["storage"]


# Підписи кнопок постійної (reply) клавіатури — вони ж надходять як текст від користувача.
BTN_COST = "💰 Витрати"
BTN_REPORT = "📋 Звіти"
BTN_PANEL = "🏠 Панель"
BTN_REFRESH = "🔄 Оновити"
BTN_STATUS = "🔌 Стан"
BTN_BATTERY = "🔋 Батарея"
BTN_STATS = "📊 Споживання"
BTN_HISTORY = "🕓 Історія"
BTN_OUTAGES = "⚡ Відключення"
BTN_CHARTS = "📈 Графіки"
BTN_SUBSCRIBE = "🔔 Підписатись"
BTN_UNSUBSCRIBE = "🔕 Відписатись"


def _menu_kb(subscribed: bool) -> ReplyKeyboardMarkup:
    toggle = BTN_UNSUBSCRIBE if subscribed else BTN_SUBSCRIBE
    return ReplyKeyboardMarkup(
        [[BTN_PANEL], [BTN_STATUS, BTN_REFRESH], [BTN_BATTERY, BTN_STATS],
         [BTN_CHARTS, BTN_REPORT], [BTN_OUTAGES, BTN_HISTORY], [BTN_COST, toggle]],
        resize_keyboard=True,
        is_persistent=True,
    )


# --- форматування ---

def _soc_bar(soc: int | None) -> str:
    if soc is None:
        return ""
    filled = round(soc / 10)
    return "▰" * filled + "▱" * (10 - filled)


def _fmt_status(s: Snapshot) -> str:
    grid = "🟢 Мережа Є" if s.is_present else "🔴 Мережі НЕМАЄ"
    if not s.grid_known:
        grid = "⚠️ Стан мережі невідомий"
    elif not is_fresh(s.timestamp, _utc_now(), cfg.stale_after_minutes):
        grid = "⚠️ Останній відомий стан: мережа " + ("була" if s.is_present else "була відсутня")
    volt = f"{s.voltage:.0f} В" if s.voltage is not None else "—"
    freq = f"{s.frequency:.2f} Гц" if s.frequency is not None else "—"
    soc = f"{s.soc}%" if s.soc is not None else "—"
    return (
        f"{grid}\n"
        f"Напруга: {volt} · Частота: {freq}\n"
        f"🔋 Батарея: {soc}\n"
        f"Оновлено: {_local_time(s.timestamp)}{_freshness_warning(s)}"
    )


def _fmt_battery(s: Snapshot) -> str:
    soc = f"{s.soc}%" if s.soc is not None else "—"
    volt = f"{s.batt_voltage:.1f} В" if s.batt_voltage is not None else "—"
    curr = f"{s.batt_current:.1f} А" if s.batt_current is not None else "—"
    load = f"{s.load_percent}%" if s.load_percent is not None else "—"
    direction = battery_direction(s.batt_power)
    if direction == "charging":
        flow = f"⚡ Заряджання: {_fmt_power(abs(s.batt_power))}"
    elif direction == "discharging":
        flow = f"🔻 Розряджання: {_fmt_power(abs(s.batt_power))}"
    elif direction == "idle":
        flow = "⏸ Акумулятор не заряджається і не розряджається"
    else:
        flow = "Потужність заряджання/розряджання: —"
    lines = [
        f"🔋 Заряд: {soc}",
        _soc_bar(s.soc),
        f"Напруга: {volt} · Струм: {curr}",
        flow,
        f"Навантаження: {load}",
        f"SOH · {diagnostics.number(s.soh, '%')}   Цикли · {diagnostics.number(s.cycles)}",
        f"Оновлено: {_local_time(s.timestamp)}",
    ]
    return "\n".join(line for line in lines if line) + _freshness_warning(s)


def _fmt_power(value: float | None) -> str:
    if value is None:
        return "—"
    if abs(value) >= 1000:
        return f"{value / 1000:.2f} кВт"
    return f"{value:.0f} Вт"


def _fmt_energy(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f} кВт·год"


def _fmt_stats(s: Snapshot) -> str:
    return (
        "📊 Споживання електроенергії\n"
        f"Зараз: {_fmt_power(s.load_power)}\n"
        f"Сьогодні: {_fmt_energy(s.load_energy_today)}\n"
        f"Цього місяця: {_fmt_energy(s.load_energy_month)}\n"
        f"Цього року: {_fmt_energy(s.load_energy_year)}\n"
        f"За весь час: {_fmt_energy(s.load_energy_total)}\n"
        f"Оновлено: {_local_time(s.timestamp)}{_freshness_warning(s)}"
    )


def _fmt_transition(event_type: str, s: Snapshot, outage: Outage | None = None) -> str:
    soc = f" · Батарея {s.soc}%" if s.soc is not None else ""
    when = _local_time(s.timestamp, "%H:%M")
    if event_type == "gridLost":
        return f"⚡️ Зникла мережа о {when}{soc}"
    message = f"✅ Зʼявилась мережа о {when}{soc}"
    if outage is None or s.timestamp is None:
        return message + "\nЧас початку відключення невідомий."
    duration = format_duration(int(s.timestamp.timestamp()) - outage.started_at)
    if outage.has_gaps:
        message += f"\nІнтервал між показниками: ≈ {duration}"
        message += "\nБули прогалини у зв’язку — точна тривалість відключення невідома."
    elif not outage.start_known:
        message += f"\nВідключення спостерігалось щонайменше {duration}; початок невідомий."
    else:
        message += f"\nВідключення тривало ≈ {duration}."
    if outage.start_soc is not None and s.soc is not None:
        message += f"\n🔋 Заряд батареї: {outage.start_soc}% → {s.soc}%."
    return message


def _fmt_outages(storage: Storage) -> str:
    now = _utc_now()
    local_now = now.astimezone(TZ)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = day_start.replace(day=1)
    lines = ["⚡ Статистика відключень"]
    for title, start in (("Сьогодні", day_start), ("Цього місяця", month_start)):
        count, seconds, incomplete = storage.outage_summary(int(start.timestamp()), int(now.timestamp()))
        duration = format_duration(seconds) if count else "0 хв"
        lines.append(f"{title}: {count} · ≈ {duration}" + (" *" if incomplete else ""))
    outage = storage.open_outage()
    if outage:
        lines.append(f"\nОстанній відомий стан: мережі немає з {datetime.fromtimestamp(outage.started_at, TZ):%d.%m %H:%M}.")
        if not outage.start_known:
            lines.append("Початок відключення не зафіксовано.")
    if storage.get_value("connection_offline") == "1":
        lines.append("📡 Немає свіжих даних; поточний стан невідомий.")
    started = storage.get_value("monitor_started_at")
    if started:
        lines.append(f"\nОблік від {datetime.fromtimestamp(int(started), TZ):%d.%m.%Y %H:%M}.")
    else:
        lines.append("\nОблік почнеться після першого опитування.")
    lines.append("Тривалість приблизна, за телеметрією. * Є невідомий початок або прогалини.")
    return "\n".join(lines)


def _chart_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(label, callback_data=f"charts:{period}")
        for period, (_, label) in PERIODS.items()
    ]])


async def _send_charts(message, storage: Storage, period: str = "day") -> None:
    if period not in PERIODS:
        await message.reply_text("Використайте /charts day, /charts week або /charts month.")
        return
    end = _utc_now()
    start = end - timedelta(days=PERIODS[period][0])
    rows = storage.chart_rows(int(start.timestamp()), int(end.timestamp()))
    if not rows:
        await message.reply_text(
            "📈 За цей період ще немає записаних показників. Історія накопичується "
            "під час опитування інвертора; старі дані з FSolar не завантажуються.",
            reply_markup=_chart_keyboard(),
        )
        return
    try:
        chart = await asyncio.to_thread(
            render_chart, rows, start, end, TZ, period,
            gap_seconds=cfg.stale_after_minutes * 60,
        )
        try:
            await message.reply_photo(
                photo=chart,
                caption=f"📈 {PERIODS[period][1]} · записів: {len(rows)}. "
                "Графік містить лише накопичені показники.",
                reply_markup=_chart_keyboard(),
            )
        finally:
            chart.close()
    except Exception as exc:
        log.warning("chart failed: %s", type(exc).__name__)
        await message.reply_text("⚠️ Не вдалося побудувати або надіслати графік. Спробуйте ще раз.")


def _fmt_battery_threshold(direction: str, threshold: int, s: Snapshot) -> str:
    soc = f"{s.soc}%" if s.soc is not None else "—"
    power = _fmt_power(abs(s.batt_power)) if s.batt_power is not None else "—"
    when = _local_time(s.timestamp, "%H:%M")
    if direction == "discharging":
        return (
            "🔋 Акумулятор розряджається\n"
            f"Заряд опустився нижче {threshold}%: зараз {soc}\n"
            f"Потужність розряджання: {power}\n"
            f"Оновлено: {when}"
        )
    return (
        "⚡ Акумулятор заряджається\n"
        f"Заряд перевищив {threshold}%: зараз {soc}\n"
        f"Потужність заряджання: {power}\n"
        f"Оновлено: {when}"
    )


def _fmt_history(events) -> str:
    if not events:
        return "Поки немає зафіксованих подій."
    lines = []
    for event_type, ts, soc in events:
        icon = "⚡️" if event_type == "gridLost" else "✅"
        label = "зникла" if event_type == "gridLost" else "зʼявилась"
        soc_str = f" ({soc}%)" if soc is not None else ""
        when = _local_datetime(ts)
        lines.append(f"{icon} {when} — мережа {label}{soc_str}")
    return "Останні події (час виявлення):\n" + "\n".join(lines)


def _local_datetime(iso_ts: str) -> str:
    """ISO-час події (UTC) → рядок у локальному поясі. Старі naive-записи лишаємо як є."""
    try:
        dt = datetime.fromisoformat(iso_ts)
    except ValueError:
        return iso_ts.replace("T", " ")
    if dt.tzinfo is not None:
        dt = dt.astimezone(TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


# --- спільні дії (команда + кнопка) ---

class SnapshotCache:
    def __init__(self, source):
        self.source = source
        self.last = None
        self.failed = False
        self.expires = 0
        self.task = None

    async def _fetch(self):
        try:
            snapshot = await self.source.get_snapshot()
        except Exception:
            self.failed = True
            raise
        self.failed = False
        self.last = snapshot
        self.expires = time.monotonic() + 20
        return snapshot

    async def read(self, force=False):
        if self.task is None or self.task.done():
            if not force and self.last is not None and time.monotonic() < self.expires:
                return self.last
            self.task = asyncio.create_task(self._fetch())
        return await asyncio.shield(self.task)


cache = SnapshotCache(client)


def _cache():
    global cache
    if cache.source is not client:
        cache = SnapshotCache(client)
    return cache


def _projection(storage, s):
    if not is_fresh(s.timestamp, _utc_now(), cfg.stale_after_minutes):
        return ""
    ts = int(s.timestamp.timestamp())
    rows = storage.recent_samples(ts)
    if not rows or rows[-1][0] != ts:
        rows.append((ts, s.soc, s.batt_power, s.load_power, s.is_present))
    estimate = forecast(rows, cfg.limits, cfg.stale_after_minutes * 60)
    backup = ""
    if not estimate or estimate.charging:
        learned = history_runtime(storage, rows, cfg.limits, cfg.stale_after_minutes*60,
                                  efficiency=cfg.dtek_efficiency)
        if learned:
            basis = f"ККД {cfg.dtek_efficiency}%" if cfg.limits.capacity_wh else "За історією відключень"
            backup = (f"\n⏳ Без мережі до резерву {cfg.limits.reserve}% ≈ {format_duration(learned.seconds)}"
                      f"\n{basis} · навантаження {learned.watts:.0f} Вт")
    if not estimate:
        return backup
    target = "100%" if estimate.charging else f"резерву {cfg.limits.reserve}%"
    return (
        f"\n⏳ До {target} ≈ {format_duration(estimate.seconds)}"
        f" від часу виміру\n{estimate.wh:.0f} Вт·год · у середньому {estimate.watts:.0f} Вт{backup}"
    )


async def _send_snapshot(send, formatter, storage=None, force=False):
    source = _cache()
    warning = ""
    try:
        snapshot = await source.read(force)
    except Exception as exc:
        log.warning("snapshot failed: %s", type(exc).__name__)
        snapshot = source.last
        if snapshot is None:
            await send("⚠️ Не вдалося отримати дані інвертора.")
            return
        age = "невідомий"
        if snapshot.timestamp:
            age = format_duration((_utc_now() - snapshot.timestamp).total_seconds())
        warning = f"⚠️ Джерело недоступне. Дані з кешу, вік показників: {age}.\n"
    text = formatter(snapshot)
    if storage and not warning:
        text += _projection(storage, snapshot)
    await send(warning + text)


async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await _send_snapshot(update.message.reply_text, _fmt_status, force=True)


# --- команди ---

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not cfg.allowed_chat_ids:
        await update.message.reply_text(
            "🔒 Доступ ще не налаштовано. "
            f"Додайте ALLOWED_CHAT_ID={chat_id} до .env і перезапустіть бота."
        )
        return
    if not _allowed(update):
        await update.message.reply_text(f"⛔ Доступ обмежено. Ваш chat_id: {chat_id}")
        return
    storage = _storage(context)
    storage.add_subscriber(chat_id)
    await update.message.reply_text(
        "✅ Підписано на сповіщення про мережу, батарею та втрату/відновлення зв’язку.",
        reply_markup=_menu_kb(subscribed=True),
    )


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    subscribed = update.effective_chat.id in _storage(context).subscribers()
    await update.message.reply_text("Меню:", reply_markup=_menu_kb(subscribed))


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await _send_snapshot(update.message.reply_text, _fmt_status)


async def cmd_battery(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await _send_snapshot(update.message.reply_text, _fmt_battery, _storage(context))


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await _send_snapshot(update.message.reply_text, _fmt_stats)


async def cmd_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await update.message.reply_text(_fmt_history(_storage(context).recent_events()))


async def cmd_outages(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        await update.message.reply_text(_fmt_outages(_storage(context)))


def report_keyboard(db, chat):
    enabled = db.get_value(f"reports_{chat}") == "1"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data="report:" + key)
         for key, label in (("day", "Вчора"), ("week", "Тиждень"), ("month", "Місяць"))],
        [InlineKeyboardButton("Вимкнути розсилку" if enabled else "Увімкнути розсилку о 08:00",
                              callback_data="report:off" if enabled else "report:on")],
    ])


def _observed_duration(db, s):
    since = db.get_value("grid_since")
    if (not since or not s.grid_known or db.get_last_present() != s.is_present
            or not is_fresh(s.timestamp, _utc_now(), cfg.stale_after_minutes)
            or db.get_value("last_processed_at") != str(int(s.timestamp.timestamp()))):
        return ""
    duration = int(s.timestamp.timestamp()) - int(since)
    if duration <= 0:
        return ""
    return f"\nБез зміни за вимірами · {format_duration(duration)}"


def _panel_energy(db, s, now):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    values = []
    for start, measured in ((today, s.load_energy_today), (today.replace(day=1), s.load_energy_month)):
        if measured is not None and s.timestamp and s.timestamp.tzinfo and s.timestamp >= start:
            values.append(_fmt_energy(measured))
            continue
        a, b = int(start.timestamp()), int(now.timestamp())
        rows = db.telemetry_between(a - cfg.stale_after_minutes * 60, b)
        day, night, seconds = integrate([(r[0], r[2]) for r in rows], a, b, cfg, TZ)
        values.append(f"≈ {_fmt_energy(day + night)} ({seconds/(b-a):.0%})" if seconds else "—")
    return f"Сьогодні {values[0]} · місяць {values[1]}"


def _panel_content(db, chat):
    source = _cache()
    s = source.last
    if panel.active(db, chat, "settings"):
        text = ("⚙️ Сповіщення для цього чату\n"
                "Натисніть категорію, щоб змінити її стан. ✅ означає увімкнено."
                "\nЗміни стосуються нових подій. Для підписки введіть /start.")
    elif s is None:
        status = "⚠️ Джерело недоступне. Натисніть «Оновити»." if source.failed else "Очікуємо на дані інвертора."
        text = f"🏠 Енергомоніторинг\n{status}"
    else:
        warning = "⚠️ Останній запит не вдався. Показано кеш.\n" if source.failed else ""
        direction = {"charging": "Заряджання", "discharging": "Розряджання",
                     "idle": "Очікування", "unknown": "Потужність"}[battery_direction(s.batt_power)]
        power = _fmt_power(abs(s.batt_power) if s.batt_power is not None else None)
        projection = "" if source.failed else _projection(db, s)
        now = _utc_now().astimezone(TZ)
        bill = costs(db, cfg, now, compact=True)
        origin = "Modbus TCP" if s.source == "modbus" else "FSolar"
        text = (
            f"🏠 Енергомоніторинг · {origin}\n{warning}{_fmt_status(s)}{_observed_duration(db, s)}\n"
            f"{_soc_bar(s.soc)}\n{direction} · {power}{projection}\n\n"
            f"🏡 Навантаження · {_fmt_power(s.load_power)}\n"
            f"{_panel_energy(db, s, now)}\n"
            f"Імпорт ≈ {_fmt_power(s.grid_import_w)}\n"
            f"🌡 Інвертор · {diagnostics.number(s.inverter_max, ' °C')} · /device\n\n💰 {bill}"
        )
    if not panel.active(db, chat, "settings") and dtek.cached(db, _utc_now()):
        text += "\n\n" + dtek.describe(db, cfg, chat, _utc_now(), True)
    return dict(text=text, reply_markup=panel.keyboard(db, chat))


async def _edit_panel(context, db, chat, message_id, *, automatic=False):
    contents = _panel_content(db, chat)
    previous = context.application.bot_data.setdefault("last_panels", {})
    if automatic and previous.get(chat) == (message_id, contents):
        return True
    try:
        await context.bot.edit_message_text(chat_id=chat, message_id=message_id, **contents)
    except BadRequest as exc:
        reason = str(exc).lower()
        if "message is not modified" in reason:
            previous[chat] = (message_id, contents)
            return True
        if "message to edit not found" not in reason and "message can't be edited" not in reason:
            raise
        if db.get_value(f"panel_{chat}") == str(message_id):
            db.set_value(f"panel_{chat}", "")
            db.set_value(f"auto_{chat}", 0)
        return False
    previous[chat] = (message_id, contents)
    return True


async def _open_panel(update, context, settings):
    if not _allowed(update):
        return
    db = _storage(context)
    chat = update.effective_chat.id
    if not settings:
        try:
            await _cache().read()
        except Exception as exc:
            log.warning("panel read failed: %s", type(exc).__name__)
    db.set_value(f"settings_{chat}", int(settings))
    previous = db.get_value(f"panel_{chat}")
    if previous and await _edit_panel(context, db, chat, int(previous)):
        return
    sent = await update.message.reply_text(**_panel_content(db, chat))
    db.set_value(f"panel_{chat}", sent.message_id)


async def cmd_dashboard(update, context):
    await _open_panel(update, context, False)


async def cmd_settings(update, context):
    await _open_panel(update, context, True)


async def on_panel(update, context):
    query = update.callback_query
    if not _allowed(update) or not query.message:
        await query.answer()
        return
    db = _storage(context)
    chat = update.effective_chat.id
    mid = query.message.message_id
    if db.get_value(f"panel_{chat}") != str(mid):
        await query.answer("Відкрийте актуальну панель через /dashboard")
        return
    action = query.data.split(":")[1]
    if (action in panel.CATEGORIES or action == "auto") and chat not in db.subscribers():
        await query.answer("Спочатку підпишіться через /start", show_alert=True)
        return
    await query.answer()
    send = query.message.reply_text
    if action == "device":
        return await _send_snapshot(send, _fmt_device)
    if action == "alarmlog":
        return await send(diagnostics.history(db,TZ))
    if action == "dtekview":
        return await send_dtek(query.message, db, chat)
    if action == "charts":
        return await _send_charts(query.message, db)
    if action == "battery":
        return await _send_snapshot(send, _fmt_battery, db)
    if action == "cost":
        return await send(costs(db, cfg, _utc_now().astimezone(TZ)))
    if action == "report":
        return await send(report(db, _utc_now().astimezone(TZ), "day", cfg.stale_after_minutes * 60),
                          reply_markup=report_keyboard(db, chat))
    if action in panel.CATEGORIES or action == "auto":
        panel.toggle(db, chat, action)
        if action == "revisions":
            db.reset_revisions(chat)
            dtek_chart.changes(db, cfg, _utc_now())
        if action == "dtek":
            dtek.reminders(db, cfg, _utc_now())
    elif action in ("settings", "back"):
        db.set_value(f"settings_{chat}", int(action == "settings"))
    if action in ("refresh", "back"):
        try:
            await _cache().read(force=action == "refresh")
        except Exception as exc:
            log.warning("panel refresh failed: %s", type(exc).__name__)
    await _edit_panel(context, db, chat, mid)


async def panel_job(context):
    db = _storage(context)
    for chat in db.subscribers():
        if chat not in cfg.allowed_chat_ids or not panel.active(db, chat, "auto"):
            continue
        mid = db.get_value(f"panel_{chat}")
        if not mid or panel.active(db, chat, "settings"):
            continue
        try:
            await _edit_panel(context, db, chat, int(mid), automatic=True)
        except Forbidden:
            db.remove_subscriber(chat)
        except TelegramError as exc:
            log.warning("panel edit failed: %s", type(exc).__name__)


async def send_dtek(message, db, chat):
    await dtek.refresh(db, _utc_now())
    now = _utc_now()
    dtek.reminders(db, cfg, now)
    dtek_chart.changes(db, cfg, now)
    group = dtek.group_for(db, cfg, chat)
    data = dtek.for_group(dtek.cached(db, now), group, now)
    text = dtek.describe(db, cfg, chat, now) + "\nЗмінити чергу: /dtek 4.2\n" + dtek.URL
    if data:
        view = dtek_chart.days(db, cfg, now, data, group)
        try:
            with await asyncio.to_thread(dtek_chart.render, view, group, now, data) as photo:
                await message.reply_photo(photo=photo, caption=text if len(text)<960 else None)
            if len(text)<960:
                return
        except Exception as exc:
            log.warning("DTEK chart failed: %s", type(exc).__name__)
            text = "\n".join(f"{label} · {dtek_chart.ranges(day)}" for label,day in
                             zip(("Сьогодні","Завтра"),view)) + "\n" + text
    await message.reply_text(text, disable_web_page_preview=True)


def _fmt_device(s):
    control = "ліміт через /charge" if cfg.control else "запис вимкнено"
    return diagnostics.details(s) + f"\nКерування · {control}\nОновлено: {_local_time(s.timestamp)}" + _freshness_warning(s)


async def cmd_device(update, context):
    if _allowed(update):
        await _send_snapshot(update.message.reply_text, _fmt_device)


async def alarm_job(context):
    cloud = getattr(client, "fallback", client)
    await diagnostics.sync(_storage(context), cloud, _utc_now(), TZ)


async def cmd_alarms(update, context):
    if _allowed(update):
        db = _storage(context)
        if not db.get_value("fs_alarm_sync"):
            await alarm_job(context)
        await update.message.reply_text(diagnostics.history(db,TZ))


async def cmd_charge(update, context):
    if _allowed(update):
        await charge.show(update, context, cfg)


async def on_charge(update, context):
    await charge.callback(update, context, cfg)


async def cmd_dtek(update, context):
    if not _allowed(update):
        return
    db = _storage(context)
    chat = update.effective_chat.id
    args = getattr(context, "args", None)
    if args:
        group = args[0].replace(",", ".")
        if group not in dtek.GROUPS or len(args) != 1:
            await update.message.reply_text("Вкажіть чергу від 1.1 до 6.2, наприклад /dtek 4.2")
            return
        if group != dtek.group_for(db, cfg, chat):
            db.reset_revisions(chat)
        db.set_value(f"dtek_group_{chat}", group)
    await send_dtek(update.message, db, chat)


async def dtek_job(context):
    db = _storage(context)
    if cfg.allowed_chat_ids:
        await dtek.refresh(db, _utc_now())
        dtek_chart.changes(db, cfg, _utc_now())
        dtek.reminders(db, cfg, _utc_now())


async def cmd_cost(update, context):
    if _allowed(update):
        await update.message.reply_text(costs(_storage(context), cfg, _utc_now().astimezone(TZ)))


async def cmd_report(update, context):
    if not _allowed(update):
        return
    db = _storage(context)
    args = getattr(context, "args", None)
    period = args[0] if args and args[0] in PERIODS else "day"
    text = report(db, _utc_now().astimezone(TZ), period, cfg.stale_after_minutes * 60)
    await update.message.reply_text(text, reply_markup=report_keyboard(db, update.effective_chat.id))


async def on_report(update, context):
    query = update.callback_query
    if not _allowed(update) or not query.message:
        await query.answer()
        return
    db = _storage(context)
    chat = update.effective_chat.id
    action = query.data.split(":")[1]
    if action in ("on", "off"):
        if chat not in db.subscribers():
            await query.answer("Спочатку підпишіться через /start", show_alert=True)
            return
        db.set_value(f"reports_{chat}", int(action == "on"))
        await query.answer("Налаштування збережено")
        await query.edit_message_reply_markup(reply_markup=report_keyboard(db, chat))
    else:
        await query.answer()
        text = report(db, _utc_now().astimezone(TZ), action, cfg.stale_after_minutes * 60)
        if query.message.text != text:
            await query.edit_message_text(text, reply_markup=report_keyboard(db, chat))


async def report_job(context):
    queue_reports(_storage(context), _utc_now().astimezone(TZ),
                  cfg.stale_after_minutes * 60, cfg.allowed_chat_ids)


async def cmd_charts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if _allowed(update):
        period = context.args[0].lower() if context.args else "day"
        await _send_charts(update.message, _storage(context), period)


async def on_chart_period(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if _allowed(update) and query.message:
        await _send_charts(query.message, _storage(context), query.data.split(":", 1)[1])


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    _storage(context).remove_subscriber(update.effective_chat.id)
    await update.message.reply_text(
        "🔕 Відписано. /start — щоб підписатися знову.",
        reply_markup=_menu_kb(False),
    )


# --- натискання кнопок постійного меню (надходять як текст) ---

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    storage = _storage(context)
    chat_id = update.effective_chat.id
    text = update.message.text

    if text == BTN_PANEL:
        await cmd_dashboard(update, context)
    elif text == BTN_COST:
        await cmd_cost(update, context)
    elif text == BTN_REPORT:
        await cmd_report(update, context)
    elif text == BTN_REFRESH:
        await cmd_refresh(update, context)
    elif text == BTN_STATUS:
        await _send_snapshot(update.message.reply_text, _fmt_status)
    elif text == BTN_BATTERY:
        await _send_snapshot(update.message.reply_text, _fmt_battery, _storage(context))
    elif text == BTN_STATS:
        await _send_snapshot(update.message.reply_text, _fmt_stats)
    elif text == BTN_HISTORY:
        await update.message.reply_text(_fmt_history(storage.recent_events()))
    elif text == BTN_OUTAGES:
        await update.message.reply_text(_fmt_outages(storage))
    elif text == BTN_CHARTS:
        await _send_charts(update.message, storage)
    elif text == BTN_SUBSCRIBE:
        storage.add_subscriber(chat_id)
        await update.message.reply_text("🔔 Підписано.", reply_markup=_menu_kb(True))
    elif text == BTN_UNSUBSCRIBE:
        storage.remove_subscriber(chat_id)
        await update.message.reply_text("🔕 Відписано.", reply_markup=_menu_kb(False))


# --- фоновий поллер ---

async def poll_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await collect(_storage(context))


async def collect(storage):
    try:
        snapshot = await _cache().read(force=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("poll failed: %s", type(exc).__name__)
        snapshot = None
    _process_observation(storage, snapshot)


def _process_observation(storage: Storage, snapshot: Snapshot | None) -> None:
    process_observation(
        storage, snapshot, _utc_now(), stale_minutes=cfg.stale_after_minutes,
        retention_days=cfg.telemetry_retention_days, zone=TZ, limits=cfg.limits,
        transition_message=_fmt_transition, battery_message=_fmt_battery_threshold,
    )


async def health_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    _process_observation(_storage(context), None)


async def delivery_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Доставляє персистентну чергу; невдалі повідомлення лишаються для повтору."""
    storage = context.application.bot_data["storage"]
    # Revocation also removes persisted subscriptions after a config change.
    for chat_id in storage.subscribers():
        if chat_id not in cfg.allowed_chat_ids:
            storage.remove_subscriber(chat_id)
    dtek.reminders(storage, cfg, _utc_now())
    blocked = set()
    for notification_id, chat_id, message, attempts in storage.ready_notifications(int(time.time())):
        if chat_id in blocked or not storage.still_pending(notification_id, int(time.time())):
            continue
        # Recheck each send: /stop or Forbidden may have removed the subscription
        # while a previous message in this batch was being sent.
        if chat_id not in cfg.allowed_chat_ids or chat_id not in storage.subscribers():
            storage.remove_subscriber(chat_id)
            continue
        try:
            await context.bot.send_message(chat_id, message)
        except Forbidden as exc:
            storage.remove_subscriber(chat_id)
            log.warning("chat %s rejected the bot; subscription removed: %s", chat_id, exc)
        except Exception as exc:  # noqa: BLE001
            blocked.add(chat_id)
            now = math.ceil(time.time())
            delay = min(3600, 30 * 2 ** min(7, attempts))
            if isinstance(exc, RetryAfter):
                retry = exc.retry_after
                if isinstance(retry, timedelta):
                    retry = retry.total_seconds()
                delay = max(delay, math.ceil(retry))
            archived = now if attempts >= 11 else None
            storage.mark_notification_failed(notification_id, now + delay, type(exc).__name__, archived)
            log.warning("delivery %s attempt %s: %s archived=%s",
                        notification_id, attempts + 1, type(exc).__name__, bool(archived))
        else:
            storage.mark_notification_sent(notification_id)


async def _on_shutdown(app: Application) -> None:
    server = app.bot_data.get("dashboard")
    if server:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
    storage = app.bot_data.get("storage")
    if storage is not None:
        storage.close()
    await client.aclose()


async def standalone():
    from dashboard import start_dashboard
    storage = Storage(cfg.db_path)
    server = None
    try:
        server = start_dashboard(cfg, TZ)
        while True:
            await collect(storage)
            await asyncio.sleep(cfg.poll_interval_minutes * 60)
    finally:
        if server:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
        storage.close()
        await client.aclose()


def main() -> None:
    if cfg.standalone:
        asyncio.run(standalone())
        return
    # Python 3.12+/3.14: run_polling() викликає asyncio.get_event_loop(), який більше не
    # створює цикл автоматично і кидає RuntimeError — створюємо його явно.
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app = ApplicationBuilder().token(cfg.bot_token).post_shutdown(_on_shutdown).build()
    app.bot_data["storage"] = Storage(cfg.db_path)
    if cfg.web_port:
        from dashboard import start_dashboard
        app.bot_data["dashboard"] = start_dashboard(cfg, TZ)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("device", cmd_device))
    app.add_handler(CommandHandler("alarms", cmd_alarms))
    app.add_handler(CommandHandler("charge", cmd_charge))
    app.add_handler(CallbackQueryHandler(on_charge, pattern=r"^charge:(?:[0-9]+:[0-9]+|(?:yes|no):[a-f0-9]{16})$"))
    app.add_handler(CommandHandler("dtek", cmd_dtek))
    app.add_handler(CommandHandler("dashboard", cmd_dashboard))
    app.add_handler(CommandHandler("settings", cmd_settings))
    app.add_handler(CallbackQueryHandler(
        on_panel, pattern=r"^panel:(device|alarmlog|alarms|revisions|dtek|dtekview|refresh|auto|settings|back|charts|battery|cost|report|grid|connection|alerts|reports|soc)$"
    ))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("battery", cmd_battery))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("outages", cmd_outages))
    app.add_handler(CommandHandler("cost", cmd_cost))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CallbackQueryHandler(on_report, pattern=r"^report:(day|week|month|on|off)$"))
    app.add_handler(CommandHandler("charts", cmd_charts))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CallbackQueryHandler(on_chart_period, pattern=r"^charts:(day|week|month)$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    app.job_queue.run_repeating(
        poll_job,
        interval=timedelta(minutes=cfg.poll_interval_minutes),
        first=timedelta(seconds=15),
        name="telemetry-poll",
    )
    if cfg.source != "local":
        app.job_queue.run_repeating(alarm_job, interval=300, first=35, name="fs-alarms")
    app.job_queue.run_repeating(dtek_job, interval=60, first=23, name="dtek")
    app.job_queue.run_repeating(panel_job, interval=60, first=30, name="telegram-panels")
    app.job_queue.run_repeating(report_job, interval=60, first=20, name="reports")
    app.job_queue.run_repeating(
        health_job, interval=60, first=60, name="telemetry-health",
    )
    app.job_queue.run_repeating(
        delivery_job,
        interval=timedelta(seconds=30),
        first=timedelta(seconds=5),
        name="telegram-delivery",
    )

    log.info("Бот стартував. Опитування кожні %s хв.", cfg.poll_interval_minutes)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
