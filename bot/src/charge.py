"""Optional control of one explicitly configured integer-ampere Modbus setpoint."""
from dataclasses import dataclass
import logging
import os
import secrets
import time

from pymodbus.client import AsyncModbusTcpClient
from telegram import InlineKeyboardButton, InlineKeyboardMarkup


@dataclass(frozen=True)
class Control:
    owner: int
    register: int
    values: tuple[int, ...]
    scale: int
    scope: str


def settings(allowed, source, registers):
    if not os.getenv("CHARGE_OWNER_ID", "").strip():
        return None
    try:
        owner = int(os.environ["CHARGE_OWNER_ID"])
        register = int(os.environ["CHARGE_REGISTER"])
        scale = int(os.environ["CHARGE_UNITS_PER_AMP"])
        values = tuple(sorted(set(map(int, os.environ["CHARGE_ALLOWED_AMPS"].split(",")))))
        scope = {"grid":"від мережі", "total":"загальний"}[os.environ["CHARGE_SCOPE"]]
        if owner <= 0 or owner not in allowed or source not in ("local","auto"):
            raise ValueError
        if not 0 <= register <= 65535 or scale <= 0 or not 2 <= len(values) <= 20:
            raise ValueError
        if values[0] <= 0 or values[-1]*scale > 65535:
            raise ValueError
        for bank, address, kind, _ in registers.values():
            if bank == "holding" and address <= register <= address + int(kind.endswith("32")):
                raise ValueError
        return Control(owner, register, values, scale, scope)
    except (KeyError, ValueError) as exc:
        raise SystemExit("Перевірте CHARGE_* і режим Modbus TCP") from exc


def authorized(update, cfg):
    chat = update.effective_chat
    actor = getattr(update, "effective_user", None)
    return bool(cfg.control and actor and chat and chat.type == "private"
                and chat.id == actor.id == cfg.control.owner and actor.id in cfg.allowed_chat_ids)


async def setpoint(cfg, change=None):
    c = cfg.control
    client = AsyncModbusTcpClient(cfg.modbus_host, port=cfg.modbus_port, timeout=3, retries=0)

    async def read():
        result = await client.read_holding_registers(c.register, count=1, device_id=cfg.modbus_unit)
        if result.isError() or len(result.registers) != 1:
            raise ValueError
        amps, remainder = divmod(result.registers[0], c.scale)
        if remainder or amps not in c.values:
            raise ValueError
        return amps

    try:
        if not await client.connect():
            raise ConnectionError
        current = await read()
        if change is None:
            return current
        expected, target = change
        if expected != current or abs(c.values.index(current)-c.values.index(target)) != 1:
            raise ValueError
        result = await client.write_register(c.register, target*c.scale, device_id=cfg.modbus_unit)
        if result.isError() or await read() != target:
            raise ValueError
        return target
    finally:
        client.close()


def controls(c, amps):
    i = c.values.index(amps)
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"{sign} {c.values[j]} А", callback_data=f"charge:{amps}:{c.values[j]}")
        for j, sign in [(i-1,"↓"),(i+1,"↑")] if 0 <= j < len(c.values)
    ]])


async def show(update, context, cfg):
    if not authorized(update, cfg):
        await update.message.reply_text("Керування недоступне. Потрібні приватний чат власника та налаштований Modbus.")
        return
    context.user_data.pop("confirm_charge", None)
    try:
        amps = await setpoint(cfg)
    except Exception as exc:
        logging.warning("Charge read failed: %s", type(exc).__name__)
        await update.message.reply_text("Не вдалося перевірити ліміт. Запис не виконувався.")
        return
    await update.message.reply_text(
        f"🔌 Ліміт струму заряджання ({cfg.control.scope}) · {amps} А\n"
        "Фактична потужність залежить від напруги й роботи BMS.",
        reply_markup=controls(cfg.control, amps))


async def callback(update, context, cfg):
    q = update.callback_query
    if not authorized(update, cfg) or not q.message:
        await q.answer("Доступ закрито", show_alert=True)
        return
    _, action, value = q.data.split(":")
    mid = q.message.message_id
    c = cfg.control
    if action.isdigit():
        old, target = int(action), int(value)
        if old not in c.values or target not in c.values or abs(c.values.index(old)-c.values.index(target)) != 1:
            await q.answer("Недозволене значення", show_alert=True)
            return
        token = secrets.token_hex(8)
        context.user_data["confirm_charge"] = (token, mid, time.monotonic()+60, old, target)
        await q.answer()
        await q.edit_message_text(
            f"Змінити ліміт заряджання ({c.scope}) з {old} А до {target} А? Підтвердження діє 60 с.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Підтвердити", callback_data="charge:yes:"+token),
                InlineKeyboardButton("Скасувати", callback_data="charge:no:"+token)]]))
        return
    pending = context.user_data.get("confirm_charge")
    if not pending or pending[:2] != (value, mid) or time.monotonic() > pending[2]:
        await q.answer("Підтвердження недійсне. Відкрийте /charge", show_alert=True)
        return
    context.user_data.pop("confirm_charge")
    await q.answer()
    if action != "yes":
        await q.edit_message_text("Зміну скасовано.")
        return
    try:
        amps = await setpoint(cfg, pending[3:])
    except Exception as exc:
        logging.warning("Charge change unverified: %s", type(exc).__name__)
        await q.edit_message_text("Зміну не підтверджено. Перевірте ліміт на інверторі або через /charge.")
        return
    logging.info("Verified charge limit %s -> %s A", pending[3], amps)
    await q.edit_message_text(f"✅ Перевірений ліміт ({c.scope}) · {amps} А", reply_markup=controls(c, amps))
