"""Telegram bot + mini app server (Python standard library only)"""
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
ENV_CHANNELS = [x.strip() for x in os.environ.get("CHANNELS", "").split(",") if x.strip()]

def detect_webapp_url():
    url = os.environ.get("WEBAPP_URL", "").strip()
    if not url:  # Railway provides the public domain automatically
        url = (os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("RAILWAY_STATIC_URL") or "").strip()
    if url and not url.startswith("http"):
        url = "https://" + url
    return url.rstrip("/")

WEBAPP_URL = detect_webapp_url()
PORT = int(os.environ.get("PORT", "8080"))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE, "data_v3.db"))
SCALE = {"BDT": 100, "USDT": 1_000_000}
# every setting below can be changed from the admin panel
DEFAULTS = {"bonus_points": "5", "min_points": "10", "point_BDT": "10", "point_USDT": "0.1",
            "dep_bkash": "", "dep_nagad": "", "dep_usdt": "",
            "accent": "#1fc16b", "bg": "#0d1b17", "anim": "1", "channels_seeded": "0"}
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
      rewarded INTEGER DEFAULT 0, points INTEGER DEFAULT 0, banned INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY AUTOINCREMENT, emoji TEXT, home TEXT, away TEXT,
      description TEXT, kickoff INTEGER, winner TEXT, settled INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS picks(user_id INTEGER, match_id INTEGER, pick TEXT, stake INTEGER,
      PRIMARY KEY(user_id, match_id));
    CREATE TABLE IF NOT EXISTS deposits(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, method TEXT,
      currency TEXT, amount INTEGER, txid TEXT, status TEXT DEFAULT 'pending', created INTEGER);
    CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, method TEXT,
      currency TEXT, amount INTEGER, points INTEGER, account TEXT, status TEXT DEFAULT 'pending', created INTEGER);
    CREATE TABLE IF NOT EXISTS channels(chat_id TEXT PRIMARY KEY, title TEXT, url TEXT);
    """)
    for k, v in DEFAULTS.items():
        db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    if db.execute("SELECT v FROM settings WHERE k='channels_seeded'").fetchone()[0] == "0":
        for ch in ENV_CHANNELS:
            url = "" if re.fullmatch(r"-?\d+", ch) else "https://t.me/" + ch.lstrip("@")
            db.execute("INSERT OR IGNORE INTO channels VALUES(?,?,?)", (ch, ch, url))
        db.execute("UPDATE settings SET v='1' WHERE k='channels_seeded'")
    db.commit()

def cfg(k):
    return db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()[0]

def rate(cur):
    """Value of 1 point in BDT or USDT"""
    return Decimal(cfg("point_" + cur))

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
        try:
            m = tg("getChatMember", chat_id=c["chat_id"], user_id=uid)
        except Exception as e:
            print("getChatMember failed:", c["chat_id"], e)
            return False
        if not (m["status"] in ("creator", "administrator", "member")
                or (m["status"] == "restricted" and m.get("is_member"))):
            return False
    return True

def to_units(value, cur):
    try:
        d = Decimal(str(value).strip())
        if not d.is_finite() or d < 0 or d > 10**9:
            raise Err("Enter a valid amount")
        u = d * SCALE[cur]
        if u != int(u):
            raise Err("Too many decimal places")
        return int(u)
    except InvalidOperation:
        raise Err("Enter a valid amount")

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
    """The referrer gets the bonus once, when the referred user joins the channels"""
    with LOCK, db:
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u or u["rewarded"] or not u["ref_by"] or u["banned"]:
            return
        bonus = int(cfg("bonus_points"))
        db.execute("UPDATE users SET rewarded=1 WHERE id=?", (uid,))
        db.execute("UPDATE users SET points=points+? WHERE id=?", (bonus, u["ref_by"]))
    notify(u["ref_by"], f"🎉 New referral! Bonus: {bonus} points")

def check_init_data(raw):
    data = dict(parse_qsl(raw, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    want = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not TOKEN or not hmac.compare_digest(want.encode(), got.encode()):
        raise Err("Please open this app from Telegram")
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        raise Err("Session expired, please reopen the app")
    return json.loads(data["user"])

def settle_due():
    """When kickoff passes, pay out using the admin's preset winner.
    Winners get 2x their stake back (stake + profit). Losers already lost their stake."""
    with LOCK, db:
        for m in db.execute("SELECT id, winner FROM matches WHERE settled=0 AND kickoff<=?",
                            (int(time.time()),)).fetchall():
            for p in db.execute("SELECT user_id, stake, pick FROM picks WHERE match_id=?", (m["id"],)).fetchall():
                if p["pick"] == m["winner"]:
                    db.execute("UPDATE users SET points=points+? WHERE id=?", (p["stake"] * 2, p["user_id"]))
            db.execute("UPDATE matches SET settled=1 WHERE id=?", (m["id"],))

# ---------- User API ----------
def state(uid):
    settle_due()
    joined = uid in ADMINS or is_joined(uid)
    if joined:
        reward_referrer(uid)
    with LOCK:
        s = {r["k"]: r["v"] for r in db.execute("SELECT * FROM settings")}
        out = {"joined": joined, "admin": uid in ADMINS, "now": int(time.time()),
               "theme": {"accent": s["accent"], "bg": s["bg"], "anim": s["anim"] == "1"},
               "channels": get_channels()}
        if not joined:
            return out  # join gate: only channels and theme
        u = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        matches = []
        for r in db.execute("""SELECT m.id, m.emoji, m.home, m.away, m.description, m.kickoff, m.settled, m.winner,
                p.pick, p.stake FROM matches m LEFT JOIN picks p ON p.match_id=m.id AND p.user_id=?
                ORDER BY m.settled, m.kickoff""", (uid,)):
            m = dict(r)
            if not m["settled"] and uid not in ADMINS:
                m["winner"] = None  # hide the result until kickoff
            matches.append(m)
        hist = [dict(r, kind="Deposit") for r in db.execute(
            "SELECT method, currency, amount, status FROM deposits WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,))]
        hist += [dict(r, kind="Withdraw") for r in db.execute(
            "SELECT method, currency, amount, status FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,))]
        for h in hist:
            h["amount"] = money(h["amount"], h["currency"])
        out.update({
            "balance": u["points"],
            "rate": {c: s["point_" + c] for c in SCALE},
            "bonus": int(s["bonus_points"]), "min_points": int(s["min_points"]),
            "deposit": {k: s["dep_" + k] for k in ("bkash", "nagad", "usdt")},
            "refs": db.execute("SELECT COUNT(*) FROM users WHERE ref_by=? AND rewarded=1", (uid,)).fetchone()[0],
            "link": f"https://t.me/{BOT_USERNAME}?start={uid}",
            "matches": matches, "history": hist,
            "board": [dict(r) for r in db.execute(
                "SELECT name, points FROM users WHERE banned=0 ORDER BY points DESC LIMIT 20")],
        })
        if uid in ADMINS:
            out["settings"] = {k: s[k] for k in DEFAULTS if k != "channels_seeded"}
            out["pending_deposits"] = [dict(r) for r in db.execute("""SELECT d.id, d.method, d.currency, d.amount,
                d.txid, d.user_id, u.name FROM deposits d JOIN users u ON u.id=d.user_id
                WHERE d.status='pending' ORDER BY d.id LIMIT 100""")]
            out["pending_withdrawals"] = [dict(r) for r in db.execute("""SELECT w.id, w.method, w.currency, w.amount,
                w.points, w.account, w.user_id, u.name FROM withdrawals w JOIN users u ON u.id=w.user_id
                WHERE w.status='pending' ORDER BY w.id LIMIT 100""")]
            for x in out["pending_deposits"] + out["pending_withdrawals"]:
                x["amount"] = money(x["amount"], x["currency"])
            out["total_users"] = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        return out

def predict(uid, d):
    if d["pick"] not in ("H", "D", "A"):
        raise Err("Invalid option")
    stake = int(d["stake"])
    if stake < 1:
        raise Err("Minimum stake is 1 point")
    with LOCK, db:
        m = db.execute("SELECT * FROM matches WHERE id=?", (int(d["match_id"]),)).fetchone()
        if not m or m["settled"] or time.time() >= m["kickoff"]:
            raise Err("Predictions for this match are closed")
        old = db.execute("SELECT stake FROM picks WHERE user_id=? AND match_id=?", (uid, m["id"])).fetchone()
        refund = old["stake"] if old else 0
        bal = db.execute("SELECT points FROM users WHERE id=?", (uid,)).fetchone()[0]
        if stake > bal + refund:
            raise Err("Not enough points for this stake")
        db.execute("UPDATE users SET points=points+?-? WHERE id=?", (refund, stake, uid))
        db.execute("INSERT OR REPLACE INTO picks VALUES(?,?,?,?)", (uid, m["id"], d["pick"], stake))

def deposit(uid, d):
    method = d["method"]
    cur = {"bkash": "BDT", "nagad": "BDT", "usdt": "USDT"}.get(method)
    if not cur:
        raise Err("Invalid method")
    txid = str(d["txid"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9]{4,64}", txid):
        raise Err("Enter a valid transaction ID")
    amount = to_units(d["amount"], cur)
    if amount <= 0:
        raise Err("Enter a valid amount")
    with LOCK, db:
        if not cfg("dep_" + method):
            raise Err("This method is currently unavailable")
        db.execute("INSERT INTO deposits(user_id,method,currency,amount,txid,created) VALUES(?,?,?,?,?,?)",
                   (uid, method, cur, amount, txid, int(time.time())))
    for a in ADMINS:
        notify(a, f"💰 New deposit: {money(amount, cur)} {cur} ({method}) user {uid}, TXID {txid}")

def withdraw(uid, d):
    method, account = d["method"], str(d["account"]).strip()
    rules = {"bkash": ("BDT", r"01[3-9]\d{8}"), "nagad": ("BDT", r"01[3-9]\d{8}"),
             "usdt_trc20": ("USDT", r"T[1-9A-HJ-NP-Za-km-z]{33}"),
             "usdt_bep20": ("USDT", r"0x[0-9a-fA-F]{40}")}
    if method not in rules:
        raise Err("Invalid method")
    cur, pattern = rules[method]
    if not re.fullmatch(pattern, account, re.ASCII):
        raise Err("Invalid number or wallet address")
    pts = int(d["points"])
    with LOCK, db:
        if pts < int(cfg("min_points")):
            raise Err("Below the minimum withdrawal points")
        amount = int(Decimal(pts) * rate(cur) * SCALE[cur])
        done = db.execute("UPDATE users SET points=points-? WHERE id=? AND points>=?", (pts, uid, pts))
        if not done.rowcount:
            raise Err("Not enough points")
        db.execute("INSERT INTO withdrawals(user_id,method,currency,amount,points,account,created) VALUES(?,?,?,?,?,?,?)",
                   (uid, method, cur, amount, pts, account, int(time.time())))
    for a in ADMINS:
        notify(a, f"💸 New withdrawal: {pts} points = {money(amount, cur)} {cur} ({method}) user {uid}")

# ---------- Admin API ----------
def admin_settings(uid, d):
    with LOCK, db:
        for k in DEFAULTS:
            if k not in d or k == "channels_seeded":
                continue
            v = str(d[k]).strip()
            if k in ("bonus_points", "min_points"):
                if not re.fullmatch(r"\d{1,6}", v):
                    raise Err("Points must be a whole number")
            elif k.startswith("point_"):
                try:
                    r = Decimal(v)
                except InvalidOperation:
                    raise Err("Rate must be a number")
                if r <= 0:
                    raise Err("Rate must be greater than 0")
                v = format(r.normalize(), "f")
            elif k in ("accent", "bg"):
                if not re.fullmatch(r"#[0-9a-fA-F]{6}", v):
                    raise Err("Color must be in #RRGGBB format")
            elif k == "anim":
                v = "1" if v == "1" else "0"
            else:
                v = v[:120]
            db.execute("UPDATE settings SET v=? WHERE k=?", (v, k))

def admin_add_match(uid, d):
    emoji = str(d.get("emoji", "⚽")).strip()[:8] or "⚽"
    home, away = str(d["home"]).strip()[:40], str(d["away"]).strip()[:40]
    desc = str(d.get("description", "")).strip()[:200]
    kickoff, winner = int(d["kickoff"]), d["winner"]
    if not home or not away or kickoff <= time.time() or winner not in ("H", "D", "A"):
        raise Err("Enter team names, a future kickoff time and the winning side")
    with LOCK, db:
        db.execute("INSERT INTO matches(emoji,home,away,description,kickoff,winner) VALUES(?,?,?,?,?,?)",
                   (emoji, home, away, desc, kickoff, winner))

def admin_winner(uid, d):
    if d["winner"] not in ("H", "D", "A"):
        raise Err("Invalid result")
    with LOCK, db:
        if not db.execute("UPDATE matches SET winner=? WHERE id=? AND settled=0 AND kickoff>?",
                          (d["winner"], int(d["match_id"]), int(time.time()))).rowcount:
            raise Err("Kickoff has passed, the winner can no longer be changed")

def admin_delete_match(uid, d):
    mid = int(d["match_id"])
    with LOCK, db:
        m = db.execute("SELECT settled FROM matches WHERE id=?", (mid,)).fetchone()
        if m and not m["settled"]:  # refund stakes of unsettled match
            for p in db.execute("SELECT user_id, stake FROM picks WHERE match_id=?", (mid,)).fetchall():
                db.execute("UPDATE users SET points=points+? WHERE id=?", (p["stake"], p["user_id"]))
        db.execute("DELETE FROM picks WHERE match_id=?", (mid,))
        db.execute("DELETE FROM matches WHERE id=?", (mid,))

def admin_deposit(uid, d):
    with LOCK, db:
        dep = db.execute("SELECT * FROM deposits WHERE id=? AND status='pending'", (int(d["id"]),)).fetchone()
        if not dep:
            raise Err("This request was already processed")
        pts = 0
        if d["approve"]:
            pts = int(Decimal(dep["amount"]) / SCALE[dep["currency"]] / rate(dep["currency"]))
            db.execute("UPDATE users SET points=points+? WHERE id=?", (pts, dep["user_id"]))
            status = "approved"
        else:
            status = "rejected"
        db.execute("UPDATE deposits SET status=? WHERE id=?", (status, dep["id"]))
    text = f"✅ Deposit approved: +{pts} points" if status == "approved" else "❌ Deposit rejected"
    notify(dep["user_id"], text)

def admin_withdrawal(uid, d):
    with LOCK, db:
        w = db.execute("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (int(d["id"]),)).fetchone()
        if not w:
            raise Err("This request was already processed")
        if d["approve"]:
            status = "paid"
        else:
            status = "rejected"
            db.execute("UPDATE users SET points=points+? WHERE id=?", (w["points"], w["user_id"]))
        db.execute("UPDATE withdrawals SET status=? WHERE id=?", (status, w["id"]))
    if status == "paid":
        text = "✅ Payment sent"
    else:
        text = f"❌ Withdrawal cancelled, {w['points']} points refunded"
    notify(w["user_id"], f"{text} ({money(w['amount'], w['currency'])} {w['currency']})")

def admin_ban(uid, d):
    with LOCK, db:
        if not db.execute("UPDATE users SET banned=? WHERE id=?", (int(bool(d["ban"])), int(d["user_id"]))).rowcount:
            raise Err("User not found")

def admin_add_channel(uid, d):
    raw = str(d["channel"]).strip()
    raw = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", raw).split("?")[0].strip("/")
    if re.fullmatch(r"-?\d{5,20}", raw):
        chat_id = raw
    elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", raw):
        chat_id = "@" + raw.lstrip("@")
    else:
        raise Err("Enter a channel @username, t.me link or ID")
    try:
        chat = tg("getChat", chat_id=chat_id)
    except Exception:
        raise Err("Channel not found. Make the bot an admin in that channel first")
    try:
        me = tg("getChatMember", chat_id=chat["id"], user_id=BOT_ID)
    except Exception:
        me = {}
    if me.get("status") not in ("administrator", "creator"):
        raise Err("Make the bot an admin in that channel, then add it again")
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
            raise Err("Channel not found")

ROUTES = {"state": None, "verify": None, "predict": predict, "deposit": deposit, "withdraw": withdraw,
          "admin/settings": admin_settings, "admin/add_match": admin_add_match, "admin/winner": admin_winner,
          "admin/delete_match": admin_delete_match, "admin/deposit": admin_deposit,
          "admin/withdrawal": admin_withdrawal, "admin/ban": admin_ban,
          "admin/add_channel": admin_add_channel, "admin/remove_channel": admin_remove_channel}

def api(route, init_data, body):
    user = check_init_data(init_data)
    uid = user["id"]
    if route not in ROUTES:
        raise Err("Not found")
    if route.startswith("admin/") and uid not in ADMINS:
        raise Err("Not allowed")
    register(uid, user.get("first_name", "User"))
    with LOCK:
        if uid not in ADMINS and db.execute("SELECT banned FROM users WHERE id=?", (uid,)).fetchone()[0]:
            raise Err("Your account has been suspended")
    if route != "state" and uid not in ADMINS and not is_joined(uid):
        raise Err("Join all channels first, then tap Verify")
    if ROUTES[route]:
        try:
            ROUTES[route](uid, body)
        except (KeyError, ValueError, TypeError, OverflowError):
            raise Err("Invalid data")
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
                raise Err("Request too large")
            body = json.loads(self.rfile.read(n) or b"{}")
            out, code = api(self.path.removeprefix("/api/"), self.headers.get("X-Init-Data", ""), body), 200
        except Err as e:
            out, code = {"error": str(e)}, 400
        except Exception as e:
            print("API error:", repr(e))
            out, code = {"error": "Server error, please try again"}, 500
        self.send(code, json.dumps(out).encode())

# ---------- Bot ----------
def gate(uid, chat):
    if uid in ADMINS or is_joined(uid):
        reward_referrer(uid)
        notify(chat, "✅ Welcome! Tap the button below to open the app.",
               reply_markup={"inline_keyboard": [[{"text": "🚀 Open app", "web_app": {"url": WEBAPP_URL}}]]})
    else:
        rows = [[{"text": f"📢 {c['title']}", "url": c["url"]}]
                for c in get_channels() if c["url"]]
        rows.append([{"text": "✅ I've joined", "callback_data": "check"}])
        notify(chat, "Please join the channels below to start the bot:", reply_markup={"inline_keyboard": rows})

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
        raise SystemExit("Set BOT_TOKEN and ADMIN_IDS in Variables")
    if not WEBAPP_URL.startswith("https://"):
        raise SystemExit("On Railway, go to Settings > Networking and generate a domain (WEBAPP_URL is not needed separately)")
    init_db()
    me = tg("getMe")
    BOT_USERNAME, BOT_ID = me["username"], me["id"]
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Running: @{BOT_USERNAME}, port {PORT}")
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
