# -*- coding: utf-8 -*-
"""
Календарь-хирург: смены, дежурства, общие и личные события.
Один общий календарь для пары + фильтры по типам.
Время: Новосибирск (UTC+7).
"""
import html
import os
import re
import sqlite3
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonCommands
from telegram.ext import (Application, CommandHandler, CallbackQueryHandler,
                          MessageHandler, ContextTypes, filters)

_DATA_DIR = "/data" if os.path.isdir("/data") else os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_DATA_DIR, "calendar.db")
TZ = ZoneInfo("Asia/Novosibirsk")

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь",
          "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# ---------- типы событий ----------
# oncall     🚑 дежурство в неотложке (время ставится само по правилам)
# privshift  🏥 дежурство в частной клинике 18:00 → 8:00
# privappt   🩺 операция / приём в частной клинике (любое время)
# shared     ❤️ общее событие
# personal   🌸 личное событие (чьё — видно по подписи)
TYPES = {
    "oncall":      {"emoji": "🚑", "name": "Дежурство в неотложке"},
    "privshift":   {"emoji": "🏥", "name": "Дежурство в частной клинике"},
    "privappt":    {"emoji": "🩺", "name": "Операция / приём (частная)"},
    "shared":      {"emoji": "❤️", "name": "Общее событие"},
    "personal":    {"emoji": "🌸", "name": "Личное событие"},
}
WORK_TYPES = ("oncall", "privshift", "privappt")

REC_LABEL = {"once": "", "weekly": "🔁 каждую неделю",
             "monthly": "🔁 каждый месяц", "yearly": "🔁 каждый год"}

# ---------- праздники РФ (нерабочие дни помимо Сб/Вс) ----------
# поправь при выходе новых переносов — просто добавь "2027-05-03" и т.п.
HOLIDAYS = set()
for y in (2025, 2026, 2027, 2028):
    HOLIDAYS |= {f"{y}-01-0{d}" for d in range(1, 8)}   # новогодние каникулы
HOLIDAYS |= {
    "2025-02-23", "2026-02-23", "2027-02-23", "2028-02-23",
    "2025-03-08", "2026-03-09", "2027-03-08", "2028-03-08",
    "2025-05-01", "2026-05-01", "2027-05-03", "2028-05-01",
    "2025-05-09", "2026-05-11", "2027-05-10", "2028-05-09",
    "2025-06-12", "2026-06-12", "2027-06-14", "2028-06-12",
    "2025-11-04", "2026-11-04", "2027-11-04", "2028-11-06",
    "2026-01-08", "2026-01-09", "2026-12-31",
}


def is_day_off(d: date) -> bool:
    return d.weekday() >= 5 or d.isoformat() in HOLIDAYS


def today() -> date:
    return datetime.now(TZ).date()


def parse_date(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def fmt_d(d: date) -> str:
    return f"{d.day} {MONTHS_GEN[d.month - 1]}"


def fmt_d_full(d: date) -> str:
    wd = ["понедельник", "вторник", "среда", "четверг",
          "пятница", "суббота", "воскресенье"][d.weekday()]
    return f"{d.day} {MONTHS_GEN[d.month - 1]} {d.year}, {wd}"


def e(s) -> str:
    return html.escape(str(s or ""))


# ---------------- база ----------------

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL,
            title TEXT,
            start_date TEXT NOT NULL,
            start_time TEXT,
            end_date TEXT,
            end_time TEXT,
            recurrence TEXT NOT NULL DEFAULT 'once',
            owner_id INTEGER,
            author TEXT,
            created_at TEXT NOT NULL
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY, name TEXT)""")


def save_user(u):
    with db() as conn:
        conn.execute("INSERT OR IGNORE INTO users (id, name) VALUES (?, ?)",
                     (u.id, u.first_name or str(u.id)))
        conn.execute("UPDATE users SET name=? WHERE id=?",
                     (u.first_name or str(u.id), u.id))


def all_events():
    with db() as conn:
        return conn.execute("SELECT * FROM events ORDER BY start_date, start_time").fetchall()


def add_event(**kw) -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO events (type,title,start_date,start_time,end_date,end_time,"
            "recurrence,owner_id,author,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (kw["type"], kw.get("title"), kw["start_date"], kw.get("start_time"),
             kw.get("end_date"), kw.get("end_time"), kw.get("recurrence", "once"),
             kw.get("owner_id"), kw.get("author"), datetime.now(TZ).isoformat()))
        return cur.lastrowid


def delete_event(eid: int):
    with db() as conn:
        conn.execute("DELETE FROM events WHERE id=?", (eid,))


# ---------------- когда событие попадает на дату ----------------

def shift_bounds(ev) -> tuple:
    s = parse_date(ev["start_date"])
    end = parse_date(ev["end_date"]) if ev["end_date"] else s
    return s, end


def occurs(ev, d: date) -> bool:
    s, end = shift_bounds(ev)
    if s > d:
        return False
    if ev["recurrence"] == "once":
        return s <= d <= end
    # повторы: показываем на дне-якоре (продолжение на след. день не дублируем)
    if d < s:
        return False
    if ev["recurrence"] == "weekly" and d.weekday() != s.weekday():
        return False
    if ev["recurrence"] == "monthly" and d.day != s.day:
        return False
    if ev["recurrence"] == "yearly" and (d.day, d.month) != (s.day, s.month):
        return False
    return True


def events_on(d: date, flt="all", user_id=None):
    out = []
    for ev in all_events():
        if not occurs(ev, d):
            continue
        if flt == "work" and ev["type"] not in WORK_TYPES:
            continue
        if flt == "shared" and ev["type"] != "shared":
            continue
        if flt == "mine" and (ev["type"] != "personal" or ev["owner_id"] != user_id):
            continue
        out.append(ev)
    return out


def day_marks(y, m, flt="all", user_id=None):
    """день -> набор типов событий (для меток в сетке).
    Многодневные дежурства помечаем только в первый день."""
    _, n = monthrange(y, m)
    marks = {}
    for day in range(1, n + 1):
        d = date(y, m, day)
        types = set()
        for ev in events_on(d, flt, user_id):
            if ev["type"] in WORK_TYPES and ev["end_date"] and \
                    d.isoformat() > ev["start_date"]:
                continue  # не первый день смены — без метки
            types.add(ev["type"])
        if types:
            marks[day] = types
    return marks


# ---------------- тексты и клавиатуры ----------------

LEGEND = ("🚑 дежурство в неотложке\n"
          "🏥 дежурство в частной клинике\n"
          "🩺 операция / приём (частная)\n"
          "❤️ общие события\n"
          "🌸 личные события (чьи — по подписи)")

FILTER_LABEL = {"all": "Все", "work": "Работа", "shared": "❤️ Общие", "mine": "🌸 Мои"}


def event_block(ev, d: date) -> str:
    """красивый блок одного события для просмотра дня"""
    t = TYPES[ev["type"]]
    s, end = shift_bounds(ev)
    lines = [f"{t['emoji']} <b>{e(ev['title'] or t['name'])}</b>"]
    if ev["type"] in WORK_TYPES and ev["start_time"]:
        if d > s:  # день, когда смена продолжается
            lines.append(f"    до {ev['end_time']} (окончание)")
        elif end > s:  # первый день смены
            lines.append(f"    {ev['start_time']} → {ev['end_time']} "
                         f"({fmt_d(end)})")
        else:
            lines.append(f"    {ev['start_time']}")
    elif ev["start_time"]:
        lines.append(f"    ⏰ {ev['start_time']}")
    if ev["recurrence"] != "once":
        lines.append(f"    {REC_LABEL[ev['recurrence']]}")
    who = ev["author"] or ""
    if ev["type"] == "personal" and who:
        lines.append(f"    · {e(who)}")
    return "\n".join(lines)


def planned_hint(d: date) -> str:
    if d.weekday() < 5:
        return "〰️ <i>будни: плановая хирургия 8:30–16:00</i>"
    return ""


def calendar_kb(y, m, flt, user_id, mode="view", selected=None):
    nav, sel = ("cal", "day") if mode == "view" else ("picknav", "picksel")
    if mode == "pick":
        flt = "all"
    prev_m, prev_y = (m - 1, y) if m > 1 else (12, y - 1)
    next_m, next_y = (m + 1, y) if m < 12 else (1, y + 1)

    rows = [[
        InlineKeyboardButton("◀", callback_data=f"{nav}:{prev_y}:{prev_m}"),
        InlineKeyboardButton(f"{MONTHS[m - 1].capitalize()} {y}", callback_data="noop"),
        InlineKeyboardButton("▶", callback_data=f"{nav}:{next_y}:{next_m}"),
    ], [InlineKeyboardButton(w, callback_data="noop") for w in WEEKDAYS]]

    marks = day_marks(y, m, flt if mode == "view" else "all",
                      user_id if mode == "view" else None)
    first_wd, n = monthrange(y, m)
    row = [InlineKeyboardButton(" ", callback_data="noop") for _ in range(first_wd)]
    for day in range(1, n + 1):
        d = date(y, m, day)
        types = marks.get(day, set())
        mark = ""
        if mode == "pick" and selected and d.isoformat() in selected:
            mark = "✔"
        elif types:
            for tm, mk in (("oncall", "🚑"), ("privshift", "🏥"),
                           ("privappt", "🩺"), ("shared", "❤️"),
                           ("personal", "🌸")):
                if tm in types:
                    mark = mk
                    break
        row.append(InlineKeyboardButton(f"{day}{mark}",
                   callback_data=f"{sel}:{y}-{m:02d}-{day:02d}"))
        if len(row) == 7:
            rows.append(row)
            row = []
    if row:
        row += [InlineKeyboardButton(" ", callback_data="noop")] * (7 - len(row))
        rows.append(row)

    if mode == "view":
        rows.append([InlineKeyboardButton(
            ("● " if flt == f else "") + FILTER_LABEL[f],
            callback_data=f"fltr:{y}:{m}:{f}") for f in ("all", "work", "shared", "mine")])
    return InlineKeyboardMarkup(rows)


def day_kb(d: date, flt, evs, undo_ev=None):
    rows = []
    if undo_ev:
        t = TYPES[undo_ev["type"]]
        rows.append([InlineKeyboardButton(
            f"↩️ Вернуть: {t['emoji']} {undo_ev['title'] or t['name']}",
            callback_data=f"undo:{d.isoformat()}:{flt}")])
    for ev in evs:
        title = ev["title"] or TYPES[ev["type"]]["name"]
        if len(title) > 25:
            title = title[:24] + "…"
        tm = f" {ev['start_time']}" if ev["start_time"] else ""
        rows.append([InlineKeyboardButton(
            f"🗑 {TYPES[ev['type']]['emoji']}{tm} {title}",
            callback_data=f"del:{ev['id']}:{d.isoformat()}:{flt}")])
    rows.append([InlineKeyboardButton(
        "➕ Добавить на этот день", callback_data=f"addday:{d.isoformat()}")])
    rows.append([InlineKeyboardButton(
        "◀ к календарю", callback_data=f"cal:{d.year}:{d.month}:{flt}")])
    return InlineKeyboardMarkup(rows)


def menu_kb():
    t = today()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🗓 Календарь",
                              callback_data=f"cal:{t.year}:{t.month}:all")],
        [InlineKeyboardButton("🚑 Дежурства: неотложка",
                              callback_data="f:oncall"),
         InlineKeyboardButton("🏥 Дежурства: частная",
                              callback_data="f:privshift")],
        [InlineKeyboardButton("🩺 Операция / приём (частная)",
                              callback_data="f:privappt")],
        [InlineKeyboardButton("❤️ Общее событие", callback_data="f:shared"),
         InlineKeyboardButton("🌸 Личное событие", callback_data="f:personal")],
        [InlineKeyboardButton("📋 Ближайшие 14 дней", callback_data="upcoming"),
         InlineKeyboardButton("🎨 Легенда", callback_data="legend")],
    ])


# ---------------- сообщение месяца ----------------

def month_message(y, m, flt, user_id=None):
    return (f"🗓 <b>{MONTHS[m - 1].capitalize()} {y}</b> · {FILTER_LABEL[flt]}\n"
            "Нажми на день, чтобы увидеть события.")


# ---------------- хендлеры ----------------

HELP = ("🗓 <b>Наш календарь</b>\n\n"
        f"{LEGEND}\n\n"
        "⚡ Быстрый ввод — пиши текстом:\n"
        "• дежурство 5, 6, 12 дек\n"
        "• частная 3 дек\n"
        "• ужин с родителями 28 дек 19:00\n"
        "• личное йога 30 дек 10:00\n\n"
        "🗑 Удалить: открой день, у события кнопка 🗑.")


async def ensure_group_menu(update, ctx):
    """в группах Telegram требует включать меню для конкретного чата"""
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return
    done = ctx.bot_data.setdefault("menus_done", set())
    if chat.id in done:
        return
    done.add(chat.id)
    from telegram import BotCommand, BotCommandScopeChat
    try:
        await ctx.bot.set_my_commands([
            BotCommand("calendar", "🗓 открыть календарь"),
            BotCommand("add", "➕ добавить событие"),
            BotCommand("help", "❓ помощь и примеры"),
        ], scope=BotCommandScopeChat(chat_id=chat.id))
        await ctx.bot.set_chat_menu_button(
            chat_id=chat.id, menu_button=MenuButtonCommands())
    except Exception:
        pass




async def cmd_start(update, ctx):
    save_user(update.effective_user)
    await ensure_group_menu(update, ctx)
    await update.message.reply_text(HELP, parse_mode="HTML", reply_markup=menu_kb())


async def cmd_help(update, ctx):
    save_user(update.effective_user)
    await update.message.reply_text(HELP, parse_mode="HTML", reply_markup=menu_kb())


async def cmd_calendar(update, ctx):
    save_user(update.effective_user)
    t = today()
    await update.message.reply_text(
        month_message(t.year, t.month, "all"), parse_mode="HTML",
        reply_markup=calendar_kb(t.year, t.month, "all", update.effective_user.id))


async def cmd_add(update, ctx):
    save_user(update.effective_user)
    await update.message.reply_text("Что добавляем? 👇", reply_markup=menu_kb())


# --- маршрутизатор кнопок ---

async def on_button(update, ctx):
    q = update.callback_query
    await q.answer()
    save_user(update.effective_user)
    await ensure_group_menu(update, ctx)
    data = q.data
    uid = update.effective_user.id
    flow = ctx.user_data.get("flow")

    if data == "noop":
        return
    if data == "back":
        ctx.user_data["flow"] = None
        await q.edit_message_text("Главное меню 👇", reply_markup=menu_kb())
        return
    if data.startswith("qt:"):
        flow = ctx.user_data.get("flow")
        if not flow or flow.get("stage") != "time":
            await q.edit_message_text("Главное меню 👇", reply_markup=menu_kb())
            return
        v = data.split(":")[1]
        if v == "none":
            flow["time"] = None
        elif v == "type":
            await q.answer("Напиши время сообщением, например 19:30 🙂")
            return
        else:
            flow["time"] = f"{v}"
        flow["stage"] = "title"
        await q.edit_message_text(
            f"Время: <b>{flow['time'] or 'без времени'}</b>.\n\n"
            "📝 Теперь название события (например «Консультация у Иванова»):",
            parse_mode="HTML")
        return
    if data == "menu":
        ctx.user_data["flow"] = None
        await q.edit_message_text("Главное меню 👇", reply_markup=menu_kb())
        return
    if data == "legend":
        await q.edit_message_text(f"🎨 <b>Легенда</b>\n\n{LEGEND}",
                                  parse_mode="HTML",
                                  reply_markup=InlineKeyboardMarkup(
                                      [[InlineKeyboardButton("◀ меню", callback_data="menu")]]))
        return
    if data == "upcoming":
        await show_upcoming(q, uid)
        return
    if data == "fltr:y" or data.startswith("fltr:"):
        _, y, m, f = data.split(":")
        await q.edit_message_text(month_message(int(y), int(m), f, uid),
                                  parse_mode="HTML",
                                  reply_markup=calendar_kb(int(y), int(m), f, uid))
        return
    if data.startswith("cal:"):
        _, y, m, f = (data.split(":") + ["all"])[:4]
        ctx.user_data["flow"] = None
        await q.edit_message_text(month_message(int(y), int(m), f, uid),
                                  parse_mode="HTML",
                                  reply_markup=calendar_kb(int(y), int(m), f, uid))
        return
    if data.startswith("day:"):
        _, dstr, f = (data.split(":") + ["all"])[:3]
        await show_day(q, parse_date(dstr), f, uid)
        return
    if data.startswith("del:"):
        _, eid, dstr, f = (data.split(":") + ["all"])[:4]
        ev = next((e for e in all_events() if e["id"] == int(eid)), None)
        delete_event(int(eid))
        ctx.chat_data["last_deleted"] = ev
        await show_day(q, parse_date(dstr), f, uid, header="🗑 Удалено.",
                       undo_ev=ev)
        return
    if data.startswith("undo:"):
        _, dstr, f = (data.split(":") + ["all"])[:3]
        ev = ctx.chat_data.get("last_deleted")
        if ev:
            add_event(**{k: ev[k] for k in
                         ("type", "title", "start_date", "start_time",
                          "end_date", "end_time", "owner_id", "author")
                         if ev.get(k) is not None})
            ctx.chat_data["last_deleted"] = None
            await show_day(q, parse_date(dstr), f, uid, header="↩️ Вернулось.")
        else:
            await show_day(q, parse_date(dstr), f, uid)
        return

    # ---- выбор типа события ----
    if data.startswith("addday:"):
        d = parse_date(data.split(":")[1])
        ctx.user_data["flow"] = {"type": None, "stage": None,
                                 "selected": set(), "date": d}
        await q.edit_message_text(
            f"Что добавляем на <b>{fmt_d(d)}</b>? 👇", parse_mode="HTML",
            reply_markup=menu_kb())
        return
    if data.startswith("f:"):
        typ = data.split(":")[1]
        t = today()
        prev_date = (ctx.user_data.get("flow") or {}).get("date")
        ctx.user_data["flow"] = {
            "type": typ,
            "stage": "dates" if typ in ("oncall", "privshift") else "date",
            "selected": set(),
            "date": prev_date if typ not in ("oncall", "privshift") else None,
        }
        if typ in ("oncall", "privshift"):
            await q.edit_message_text(
                f"{TYPES[typ]['emoji']} <b>{TYPES[typ]['name']}</b>\n\n"
                "Просто нажимай дни в календаре — события создаются сразу, "
                "время проставится само. Выбери все даты, затем «Готово».",
                parse_mode="HTML",
                reply_markup=pick_kb(t.year, t.month, ctx.user_data["flow"]))
        elif prev_date:
            ctx.user_data["flow"]["stage"] = "time"
            await q.edit_message_text(
                f"Дата: <b>{fmt_d_full(prev_date)}</b>.\n\n"
                "⏰ Во сколько? Выбери или напиши текстом (например 19:30).\n"
                "«–» — если время не нужно:",
                parse_mode="HTML", reply_markup=quick_time_kb())
        else:
            await q.edit_message_text(
                f"{TYPES[typ]['emoji']} <b>{TYPES[typ]['name']}</b>\n\n"
                "Выбери дату в календаре:",
                parse_mode="HTML",
                reply_markup=pick_kb(t.year, t.month, ctx.user_data["flow"]))
        return

    # ---- навигация в режиме выбора ----
    if data.startswith("picknav:"):
        if not flow:
            await q.edit_message_text("Главное меню 👇", reply_markup=menu_kb())
            return
        _, y, m = data.split(":")
        typ = TYPES[flow["type"]]
        if flow.get("stage") == "dates":
            text = (f"{typ['emoji']} <b>{typ['name']}</b>\n"
                    f"Выбрано дат: <b>{len(flow['selected'])}</b> — "
                    "тапай дни или жми «Готово».")
        else:
            text = "Выбери дату:"
        await q.edit_message_text(text, parse_mode="HTML",
                                  reply_markup=pick_kb(int(y), int(m), flow))
        return
    if data.startswith("picksel:"):
        if not flow:
            await q.edit_message_text("Главное меню 👇", reply_markup=menu_kb())
            return
        d = parse_date(data.split(":")[1])
        await handle_pick(q, ctx, d)
        return
    if data == "pickdone":
        n = len(flow.get("selected", set()))
        ctx.user_data["flow"] = None
        await q.edit_message_text(
            f"✅ Готово, событий добавлено: {n}.",
            reply_markup=menu_kb())
        return

    if data.startswith("rec:"):
        await handle_recurrence(q, ctx, data.split(":")[1])
        return
    if data == "reccancel":
        ctx.user_data["flow"] = None
        await q.edit_message_text("❌ Отменено.", reply_markup=menu_kb())
        return


def quick_time_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("9:00", callback_data="qt:09:00"),
         InlineKeyboardButton("12:00", callback_data="qt:12:00"),
         InlineKeyboardButton("18:00", callback_data="qt:18:00"),
         InlineKeyboardButton("19:00", callback_data="qt:19:00")],
        [InlineKeyboardButton("🕐 другое — напишу текстом", callback_data="qt:type")],
        [InlineKeyboardButton("✖ без времени", callback_data="qt:none")],
    ])



def pick_kb(y, m, flow):
    sel = set(flow.get("selected") or set())
    # дни, где дежурство этого типа уже стоит — тоже покажем галочкой
    if flow.get("type") in ("oncall", "privshift"):
        sel |= {ev["start_date"] for ev in all_events()
                if ev["type"] == flow["type"]}
    flow = dict(flow)
    flow["selected"] = sel
    kb = calendar_kb(y, m, "all", None, mode="pick", selected=sel)
    rows = [list(row) for row in kb.inline_keyboard]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="back"),
                 InlineKeyboardButton("✅ Готово", callback_data="pickdone")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


async def handle_pick(q, ctx, d):
    flow = ctx.user_data["flow"]
    typ = flow["type"]

    if typ in ("oncall", "privshift"):
        existing = [ev for ev in all_events()
                    if ev["type"] == typ and ev["start_date"] == d.isoformat()]
        if d.isoformat() in flow["selected"]:
            flow["selected"].discard(d.isoformat())
            for ev in existing:  # повторный тап = снять дежурство
                delete_event(ev["id"])
            note = "снято ❌"
        else:
            flow["selected"].add(d.isoformat())
            if not existing:
                author = q.from_user.first_name
                if typ == "oncall":
                    if is_day_off(d):
                        add_event(type="oncall", start_date=d.isoformat(),
                                  start_time="8:30",
                                  end_date=(d + timedelta(days=1)).isoformat(),
                                  end_time="8:30", author=author)
                    else:
                        add_event(type="oncall", start_date=d.isoformat(),
                                  start_time="16:00",
                                  end_date=(d + timedelta(days=1)).isoformat(),
                                  end_time="8:30", author=author)
                else:
                    add_event(type="privshift", start_date=d.isoformat(),
                              start_time="18:00",
                              end_date=(d + timedelta(days=1)).isoformat(),
                              end_time="8:00", author=author)
                note = "поставлено ✅"
            else:
                note = "уже стоит"
        await q.edit_message_text(
            f"{TYPES[typ]['emoji']} <b>{TYPES[typ]['name']}</b> · {fmt_d(d)} — {note}\n"
            f"Выбрано дат: <b>{len(flow['selected'])}</b> — тапай ещё или жми «Готово».",
            parse_mode="HTML",
            reply_markup=pick_kb(d.year, d.month, flow))
        return

    # appt / shared / personal: выбрали дату — спрашиваем время
    flow["date"] = d
    flow["stage"] = "time"
    await q.edit_message_text(
        f"Дата: <b>{fmt_d_full(d)}</b>.\n\n"
        "⏰ Во сколько? Выбери или напиши текстом (например 19:30).\n"
        "«–» — если время не нужно:",
        parse_mode="HTML", reply_markup=quick_time_kb())
    return


def update_uid(q):
    return q.from_user.id


MONTH_WORDS = {
    "янв": 1, "январь": 1, "января": 1, "фев": 2, "февраль": 2, "февраля": 2,
    "мар": 3, "март": 3, "марта": 3, "апр": 4, "апрель": 4, "апреля": 4,
    "май": 5, "мая": 5, "июн": 6, "июнь": 6, "июня": 6, "июл": 7, "июль": 7,
    "июля": 7, "авг": 8, "август": 8, "августа": 8, "сен": 9, "сентябрь": 9,
    "сентября": 9, "сент": 9, "окт": 10, "октябрь": 10, "октября": 10,
    "ноя": 11, "ноябрь": 11, "ноября": 11, "дек": 12, "декабрь": 12, "декабря": 12,
}

FAST_TYPES = [  # (ключевые слова, тип)
    (("неотл", "неотложк", "дежурство"), "oncall"),
    (("частн", "клиник"), "privshift"),
    (("операци", "приём", "прием", "консультац"), "privappt"),
    (("личное", "личная", "мое", "моё"), "personal"),
]


def parse_fast(text: str):
    """Быстрый ввод текстом. Возвращает dict(type, dates, time, title) или None."""
    words = [w for w in re.split(r"[\s,;]+", text.lower().strip()) if w]
    if not words:
        return None

    # тип события: ключевое слово в первых 3 словах
    # (специфичные ключи проверяем раньше «дежурства»)
    typ, cut = "shared", 0
    window = words[:3]
    for keys, t in FAST_TYPES:
        if t == "oncall":
            continue
        for idx, w in enumerate(window):
            if any(w.startswith(k) for k in keys):
                typ, cut = t, idx + 1
                break
        if typ != "shared":
            break
    if typ == "shared":
        for idx, w in enumerate(window):
            if any(w.startswith(k) for k in FAST_TYPES[0][0]):
                typ, cut = "oncall", idx + 1
                break

    rest = words[cut:]
    if not rest:
        return None

    t = today()
    # месяц: первое упоминание месяца в остатке
    cur_month, cur_year = None, t.year
    for w in rest:
        if w in MONTH_WORDS:
            cur_month = MONTH_WORDS[w]
            break

    dates, tm, title_words = [], None, []
    for w in rest:
        if w in MONTH_WORDS:
            continue
        if w in ("сегодня",):
            dates.append(t)
        elif w == "завтра":
            dates.append(t + timedelta(days=1))
        elif w == "послезавтра":
            dates.append(t + timedelta(days=2))
        elif re.fullmatch(r"\d{1,2}[.]\d{1,2}([.]\d{2,4})?", w):
            p = w.split(".")
            dnum, mm = int(p[0]), int(p[1])
            yy = cur_year
            if len(p) == 3:
                yy = int(p[2])
                yy = yy + 2000 if yy < 100 else yy
            if 1 <= dnum <= 31 and 1 <= mm <= 12:
                d = date(yy, mm, dnum)
                if d < t - timedelta(days=60):
                    d = date(yy + 1, mm, dnum)
                dates.append(d)
        elif re.fullmatch(r"\d{1,4}", w) and cur_month:
            dnum = int(w)
            if 1 <= dnum <= 31:
                d = date(cur_year, cur_month, dnum)
                if d < t - timedelta(days=60):
                    d = date(cur_year + 1, cur_month, dnum)
                dates.append(d)
        elif re.fullmatch(r"\d{1,2}[:.]\d{2}", w) and tm is None:
            h, mnt = map(int, w.replace(".", ":").split(":"))
            if 0 <= h <= 23 and 0 <= mnt <= 59:
                tm = f"{h:02d}:{mnt:02d}"
        else:
            title_words.append(w)

    if not dates:
        return None
    title = " ".join(title_words).strip()
    if typ in ("oncall", "privshift") and not title:
        title = None
    return {"type": typ, "dates": dates, "time": tm, "title": title or None}


async def fast_remove(update, ctx, p):
    t = TYPES[p["type"]]
    lines, removed = [], 0
    for d in p["dates"]:
        evs = [ev for ev in all_events()
               if ev["type"] == p["type"] and ev["start_date"] == d.isoformat()]
        if not evs and p["title"]:
            evs = [ev for ev in all_events()
                   if (ev["title"] or "").lower() == p["title"].lower()
                   and ev["start_date"] == d.isoformat()]
        for ev in evs:
            delete_event(ev["id"])
            removed += 1
        label = t["name"] if p["type"] in ("oncall", "privshift") \
            else (p["title"] or t["name"])
        lines.append(f"{t['emoji']} {fmt_d(d)} — "
                     + ("удалено ❌" if evs else "не найдено"))
    await update.message.reply_text(
        (f"🗑 Убрала ({removed}):\n" if removed else "Ничего не нашла 🙂\n")
        + "\n".join(lines))


async def on_text(update, ctx):
    await ensure_group_menu(update, ctx)
    flow = ctx.user_data.get("flow")
    if not flow or flow.get("stage") in (None, "dates") or "stage" not in flow:
        # ---- быстрый ввод текстом ----
        raw = update.message.text.strip()
        low = raw.lower()
        rm_words = ("убрать", "убери", "снять", "сними", "удалить", "удали")
        if low.split() and low.split()[0] in rm_words:
            p = parse_fast(" ".join(low.split()[1:]))
            if p and p["dates"]:
                await fast_remove(update, ctx, p)
                return
            await update.message.reply_text(
                "Не поняла, что убрать. Например:\n"
                "• убрать дежурство 5 дек\n"
                "• убрать частную 3 дек\n"
                "• убрать личное йога 30 дек")
            return
        parsed = parse_fast(raw)
        if parsed:
            await fast_add(update, ctx, parsed)
            return
        await update.message.reply_text(
            "Нажми /calendar или /add 🙂\n\n"
            "Или пиши сразу текстом:\n"
            "• дежурство 5, 6, 12 дек\n"
            "• частная 3 дек\n"
            "• ужин с родителями 28 дек 19:00\n"
            "• личное йога 30 дек 10:00")
        return
    stage = flow["stage"]

    if stage == "title":
        await on_title(update, ctx)
        return
    if stage != "time":
        return
    txt = update.message.text.strip()
    if txt in ("–", "-", "—", "без", "нет"):
        flow["time"] = None
    elif re.fullmatch(r"\d{1,2}[:.]\d{2}", txt):
        h, m = map(int, txt.replace(".", ":").split(":"))
        if not (0 <= h <= 23 and 0 <= m <= 59):
            await update.message.reply_text("Такого времени не бывает 🙂 Попробуй ещё раз:")
            return
        flow["time"] = f"{h:02d}:{m:02d}"
    else:
        await update.message.reply_text("Не поняла формат. Например 19:30 или «–»:")
        return
    flow["stage"] = "title"
    await update.message.reply_text(
        "📝 Теперь название события (например «Консультация у Иванова»):")


async def fast_add(update, ctx, p):
    author = update.effective_user.first_name
    uid = update.effective_user.id
    t = TYPES[p["type"]]
    made, lines = 0, []
    for d in p["dates"]:
        if p["type"] in ("oncall", "privshift"):
            if any(ev["type"] == p["type"] and ev["start_date"] == d.isoformat()
                   for ev in all_events()):
                lines.append(f"{t['emoji']} {fmt_d(d)} — уже стоит")
                continue
        if p["type"] == "oncall":
            if is_day_off(d):
                add_event(type="oncall", start_date=d.isoformat(),
                          start_time="8:30",
                          end_date=(d + timedelta(days=1)).isoformat(),
                          end_time="8:30", author=author)
            else:
                add_event(type="oncall", start_date=d.isoformat(),
                          start_time="16:00",
                          end_date=(d + timedelta(days=1)).isoformat(),
                          end_time="8:30", author=author)
        elif p["type"] == "privshift":
            add_event(type="privshift", start_date=d.isoformat(),
                      start_time="18:00",
                      end_date=(d + timedelta(days=1)).isoformat(),
                      end_time="8:00", author=author)
        else:
            add_event(type=p["type"], title=p["title"],
                      start_date=d.isoformat(), start_time=p["time"],
                      owner_id=uid if p["type"] == "personal" else None,
                      author=author)
        made += 1
        lines.append(f"{t['emoji']} {fmt_d(d)}" +
                     (f" ⏰{p['time']}" if p["time"] else ""))
    title_part = f" <b>{e(p['title'])}</b> —" if p["title"] else ""
    await update.message.reply_text(
        f"✅ Добавлено ({made}):{title_part}\n" + "\n".join(lines),
        parse_mode="HTML")


async def on_title(update, ctx):
    flow = ctx.user_data["flow"]
    flow["title"] = update.message.text.strip()[:100]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("1️⃣ Однократно", callback_data="rec:once")],
        [InlineKeyboardButton("🔁 Каждую неделю", callback_data="rec:weekly")],
        [InlineKeyboardButton("🔁 Каждый месяц", callback_data="rec:monthly")],
        [InlineKeyboardButton("🔁 Каждый год", callback_data="rec:yearly")],
        [InlineKeyboardButton("❌ Отмена", callback_data="reccancel")],
    ])
    await update.message.reply_text("🔁 Как часто повторяется?", reply_markup=kb)


async def handle_recurrence(q, ctx, rec):
    flow = ctx.user_data["flow"]
    d = flow["date"]
    t = flow.get("time")
    typ = flow["type"]
    title = flow.get("title")
    author = q.from_user.first_name
    uid = q.from_user.id
    add_event(type=typ, title=title, start_date=d.isoformat(), start_time=t,
              recurrence=rec, owner_id=uid if typ == "personal" else None,
              author=author)
    ctx.user_data["flow"] = None
    await show_day(q, d, "all", uid, header="✅ Событие добавлено!")


# --- просмотр дня ---

async def show_day(q, d: date, flt, uid, header=None, undo_ev=None):
    evs = events_on(d, flt, uid)
    parts = [f"🗓 <b>{fmt_d_full(d).capitalize()}</b>", ""]
    if evs:
        parts += [event_block(ev, d) for ev in evs]
    else:
        parts.append("Ничего нет.")
    hint = planned_hint(d)
    if hint:
        parts += ["", hint]
    if header:
        parts = [header, ""] + parts
    await q.edit_message_text("\n".join(parts), parse_mode="HTML",
                              reply_markup=day_kb(d, flt, evs, undo_ev=undo_ev))


async def show_upcoming(q, uid):
    lines = ["📋 <b>Ближайшие 14 дней</b>"]
    found = False
    for i in range(14):
        d = today() + timedelta(days=i)
        evs = events_on(d, "all", uid)
        if evs:
            found = True
            wd = WEEKDAYS[d.weekday()]
            lines.append(f"\n🗓 <b>{fmt_d(d)}</b> ({wd}):")
            lines += ["  " + event_block(ev, d).replace("\n", "\n  ") for ev in evs]
    if not found:
        lines.append("\nПока ничего не запланировано 🌿")
    await q.edit_message_text("\n".join(lines), parse_mode="HTML",
                              reply_markup=InlineKeyboardMarkup(
                                  [[InlineKeyboardButton("◀ меню", callback_data="menu")]]))


# ---------------- запуск ----------------

def main():
    token = os.environ.get("TG_TOKEN")
    if not token:
        raise SystemExit("Не задан TG_TOKEN — см. README.md")
    init_db()
    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("calendar", cmd_calendar))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_button))

    # меню-подсказки в поле ввода (кнопка «/» и слева от поля ввода)
    from telegram import BotCommand, BotCommandScopeChat, MenuButtonCommands
    async def setup(app):
        from telegram import BotCommandScopeAllPrivateChats, \
            BotCommandScopeAllGroupChats
        cmds = [
            BotCommand("calendar", "🗓 открыть календарь"),
            BotCommand("add", "➕ добавить событие"),
            BotCommand("help", "❓ помощь и примеры"),
        ]
        for scope in (BotCommandScopeAllPrivateChats(),
                      BotCommandScopeAllGroupChats()):
            try:
                await app.bot.set_my_commands(cmds, scope=scope)
            except Exception:
                pass
        try:
            await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
        except Exception:
            pass
    app.post_init = setup

    print("Бот запущен. Остановить: Ctrl+C")
    app.run_polling()


if __name__ == "__main__":
    main()
