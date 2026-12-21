import os, json, time, hmac, hashlib, sqlite3, asyncio
from urllib.parse import parse_qsl
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Depends
from fastapi.responses import FileResponse
from pydantic import BaseModel
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo, MenuButtonWebApp

TOKEN = os.environ["BOT_TOKEN"]
URL = os.environ["WEBAPP_URL"]
ADMIN = int(os.environ["ADMIN_ID"])
FREE_MAX, PREM_MAX, SEC_PER_Q = 20, 100, 30

db = sqlite3.connect(os.getenv("DB_PATH", "quiz.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, premium INTEGER DEFAULT 0, points INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS quizzes(id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, title TEXT, official INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS questions(id INTEGER PRIMARY KEY AUTOINCREMENT, quiz_id INTEGER, text TEXT, img TEXT, opts TEXT, ans INTEGER);
CREATE TABLE IF NOT EXISTS attempts(user_id INTEGER, quiz_id INTEGER, started REAL, PRIMARY KEY(user_id, quiz_id));
CREATE TABLE IF NOT EXISTS results(user_id INTEGER, quiz_id INTEGER, score INTEGER, total INTEGER, secs REAL, PRIMARY KEY(user_id, quiz_id));
CREATE TABLE IF NOT EXISTS channels(chat TEXT PRIMARY KEY, title TEXT);
CREATE TABLE IF NOT EXISTS stories(id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, img TEXT, created REAL);
""")

try: db.execute("ALTER TABLE results ADD COLUMN created REAL DEFAULT 0")
except Exception: pass

def q(sql, *a): return db.execute(sql, a).fetchall()
def one(sql, *a): return db.execute(sql, a).fetchone()
def run(sql, *a):
    c = db.execute(sql, a); db.commit(); return c

# ---------- Telegram initData tekshiruvi ----------
async def auth(x_init: str = Header("")):
    d = dict(parse_qsl(x_init, keep_blank_values=True))
    h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not h or not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h):
        raise HTTPException(401, "Ilovani Telegram ichidan oching")
    u = json.loads(d["user"])
    name = (u.get("first_name", "") + " " + u.get("last_name", "")).strip() or "Foydalanuvchi"
    run("INSERT INTO users(id,name) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name", u["id"], name)
    r = one("SELECT premium FROM users WHERE id=?", u["id"])
    return {"id": u["id"], "name": name, "premium": r["premium"]}

def sweep(uid):
    # yarim qolib ketgan (ilova o'chib qolgan) urinishlarni 0 ball bilan yopish
    for r in q("""SELECT a.quiz_id, a.started, (SELECT COUNT(*) FROM questions WHERE quiz_id=a.quiz_id) n
                  FROM attempts a WHERE a.user_id=? AND NOT EXISTS
                  (SELECT 1 FROM results WHERE user_id=a.user_id AND quiz_id=a.quiz_id)""", uid):
        if time.time() - r["started"] > r["n"] * SEC_PER_Q + 30:
            run("INSERT OR IGNORE INTO results(user_id,quiz_id,score,total,secs,created) VALUES(?,?,0,?,?,?)", uid, r["quiz_id"], r["n"], r["n"] * SEC_PER_Q, time.time())

# ---------- Bot ----------
bot = Bot(TOKEN)
dp = Dispatcher()

@dp.message(Command("start"))
async def start_cmd(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Quizlarni ochish", web_app=WebAppInfo(url=URL))]])
    await m.answer("Quiz botga xush kelibsiz! Quizlarda qatnashing, reytingda ko‘tariling.", reply_markup=kb)

@dp.message(Command("premium"))
async def premium_cmd(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    try:
        p = (command.args or "").split()
        run("UPDATE users SET premium=? WHERE id=?", 0 if p[1:] == ["0"] else 1, int(p[0]))
        await m.answer("Tayyor.")
    except Exception:
        await m.answer("Format: /premium ID  yoki  /premium ID 0 (o‘chirish)")

joined = {}

async def missing(uid):
    """Foydalanuvchi obuna bo'lmagan majburiy kanallar ro'yxati."""
    if uid == ADMIN: return []
    out = []
    for c in q("SELECT chat, title FROM channels"):
        if joined.get((uid, c["chat"]), 0) > time.time() - 120: continue
        try:
            m = await bot.get_chat_member(c["chat"], uid)
            ok = m.status in ("member", "administrator", "creator")
        except Exception:
            ok = True  # tekshirib bo'lmasa (masalan bot admin emas), foydalanuvchini to'smaymiz
        if ok: joined[(uid, c["chat"])] = time.time()
        else: out.append({"chat": c["chat"], "title": c["title"], "url": "https://t.me/" + c["chat"].lstrip("@")})
    return out

@dp.message(Command("addchannel"))
async def addch(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    ch = (command.args or "").strip()
    if not ch.startswith("@"): return await m.answer("Format: /addchannel @kanal_username")
    try:
        chat = await bot.get_chat(ch)
        me = await bot.get_chat_member(ch, bot.id)
        if me.status not in ("administrator", "creator"):
            return await m.answer("Avval botni shu kanalga admin qiling, keyin qayta yozing.")
    except Exception:
        return await m.answer("Kanal topilmadi yoki bot kanalda yo‘q.")
    run("INSERT OR REPLACE INTO channels VALUES(?,?)", ch, chat.title)
    await m.answer(f"Qo‘shildi: {chat.title}")

@dp.message(Command("delchannel"))
async def delch(m: Message, command: CommandObject):
    if m.from_user.id != ADMIN: return
    run("DELETE FROM channels WHERE chat=?", (command.args or "").strip())
    await m.answer("O‘chirildi.")

@dp.message(Command("channels"))
async def listch(m: Message):
    if m.from_user.id != ADMIN: return
    await m.answer("\n".join(r["chat"] for r in q("SELECT chat FROM channels")) or "Majburiy kanal yo‘q.")

@asynccontextmanager
async def lifespan(app):
    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Ochish", web_app=WebAppInfo(url=URL)))
    task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    yield
    task.cancel()

app = FastAPI(lifespan=lifespan)

@app.get("/")
async def index(): return FileResponse("index.html")

# ---------- API ----------
@app.get("/api/home")
async def home(u=Depends(auth)):
    sweep(u["id"])
    rows = q("""SELECT q.id, q.title, q.official, us.name author,
        (SELECT COUNT(*) FROM questions WHERE quiz_id=q.id) n,
        (SELECT COUNT(*) FROM results WHERE quiz_id=q.id) players,
        (SELECT 1 FROM attempts WHERE quiz_id=q.id AND user_id=?) done
        FROM quizzes q LEFT JOIN users us ON us.id=q.owner ORDER BY q.id DESC LIMIT 100""", u["id"])
    st = q("SELECT text, img FROM stories ORDER BY id DESC LIMIT 15")
    return {"quizzes": [dict(r) for r in rows], "stories": [dict(r) for r in st], "admin": u["id"] == ADMIN, "need": await missing(u["id"])}

@app.post("/api/quiz/{qid}/start")
async def start(qid: int, u=Depends(auth)):
    if await missing(u["id"]): raise HTTPException(403, "Avval majburiy kanallarga obuna bo‘ling")
    qs = q("SELECT text, img, opts FROM questions WHERE quiz_id=? ORDER BY id", qid)
    if not qs: raise HTTPException(404, "Quiz topilmadi")
    if one("SELECT 1 FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid):
        raise HTTPException(409, "Siz bu quizda allaqachon qatnashgansiz")
    run("INSERT INTO attempts VALUES(?,?,?)", u["id"], qid, time.time())
    return {"sec": SEC_PER_Q, "questions": [{"q": r["text"], "img": r["img"], "o": json.loads(r["opts"])} for r in qs]}

class Fin(BaseModel):
    answers: list[int]

@app.post("/api/quiz/{qid}/finish")
async def finish(qid: int, f: Fin, u=Depends(auth)):
    a = one("SELECT started FROM attempts WHERE user_id=? AND quiz_id=?", u["id"], qid)
    if not a or one("SELECT 1 FROM results WHERE user_id=? AND quiz_id=?", u["id"], qid):
        raise HTTPException(409, "Quiz allaqachon yakunlangan")
    keys = [r["ans"] for r in q("SELECT ans FROM questions WHERE quiz_id=? ORDER BY id", qid)]
    ans = (f.answers + [-1] * len(keys))[:len(keys)]
    score = sum(x == k for x, k in zip(ans, keys))
    secs = round(time.time() - a["started"])
    run("INSERT INTO results(user_id,quiz_id,score,total,secs,created) VALUES(?,?,?,?,?,?)", u["id"], qid, score, len(keys), secs, time.time())
    run("UPDATE users SET points=points+? WHERE id=?", score, u["id"])
    return {"score": score, "total": len(keys), "secs": secs}

@app.get("/api/profile")
async def profile(u=Depends(auth)):
    sweep(u["id"])
    me = one("SELECT points, premium FROM users WHERE id=?", u["id"])
    rank = one("SELECT COUNT(*)+1 c FROM users WHERE points>?", me["points"])["c"]
    rs = q("""SELECT qz.title, r.score, r.total, r.secs,
        (SELECT COUNT(*)+1 FROM results x WHERE x.quiz_id=r.quiz_id
         AND (x.score>r.score OR (x.score=r.score AND x.secs<r.secs))) place
        FROM results r JOIN quizzes qz ON qz.id=r.quiz_id WHERE r.user_id=? ORDER BY r.rowid DESC""", u["id"])
    return {"id": u["id"], "name": u["name"], "premium": me["premium"], "points": me["points"], "rank": rank, "results": [dict(r) for r in rs]}

@app.get("/api/leaderboard")
async def leaderboard(week: int = 0, u=Depends(auth)):
    if week:
        rows = q("""SELECT us.id, us.name, SUM(r.score) points, COUNT(*) n FROM results r JOIN users us ON us.id=r.user_id
                    WHERE r.created>? GROUP BY us.id ORDER BY points DESC LIMIT 20""", time.time() - 7 * 86400)
    else:
        rows = q("""SELECT id, name, points, (SELECT COUNT(*) FROM results WHERE user_id=users.id) n
                    FROM users WHERE points>0 ORDER BY points DESC LIMIT 20""")
    return [dict(r) for r in rows]

@app.get("/api/quiz/{qid}/top")
async def top(qid: int, u=Depends(auth)):
    rows = q("""SELECT us.name, r.score, r.total, r.secs FROM results r JOIN users us ON us.id=r.user_id
                WHERE r.quiz_id=? ORDER BY r.score DESC, r.secs LIMIT 10""", qid)
    return [dict(r) for r in rows]

@app.get("/api/mine")
async def mine(u=Depends(auth)):
    rows = q("""SELECT id, title, (SELECT COUNT(*) FROM results WHERE quiz_id=quizzes.id) players
                FROM quizzes WHERE owner=? ORDER BY id DESC""", u["id"])
    return [dict(r) for r in rows]

@app.post("/api/quiz/{qid}/delete")
async def delete(qid: int, u=Depends(auth)):
    o = one("SELECT owner FROM quizzes WHERE id=?", qid)
    if not o or (o["owner"] != u["id"] and u["id"] != ADMIN): raise HTTPException(403, "Ruxsat yo‘q")
    for t in ("questions", "results", "attempts"): run(f"DELETE FROM {t} WHERE quiz_id=?", qid)
    run("DELETE FROM quizzes WHERE id=?", qid)
    return {"ok": 1}

@app.get("/api/admin")
async def admin(u=Depends(auth)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    c = lambda t, w="1": one(f"SELECT COUNT(*) c FROM {t} WHERE {w}")["c"]
    return {"users": c("users"), "quizzes": c("quizzes"), "results": c("results"), "premium": c("users", "premium=1"),
            "channels": [r["chat"] for r in q("SELECT chat FROM channels")]}

@app.get("/api/admin/users")
async def users(s: str = "", u=Depends(auth)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    rows = q("SELECT id, name, premium, points FROM users WHERE name LIKE ? ORDER BY rowid DESC LIMIT 30", f"%{s}%")
    return [dict(r) for r in rows]

class Pr(BaseModel):
    id: int
    on: int = 1

@app.post("/api/admin/premium")
async def set_premium(b: Pr, u=Depends(auth)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if run("UPDATE users SET premium=? WHERE id=?", b.on, b.id).rowcount == 0:
        raise HTTPException(404, "Foydalanuvchi topilmadi (u botni ochgan bo‘lishi kerak)")
    return {"ok": 1}

class Q(BaseModel):
    q: str
    o: list[str]
    a: int
    img: str = ""

class NewQuiz(BaseModel):
    title: str
    qs: list[Q]

@app.post("/api/quiz")
async def create(b: NewQuiz, u=Depends(auth)):
    if await missing(u["id"]): raise HTTPException(403, "Avval majburiy kanallarga obuna bo‘ling")
    prem = u["premium"] or u["id"] == ADMIN
    if not b.title.strip() or not b.qs: raise HTTPException(400, "Nom va kamida bitta savol kerak")
    if len(b.qs) > (PREM_MAX if prem else FREE_MAX):
        raise HTTPException(403, f"Bepul rejimda {FREE_MAX} tagacha savol. Premium oling.")
    for x in b.qs:
        if len(x.o) != 4 or not 0 <= x.a < 4 or not x.q.strip() or not all(o.strip() for o in x.o):
            raise HTTPException(400, "Barcha savol va variantlarni to‘ldiring")
        if x.img and (not prem or not x.img.startswith("https://")):
            raise HTTPException(403, "Rasm faqat premium foydalanuvchilar uchun (https havola)")
    c = run("INSERT INTO quizzes(owner,title,official,created) VALUES(?,?,?,?)",
            u["id"], b.title.strip()[:80], int(u["id"] == ADMIN), time.time())
    for x in b.qs:
        run("INSERT INTO questions(quiz_id,text,img,opts,ans) VALUES(?,?,?,?,?)",
            c.lastrowid, x.q.strip()[:300], x.img, json.dumps([o.strip()[:100] for o in x.o]), x.a)
    return {"id": c.lastrowid}

class St(BaseModel):
    text: str
    img: str = ""

@app.post("/api/story")
async def story(b: St, u=Depends(auth)):
    if u["id"] != ADMIN: raise HTTPException(403, "Faqat admin")
    if b.img and not b.img.startswith("https://"): raise HTTPException(400, "Rasm https havola bo‘lishi kerak")
    run("INSERT INTO stories(text,img,created) VALUES(?,?,?)", b.text.strip()[:200], b.img, time.time())
    return {"ok": 1}
