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


def history_runtime(db, rows, limits, gap, *, efficiency=None):
    if not rows or rows[-1][1] is None:
        return None
    if limits.capacity_wh and not efficiency or not limits.capacity_wh and not limits.history:
        return None
    span = energy = intervals = 0
    for a,b in reversed(list(zip(rows,rows[1:]))):
        dt = b[0]-a[0]
        if dt>gap or a[3] is None or b[3] is None or min(a[3],b[3])<0:
            break
        span += dt
        intervals += 1
        energy += dt*(a[3]+b[3])/2
    if span<900 or energy/span<10 or intervals<2:
        return None
    capacity = (limits.capacity_wh*efficiency/100 if limits.capacity_wh
                else db.empirical_wh(rows[-1][0],gap))
    if not capacity:
        return None
    watts = energy/span
    wh = capacity*max(0,rows[-1][1]-limits.reserve)/100
    return Estimate(int(3600*wh/watts),watts,wh,False)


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

    if limits.inverter_c:
        hot = None if s.inverter_max is None else s.inverter_max >= limits.inverter_c
        alert("temperature", hot, f"🌡 Інвертор · максимальна температура {s.inverter_max} °C")
    alert("bms", None if s.bms is None else not s.bms, "⚠️ FSolar повідомляє про втрату зв’язку з BMS")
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
    if limits.drop_pct and s.soc is not None:
        segment = []
        for row in reversed(rows):
            if row[1] is None or (segment and segment[-1][0] - row[0] > max_gap):
                break
            segment.append(row)
        drop = max((row[1] - s.soc for row in segment), default=0)
        alert("drop", drop >= limits.drop_pct if segment else None,
              f"🔻 Швидкий розряд · −{drop} в.п. за останні 30 хв")
    if limits.runtime_min and (limits.capacity_wh or limits.history):
        if not limits.capacity_wh and not s.is_present:
            estimate = history_runtime(db, rows, limits, max_gap)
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
