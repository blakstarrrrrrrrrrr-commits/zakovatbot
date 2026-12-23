import os, json, time, hmac, hashlib, sqlite3, asyncio, base64, random, threading
from urllib.parse import parse_qsl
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
    "CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)"]:
    run(s)
for t, col in [("users", "premium_until DOUBLE PRECISION DEFAULT 0"), ("quizzes", "secs INTEGER DEFAULT 30"),
               ("quizzes", "closes DOUBLE PRECISION DEFAULT 0"), ("channels", "link TEXT DEFAULT ''"),
               ("results", "created DOUBLE PRECISION DEFAULT 0"), ("users", "can_create INTEGER DEFAULT 0")]:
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
    r = one("SELECT premium_until, can_create FROM users WHERE id=?", uid)
    if not r:
        run(up, uid, name); r = one("SELECT premium_until, can_create FROM users WHERE id=?", uid)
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

@dp.message(Command("start"))
async def start_cmd(m: Message):
    need = await missing(m.from_user.id)
    if need:
        return await m.answer("Botdan foydalanish uchun avval quyidagi kanallarga obuna bo‘ling, so‘ng «Tekshirish» tugmasini bosing:",
                              reply_markup=sub_kb(need))
    await m.answer("Quiz botga xush kelibsiz! Quizlarda qatnashing, reytingda ko‘tariling.", reply_markup=open_kb())

@dp.callback_query(F.data == "chk")
async def chk_cb(c: CallbackQuery):
    if await missing(c.from_user.id):
        return await c.answer("Hali barcha kanallarga obuna bo‘lmadingiz.", show_alert=True)
    await c.message.edit_text("✅ Rahmat! Endi botdan foydalanishingiz mumkin.", reply_markup=open_kb())
    await c.answer()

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

async def missing(uid):
    """Foydalanuvchi obuna bo'lmagan majburiy kanallar."""
    if uid == ADMIN: return []
    out = []
    for c in channels():
        if joined.get((uid, c["chat"]), 0) > time.time() - 120: continue
        try:
            cid = int(c["chat"]) if c["chat"].lstrip("-").isdigit() else c["chat"]
            m = await bot.get_chat_member(cid, uid)
            ok = m.status in ("member", "administrator", "creator")
        except Exception:
            ok = True  # tekshirib bo'lmasa foydalanuvchini to'smaymiz
        if ok: joined[(uid, c["chat"])] = time.time()
        else: out.append({"chat": c["chat"] if c["chat"].startswith("@") else c["title"], "title": c["title"],
                          "url": c["link"] or "https://t.me/" + c["chat"].lstrip("@")})
    return out

async def authg(u=Depends(auth)):
    """Majburiy kanallarga obuna bo'lmagan foydalanuvchi hech qanday amalni bajara olmaydi."""
    if await missing(u["id"]): raise HTTPException(403, "Avval majburiy kanallarga obuna bo‘ling")
    return u

@dp.my_chat_member()
async def on_member(ev: ChatMemberUpdated):
    """Bot kanalga admin qilinsa, kanal o'zi majburiy obunaga qo'shiladi; olib tashlansa, o'chadi."""
    c = ev.chat
    if c.type != "channel" or ev.from_user.id != ADMIN: return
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
        await tell(ADMIN, f"✅ «{c.title}» kanali majburiy obunaga qo‘shildi.")
    elif st in ("left", "kicked"):
        run("DELETE FROM channels WHERE chat=?", key); drop_chans()
        await tell(ADMIN, f"❌ «{c.title}» kanali majburiy obunadan chiqarildi.")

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
                            WHERE r.created>? GROUP BY us.id, us.name, us.premium_until ORDER BY p DESC LIMIT 3""", time.time() - 7 * 86400)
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

def home_data(u):
    sweep(u["id"])
    rows = q("""SELECT q.id, q.title, q.official, q.owner, q.secs, q.closes, us.name author,
        (SELECT COUNT(*) FROM questions WHERE quiz_id=q.id) n,
        (SELECT COUNT(*) FROM results WHERE quiz_id=q.id) players,
        (SELECT 1 FROM attempts WHERE quiz_id=q.id AND user_id=?) done
        FROM quizzes q LEFT JOIN users us ON us.id=q.owner ORDER BY q.id DESC LIMIT 100""", u["id"])
    st = q("SELECT id, text, img FROM stories ORDER BY id DESC LIMIT 15")
    pts = one("SELECT points FROM users WHERE id=?", u["id"])["points"]
    rank = one("SELECT COUNT(*)+1 c FROM users WHERE points>?", pts)["c"]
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
    return await run_in_threadpool(home_data, u)

@app.post("/api/quiz/{qid}/start")
def start(qid: int, u=Depends(authg)):
    z = one("SELECT secs, closes FROM quizzes WHERE id=?", qid)
    rows = list(q("SELECT id, text, img, opts FROM questions WHERE quiz_id=?", qid))
    if not z or not rows: raise HTTPException(404, "Quiz topilmadi")
    if z["closes"] and z["closes"] < time.time(): raise HTTPException(410, "Quiz muddati tugagan")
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
    return {"sec": z["secs"] or 30, "questions": out}

class Fin(BaseModel):
    answers: dict[str, str] = {}
    left: bool = False
    at: int = 0

@app.post("/api/quiz/{qid}/finish")
def finish(qid: int, f: Fin, u=Depends(authg)):
    a = one("SELECT started FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid)
    if not a or one("SELECT 1 FROM results WHERE user_id=? AND quiz_id=?", u["id"], qid):
        raise HTTPException(409, "Quiz allaqachon yakunlangan")
    score, review = 0, []
    rows = q("SELECT id, text, opts, ans FROM questions WHERE quiz_id=? ORDER BY id", qid)
    for r in rows:
        right = json.loads(r["opts"])[r["ans"]]
        mine = f.answers.get(str(r["id"]), "")
        if mine == right: score += 1
        else: review.append({"q": r["text"], "mine": mine, "right": right})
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
                WHERE r.quiz_id=? ORDER BY r.score DESC, r.secs LIMIT ?""", qid, min(max(n, 1), 50))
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
    return {"id": qid}

@app.get("/api/quiz/{qid}/full")
def full(qid: int, u=Depends(authg)):
    o = own(qid, u)
    rows = q("SELECT text, img, opts, ans FROM questions WHERE quiz_id=? ORDER BY id", qid)
    return {"title": o["title"], "secs": o["secs"] or 30,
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
    return {"ok": 1}

@app.post("/api/quiz/{qid}/delete")
def delete(qid: int, u=Depends(authg)):
    own(qid, u)
    for t in ("questions", "results", "attempts", "events"): run(f"DELETE FROM {t} WHERE quiz_id=?", qid)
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
    rank = one("SELECT COUNT(*)+1 c FROM users WHERE points>?", me["points"])["c"]
    rs = q("""SELECT qz.title, r.score, r.total, r.secs,
        (SELECT COUNT(*)+1 FROM results x WHERE x.quiz_id=r.quiz_id
         AND (x.score>r.score OR (x.score=r.score AND x.secs<r.secs))) place
        FROM results r JOIN quizzes qz ON qz.id=r.quiz_id WHERE r.user_id=? ORDER BY r.created DESC""", u["id"])
    return {"id": u["id"], "name": u["name"], "premium": is_prem(me["premium_until"]), "until": me["premium_until"] or 0,
            "points": me["points"], "rank": rank, "can": u["can"], "plans": PLANS, "admin": ADMIN_USERNAME,
            "results": [dict(r) for r in rs]}

@app.get("/api/leaderboard")
def leaderboard(kind: str = "all", u=Depends(authg)):
    if kind in ("week", "month"):
        days = 7 if kind == "week" else 30
        rows = q("""SELECT us.id, us.name, us.premium_until pu, CAST(SUM(r.score) AS INTEGER) points, COUNT(*) n FROM results r
                    JOIN users us ON us.id=r.user_id WHERE r.created>? GROUP BY us.id, us.name, us.premium_until
                    ORDER BY points DESC LIMIT 20""", time.time() - days * 86400)
    elif kind == "official":
        rows = q("""SELECT us.id, us.name, us.premium_until pu, CAST(SUM(r.score) AS INTEGER) points, COUNT(*) n FROM results r
                    JOIN users us ON us.id=r.user_id JOIN quizzes z ON z.id=r.quiz_id WHERE z.official=1
                    GROUP BY us.id, us.name, us.premium_until ORDER BY points DESC LIMIT 20""")
    else:
        rows = q("""SELECT id, name, premium_until pu, points, (SELECT COUNT(*) FROM results WHERE user_id=users.id) n
                    FROM users WHERE points>0 ORDER BY points DESC LIMIT 20""")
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
            "channels": [r["title"] or r["chat"] for r in q("SELECT chat, title FROM channels")]}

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
    rows = q("SELECT id, name, premium_until, points, can_create FROM users WHERE LOWER(name) LIKE LOWER(?) ORDER BY id DESC LIMIT 30", f"%{s}%")
    return [{"id": r["id"], "name": r["name"], "points": r["points"], "until": r["premium_until"] or 0,
             "premium": is_prem(r["premium_until"]), "can": int(bool(r["can_create"]))} for r in rows]

class Pr(BaseModel):
    id: int
    months: int = 1

@app.post("/api/admin/premium")
async def set_premium(b: Pr, u=Depends(authg)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if not grant(b.id, b.months): raise HTTPException(404, "Foydalanuvchi topilmadi")
    if b.months > 0: await tell(b.id, f"💎 Premium faollashdi: {b.months} oy. Rahmat!")
    return {"ok": 1}
