"""Calendar reports from observed intervals only."""
from datetime import timedelta

from monitoring import format_duration


def bounds(now, period):
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        end = end.replace(day=1)
        start = (end - timedelta(days=1)).replace(day=1)
    elif period == "week":
        end -= timedelta(days=end.weekday())
        start = end - timedelta(days=7)
    else:
        start = end - timedelta(days=1)
    return start, end


def report(db, now, period, gap):
    start, end = bounds(now, period)
    a, b = int(start.timestamp()), int(end.timestamp())
    rows = db.telemetry_between(a - gap, b + gap)
    header = f"📊 Енергозвіт · {start:%d.%m.%Y} — {end - timedelta(days=1):%d.%m.%Y}"
    covered = offline = measured = energy = 0
    for left, right in zip(rows, rows[1:]):
        dt = min(right[0], b) - max(left[0], a)
        if dt <= 0 or right[0] - left[0] > gap:
            continue
        covered += dt
        if not left[3]:
            offline += dt
        if left[2] is not None and right[2] is not None:
            measured += dt
            # Clip the linear power estimate at local calendar boundaries.
            midpoint = max(left[0], a) + dt / 2
            fraction = (midpoint - left[0]) / (right[0] - left[0])
            energy += dt * (left[2] + fraction * (right[2] - left[2]))
    if not covered:
        return header + "\nНедостатньо даних за цей період."
    count, _, _ = db.outage_summary(a, b)
    lines = [
        header, f"Покриття даними · {covered/(b-a):.1%}",
        f"⚡ Відключень у періоді · {count}",
        f"Без мережі за вимірами · ≈ {format_duration(offline) if offline else '0 хв'}",
        f"Доступність за час спостереження · {1-offline/covered:.1%}",
    ]
    soc = [r[1] for r in rows if a <= r[0] < b and r[1] is not None]
    if soc:
        lines.append(f"🔋 Заряд · {min(soc)}–{max(soc)}%")
    if measured:
        lines.append(f"🏠 Споживання ≈ {energy/3600000:.2f} кВт·год за {measured/(b-a):.1%} періоду")
        lines.append(f"Середнє навантаження · {energy/measured:.0f} Вт")
    return "\n".join(lines)


def queue_reports(db, now, gap, allowed):
    if now.hour < 8:
        return
    periods = ["day"]
    if now.weekday() == 0:
        periods.append("week")
    if now.day == 1:
        periods.append("month")
    with db.transaction():
        for period in periods:
            key = f"report_sent_{period}"
            today = now.date().isoformat()
            if db.get_value(key) == today:
                continue
            chats = [chat for chat in db.subscribers()
                     if chat in allowed and db.get_value(f"reports_{chat}") == "1"]
            if chats:
                message = report(db, now, period, gap)
                for chat in chats:
                    db.queue_for_chat(chat, message)
            db.set_value(key, today)
