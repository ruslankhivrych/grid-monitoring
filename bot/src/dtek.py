"""DTEK Kyiv Regional Networks. All intervals are UTC seconds."""
import json
import logging
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from monitoring import format_duration

ZONE = ZoneInfo("Europe/Kyiv")
URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
MIRROR = "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json"
GROUPS = tuple(f"{i}.{j}" for i in range(1, 7) for j in (1, 2))
SLOTS = {"yes": (False, False), "no": (True, True),
         "first": (True, False), "second": (False, True)}


def parse_page(html, now):
    match = re.search(r"DisconSchedule\.fact\s*=\s*", html)
    if not match:
        raise ValueError("Missing DTEK factual schedule")
    fact, _ = json.JSONDecoder().raw_decode(html, match.end())
    return parse_fact(fact, now)


def parse_mirror(payload, now):
    if payload["regionId"] != "kyiv-region" or payload["lastUpdateStatus"]["ok"] is not True:
        raise ValueError("Invalid regional feed")
    published = datetime.fromisoformat(payload["lastUpdated"])
    if published.tzinfo is None or not -300 <= now.timestamp()-published.timestamp() <= 86400:
        raise ValueError("Expired regional feed")
    data = parse_fact(payload["fact"], now)
    data["mirror"] = True
    data["published"] = int(published.timestamp())
    return data


def parse_fact(fact, now):
    today = now.astimezone(ZONE).date()
    days = {}
    for key, rows in fact["data"].items():
        date = datetime.fromtimestamp(int(key), ZONE)
        if date.time() != time.min or (date.date()-today).days not in (0, 1):
            continue
        groups = {}
        for group in GROUPS:
            row = rows.get("GPV"+group)
            if isinstance(row, dict) and all(row.get(str(i)) in SLOTS for i in range(1, 25)):
                groups[group] = [row[str(i)] for i in range(1, 25)]
        if groups:
            days[date.date().isoformat()] = groups
    if not days:
        raise ValueError("No current schedule")
    updated = datetime.strptime(fact["update"], "%d.%m.%Y %H:%M")
    return {"days": days, "updated": updated.strftime("%d.%m %H:%M"), "at": int(now.timestamp())}


async def refresh(db, now):
    ts = int(now.timestamp())
    if 0 <= ts-int(db.get_value("dtek_attempt") or 0) < 240:
        return
    db.set_value("dtek_attempt", ts)
    today = now.astimezone(ZONE).date().isoformat()
    primary = None
    async with httpx.AsyncClient(timeout=12) as client:
        for url in (URL, MIRROR):
            try:
                response = await client.get(url)
                response.raise_for_status()
                if url == URL:
                    primary = parse_page(response.text, now)
                    if len(primary["days"].get(today, {})) == len(GROUPS):
                        break
                else:
                    backup = parse_mirror(response.json(), now)
                    if today in backup["days"] and not primary:
                        primary = backup
                    elif primary and today in backup["days"]:
                        primary["backup"] = backup
            except (httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError) as exc:
                logging.info("Schedule unavailable at %s: %s", url, type(exc).__name__)
    if primary:
        db.set_value("dtek_cache", json.dumps(primary))
    else:
        logging.warning("No valid DTEK schedule from either source")


def intervals(data, group, now):
    date = now.astimezone(ZONE).date()
    windows, known = [], []
    for offset in (0, 1):
        day = date + timedelta(days=offset)
        row = data["days"].get(day.isoformat(), {}).get(group)
        known.append(bool(row))
        if not row:
            continue
        start = datetime.combine(day, time.min, ZONE)
        for ts in range(int(start.timestamp()), int((start+timedelta(days=1)).timestamp()), 1800):
            local = datetime.fromtimestamp(ts, ZONE)
            if SLOTS[row[local.hour]][local.minute//30]:
                if windows and windows[-1][1] == ts:
                    windows[-1][1] += 1800
                else:
                    windows.append([ts, ts+1800])
    return windows, known


def estimate(db, cfg, now, duration, ongoing=False, open_end=False):
    ts = int(now.timestamp())
    rows = db.recent_samples(ts)
    gap = cfg.stale_after_minutes*60
    if not rows or ts-rows[-1][0] > gap or rows[-1][1] is None:
        return "Немає свіжих даних про заряд."
    soc = rows[-1][1]
    available = max(0, soc-cfg.limits.reserve)
    if not available:
        return "🔴 Заряд уже на рівні резерву або нижче."
    capacity = cfg.limits.capacity_wh
    inferred = not capacity and cfg.limits.history
    if inferred:
        capacity = db.empirical_wh(ts,gap)
    if not ongoing and not rows[-1][4]:
        return "Мережа вже відсутня. До наступного відключення заряд може змінитися."
    if not capacity and not ongoing:
        return "Для прогнозу до відключення задайте BATTERY_CAPACITY_WH у Вт·год."
    history = [rows[-1]]
    for row in reversed(rows[:-1]):
        if history[-1][0]-row[0] > gap or (not capacity and row[4]):
            break
        history.append(row)
    span = history[0][0]-history[-1][0]
    if span < 900 or len(history) < 3:
        return "Для прогнозу потрібно 15 хв безперервних вимірів."
    cap = ""
    if capacity:
        if any(r[3] is None or r[3] < 0 for r in history):
            return "Бракує вимірів навантаження."
        watts = sum((a[0]-b[0])*(a[3]+b[3])/2 for a, b in zip(history, history[1:]))/span
        if watts < 10:
            return "Замале навантаження для прогнозу."
        wh = capacity*available/100*(1 if inferred else cfg.dtek_efficiency/100)
        runtime = wh*3600/watts
        detail = (f"За історією, {watts:.0f} Вт" if inferred else f"За {watts:.0f} Вт, ККД {cfg.dtek_efficiency}%")
        if runtime < duration and rows[-1][4]:
            cap = f"\nЦільове навантаження до {int(wh*3600/duration)} Вт."
    else:
        if any(r[4] or r[1] is None for r in history) or any(
            a[1] > b[1] for a, b in zip(history, history[1:])
        ) or history[-1][1]-soc < 2:
            return "Потрібна ємність батареї або стабільний розряд без мережі за 15–30 хв."
        runtime = span*available/(history[-1][1]-soc)
        detail = "За темпом розряду"
    runtime = max(0, runtime - (ts-rows[-1][0] if not rows[-1][4] else 0))
    delta = runtime-duration
    if delta < 0:
        verdict = "🔴 Може забракнути ≈ " + format_duration(-delta)
    elif open_end:
        verdict = "🟡 Вистачає до межі відомого графіка. Далі час невідомий."
    else:
        verdict = "🟢 Має вистачити. Запас ≈ " + format_duration(delta)
    return (f"🔋 {soc}% · резерв {cfg.limits.reserve}%\n{detail} до резерву ≈ "
            f"{format_duration(runtime)}\n{verdict}{cap}")


def group_for(db, cfg, chat):
    return db.get_value(f"dtek_group_{chat}") or cfg.dtek_group


def cached(db, now):
    data = json.loads(db.get_value("dtek_cache") or "null")
    if data and data.get("mirror") and now.timestamp()-data["published"] > 86400:
        return None
    if data and 0 <= now.timestamp()-data["at"] <= 900:
        return data


def for_group(data, group, now):
    if not data or "backup" not in data:
        return data
    day = now.astimezone(ZONE).date().isoformat()
    backup = data["backup"]
    if (group not in data["days"].get(day, {}) and group in backup["days"].get(day, {})
            and now.timestamp()-backup["published"] <= 86400):
        return backup
    return data


def describe(db, cfg, chat, now, compact=False):
    data = cached(db, now)
    group = group_for(db, cfg, chat)
    data = for_group(data, group, now)
    header = f"🗓 ДТЕК · Київська область · {group}"
    if not data:
        return header + "\nАктуальний графік недоступний."
    windows, known = intervals(data, group, now)
    ts = int(now.timestamp())
    upcoming = [(a,b) for a,b in windows if b > ts]
    lines = [header]
    if data.get("mirror"):
        lines.append(f"Резервне джерело · UA Power Guard Kit · графік від {data['updated']}")
    if not known[0]:
        lines.append("Графік на сьогодні недоступний.")
    if not known[1] and not compact:
        lines.append("Графік на завтра ще недоступний.")
    for a, b in upcoming[:1 if compact else None]:
        start, end = datetime.fromtimestamp(a, ZONE), datetime.fromtimestamp(b, ZONE)
        label = "За графіком зараз" if a <= ts else f"{start:%d.%m}"
        finish = end.strftime("%d.%m %H:%M" if end.date()!=start.date() else "%H:%M")
        lines.append(f"{label} · {start:%H:%M}–{finish}")
    if upcoming:
        a,b = upcoming[0]
        end = datetime.fromtimestamp(b, ZONE)
        open_end = end.time() == time.min and group not in data["days"].get(end.date().isoformat(), {})
        duration = b-max(a, ts)
        lines.append(("Залишилось " if a <= ts else "Найближче відключення · ") +
                     ("щонайменше " if open_end else "") + format_duration(duration))
        lines.append(estimate(db, cfg, now, duration, a <= ts, open_end))
    elif known[0]:
        lines.append("У доступному графіку більше немає планових відключень.")
    if not compact:
        if not data.get("mirror"):
            lines.append(f"ДТЕК оновив графік {data['updated']}.")
        lines.append("Час київський. Оцінка за поточним зарядом. Графік може змінитися.")
    return "\n".join(lines)


def reminders(db, cfg, now):
    data = cached(db, now)
    ts = int(now.timestamp())
    with db.transaction():
        for chat in db.subscribers():
            group = group_for(db, cfg, chat)
            key = f"dtek_reminder_{chat}"
            enabled = chat in cfg.allowed_chat_ids and db.enabled(chat, "dtek")
            schedule = for_group(data, group, now)
            windows = intervals(schedule, group, now)[0] if schedule and enabled else []
            event = next(((a,b) for a,b in windows if 0 < a-ts <= 1800), None)
            previous = db.get_value(key)
            marker = f"{group}/{event[0]}/{event[1]}" if event else ""
            if (previous or "") == marker:
                continue
            if not data and enabled:
                # Drop unsent reminders during a feed outage. Allow a fresh replacement.
                if db.cancel_dtek(chat):
                    db.set_value(key, "")
                continue
            db.cancel_dtek(chat)
            if event:
                text = "⚠️ Планове відключення протягом 30 хв\n"+describe(db, cfg, chat, now, True)
                db.queue_for_chat(chat, text, expires=event[0])
                db.set_value(key, marker)
            elif previous:
                db.set_value(key, "")
