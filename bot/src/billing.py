"""Estimate imported energy from timestamped power, skipping unknown intervals."""
from datetime import datetime


def integrate(rows, start, end, cfg, zone):
    energy = [0., 0.]
    covered = 0
    for (a, p), (b, q) in zip(rows, rows[1:]):
        if p is None or q is None or not 0 < b-a <= cfg.stale_after_minutes * 60:
            continue
        left, stop = max(a, start), min(b, end)
        while left < stop:
            local = datetime.fromtimestamp(left, zone)
            right = min(stop, left + 3600 - local.minute * 60 - local.second)
            night = (local.hour - cfg.night_start) % 24 < (cfg.night_end - cfg.night_start) % 24
            midpoint = ((left + right) / 2 - a) / (b-a)
            energy[night] += (right-left) * (p + (q-p) * midpoint) / 3600000
            covered += right-left
            left = right
    return *energy, covered


def costs(db, cfg, now, compact=False):
    if cfg.day_rate is None:
        return "Вкажіть DAY_RATE у грн/кВт·год у .env для розрахунку вартості."
    start = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
    end = int(now.timestamp())
    rows = db.meter_rows(start - cfg.stale_after_minutes * 60, end)
    day, night, covered = integrate(rows, start, end, cfg, now.tzinfo)
    if not covered:
        return (f"Тариф · {cfg.day_rate:g} / {cfg.night_rate:g} грн за кВт·год. "
                "Бракує вимірів імпорту з мережі для оцінки вартості.")
    total = day * cfg.day_rate + night * cfg.night_rate
    if compact:
        today = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        d, n, seconds = integrate(rows, today, end, cfg, now.tzinfo)
        daily = (f"≈ {d*cfg.day_rate+n*cfg.night_rate:.2f} грн ({seconds/(end-today):.0%})"
                 if seconds else "—")
        return (f"Сьогодні {daily}\nЗа місяць ≈ {total:.2f} грн ({covered/(end-start):.0%})"
                "\nУ дужках — покриття вимірами.")
    return (
        f"Витрати за {now:%m.%Y} · ≈ {total:.2f} грн\n"
        f"День · {day:.2f} кВт·год × {cfg.day_rate:g} грн\n"
        f"Ніч · {night:.2f} кВт·год × {cfg.night_rate:g} грн\n"
        f"Покриття від початку місяця · {covered/(end-start):.1%}\n"
        "Оцінка за поточними тарифами лише за виміряні інтервали."
        + ("\nДжерело · потік AC інвертора, окремий лічильник не враховано."
           if cfg.import_field == "acInPowerConvertion" else "")
    )
