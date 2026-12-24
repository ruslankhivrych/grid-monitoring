"""Конфігурація бота зі змінних оточення (.env). Жодних секретів у коді."""
import os
import charge
import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Limits:
    capacity_wh: int = 0
    reserve: int = 20
    load_w: int = 0
    min_v: int = 0
    max_v: int = 0
    drop_pct: int = 15
    runtime_min: int = 60
    no_charge_min: int = 0
    switches: int = 2
    inverter_c: int = 0
    history: bool = False


@dataclass(frozen=True)
class Config:
    bot_token: str
    fsolar_username: str
    fsolar_password: str
    device_sn: str
    device_type: str
    allowed_chat_ids: frozenset[int]
    poll_interval_minutes: int
    db_path: str
    timezone: str
    stale_after_minutes: int = 15
    telemetry_retention_days: int = 90
    limits: Limits = Limits()
    source: str = "cloud"
    modbus_host: str = ""
    modbus_port: int = 502
    modbus_unit: int = 1
    registers: dict | None = None
    import_field: str = ""
    day_rate: float | None = None
    night_rate: float | None = None
    night_start: int = 23
    night_end: int = 7
    web_port: int = 0
    standalone: bool = False
    dtek_group: str = "4.2"
    dtek_efficiency: int = 90
    control: charge.Control | None = None


def _parse_allowed_chat_ids(raw: str) -> frozenset[int]:
    """Accept one ID or comma-separated IDs; malformed lists fail closed."""
    if not raw.strip():
        return frozenset()
    try:
        parts = [part.strip() for part in raw.split(",")]
        if any(re.fullmatch(r"[+-]?[0-9]+", part) is None for part in parts):
            raise ValueError("invalid chat ID list")
        chat_ids = frozenset(int(part) for part in parts)
        # Negative group IDs are valid; IDs must fit SQLite's signed INTEGER.
        if any(chat_id == 0 or not -(2**63) <= chat_id < 2**63 for chat_id in chat_ids):
            raise ValueError("chat ID outside the supported range")
    except ValueError as exc:
        raise SystemExit(
            "ALLOWED_CHAT_ID має містити один ненульовий цілий chat ID або список "
            "64-бітних chat ID через кому, без порожніх елементів"
        ) from exc
    return chat_ids


def load_config() -> Config:
    def positive_int(key: str, default: int) -> int:
        try:
            value = int(os.environ.get(key, str(default)))
        except ValueError as exc:
            raise SystemExit(f"{key} має бути цілим числом") from exc
        if value <= 0:
            raise SystemExit(f"{key} має бути більшим за нуль")
        return value

    def required(key: str) -> str:
        value = os.environ.get(key, "").strip()
        if not value:
            raise SystemExit(f"Відсутня обовʼязкова змінна оточення: {key}")
        return value

    allowed_chat_ids = _parse_allowed_chat_ids(os.environ.get("ALLOWED_CHAT_ID", ""))

    interval_raw = os.environ.get("POLL_INTERVAL_MINUTES", "3").strip()
    try:
        poll_interval_minutes = int(interval_raw)
    except ValueError as exc:
        raise SystemExit("POLL_INTERVAL_MINUTES має бути цілим числом") from exc
    if poll_interval_minutes <= 0:
        raise SystemExit("POLL_INTERVAL_MINUTES має бути більшим за нуль")

    def setting(key, default=0, maximum=10**9):
        try:
            value = int(os.getenv(key, default))
            if 0 <= value <= maximum:
                return value
        except ValueError:
            pass
        raise SystemExit(f"{key} має бути цілим числом від 0 до {maximum}")

    limits = Limits(
        capacity_wh=setting("BATTERY_CAPACITY_WH"),
        reserve=setting("BATTERY_RESERVE_PCT", 20, 99),
        load_w=setting("ALERT_LOAD_W"),
        min_v=setting("ALERT_MIN_V"),
        max_v=setting("ALERT_MAX_V"),
        drop_pct=setting("ALERT_DROP_PCT", 15, 100),
        runtime_min=setting("ALERT_RUNTIME_MIN", 60),
        no_charge_min=setting("ALERT_NO_CHARGE_MIN"),
        switches=setting("ALERT_OUTAGES", 2),
        history=bool(setting("HISTORY_FORECAST", 0, 1)),
        inverter_c=setting("ALERT_INVERTER_C", 0, 150),
    )
    if limits.max_v and limits.min_v >= limits.max_v:
        raise SystemExit("ALERT_MIN_V має бути менше ALERT_MAX_V")

    source = os.getenv("GRID_SOURCE", "cloud").strip()
    if source not in {"cloud", "local", "auto"}:
        raise SystemExit("GRID_SOURCE: cloud, local, auto")
    registers = host = None
    if source != "cloud":
        from local_source import parse_map
        host = required("MODBUS_HOST")
        registers = parse_map(required("MODBUS_MAP"))
    port = positive_int("MODBUS_PORT", 502)
    unit = positive_int("MODBUS_UNIT", 1)
    if port > 65535 or unit > 247:
        raise SystemExit("Перевірте MODBUS_PORT / MODBUS_UNIT")

    def rate(key, default=None):
        raw = os.getenv(key, "").strip()
        if not raw:
            return default
        try:
            value = float(raw.replace(",", "."))
            if math.isfinite(value) and 0 <= value <= 100000:
                return value
        except ValueError:
            pass
        raise SystemExit(f"Перевірте {key}")

    day = rate("DAY_RATE")
    night = rate("NIGHT_RATE", day)
    start = setting("NIGHT_START", 23, 23)
    end = setting("NIGHT_END", 7, 23)
    if start == end or (day is None and night is not None):
        raise SystemExit("Перевірте DAY_RATE, NIGHT_START і NIGHT_END")
    standalone = bool(setting("STANDALONE", 0, 1))
    web_port = setting("WEB_PORT", 0, 65535)
    if standalone and (source != "local" or not web_port):
        raise SystemExit("STANDALONE=1 потребує GRID_SOURCE=local і WEB_PORT")
    cloud = required if source != "local" else lambda key: ""
    group = os.getenv("DTEK_GROUP", "4.2").strip().replace(",", ".")
    efficiency = positive_int("DTEK_EFFICIENCY_PCT", 90)
    if not re.fullmatch(r"[1-6]\.[12]", group) or efficiency > 100:
        raise SystemExit("Перевірте DTEK_GROUP та DTEK_EFFICIENCY_PCT")
    return Config(
        control=charge.settings(allowed_chat_ids, source, registers),
        dtek_group=group, dtek_efficiency=efficiency,
        source=source, registers=registers, modbus_host=host or "",
        modbus_port=port, modbus_unit=unit, web_port=web_port, standalone=standalone,
        import_field=os.getenv("FSOLAR_IMPORT_W_FIELD", "").strip(),
        day_rate=day, night_rate=night, night_start=start, night_end=end,
        limits=limits,
        bot_token="" if standalone else required("TELEGRAM_BOT_TOKEN"),
        fsolar_username=cloud("FSOLAR_USERNAME"),
        fsolar_password=cloud("FSOLAR_PASSWORD"),
        device_sn=cloud("FSOLAR_DEVICE_SN"),
        device_type=os.environ.get("FSOLAR_DEVICE_TYPE", "OG").strip() or "OG",
        allowed_chat_ids=allowed_chat_ids,
        poll_interval_minutes=poll_interval_minutes,
        db_path=os.environ.get("DB_PATH", "bot.db").strip() or "bot.db",
        timezone=os.environ.get("TIMEZONE", "Europe/Kyiv").strip() or "Europe/Kyiv",
        stale_after_minutes=positive_int("STALE_AFTER_MINUTES", 15),
        telemetry_retention_days=positive_int("TELEMETRY_RETENTION_DAYS", 90),
    )
