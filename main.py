import os, json, time, hmac, hashlib, sqlite3, asyncio, base64, random, threading, secrets
from urllib.parse import parse_qsl, quote
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.responses import FileResponse, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import (Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp,
                           LabeledPrice, PreCheckoutQuery, ChatMemberUpdated, CallbackQuery)

TOKEN = os.environ["BOT_TOKEN"]
URL = os.environ["WEBAPP_URL"]
ADMIN = int(os.environ["ADMIN_ID"])
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "")   # masalan @admin_username (so'mda to'lov uchun)
_st = [int(x) for x in os.getenv("PLAN_STARS", "30,45,65").split(",")]
PLANS = [{"months": 1, "som": 5990, "stars": _st[0]},
         {"months": 2, "som": 8990, "stars": _st[1]},
         {"months": 3, "som": 12990, "stars": _st[2]}]
FREE_MAX, PREM_MAX = 20, 100
LIM_HOUR = (2, 6)        # soatiga nechta quiz ishlash mumkin: (bepul, premium)
FREE_DAILY_CREATE = 3    # bepul foydalanuvchi: kuniga 3 ta quiz yaratadi
TIMES = (10, 15, 20, 30, 45, 60)
TIMES_PREM = TIMES + (90, 120, 180, 300)   # premium uchun uzoqroq vaqtlar
REF_NEED = int(os.getenv("REF_NEED", "2"))   # quizlarga kirish uchun nechta do'st taklif qilish kerak (0 = shart emas)
HELP_LIM = (1, 3)        # har bir quizda har bir yordamdan nechta: (bepul, premium)
HELP_KINDS = ("half", "one", "skip")   # 50/50, bitta noto'g'ri javobni olib tashlash, savolni o'tkazib yuborish
DBURL = os.getenv("DATABASE_URL")

# ---------- Baza: DATABASE_URL bo'lsa Postgres (Supabase), bo'lmasa SQLite ----------
LOCK = threading.RLock()
if DBURL:
    import psycopg
    from psycopg.rows import dict_row
    def _connect(): return psycopg.connect(DBURL, autocommit=True, row_factory=dict_row, prepare_threshold=None)
    conn = _connect()
    def ex(sql, a):
        global conn
        sql = sql.replace("?", "%s")
        with LOCK:
            try: return conn.execute(sql, a)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                conn = _connect(); return conn.execute(sql, a)
else:
    conn = sqlite3.connect(os.getenv("DB_PATH", "quiz.db"), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    def ex(sql, a):
        with LOCK: return conn.execute(sql, a)

def q(sql, *a): return ex(sql, a).fetchall()
def one(sql, *a): return ex(sql, a).fetchone()
def run(sql, *a):
    c = ex(sql, a)
    if not DBURL:
        with LOCK: conn.commit()
    return c
def ins(sql, *a):
    r = ex(sql + " RETURNING id", a).fetchone()
    if not DBURL:
        with LOCK: conn.commit()
    return r["id"]

PK = "BIGSERIAL PRIMARY KEY" if DBURL else "INTEGER PRIMARY KEY AUTOINCREMENT"
for s in [
    "CREATE TABLE IF NOT EXISTS users(id BIGINT PRIMARY KEY, name TEXT, points INTEGER DEFAULT 0, premium_until DOUBLE PRECISION DEFAULT 0)",
    f"CREATE TABLE IF NOT EXISTS quizzes(id {PK}, owner BIGINT, title TEXT, official INTEGER, created DOUBLE PRECISION, secs INTEGER DEFAULT 30, closes DOUBLE PRECISION DEFAULT 0)",
    f"CREATE TABLE IF NOT EXISTS questions(id {PK}, quiz_id BIGINT, text TEXT, img TEXT, opts TEXT, ans INTEGER)",
    "CREATE TABLE IF NOT EXISTS attempts(user_id BIGINT, quiz_id BIGINT, started DOUBLE PRECISION, PRIMARY KEY(user_id, quiz_id))",
    "CREATE TABLE IF NOT EXISTS results(user_id BIGINT, quiz_id BIGINT, score INTEGER, total INTEGER, secs DOUBLE PRECISION, created DOUBLE PRECISION DEFAULT 0, PRIMARY KEY(user_id, quiz_id))",
    f"CREATE TABLE IF NOT EXISTS stories(id {PK}, text TEXT, img TEXT, created DOUBLE PRECISION)",
    "CREATE TABLE IF NOT EXISTS channels(chat TEXT PRIMARY KEY, title TEXT, link TEXT DEFAULT '')",
    f"CREATE TABLE IF NOT EXISTS images(id {PK}, data TEXT)",
    f"CREATE TABLE IF NOT EXISTS events(id {PK}, user_id BIGINT, quiz_id BIGINT, kind TEXT, info TEXT, ts DOUBLE PRECISION)",
    "CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)",
    "CREATE TABLE IF NOT EXISTS referrals(invitee BIGINT PRIMARY KEY, inviter BIGINT, created DOUBLE PRECISION, counted DOUBLE PRECISION DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS quiz_blocks(quiz_id BIGINT, user_id BIGINT, PRIMARY KEY(quiz_id, user_id))",
    "CREATE TABLE IF NOT EXISTS helps(user_id BIGINT, quiz_id BIGINT, question_id BIGINT, kind TEXT, PRIMARY KEY(user_id, quiz_id, question_id, kind))"]:
    run(s)
for t, col in [("users", "premium_until DOUBLE PRECISION DEFAULT 0"), ("quizzes", "secs INTEGER DEFAULT 30"),
               ("quizzes", "closes DOUBLE PRECISION DEFAULT 0"), ("channels", "link TEXT DEFAULT ''"),
               ("results", "created DOUBLE PRECISION DEFAULT 0"), ("users", "can_create INTEGER DEFAULT 0"), ("users", "blocked INTEGER DEFAULT 0"),
               ("users", "free_access INTEGER DEFAULT 0"), ("users", "vip INTEGER DEFAULT 0")]:
    try: run(f"ALTER TABLE {t} ADD COLUMN {col}")   # eski bazalar uchun, bor bo'lsa e'tiborsiz
    except Exception: pass

def is_prem(until): return 1 if (until or 0) > time.time() else 0

def with_prem(rows):
    """Reyting qatorlariga premium belgisi uchun prem maydonini qo'shadi (qo'shimcha so'rovsiz)."""
    out = []
    for r in rows:
        d = dict(r); d["prem"] = is_prem(d.pop("pu", 0)); out.append(d)
    return out

def log(uid, qid, kind, info=""):
    run("INSERT INTO events(user_id,quiz_id,kind,info,ts) VALUES(?,?,?,?,?)", uid, qid, kind, info, time.time())

def grant(uid, months):
    r = one("SELECT premium_until FROM users WHERE id=?", uid)
    if not r: return False
    until = 0 if months <= 0 else max(time.time(), r["premium_until"] or 0) + months * 30 * 86400
    run("UPDATE users SET premium_until=? WHERE id=?", until, uid)
    return True

# ---------- Sozlamalar, bloklash, referal ----------
BOT_USERNAME = ""   # bot ishga tushganda Telegramdan olinadi (yangi botga o'tganda o'zi o'zgaradi)

def kv_get(k, default=""):
    r = one("SELECT v FROM kv WHERE k=?", k)
    return r["v"] if r else default

def kv_set(k, v):
    run("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, v)

def hidden_admin():
    """Admin reytingda yashirilgan bo'lsa uning ID si, aks holda 0 (hech kimga to'g'ri kelmaydi)."""
    return ADMIN if kv_get("hide_admin") == "1" else 0

def flags(uid):
    r = one("SELECT blocked, free_access, vip FROM users WHERE id=?", uid)
    return {k: int(bool(r[k])) if r else 0 for k in ("blocked", "free_access", "vip")}

def add_user(uid, name):
    """Foydalanuvchini qo'shadi. Yangi bo'lsa True."""
    return run("INSERT INTO users(id,name) VALUES(?,?) ON CONFLICT(id) DO NOTHING", uid, name).rowcount == 1

def ref_count(uid):
    return one("""SELECT COUNT(*) c FROM referrals r JOIN users us ON us.id=r.invitee
                  WHERE r.inviter=? AND r.counted>0 AND COALESCE(us.blocked,0)=0""", uid)["c"]

def has_access(uid, premium):
    """Quizlarga kirish huquqi: admin, premium, maxsus havola / admin ruxsati yoki yetarlicha referal."""
    if uid == ADMIN or premium or REF_NEED <= 0: return True
    f = flags(uid)
    return bool(f["vip"] or f["free_access"]) or ref_count(uid) >= REF_NEED

def ref_link(uid):
    return f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"

def share_url(uid):
    return "https://t.me/share/url?url=" + quote(ref_link(uid), safe="") + "&text=" + quote("Zakovat quiz botiga qo‘shiling!")

def ref_info(uid):
    return {"have": ref_count(uid), "need": REF_NEED, "link": ref_link(uid), "share": share_url(uid)}

def vip_code():
    c = kv_get("vip")
    if not c:
        c = secrets.token_urlsafe(9); kv_set("vip", c)
    return c

# ---------- Telegram initData tekshiruvi ----------
_seen = {}

def auth(x_init: str = Header("")):
    d = dict(parse_qsl(x_init, keep_blank_values=True))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        raise HTTPException(401, "Ilovani Telegram ichidan oching")
    u = json.loads(d["user"])
    uid = u["id"]
    name = (u.get("first_name", "") + " " + u.get("last_name", "")).strip() or "Foydalanuvchi"
    up = "INSERT INTO users(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name"
    if _seen.get(uid) != name:
        run(up, uid, name); _seen[uid] = name
    r = one("SELECT premium_until, can_create, blocked FROM users WHERE id=?", uid)
    if not r:
        run(up, uid, name); r = one("SELECT premium_until, can_create, blocked FROM users WHERE id=?", uid)
    if r["blocked"] and uid != ADMIN: raise HTTPException(403, "Siz admin tomonidan bloklangansiz")
    return {"id": uid, "name": name, "premium": is_prem(r["premium_until"]),
            "can": int(bool(r["can_create"]) or uid == ADMIN)}

def sweep(uid):
    # yarim qolib ketgan urinishlarni 0 ball bilan yopish
    for r in q("""SELECT a.quiz_id, a.started, (SELECT COUNT(*) FROM questions WHERE quiz_id=a.quiz_id) n,
                  (SELECT secs FROM quizzes WHERE id=a.quiz_id) sq FROM attempts a WHERE a.user_id=? AND NOT EXISTS
                  (SELECT 1 FROM results WHERE user_id=a.user_id AND quiz_id=a.quiz_id)""", uid):
        total = r["n"] * (r["sq"] or 30)
        if time.time() - r["started"] > total + 30:
            run("INSERT INTO results(user_id,quiz_id,score,total,secs,created) VALUES(?,?,0,?,?,?) ON CONFLICT DO NOTHING",
                uid, r["quiz_id"], r["n"], total, time.time())
            log(uid, r["quiz_id"], "timeout", "aloqa uzilgan yoki ilova yopilgan")

# ---------- Bot ----------
bot = Bot(TOKEN)
dp = Dispatcher()

async def tell(uid, text):
    try: await bot.send_message(uid, text)
    except Exception: pass

def open_kb():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Quizlarni ochish", web_app=WebAppInfo(url=URL))]])

def sub_kb(need):
    rows = [[InlineKeyboardButton(text=f"📢 {c['title']}", url=c["url"])] for c in need if str(c["url"]).startswith("http")]
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="chk")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def ref_kb(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Do‘stlarga yuborish", url=share_url(uid))],
        [InlineKeyboardButton(text="🔄 Tekshirish", callback_data="chk")],
        [InlineKeyboardButton(text="🏆 Referal reyting", web_app=WebAppInfo(url=URL))]])

async def welcome(uid):
    """Obunadan keyingi xabar: ruxsat bo'lsa quizlar tugmasi, bo'lmasa referal havola."""
    r = one("SELECT premium_until FROM users WHERE id=?", uid)
    if has_access(uid, is_prem(r["premium_until"]) if r else 0):
        return "Quiz botga xush kelibsiz! Quizlarda qatnashing, reytingda ko‘tariling.", open_kb()
    return (f"Quizlarga kirish uchun {REF_NEED} ta do‘stingizni taklif qiling.\n"
            f"Taklif qilingan: {ref_count(uid)}/{REF_NEED}\n\n"
            f"Sizning havolangiz:\n{ref_link(uid)}\n\n"
            "Do‘stingiz shu havola orqali botga kirib, majburiy kanallarga obuna bo‘lgach hisoblanadi."), ref_kb(uid)

async def count_referral(uid):
    """Taklif qilingan odam majburiy kanallarga obuna bo'lgach, taklif qilganga hisoblanadi (bir marta)."""
    r = one("SELECT inviter FROM referrals WHERE invitee=? AND counted=0", uid)
    if not r or await missing(uid, strict=True): return
    if run("UPDATE referrals SET counted=? WHERE invitee=? AND counted=0", time.time(), uid).rowcount != 1: return
    inv, n = r["inviter"], ref_count(r["inviter"])
    text = f"🎉 Taklifingiz bilan yangi do‘st qo‘shildi! Jami: {n} ta."
    if REF_NEED and n == REF_NEED: text += " Endi quizlar siz uchun ochiq."
    await tell(inv, text)

async def guard(handler, event, data):
    """Bloklangan foydalanuvchiga bot javob bermaydi (to'lov xabari bundan mustasno)."""
    u = event.from_user
    msg = event.message if isinstance(event, CallbackQuery) else event
    if msg and msg.chat.type != "private": return await handler(event, data)
    if u and u.id != ADMIN and flags(u.id)["blocked"] and not getattr(event, "successful_payment", None):
        if isinstance(event, CallbackQuery): return await event.answer("Siz bloklangansiz.", show_alert=True)
        return await event.answer("Siz admin tomonidan bloklangansiz.")
    return await handler(event, data)

dp.message.outer_middleware(guard)
dp.callback_query.outer_middleware(guard)

@dp.message(Command("start"), F.chat.type == "private")
async def start_cmd(m: Message, command: CommandObject):
    uid, arg = m.from_user.id, (command.args or "").strip()
    new = add_user(uid, m.from_user.full_name or "Foydalanuvchi")
    if arg.startswith("vip_") and hmac.compare_digest(arg[4:].encode(), vip_code().encode()):
        run("UPDATE users SET vip=1 WHERE id=?", uid)
    elif new and arg.startswith("ref_") and arg[4:].isdecimal() and len(arg) < 23:
        # faqat botga birinchi marta kirgan odam hisoblanadi, o'zini o'zi taklif qila olmaydi
        inv = int(arg[4:])
        if inv != uid and one("SELECT 1 FROM users WHERE id=?", inv):
            run("INSERT INTO referrals(invitee,inviter,created) VALUES(?,?,?) ON CONFLICT DO NOTHING", uid, inv, time.time())
    need = await missing(uid)
    if need:
        return await m.answer("Botdan foydalanish uchun avval quyidagi kanallarga obuna bo‘ling, so‘ng «Tekshirish» tugmasini bosing:",
                              reply_markup=sub_kb(need))
    await count_referral(uid)
    text, kb = await welcome(uid)
    await m.answer(text, reply_markup=kb)

@dp.message(Command("ref"), F.chat.type == "private")
async def ref_cmd(m: Message):
    add_user(m.from_user.id, m.from_user.full_name or "Foydalanuvchi")
    need = await missing(m.from_user.id)
    if need: return await m.answer("Avval majburiy kanallarga obuna bo‘ling:", reply_markup=sub_kb(need))
    await count_referral(m.from_user.id)
    await m.answer(f"Sizning referal havolangiz:\n{ref_link(m.from_user.id)}\n\nTaklif qilinganlar: {ref_count(m.from_user.id)} ta",
                   reply_markup=ref_kb(m.from_user.id))

@dp.callback_query(F.data == "chk")
async def chk_cb(c: CallbackQuery):
    if await missing(c.from_user.id):
        return await c.answer("Hali barcha kanallarga obuna bo‘lmadingiz.", show_alert=True)
    add_user(c.from_user.id, c.from_user.full_name or "Foydalanuvchi")
    await count_referral(c.from_user.id)
    text, kb = await welcome(c.from_user.id)
    try: await c.message.edit_text(text, reply_markup=kb)
    except Exception: pass   # matn o'zgarmagan bo'lsa Telegram xato qaytaradi
    await c.answer(f"Taklif qilingan: {ref_count(c.from_user.id)}/{REF_NEED}")

@dp.callback_query(F.data.startswith("allow:"))
async def allow_cb(c: CallbackQuery):
    if c.from_user.id != ADMIN: return await c.answer("Ruxsat yo‘q", show_alert=True)
    uid = int(c.data.split(":")[1])
    run("UPDATE users SET can_create=1 WHERE id=?", uid)
    await c.answer("Ruxsat berildi")
    await c.message.edit_text((c.message.text or "") + "\n\n✅ Ruxsat berildi")
    await tell(uid, "✅ Admin sizga quiz yaratish uchun ruxsat berdi.")

@dp.message(Command("premium"))
async def premium_cmd(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    try:
        p = (command.args or "").split()
        mo = int(p[1]) if p[1:] else 1
        if grant(int(p[0]), mo):
            await m.answer("Tayyor.")
            if mo > 0: await tell(int(p[0]), f"💎 Premium faollashdi: {mo} oy. Rahmat!")
        else:
            await m.answer("Foydalanuvchi topilmadi (u botni ochgan bo‘lishi kerak).")
    except Exception:
        await m.answer("Format: /premium ID oy   (masalan /premium 123456 2). Olib tashlash: /premium ID 0")

@dp.pre_checkout_query()
async def pre_checkout(p: PreCheckoutQuery):
    if flags(p.from_user.id)["blocked"]: return await p.answer(ok=False, error_message="Siz bloklangansiz.")
    await p.answer(ok=True)

@dp.message(F.successful_payment)
async def paid(m: Message):
    pl = m.successful_payment.invoice_payload
    if pl.startswith("premium:"):
        mo = int(pl.split(":")[1])
        if mo in [p["months"] for p in PLANS]:
            grant(m.from_user.id, mo)
            await tell(m.from_user.id, f"💎 Premium faollashdi: {mo} oy. Rahmat!")
            await tell(ADMIN, f"💰 {m.from_user.full_name} ({m.from_user.id}) Stars bilan {mo} oylik premium oldi.")

joined = {}
_chans = {"t": 0, "rows": []}

def channels():
    if time.time() - _chans["t"] > 60:
        _chans["rows"] = [dict(r) for r in q("SELECT chat, title, link FROM channels")]; _chans["t"] = time.time()
    return _chans["rows"]

def drop_chans(): _chans["t"] = 0

async def missing(uid, strict=False):
    """Foydalanuvchi obuna bo'lmagan majburiy kanallar. Maxsus havola egalaridan obuna talab qilinmaydi."""
    if uid == ADMIN or (not strict and flags(uid)["vip"]): return []
    out = []
    for c in channels():
        if joined.get((uid, c["chat"]), 0) > time.time() - 120: continue
        try:
            cid = int(c["chat"]) if c["chat"].lstrip("-").isdigit() else c["chat"]
            m = await bot.get_chat_member(cid, uid)
            ok = m.status in ("member", "administrator", "creator") or (m.status == "restricted" and m.is_member)
        except Exception:
            ok = True  # tekshirib bo'lmasa foydalanuvchini to'smaymiz
        if ok: joined[(uid, c["chat"])] = time.time()
        else: out.append({"chat": c["chat"] if c["chat"].startswith("@") else c["title"], "title": c["title"],
                          "url": c["link"] or "https://t.me/" + c["chat"].lstrip("@")})
    return out

async def authsub(u=Depends(auth)):
    """Faqat obuna tekshiriladi (referal bo'limi va boshlangan quizni yakunlash uchun)."""
    if await missing(u["id"]): raise HTTPException(403, "Avval majburiy kanallarga obuna bo‘ling")
    await count_referral(u["id"])
    return u

async def authg(u=Depends(authsub)):
    """Obuna bo'lmagan yoki yetarlicha do'st taklif qilmagan foydalanuvchi hech qanday amalni bajara olmaydi."""
    if not has_access(u["id"], u["premium"]): raise HTTPException(403, f"Avval {REF_NEED} ta do‘stingizni taklif qiling")
    return u

@dp.my_chat_member()
async def on_member(ev: ChatMemberUpdated):
    """Bot kanal yoki guruhga admin qilinsa, u o'zi majburiy obunaga qo'shiladi; olib tashlansa, o'chadi."""
    c = ev.chat
    if c.type not in ("channel", "group", "supergroup") or ev.from_user.id != ADMIN: return
    kind = "kanali" if c.type == "channel" else "guruhi"
    key = f"@{c.username}" if c.username else str(c.id)
    st = ev.new_chat_member.status
    if st == "administrator":
        link = f"https://t.me/{c.username}" if c.username else ""
        if not link:
            try: link = await bot.export_chat_invite_link(c.id)
            except Exception: link = ""
        run("INSERT INTO channels(chat,title,link) VALUES(?,?,?) ON CONFLICT(chat) DO UPDATE SET title=excluded.title, link=excluded.link",
            key, c.title, link)
        drop_chans()
        await tell(ADMIN, f"✅ «{c.title}» {kind} majburiy obunaga qo‘shildi.")
    elif st in ("left", "kicked"):
        run("DELETE FROM channels WHERE chat=?", key); drop_chans()
        await tell(ADMIN, f"❌ «{c.title}» {kind} majburiy obunadan chiqarildi.")

@dp.message(F.migrate_to_chat_id)
async def migrated(m: Message):
    """Oddiy guruh superguruhga aylanganda ID o'zgaradi: ro'yxatdagi eski yozuvni yangilaymiz."""
    old, new = str(m.chat.id), str(m.migrate_to_chat_id)
    if one("SELECT 1 FROM channels WHERE chat=?", new): run("DELETE FROM channels WHERE chat=?", old)
    else: run("UPDATE channels SET chat=? WHERE chat=?", new, old)
    drop_chans()

@dp.message(Command("delchannel"))
async def delch(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    run("DELETE FROM channels WHERE chat=?", (command.args or "").strip()); drop_chans()
    await m.answer("O‘chirildi.")

@dp.message(Command("channels"))
async def listch(m: Message):
    if m.from_user.id != ADMIN: return
    await m.answer("\n".join(r["chat"] for r in q("SELECT chat FROM channels")) or "Majburiy kanal yo‘q.")

async def weekly():
    """Dushanba kuni o'tgan haftaning g'oliblarini hikoya qilib e'lon qiladi."""
    while True:
        await asyncio.sleep(3600)
        try:
            wk = time.strftime("%G-%V", time.gmtime())
            if time.gmtime().tm_wday == 0 and not one("SELECT 1 FROM kv WHERE k='week' AND v=?", wk):
                run("INSERT INTO kv VALUES('week',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", wk)
                rows = q("""SELECT us.id, us.name, CAST(SUM(r.score) AS INTEGER) p FROM results r JOIN users us ON us.id=r.user_id
                            WHERE r.created>? AND COALESCE(us.blocked,0)=0 AND us.id<>?
                            GROUP BY us.id, us.name, us.premium_until ORDER BY p DESC LIMIT 3""", time.time() - 7 * 86400, hidden_admin())
                if rows:
                    txt = "🏆 Haftalik g‘oliblar: " + ", ".join(f"{i + 1}. {r['name']} ({r['p']})" for i, r in enumerate(rows))
                    run("INSERT INTO stories(text,img,created) VALUES(?,?,?)", txt[:200], "", time.time())
                    for r in rows: await tell(r["id"], "Tabriklaymiz! Siz o‘tgan haftaning eng yaxshilari qatoridasiz 🏆")
        except Exception:
            pass

async def keepalive():
    """Render bepul serveri 15 daqiqa jim qolsa uxlaydi. O'ziga vaqti-vaqti bilan so'rov yuborib uyg'oq turadi."""
    import aiohttp
    while True:
        await asyncio.sleep(540)
        try:
            async with aiohttp.ClientSession() as ses:
                await ses.get(URL.rstrip("/") + "/health", timeout=aiohttp.ClientTimeout(total=25))
        except Exception:
            pass

@asynccontextmanager
async def lifespan(app):
    global BOT_USERNAME
    BOT_USERNAME = (await bot.get_me()).username
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Ochish", web_app=WebAppInfo(url=URL)))
    tasks = [asyncio.create_task(dp.start_polling(bot, handle_signals=False, allowed_updates=dp.resolve_used_update_types())), asyncio.create_task(weekly()), asyncio.create_task(keepalive())]
    yield
    for t in tasks: t.cancel()

app = FastAPI(lifespan=lifespan)

@app.get("/")
async def index(): return FileResponse("index.html")

@app.api_route("/health", methods=["GET", "HEAD"])
async def health(): return {"ok": 1}

# ---------- Rasmlar ----------
class Img(BaseModel):
    data: str

@app.post("/api/img")
def upload_img(b: Img, u=Depends(authg)):
    if not (u["premium"] or u["id"] == ADMIN): raise HTTPException(403, "Rasm yuklash faqat premium uchun")
    if len(b.data) > 700_000: raise HTTPException(400, "Rasm juda katta")
    base64.b64decode(b.data, validate=True)
    return {"url": f"/img/{ins('INSERT INTO images(data) VALUES(?)', b.data)}"}

@app.get("/img/{iid}")
def get_img(iid: int):
    r = one("SELECT data FROM images WHERE id=?", iid)
    if not r: raise HTTPException(404, "Topilmadi")
    return Response(base64.b64decode(r["data"]), media_type="image/jpeg", headers={"Cache-Control": "public, max-age=31536000"})

# ---------- Quizlar ----------
def hour_info(u):
    lim = 999 if u["id"] == ADMIN else LIM_HOUR[int(bool(u["premium"]))]
    rows = q("SELECT started FROM attempts WHERE user_id=? AND started>? ORDER BY started", u["id"], time.time() - 3600)
    wait = int(rows[0]["started"] + 3600 - time.time()) if len(rows) >= lim else 0
    return {"lim": lim, "used": len(rows), "wait": wait}

def user_rank(uid, pts):
    hid = hidden_admin()
    if uid == hid: return 0   # reytingda yashirilgan
    return one("SELECT COUNT(*)+1 c FROM users WHERE points>? AND COALESCE(blocked,0)=0 AND id<>?", pts, hid)["c"]

def home_data(u):
    sweep(u["id"])
    rows = q("""SELECT q.id, q.title, q.official, q.owner, q.secs, q.closes, us.name author,
        (SELECT COUNT(*) FROM questions WHERE quiz_id=q.id) n,
        (SELECT COUNT(*) FROM results WHERE quiz_id=q.id) players,
        (SELECT 1 FROM attempts WHERE quiz_id=q.id AND user_id=?) done,
        (SELECT 1 FROM quiz_blocks WHERE quiz_id=q.id AND user_id=?) blocked
        FROM quizzes q LEFT JOIN users us ON us.id=q.owner ORDER BY q.id DESC LIMIT 100""", u["id"], u["id"])
    st = q("SELECT id, text, img FROM stories ORDER BY id DESC LIMIT 15")
    pts = one("SELECT points FROM users WHERE id=?", u["id"])["points"]
    rank = user_rank(u["id"], pts)
    n = one("SELECT COUNT(*) c FROM results WHERE user_id=?", u["id"])["c"]
    return {"quizzes": [dict(r) for r in rows], "stories": [dict(r) for r in st], "admin": u["id"] == ADMIN, "need": [],
            "hour": hour_info(u), "me": {"id": u["id"], "name": u["name"], "points": pts, "rank": rank, "n": n,
                                         "premium": u["premium"], "can": u["can"]}}

@app.get("/api/home")
async def home(u=Depends(auth)):
    need = await missing(u["id"])
    if need:
        return {"need": need, "quizzes": [], "stories": [], "admin": False, "hour": {"lim": 0, "used": 0, "wait": 0},
                "me": {"id": u["id"], "name": u["name"], "points": 0, "rank": 0, "n": 0, "premium": 0, "can": 0}}
    await count_referral(u["id"])
    if not has_access(u["id"], u["premium"]):
        return {"need": [], "lock": ref_info(u["id"]), "quizzes": [], "stories": [], "admin": False, "hour": {"lim": 0, "used": 0, "wait": 0},
                "me": {"id": u["id"], "name": u["name"], "points": 0, "rank": 0, "n": 0, "premium": 0, "can": 0}}
    return await run_in_threadpool(home_data, u)

@app.post("/api/quiz/{qid}/start")
def start(qid: int, u=Depends(authg)):
    z = one("SELECT secs, closes FROM quizzes WHERE id=?", qid)
    rows = list(q("SELECT id, text, img, opts FROM questions WHERE quiz_id=?", qid))
    if not z or not rows: raise HTTPException(404, "Quiz topilmadi")
    if z["closes"] and z["closes"] < time.time(): raise HTTPException(410, "Quiz muddati tugagan")
    if u["id"] != ADMIN and one("SELECT 1 FROM quiz_blocks WHERE quiz_id=? AND user_id=?", qid, u["id"]):
        raise HTTPException(403, "Siz bu quizga kira olmaysiz")
    if one("SELECT 1 FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid):
        log(u["id"], qid, "reentry")
        raise HTTPException(409, "Siz bu quizda allaqachon qatnashgansiz")
    h = hour_info(u)
    if h["used"] >= h["lim"]:
        raise HTTPException(429, f"Soatiga {h['lim']} ta quiz ishlash mumkin. Keyingisiga {h['wait'] // 60 + 1} daqiqa qoldi."
                                 + ("" if u["premium"] else f" Premiumda soatiga {LIM_HOUR[1]} ta."))
    if run("INSERT INTO attempts VALUES(?,?,?) ON CONFLICT DO NOTHING", u["id"], qid, time.time()).rowcount == 0:
        raise HTTPException(409, "Siz bu quizda allaqachon qatnashgansiz")
    log(u["id"], qid, "start")
    random.shuffle(rows)
    out = []
    for r in rows:
        o = json.loads(r["opts"]); random.shuffle(o)
        out.append({"id": r["id"], "q": r["text"], "img": r["img"], "o": o})
    lim = HELP_LIM[int(bool(u["premium"] or u["id"] == ADMIN))]
    return {"sec": z["secs"] or 30, "questions": out, "helps": {k: lim for k in HELP_KINDS}}

class Help(BaseModel):
    question: int
    kind: str

@app.post("/api/quiz/{qid}/help")
def use_help(qid: int, h: Help, u=Depends(authsub)):
    if h.kind not in HELP_KINDS: raise HTTPException(400, "Noto‘g‘ri yordam turi")
    lim = HELP_LIM[int(bool(u["premium"] or u["id"] == ADMIN))]
    with LOCK:   # ikki marta tez bosilganda limitdan oshib ketmasligi uchun
        if not one("SELECT 1 FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid) or \
                one("SELECT 1 FROM results WHERE user_id=? AND quiz_id=?", u["id"], qid):
            raise HTTPException(409, "Quiz faol emas")
        r = one("SELECT opts, ans FROM questions WHERE id=? AND quiz_id=?", h.question, qid)
        if not r: raise HTTPException(404, "Savol topilmadi")
        if one("SELECT COUNT(*) c FROM helps WHERE user_id=? AND quiz_id=? AND kind=?", u["id"], qid, h.kind)["c"] >= lim:
            raise HTTPException(429, "Bu yordam tugagan")
        used = [x["kind"] for x in q("SELECT kind FROM helps WHERE user_id=? AND quiz_id=? AND question_id=?", u["id"], qid, h.question)]
        if h.kind != "skip" and ("half" in used or "one" in used):
            raise HTTPException(409, "Bu savolda variant allaqachon olib tashlangan")
        if h.kind in used: raise HTTPException(409, "Bu yordam ishlatilgan")
        run("INSERT INTO helps(user_id,quiz_id,question_id,kind) VALUES(?,?,?,?)", u["id"], qid, h.question, h.kind)
    opts = json.loads(r["opts"])
    wrong = [o for i, o in enumerate(opts) if i != r["ans"]]
    return {"hide": random.sample(wrong, {"half": 2, "one": 1, "skip": 0}[h.kind])}

class Fin(BaseModel):
    answers: dict[str, str] = {}
    left: bool = False
    at: int = 0

@app.post("/api/quiz/{qid}/finish")
def finish(qid: int, f: Fin, u=Depends(authsub)):
    a = one("SELECT started FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid)
    if not a or one("SELECT 1 FROM results WHERE user_id=? AND quiz_id=?", u["id"], qid):
        raise HTTPException(409, "Quiz allaqachon yakunlangan")
    score, review = 0, []
    rows = q("SELECT id, text, opts, ans FROM questions WHERE quiz_id=? ORDER BY id", qid)
    skipped = {x["question_id"] for x in q("SELECT question_id FROM helps WHERE user_id=? AND quiz_id=? AND kind='skip'", u["id"], qid)}
    for r in rows:
        right = json.loads(r["opts"])[r["ans"]]
        mine = "" if r["id"] in skipped else f.answers.get(str(r["id"]), "")
        if mine == right: score += 1
        else: review.append({"q": r["text"], "mine": mine, "right": right, "skip": r["id"] in skipped})
    z = one("SELECT secs FROM quizzes WHERE id=?", qid)
    elapsed = time.time() - a["started"]
    if not f.left and elapsed > len(rows) * ((z["secs"] if z else 30) or 30) + 45: score = 0   # vaqtdan ancha kech
    secs = round(elapsed)
    run("INSERT INTO results(user_id,quiz_id,score,total,secs,created) VALUES(?,?,?,?,?,?)",
        u["id"], qid, score, len(rows), secs, time.time())
    run("UPDATE users SET points=points+? WHERE id=?", score, u["id"])
    if f.left: log(u["id"], qid, "left", str(f.at + 1))
    else: log(u["id"], qid, "finish", f"{score}/{len(rows)}")
    return {"score": score, "total": len(rows), "secs": secs, "review": review}

@app.get("/api/quiz/{qid}/top")
def top(qid: int, n: int = 10, u=Depends(authg)):
    rows = q("""SELECT us.id, us.name, us.premium_until pu, r.score, r.total, r.secs FROM results r JOIN users us ON us.id=r.user_id
                WHERE r.quiz_id=? AND COALESCE(us.blocked,0)=0 AND us.id<>?
                ORDER BY r.score DESC, r.secs LIMIT ?""", qid, hidden_admin(), min(max(n, 1), 50))
    return with_prem(rows)

class Q(BaseModel):
    q: str
    o: list[str]
    a: int
    img: str = ""

class NewQuiz(BaseModel):
    title: str
    qs: list[Q]
    secs: int = 30
    hours: int = 0
    blocked: list[int] | None = None   # faqat admin: shu quizdan bloklangan ID lar

def check(b, u):
    prem = u["premium"] or u["id"] == ADMIN
    if not b.title.strip() or not b.qs: raise HTTPException(400, "Nom va kamida bitta savol kerak")
    if b.secs not in (TIMES_PREM if prem else TIMES): raise HTTPException(400, "Savol vaqti noto‘g‘ri")
    if b.hours and (not prem or not 1 <= b.hours <= 720): raise HTTPException(403, "Quiz muddatini belgilash faqat premium uchun")
    if len(b.qs) > (PREM_MAX if prem else FREE_MAX):
        raise HTTPException(403, f"Bepul rejimda {FREE_MAX} tagacha savol. Premium oling.")
    for x in b.qs:
        o = [t.strip().lower() for t in x.o]
        if len(o) != 4 or not 0 <= x.a < 4 or not x.q.strip() or "" in o or len(set(o)) < 4:
            raise HTTPException(400, "Har bir savolga 4 ta turli variant yozing")
        if x.img and (not prem or not (x.img.startswith("https://") or x.img.startswith("/img/"))):
            raise HTTPException(403, "Rasm faqat premium foydalanuvchilar uchun")

def put_questions(qid, b):
    for x in b.qs:
        run("INSERT INTO questions(quiz_id,text,img,opts,ans) VALUES(?,?,?,?,?)",
            qid, x.q.strip()[:300], x.img, json.dumps([o.strip()[:100] for o in x.o]), x.a)

def put_blocks(qid, ids):
    run("DELETE FROM quiz_blocks WHERE quiz_id=?", qid)
    for i in sorted(set(ids))[:500]:
        if 0 < i < 10 ** 18:
            run("INSERT INTO quiz_blocks(quiz_id,user_id) VALUES(?,?) ON CONFLICT DO NOTHING", qid, i)

def own(qid, u):
    o = one("SELECT owner, title, secs, closes FROM quizzes WHERE id=?", qid)
    if not o or (o["owner"] != u["id"] and u["id"] != ADMIN): raise HTTPException(403, "Ruxsat yo‘q")
    return o

@app.post("/api/quiz")
def create(b: NewQuiz, u=Depends(authg)):
    if not u["can"]: raise HTTPException(403, "Quiz yaratish uchun admin ruxsati kerak")
    check(b, u)
    if not (u["premium"] or u["id"] == ADMIN):
        if one("SELECT COUNT(*) c FROM quizzes WHERE owner=? AND created>?", u["id"], time.time() - 86400)["c"] >= FREE_DAILY_CREATE:
            raise HTTPException(429, f"Bepul rejimda kuniga {FREE_DAILY_CREATE} ta quiz yaratish mumkin. Premium oling.")
    qid = ins("INSERT INTO quizzes(owner,title,official,created,secs,closes) VALUES(?,?,?,?,?,?)",
              u["id"], b.title.strip()[:80], int(u["id"] == ADMIN), time.time(), b.secs,
              time.time() + b.hours * 3600 if b.hours else 0)
    put_questions(qid, b)
    if u["id"] == ADMIN and b.blocked is not None: put_blocks(qid, b.blocked)
    return {"id": qid}

@app.get("/api/quiz/{qid}/full")
def full(qid: int, u=Depends(authg)):
    o = own(qid, u)
    rows = q("SELECT text, img, opts, ans FROM questions WHERE quiz_id=? ORDER BY id", qid)
    return {"title": o["title"], "secs": o["secs"] or 30,
            "blocked": [r["user_id"] for r in q("SELECT user_id FROM quiz_blocks WHERE quiz_id=?", qid)] if u["id"] == ADMIN else [],
            "hours": int(((o["closes"] or 0) - time.time()) // 3600) + 1 if (o["closes"] or 0) > time.time() else 0, "locked": bool(one("SELECT 1 FROM attempts WHERE quiz_id=?", qid)),
            "qs": [{"q": r["text"], "img": r["img"], "o": json.loads(r["opts"]), "a": r["ans"]} for r in rows]}

@app.post("/api/quiz/{qid}/update")
def update(qid: int, b: NewQuiz, u=Depends(authg)):
    own(qid, u)
    if not u["can"]: raise HTTPException(403, "Quiz yaratish uchun admin ruxsati kerak")
    if u["id"] != ADMIN and one("SELECT 1 FROM attempts WHERE quiz_id=?", qid):
        raise HTTPException(409, "Qatnashchilar bor, tahrirlab bo‘lmaydi")
    check(b, u)
    run("UPDATE quizzes SET title=?, secs=?, closes=? WHERE id=?", b.title.strip()[:80], b.secs,
        time.time() + b.hours * 3600 if b.hours else 0, qid)
    run("DELETE FROM questions WHERE quiz_id=?", qid)
    put_questions(qid, b)
    if u["id"] == ADMIN and b.blocked is not None: put_blocks(qid, b.blocked)
    return {"ok": 1}

class Blocks(BaseModel):
    ids: list[int]

@app.post("/api/quiz/{qid}/blocks")
def set_blocks(qid: int, b: Blocks, u=Depends(authg)):
    """Savollarga tegmasdan, faqat bloklangan ID larni saqlaydi."""
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    own(qid, u)
    put_blocks(qid, b.ids)
    return {"ok": 1}

@app.post("/api/quiz/{qid}/delete")
def delete(qid: int, u=Depends(authg)):
    own(qid, u)
    for t in ("questions", "results", "attempts", "events", "quiz_blocks", "helps"): run(f"DELETE FROM {t} WHERE quiz_id=?", qid)
    run("DELETE FROM quizzes WHERE id=?", qid)
    return {"ok": 1}

@app.post("/api/quiz/{qid}/official")
def official(qid: int, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    run("UPDATE quizzes SET official=1-official WHERE id=?", qid)
    return {"ok": 1}

@app.get("/api/mine")
def mine(u=Depends(authg)):
    rows = q("""SELECT id, title, (SELECT COUNT(*) FROM results WHERE quiz_id=quizzes.id) players
                FROM quizzes WHERE owner=? ORDER BY id DESC""", u["id"])
    return [dict(r) for r in rows]

# ---------- Profil, reyting ----------
@app.get("/api/profile")
def profile(u=Depends(authg)):
    sweep(u["id"])
    me = one("SELECT points, premium_until FROM users WHERE id=?", u["id"])
    rank = user_rank(u["id"], me["points"])
    rs = q("""SELECT qz.title, r.score, r.total, r.secs,
        (SELECT COUNT(*)+1 FROM results x JOIN users xu ON xu.id=x.user_id WHERE x.quiz_id=r.quiz_id
         AND COALESCE(xu.blocked,0)=0 AND xu.id<>?
         AND (x.score>r.score OR (x.score=r.score AND x.secs<r.secs))) place
        FROM results r JOIN quizzes qz ON qz.id=r.quiz_id WHERE r.user_id=? ORDER BY r.created DESC""", hidden_admin(), u["id"])
    return {"id": u["id"], "name": u["name"], "premium": is_prem(me["premium_until"]), "until": me["premium_until"] or 0,
            "points": me["points"], "rank": rank, "can": u["can"], "plans": PLANS, "admin": ADMIN_USERNAME,
            "results": [dict(r) for r in rs]}

@app.get("/api/leaderboard")
def leaderboard(kind: str = "all", u=Depends(authg)):
    hid = hidden_admin()
    if kind in ("week", "month"):
        days = 7 if kind == "week" else 30
        rows = q("""SELECT us.id, us.name, us.premium_until pu, CAST(SUM(r.score) AS INTEGER) points, COUNT(*) n FROM results r
                    JOIN users us ON us.id=r.user_id WHERE r.created>? AND COALESCE(us.blocked,0)=0 AND us.id<>?
                    GROUP BY us.id, us.name, us.premium_until
                    ORDER BY points DESC LIMIT 20""", time.time() - days * 86400, hid)
    elif kind == "official":
        rows = q("""SELECT us.id, us.name, us.premium_until pu, CAST(SUM(r.score) AS INTEGER) points, COUNT(*) n FROM results r
                    JOIN users us ON us.id=r.user_id JOIN quizzes z ON z.id=r.quiz_id
                    WHERE z.official=1 AND COALESCE(us.blocked,0)=0 AND us.id<>?
                    GROUP BY us.id, us.name, us.premium_until ORDER BY points DESC LIMIT 20""", hid)
    else:
        rows = q("""SELECT id, name, premium_until pu, points, (SELECT COUNT(*) FROM results WHERE user_id=users.id) n
                    FROM users WHERE points>0 AND COALESCE(blocked,0)=0 AND id<>? ORDER BY points DESC LIMIT 20""", hid)
    return with_prem(rows)

@app.get("/api/ref")
def my_ref(u=Depends(authsub)):
    return ref_info(u["id"])

@app.get("/api/ref/top")
def ref_top(period: str = "all", u=Depends(authsub)):
    days = {"day": 1, "week": 7, "month": 30}.get(period)
    since = time.time() - days * 86400 if days else 0
    rows = q("""SELECT us.id, us.name, us.premium_until pu, COUNT(*) c FROM referrals r
                JOIN users us ON us.id=r.inviter JOIN users i ON i.id=r.invitee
                WHERE r.counted>? AND COALESCE(us.blocked,0)=0 AND COALESCE(i.blocked,0)=0 AND us.id<>?
                GROUP BY us.id, us.name, us.premium_until ORDER BY c DESC, MAX(r.counted) LIMIT 20""", since, hidden_admin())
    return with_prem(rows)

# ---------- To'lov (Telegram Stars) ----------
class Plan(BaseModel):
    months: int

@app.post("/api/premium/invoice")
async def invoice(b: Plan, u=Depends(authg)):
    p = next((x for x in PLANS if x["months"] == b.months), None)
    if not p: raise HTTPException(400, "Tarif topilmadi")
    link = await bot.create_invoice_link(
        title=f"Premium, {p['months']} oy", description="Cheklovsiz quizlar, 100 tagacha savol, rasm yuklash",
        payload=f"premium:{p['months']}", provider_token="", currency="XTR",
        prices=[LabeledPrice(label=f"Premium {p['months']} oy", amount=p["stars"])])
    return {"link": link}

# ---------- Admin ----------
class St(BaseModel):
    text: str
    img: str = ""

@app.post("/api/story")
def story(b: St, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if b.img and not (b.img.startswith("https://") or b.img.startswith("/img/")):
        raise HTTPException(400, "Rasm noto‘g‘ri")
    run("INSERT INTO stories(text,img,created) VALUES(?,?,?)", b.text.strip()[:200], b.img, time.time())
    return {"ok": 1}

@app.post("/api/story/{sid}/update")
def story_update(sid: int, b: St, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if b.img and not (b.img.startswith("https://") or b.img.startswith("/img/")):
        raise HTTPException(400, "Rasm noto‘g‘ri")
    run("UPDATE stories SET text=?, img=? WHERE id=?", b.text.strip()[:200], b.img, sid)
    return {"ok": 1}

@app.post("/api/story/{sid}/delete")
def story_delete(sid: int, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    run("DELETE FROM stories WHERE id=?", sid)
    return {"ok": 1}

_req = {}

@app.post("/api/request-create")
async def request_create(u=Depends(authg)):
    if u["can"]: return {"ok": 1}
    if time.time() - _req.get(u["id"], 0) < 600: raise HTTPException(429, "So‘rov yaqinda yuborilgan. Admin javobini kuting.")
    _req[u["id"]] = time.time()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Ruxsat berish", callback_data=f"allow:{u['id']}")]])
    await bot.send_message(ADMIN, f"✍️ {u['name']} ({u['id']}) quiz yaratishga ruxsat so‘rayapti.", reply_markup=kb)
    return {"ok": 1}

class Cr(BaseModel):
    id: int
    on: int = 1

@app.post("/api/admin/creator")
async def set_creator(b: Cr, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if not one("SELECT 1 FROM users WHERE id=?", b.id): raise HTTPException(404, "Foydalanuvchi topilmadi")
    run("UPDATE users SET can_create=? WHERE id=?", int(bool(b.on)), b.id)
    if b.on: await tell(b.id, "✅ Admin sizga quiz yaratish uchun ruxsat berdi.")
    return {"ok": 1}

@app.get("/api/admin")
def admin(u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    c = lambda t: one(f"SELECT COUNT(*) c FROM {t}")["c"]
    return {"users": c("users"), "quizzes": c("quizzes"), "results": c("results"),
            "premium": one("SELECT COUNT(*) c FROM users WHERE premium_until>?", time.time())["c"],
            "channels": [r["title"] or r["chat"] for r in q("SELECT chat, title FROM channels")],
            "vip_link": f"https://t.me/{BOT_USERNAME}?start=vip_{vip_code()}", "hide_admin": int(bool(hidden_admin()))}

@app.get("/api/admin/events")
def events(u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    rows = q("""SELECT e.kind, e.info, e.ts, us.name, z.title FROM events e
                LEFT JOIN users us ON us.id=e.user_id LEFT JOIN quizzes z ON z.id=e.quiz_id
                ORDER BY e.id DESC LIMIT 40""")
    return [dict(r) for r in rows]

@app.get("/api/admin/users")
def users(s: str = "", u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    s = s.strip()
    uid = int(s) if s.isdecimal() and len(s) < 19 else 0   # raqam yozilsa ID bo'yicha ham qidiriladi
    rows = q("""SELECT id, name, premium_until, points, can_create, blocked, free_access, vip FROM users
                WHERE LOWER(name) LIKE LOWER(?) OR id=? ORDER BY id DESC LIMIT 30""", f"%{s}%", uid)
    return [{"id": r["id"], "name": r["name"], "points": r["points"], "until": r["premium_until"] or 0,
             "premium": is_prem(r["premium_until"]), "can": int(bool(r["can_create"])),
             "blocked": int(bool(r["blocked"])), "free": int(bool(r["free_access"] or r["vip"])),
             "refs": ref_count(r["id"])} for r in rows]

class Sw(BaseModel):
    id: int = 0
    on: int = 1

def need_user(uid):
    if not one("SELECT 1 FROM users WHERE id=?", uid): raise HTTPException(404, "Foydalanuvchi topilmadi")

@app.post("/api/admin/block")
async def set_block(b: Sw, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if b.id == ADMIN: raise HTTPException(400, "Adminni bloklab bo‘lmaydi")
    need_user(b.id)
    run("UPDATE users SET blocked=? WHERE id=?", int(bool(b.on)), b.id)
    await tell(b.id, "⛔ Siz admin tomonidan bloklandingiz." if b.on else "✅ Siz blokdan chiqarildingiz.")
    return {"ok": 1}

@app.post("/api/admin/access")
async def set_access(b: Sw, u=Depends(authg)):
    """Referalsiz ruxsat berish yoki olish (olinganda maxsus havola imtiyozi ham bekor bo'ladi)."""
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    need_user(b.id)
    if b.on: run("UPDATE users SET free_access=1 WHERE id=?", b.id)
    else: run("UPDATE users SET free_access=0, vip=0 WHERE id=?", b.id)
    return {"ok": 1}

@app.post("/api/admin/hide")
def set_hide(b: Sw, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    kv_set("hide_admin", "1" if b.on else "0")
    return {"ok": 1}

@app.post("/api/admin/vip")
def new_vip(u=Depends(authg)):
    """Yangi maxsus havola: eskisi ishlamay qoladi, avval kirganlar imtiyozi saqlanadi."""
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    kv_set("vip", secrets.token_urlsafe(9))
    return {"ok": 1}

class Pr(BaseModel):
    id: int
    months: int = 1

@app.post("/api/admin/premium")
async def set_premium(b: Pr, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if not grant(b.id, b.months): raise HTTPException(404, "Foydalanuvchi topilmadi")
    if b.months > 0: await tell(b.id, f"💎 Premium faollashdi: {b.months} oy. Rahmat!")
    return {"ok": 1}
