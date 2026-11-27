"""Telegram বট + মিনি অ্যাপ সার্ভার (শুধু Python standard library)"""
import hashlib, hmac, json, os, re, sqlite3, threading, time, urllib.request
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

BASE = os.path.dirname(os.path.abspath(__file__))

def load_env():
    path = os.path.join(BASE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())

load_env()
TOKEN = os.environ.get("BOT_TOKEN", "")
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
ENV_CHANNELS = [x.strip() for x in os.environ.get("CHANNELS", "").split(",") if x.strip()]  # শুধু প্রথমবার সিড করার জন্য (ঐচ্ছিক)

def detect_webapp_url():
    url = os.environ.get("WEBAPP_URL", "").strip()
    if not url:  # Railway নিজে থেকে লাইভ ডোমেইন দেয়
        dom = os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("RAILWAY_STATIC_URL") or ""
        url = dom.strip()
    if url and not url.startswith("http"):
        url = "https://" + url
    return url.rstrip("/")

WEBAPP_URL = detect_webapp_url()
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE, "data.db"))
SCALE = {"BDT": 100, "USDT": 1_000_000}
BOT_USERNAME = ""
BOT_ID = 0
LOCK = threading.RLock()
db = None

def init_db():
    global db
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, ref_by INTEGER,
      rewarded INTEGER DEFAULT 0, bdt INTEGER DEFAULT 0, usdt INTEGER DEFAULT 0, banned INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v INTEGER);
    CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY AUTOINCREMENT, home TEXT, away TEXT,
      kickoff INTEGER, points INTEGER, result TEXT);
    CREATE TABLE IF NOT EXISTS picks(user_id INTEGER, match_id INTEGER, pick TEXT,
      PRIMARY KEY(user_id, match_id));
    CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
      method TEXT, currency TEXT, amount INTEGER, account TEXT, status TEXT DEFAULT 'pending', created INTEGER);
    CREATE TABLE IF NOT EXISTS channels(chat_id TEXT PRIMARY KEY, title TEXT, url TEXT);
    """)
    for k, v in {"bonus_BDT": 500, "bonus_USDT": 0, "min_BDT": 5000, "min_USDT": 1_000_000}.items():
        db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    # আগের CHANNELS ভেরিয়েবল থাকলে একবারই ডাটাবেসে নেওয়া হবে
    if not db.execute("SELECT 1 FROM settings WHERE k='channels_seeded'").fetchone():
        for ch in ENV_CHANNELS:
            url = "" if re.fullmatch(r"-?\d+", ch) else "https://t.me/" + ch.lstrip("@")
            db.execute("INSERT OR IGNORE INTO channels VALUES(?,?,?)", (ch, ch, url))
        db.execute("INSERT INTO settings VALUES('channels_seeded',1)")
    db.commit()

def get_channels():
    with LOCK:
        return [dict(r) for r in db.execute("SELECT * FROM channels ORDER BY rowid")]

class Err(Exception):
    pass

def tg(method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=json.dumps(params).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=65) as r:
        return json.load(r)["result"]

def notify(chat_id, text, **kw):
    try:
        tg("sendMessage", chat_id=chat_id, text=text, **kw)
    except Exception as e:
        print("sendMessage failed:", e)

def is_joined(uid):
    for c in get_channels():
        ch = c["chat_id"]
        try:
            m = tg("getChatMember", chat_id=ch, user_id=uid)
        except Exception as e:
            print("getChatMember failed:", ch, e)
            return False
        if not (m["status"] in ("creator", "administrator", "member")
                or (m["status"] == "restricted" and m.get("is_member"))):
            return False
    return True

def settings():
    return {r["k"]: r["v"] for r in db.execute("SELECT * FROM settings")}

def to_units(value, cur):
    try:
        d = Decimal(str(value).strip())
        if not d.is_finite() or d < 0 or d > 10**9:
            raise Err("সঠিক পরিমাণ দিন")
        u = d * SCALE[cur]
        if u != int(u):
            raise Err("দশমিকের পরে অনেক বেশি সংখ্যা")
        return int(u)
    except InvalidOperation:
        raise Err("সঠিক পরিমাণ দিন")

def money(u, cur):
    s = format(Decimal(u) / SCALE[cur], "f")
    return s.rstrip("0").rstrip(".") if "." in s else s

def register(uid, name, ref=None):
    with LOCK, db:
        if db.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone():
            return
        if ref == uid or not db.execute("SELECT 1 FROM users WHERE id=?", (ref,)).fetchone():
            ref = None
        db.execute("INSERT INTO users(id,name,ref_by) VALUES(?,?,?)", (uid, name[:64], ref))

def reward_referrer(uid):
    """ইউজার চ্যানেলে জয়েন করার পর রেফারার একবারই বোনাস পাবে"""
    with LOCK, db:
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u or u["rewarded"] or not u["ref_by"] or u["banned"]:
            return
        s = settings()
        db.execute("UPDATE users SET rewarded=1 WHERE id=?", (uid,))
        db.execute("UPDATE users SET bdt=bdt+?, usdt=usdt+? WHERE id=?",
                   (s["bonus_BDT"], s["bonus_USDT"], u["ref_by"]))
    notify(u["ref_by"], f"🎉 নতুন রেফার! বোনাস: ৳{money(s['bonus_BDT'],'BDT')} ও {money(s['bonus_USDT'],'USDT')} USDT")

def check_init_data(raw):
    data = dict(parse_qsl(raw, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not TOKEN or not hmac.compare_digest(want.encode(), got.encode()):
        raise Err("টেলিগ্রাম থেকে অ্যাপটি খুলুন")
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        raise Err("সেশন শেষ, অ্যাপটি আবার খুলুন")
    return json.loads(data["user"])

# ---------- ইউজার API ----------
def state(uid):
    with LOCK:
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        s = settings()
        pts = """SELECT COALESCE(SUM(m.points),0) FROM picks p JOIN matches m
                 ON m.id=p.match_id AND m.result=p.pick WHERE p.user_id=?"""
        matches = [dict(r) for r in db.execute(
            """SELECT m.*, p.pick FROM matches m LEFT JOIN picks p ON p.match_id=m.id AND p.user_id=?
               ORDER BY m.result IS NOT NULL, m.kickoff""", (uid,))]
        board = [dict(r) for r in db.execute(
            """SELECT u.name, SUM(m.points) points FROM picks p
               JOIN matches m ON m.id=p.match_id AND m.result=p.pick
               JOIN users u ON u.id=p.user_id WHERE u.banned=0
               GROUP BY u.id ORDER BY points DESC LIMIT 20""")]
        history = [dict(r) for r in db.execute(
            "SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,))]
        for w in history:
            w["amount"] = money(w["amount"], w["currency"])
        out = {
            "balance": {"BDT": money(u["bdt"], "BDT"), "USDT": money(u["usdt"], "USDT")},
            "bonus": {c: money(s["bonus_" + c], c) for c in SCALE},
            "min": {c: money(s["min_" + c], c) for c in SCALE},
            "refs": db.execute("SELECT COUNT(*) FROM users WHERE ref_by=? AND rewarded=1", (uid,)).fetchone()[0],
            "link": f"https://t.me/{BOT_USERNAME}?start={uid}",
            "points": db.execute(pts, (uid,)).fetchone()[0],
            "matches": matches, "board": board, "history": history,
            "admin": uid in ADMINS, "now": int(time.time()),
        }
        if uid in ADMINS:
            pending = [dict(r) for r in db.execute(
                """SELECT w.*, u.name FROM withdrawals w JOIN users u ON u.id=w.user_id
                   WHERE status='pending' ORDER BY w.id LIMIT 100""")]
            for w in pending:
                w["amount"] = money(w["amount"], w["currency"])
            out["pending"] = pending
            out["total_users"] = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            out["channels"] = get_channels()
        return out

def predict(uid, d):
    if d["pick"] not in ("H", "D", "A"):
        raise Err("ভুল অপশন")
    with LOCK, db:
        m = db.execute("SELECT * FROM matches WHERE id=?", (int(d["match_id"]),)).fetchone()
        if not m or m["result"] or time.time() >= m["kickoff"]:
            raise Err("এই ম্যাচে আর অনুমান দেওয়া যাবে না")
        db.execute("INSERT OR REPLACE INTO picks VALUES(?,?,?)", (uid, m["id"], d["pick"]))

def withdraw(uid, d):
    method, account = d["method"], str(d["account"]).strip()
    rules = {"bkash": ("BDT", r"01[3-9]\d{8}"), "nagad": ("BDT", r"01[3-9]\d{8}"),
             "usdt_trc20": ("USDT", r"T[1-9A-HJ-NP-Za-km-z]{33}"),
             "usdt_bep20": ("USDT", r"0x[0-9a-fA-F]{40}")}
    if method not in rules:
        raise Err("ভুল পদ্ধতি")
    cur, pattern = rules[method]
    if not re.fullmatch(pattern, account, re.ASCII):
        raise Err("নম্বর/অ্যাড্রেস সঠিক নয়")
    amount, col = to_units(d["amount"], cur), cur.lower()
    with LOCK, db:
        if amount <= 0 or amount < settings()["min_" + cur]:
            raise Err("সর্বনিম্ন পরিমাণের চেয়ে কম")
        done = db.execute(f"UPDATE users SET {col}={col}-? WHERE id=? AND {col}>=?", (amount, uid, amount))
        if not done.rowcount:
            raise Err("পর্যাপ্ত ব্যালেন্স নেই")
        db.execute("INSERT INTO withdrawals(user_id,method,currency,amount,account,created) VALUES(?,?,?,?,?,?)",
                   (uid, method, cur, amount, account, int(time.time())))
    for a in ADMINS:
        notify(a, f"💸 নতুন উইথড্র: {money(amount,cur)} {cur} ({method}) ইউজার {uid}")

# ---------- অ্যাডমিন API ----------
def admin_settings(uid, d):
    values = {f"{k}_{c}": to_units(d[f"{k}_{c}"], c) for k in ("bonus", "min") for c in SCALE}
    with LOCK, db:
        for k, v in values.items():
            db.execute("UPDATE settings SET v=? WHERE k=?", (v, k))

def admin_add_match(uid, d):
    home, away = str(d["home"]).strip()[:40], str(d["away"]).strip()[:40]
    kickoff, points = int(d["kickoff"]), int(d["points"])
    if not home or not away or kickoff <= time.time() or not 1 <= points <= 100000:
        raise Err("দলের নাম, ভবিষ্যতের সময় ও পয়েন্ট দিন")
    with LOCK, db:
        db.execute("INSERT INTO matches(home,away,kickoff,points) VALUES(?,?,?,?)", (home, away, kickoff, points))

def admin_delete_match(uid, d):
    with LOCK, db:
        db.execute("DELETE FROM picks WHERE match_id=?", (int(d["match_id"]),))
        db.execute("DELETE FROM matches WHERE id=?", (int(d["match_id"]),))

def admin_result(uid, d):
    if d["result"] not in ("H", "D", "A"):
        raise Err("ভুল ফলাফল")
    with LOCK, db:
        done = db.execute("UPDATE matches SET result=? WHERE id=? AND kickoff<=?",
                          (d["result"], int(d["match_id"]), int(time.time())))
        if not done.rowcount:
            raise Err("খেলা শুরুর আগে ফলাফল দেওয়া যাবে না")

def admin_withdrawal(uid, d):
    status = "paid" if d["approve"] else "rejected"
    with LOCK, db:
        w = db.execute("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (int(d["id"]),)).fetchone()
        if not w:
            raise Err("রিকোয়েস্টটি আগেই প্রসেস হয়েছে")
        db.execute("UPDATE withdrawals SET status=? WHERE id=?", (status, w["id"]))
        if status == "rejected":
            col = w["currency"].lower()
            db.execute(f"UPDATE users SET {col}={col}+? WHERE id=?", (w["amount"], w["user_id"]))
    text = "✅ পেমেন্ট পাঠানো হয়েছে" if status == "paid" else "❌ বাতিল হয়েছে, ব্যালেন্স ফেরত দেওয়া হয়েছে"
    notify(w["user_id"], f"{text}: {money(w['amount'], w['currency'])} {w['currency']}")

def admin_ban(uid, d):
    with LOCK, db:
        if not db.execute("UPDATE users SET banned=? WHERE id=?", (int(bool(d["ban"])), int(d["user_id"]))).rowcount:
            raise Err("ইউজার পাওয়া যায়নি")

def admin_add_channel(uid, d):
    raw = str(d["channel"]).strip()
    raw = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", raw).split("?")[0].strip("/")
    if re.fullmatch(r"-?\d{5,20}", raw):
        chat_id = raw
    elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", raw):
        chat_id = "@" + raw.lstrip("@")
    else:
        raise Err("চ্যানেলের @username, t.me লিংক বা আইডি দিন")
    try:
        chat = tg("getChat", chat_id=chat_id)
    except Exception:
        raise Err("চ্যানেল পাওয়া যায়নি। বটকে আগে ওই চ্যানেলে অ্যাডমিন বানান")
    try:
        me = tg("getChatMember", chat_id=chat["id"], user_id=BOT_ID)
    except Exception:
        me = {}
    if me.get("status") not in ("administrator", "creator"):
        raise Err("বটকে ওই চ্যানেলে অ্যাডমিন বানান, তারপর আবার যোগ করুন")
    url = f"https://t.me/{chat['username']}" if chat.get("username") else ""
    if not url:
        try:
            url = tg("exportChatInviteLink", chat_id=chat["id"])
        except Exception:
            url = chat.get("invite_link", "")
    key = "@" + chat["username"] if chat.get("username") else str(chat["id"])
    with LOCK, db:
        db.execute("INSERT OR REPLACE INTO channels VALUES(?,?,?)", (key, chat.get("title", key)[:80], url))

def admin_remove_channel(uid, d):
    with LOCK, db:
        if not db.execute("DELETE FROM channels WHERE chat_id=?", (str(d["chat_id"]),)).rowcount:
            raise Err("চ্যানেল পাওয়া যায়নি")

ROUTES = {"state": None, "predict": predict, "withdraw": withdraw, "admin/settings": admin_settings,
          "admin/add_match": admin_add_match, "admin/delete_match": admin_delete_match,
          "admin/result": admin_result, "admin/withdrawal": admin_withdrawal, "admin/ban": admin_ban,
          "admin/add_channel": admin_add_channel, "admin/remove_channel": admin_remove_channel}

def api(route, init_data, body):
    user = check_init_data(init_data)
    uid = user["id"]
    if route not in ROUTES:
        raise Err("পাওয়া যায়নি")
    if route.startswith("admin/") and uid not in ADMINS:
        raise Err("অনুমতি নেই")
    register(uid, user.get("first_name", "User"))
    with LOCK:
        if db.execute("SELECT banned FROM users WHERE id=?", (uid,)).fetchone()[0] and uid not in ADMINS:
            raise Err("আপনার অ্যাকাউন্ট বন্ধ করা হয়েছে")
    if uid not in ADMINS:
        if not is_joined(uid):
            raise Err("আগে চ্যানেলগুলোতে জয়েন করুন, তারপর বটে /start দিন")
        reward_referrer(uid)
    if ROUTES[route]:
        try:
            ROUTES[route](uid, body)
        except (KeyError, ValueError, TypeError, OverflowError):
            raise Err("তথ্য সঠিক নয়")
    return state(uid)

class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.split("?")[0] != "/":
            return self.send(404, b"{}")
        page = os.path.join(BASE, "index.html")
        if not os.path.exists(page):
            page = os.path.join(BASE, "static", "index.html")
        with open(page, "rb") as f:
            self.send(200, f.read(), "text/html; charset=utf-8")

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if not 0 <= n <= 10000:
                raise Err("অনুরোধ অনেক বড়")
            body = json.loads(self.rfile.read(n) or b"{}")
            out, code = api(self.path.removeprefix("/api/"), self.headers.get("X-Init-Data", ""), body), 200
        except Err as e:
            out, code = {"error": str(e)}, 400
        except Exception as e:
            print("API error:", repr(e))
            out, code = {"error": "সার্ভারে সমস্যা হয়েছে"}, 500
        self.send(code, json.dumps(out).encode())

# ---------- বট ----------
def gate(uid, chat):
    if uid in ADMINS or is_joined(uid):
        reward_referrer(uid)
        notify(chat, "✅ স্বাগতম! নিচের বাটন থেকে অ্যাপ খুলুন।",
               reply_markup={"inline_keyboard": [[{"text": "🚀 অ্যাপ খুলুন", "web_app": {"url": WEBAPP_URL}}]]})
    else:
        rows = [[{"text": f"📢 {c['title']}", "url": c["url"]}]
                for c in get_channels() if c["url"]]
        rows.append([{"text": "✅ জয়েন করেছি", "callback_data": "check"}])
        notify(chat, "বট চালু করতে আগে নিচের চ্যানেলগুলোতে জয়েন করুন:", reply_markup={"inline_keyboard": rows})

def handle(update):
    msg, cb = update.get("message"), update.get("callback_query")
    if msg and msg["chat"]["type"] == "private" and msg.get("text", "").startswith("/start"):
        u, parts = msg["from"], msg["text"].split()
        ref = int(parts[1]) if len(parts) > 1 and re.fullmatch(r"\d{1,15}", parts[1]) else None
        register(u["id"], u.get("first_name", "User"), ref)
        gate(u["id"], msg["chat"]["id"])
    elif cb and cb.get("data") == "check":
        u = cb["from"]
        register(u["id"], u.get("first_name", "User"))
        tg("answerCallbackQuery", callback_query_id=cb["id"])
        gate(u["id"], u["id"])

def main():
    global BOT_USERNAME, BOT_ID
    if not (TOKEN and ADMINS):
        raise SystemExit("Variables-এ BOT_TOKEN ও ADMIN_IDS দিন")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("Railway-তে Settings > Networking থেকে Generate Domain করুন (WEBAPP_URL আলাদা দিতে হবে না)")
    init_db()
    me = tg("getMe")
    BOT_USERNAME, BOT_ID = me["username"], me["id"]
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"চলছে: @{BOT_USERNAME}, পোর্ট {PORT}")
    offset = 0
    while True:
        try:
            for up in tg("getUpdates", offset=offset, timeout=50):
                offset = up["update_id"] + 1
                try:
                    handle(up)
                except Exception as e:
                    print("update error:", repr(e))
        except Exception as e:
            print("polling error:", e)
            time.sleep(3)

if __name__ == "__main__":
    main()
