"""Telegram panel controls. Preferences belong to the chat, including groups."""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

CATEGORIES = {
    "dtek": "ДТЕК за 30 хв",
    "revisions": "Зміни графіка ДТЕК",
    "grid": "Мережа",
    "soc": "Пороги заряду",
    "connection": "Зв’язок",
    "alarms": "Події FSolar",
    "alerts": "Аварійні попередження",
    "reports": "Звіти о 08:00",
}


def key(chat, action):
    if action in ("reports", "auto", "settings"):
        return f"{action}_{chat}"
    return f"notify_{chat}_{'battery' if action == 'soc' else action}"


def active(db, chat, action):
    default_on = action in CATEGORIES and action != "reports"
    value = db.get_value(key(chat, action))
    return default_on if value is None else value == "1"


def toggle(db, chat, action):
    db.set_value(key(chat, action), int(not active(db, chat, action)))


def keyboard(db, chat):
    def button(label, action):
        return InlineKeyboardButton(label, callback_data="panel:" + action)

    if active(db, chat, "settings"):
        rows = [[button(("✅ " if active(db, chat, action) else "▫️ ") + label, action)]
                for action, label in CATEGORIES.items()]
        rows.append([button("← До панелі", "back")])
    else:
        auto = "⏸ Зупинити автооновлення" if active(db, chat, "auto") else "▶ Увімкнути автооновлення"
        rows = [
            [button("🔄 Оновити", "refresh"), button("📈 Графіки", "charts")],
            [button("🔋 Батарея", "battery"), button("💰 Витрати", "cost")],
            [button("📋 Звіти", "report"), button("⚙️ Сповіщення", "settings")],
            [button("🗓 Графік ДТЕК", "dtekview")],
            [button("🔧 Інвертор", "device"), button("⚠️ Події FSolar", "alarmlog")],
            [button(auto, "auto")],
        ]
    return InlineKeyboardMarkup(rows)
