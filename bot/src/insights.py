"""Estimates and alert decisions based on measured time, in UTC seconds."""
from typing import NamedTuple

from detector import BATTERY_POWER_DEADBAND_WATTS as DEAD


class Estimate(NamedTuple):
    seconds: int
    watts: float
    wh: float
    charging: bool


def forecast(rows, limits, max_gap):
    if not limits.capacity_wh or len(rows) < 3:
        return None
    _, soc, power, *_ = rows[-1]
    if soc is None or power is None or abs(power) <= DEAD:
        return None
    charging = power > 0
    span = energy = intervals = 0
    for left, right in reversed(list(zip(rows, rows[1:]))):
        dt = right[0] - left[0]
        watts = left[2]
        if dt > max_gap or watts is None or abs(watts) <= DEAD or (watts > 0) != charging:
            break
        energy += dt * abs(watts + right[2]) / 2
        intervals += 1
        span += dt
    if span < 900 or intervals < 2:
        return None
    wh = limits.capacity_wh * (100 - soc if charging else max(0, soc - limits.reserve)) / 100
    avg = energy / span
    return Estimate(int(3600 * wh / avg), avg, wh, charging)


def check_alerts(db, s, ts, limits, max_gap, gap):
    rows = db.recent_samples(ts)
    estimate = forecast(rows, limits, max_gap)
    messages = []

    def alert(key, condition, message, duration=0):
        state = "alert_" + key
        old = db.get_value(state)
        if condition is None:
            if old and old != "sent":
                db.set_value(state, "")
            return
        if not condition:
            if old:
                db.set_value(state, "")
            return
        if old == "sent":
            return
        start = ts if gap or not old else int(old)
        if ts - start >= duration:
            messages.append(message)
            db.set_value(state, "sent")
        elif not old or gap:
            db.set_value(state, start)

    if limits.load_w:
        alert("load", None if s.load_power is None else s.load_power >= limits.load_w,
              f"⚠️ Високе навантаження понад 5 хв · {s.load_power} Вт", 300)
    if limits.min_v or limits.max_v:
        v = s.voltage
        abnormal = None if v is None else s.is_present and (
            v < limits.min_v or (limits.max_v and v > limits.max_v))
        alert("voltage", abnormal, f"⚠️ Напруга поза заданими межами · {v} В")
    if limits.no_charge_min:
        missing = s.soc is None or s.batt_power is None
        idle = None if missing else s.is_present and s.soc < 99 and s.batt_power <= DEAD
        alert("idle", idle, f"⚠️ Мережа є, заряджання немає вже {limits.no_charge_min} хв",
              limits.no_charge_min * 60)
    if limits.drop_pct:
        segment = []
        for row in reversed(rows):
            if row[1] is None or (segment and segment[-1][0] - row[0] > max_gap):
                break
            segment.append(row)
        drop = max((row[1] - s.soc for row in segment), default=0)
        alert("drop", drop >= limits.drop_pct if segment else None,
              f"🔻 Швидкий розряд · −{drop} в.п. за останні 30 хв")
    if limits.runtime_min and limits.capacity_wh:
        low = None
        if estimate:
            low = not estimate.charging and estimate.seconds < limits.runtime_min * 60
        elif s.batt_power is not None and s.batt_power > DEAD:
            low = False
        alert("runtime", low, f"🔋 До резерву {limits.reserve}% менше {limits.runtime_min} хв")
    if limits.switches:
        count = sum(a[4] and not b[4] and b[0] >= ts - 600 and b[0] - a[0] <= max_gap
                    for a, b in zip(rows, rows[1:]))
        alert("switches", count >= limits.switches, f"⚠️ Нестабільна мережа · {count} відключень за 10 хв")
    if messages:
        db.queue_messages(messages, "alerts")
