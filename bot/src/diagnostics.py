"""Read-only FSolar diagnostics and durable alarm deduplication."""
from datetime import datetime
import json
import logging
from fsolar import _snapshot_timestamp


def number(value, unit=""):
    return "—" if value is None else f"{value:g}{unit}"


def details(s):
    bms = {True:"є зв’язок", False:"немає зв’язку", None:"—"}[s.bms]
    return "\n".join([
        f"🔧 {s.model or 'Інвертор'} · {number(s.rated_kw,' кВт')}",
        f"🌡 Інвертор · мін {number(s.inverter_min,' °C')} / макс {number(s.inverter_max,' °C')}",
        f"Датчик tempMax · {number(s.temp_max,' °C')}",
        f"Вхід AC · {number(s.voltage,' В')} · {number(s.ac_current,' А')}",
        f"Вхід за схемою FSolar · {number(s.input_w,' Вт')}",
        f"Активна потужність виходу · {number(s.output_w,' Вт')}",
        f"Сонце · {number(s.pv_w,' Вт')}   Генератор · {number(s.generator_w,' Вт')}",
        f"🔋 {s.battery_type or 'Батарея'} · BMS {bms}",
        f"Заряд · {number(s.soc,'%')}   SOH · {number(s.soh,'%')}   Цикли · {number(s.cycles)}",
        f"Пріоритет заряджання · {s.priority or '—'}",
        f"Wi-Fi · {number(s.wifi,' дБм')}   Попереджень · {number(s.warning_count)}",
        "— даних немає · журнал /alarms"
    ])


def events(records, zone):
    result = {}
    translations = {"Abnormal Mains Power Supply":"Порушення живлення від мережі",
                    "BMS Communication Missed Warning":"Втрачено зв’язок із BMS"}
    for row in records:
        stamp = _snapshot_timestamp(row, zone)
        if stamp is None:
            continue
        ts = int(stamp.timestamp())
        when = stamp.astimezone(zone)
        code = str(row.get("warnCode") or "—")[:15]
        name = str(row.get("warringName") or "Подія інвертора")[:100]
        result[f"{ts}:{code}"] = f"{when:%d.%m %H:%M} · {code} · {translations.get(name,name)}"
    return dict(sorted(result.items(),reverse=True))


async def sync(db, client, now, zone):
    if not client:
        return
    try:
        records = await client.get_alarms(90)
        current = events(records,zone)
    except Exception as exc:
        logging.warning("FSolar alarm history unavailable: %s", type(exc).__name__)
        return
    with db.transaction():
        saved = db.get_value("fs_alarm_seen")
        seen = set(json.loads(saved or "[]"))
        if saved is not None:
            messages = ["⚠️ FSolar · " + line for key,line in reversed(list(current.items()))
                        if key not in seen and now.timestamp()-86400 <= int(key.split(":")[0]) <= now.timestamp()+60]
            if messages:
                db.queue_messages(messages,"alarms")
        db.set_value("fs_alarm_seen",json.dumps(sorted(seen.union(current))[-300:]))
        db.set_value("fs_alarm_lines",json.dumps(list(current.values())[:10],ensure_ascii=False))
        db.set_value("fs_alarm_sync",int(now.timestamp()))


def history(db, zone):
    checked = db.get_value("fs_alarm_sync")
    if not checked:
        return "Журнал FSolar поки недоступний."
    lines = json.loads(db.get_value("fs_alarm_lines"))
    date = datetime.fromtimestamp(int(checked),zone)
    return (f"⚠️ Журнал FSolar · до 10 подій за 90 днів\nПеревірено {date:%d.%m %H:%M}\n"
            + ("\n".join(lines) or "Подій немає."))
