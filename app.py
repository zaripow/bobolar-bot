"""Bobolar Studio Telegram bot: ideas queue, schedule, stats, publish alerts, video archive."""
import os, json, datetime as dt, threading, traceback
import requests, psycopg
from flask import Flask, request, abort

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
DB = os.environ.get("DATABASE_URL", "")
SECRET = os.environ.get("HOOK_SECRET", "hook")
BASE = os.environ.get("RENDER_EXTERNAL_URL", "")
BUF_KEY = os.environ.get("BUFFER_API_KEY", "")
BUF_ORG = os.environ.get("BUFFER_ORG_ID", "")
MC_TOKEN = os.environ.get("METRICOOL_TOKEN", "")
MC_USER = os.environ.get("METRICOOL_USER_ID", "")
MC_BLOG = os.environ.get("METRICOOL_BLOG_ID", "")
TZ = dt.timezone(dt.timedelta(hours=5))  # Toshkent
API = f"https://api.telegram.org/bot{TOKEN}"
CHANNELS = {"bm": "@bobolar.merosi", "oy": "@oybolauz", "bfc": "@beruniy.fcc", "yt": "YouTube"}

app = Flask(__name__)
_lock = threading.Lock()


def db():
    return psycopg.connect(DB, autocommit=True)


def init_db():
    with db() as c:
        c.execute("create table if not exists owner (chat_id bigint primary key)")
        c.execute("""create table if not exists ideas (id serial primary key, channel text, text text not null,
                     status text default 'yangi', created_at timestamptz default now())""")
        c.execute("create table if not exists seen (id text primary key, at timestamptz default now())")
        c.execute("create table if not exists log (id serial primary key, kind text, body text, at timestamptz default now())")


def owner():
    with db() as c:
        r = c.execute("select chat_id from owner limit 1").fetchone()
        return r[0] if r else None


def send(chat, text, **kw):
    try:
        requests.post(f"{API}/sendMessage", json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                  "disable_web_page_preview": True, **kw}, timeout=20)
    except Exception:
        traceback.print_exc()


def send_video(chat, url, caption):
    r = requests.post(f"{API}/sendVideo", json={"chat_id": chat, "video": url, "caption": caption[:1000]}, timeout=120)
    if not r.ok:
        send(chat, f"{caption}\n🎬 {url}")


# ---------------- Buffer (GraphQL)
def buffer_posts(statuses):
    if not (BUF_KEY and BUF_ORG):
        return None, "BUFFER_API_KEY sozlanmagan"
    q = """query P($org: OrganizationId!, $st: [PostStatus!]) {
      posts(first: 30, input: {organizationId: $org, filter: {status: $st}}) {
        edges { node { id text status dueAt sentAt channelId channelService
          assets { ... on VideoAsset { source } ... on ImageAsset { source } } } } } }"""
    try:
        r = requests.post("https://api.buffer.com", json={"query": q, "variables": {"org": BUF_ORG, "st": statuses}},
                          headers={"Authorization": f"Bearer {BUF_KEY}"}, timeout=30)
        j = r.json()
        if j.get("errors"):
            return None, json.dumps(j["errors"])[:500]
        return [e["node"] for e in j["data"]["posts"]["edges"]], None
    except Exception as e:
        return None, str(e)[:300]


# ---------------- Metricool (REST)
def metricool_posts(days_back=1, days_fwd=7):
    if not (MC_TOKEN and MC_USER and MC_BLOG):
        return None, "METRICOOL_TOKEN sozlanmagan"
    now = dt.datetime.now(TZ)
    p = {"blogId": MC_BLOG, "userId": MC_USER, "timezone": "Asia/Tashkent",
         "start": (now - dt.timedelta(days=days_back)).strftime("%Y-%m-%dT00:00:00"),
         "end": (now + dt.timedelta(days=days_fwd)).strftime("%Y-%m-%dT23:59:59")}
    try:
        r = requests.get("https://app.metricool.com/api/v2/scheduler/posts", params=p,
                         headers={"X-Mc-Auth": MC_TOKEN}, timeout=30)
        j = r.json()
        return (j.get("data", j) if isinstance(j, dict) else j), None
    except Exception as e:
        return None, str(e)[:300]


def metricool_reels_stats():
    now = dt.datetime.now(TZ)
    p = {"blogId": MC_BLOG, "userId": MC_USER, "timezone": "Asia/Tashkent",
         "from": (now - dt.timedelta(days=14)).strftime("%Y-%m-%dT00:00:00"), "to": now.strftime("%Y-%m-%dT23:59:59")}
    try:
        r = requests.get("https://app.metricool.com/api/v2/analytics/reels/instagram", params=p,
                         headers={"X-Mc-Auth": MC_TOKEN}, timeout=30)
        j = r.json()
        return (j.get("data", j) if isinstance(j, dict) else j), None
    except Exception as e:
        return None, str(e)[:300]


def fmt_time(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if t.tzinfo is None:
            return t.strftime("%d.%m %H:%M")
        return t.astimezone(TZ).strftime("%d.%m %H:%M")
    except Exception:
        return str(s)


# ---------------- commands
HELP = ("<b>Bobolar Studio bot</b>\n"
        "/mavzu [bm|oy|bfc|yt] matn — g'oyani navbatga qo'shish\n"
        "/mavzular — navbatdagi g'oyalar\n"
        "/reja — rejadagi postlar (Buffer + Metricool)\n"
        "/stat — oxirgi 14 kun Reels statistikasi (@beruniy.fcc)\n"
        "/tekshir — chiqqan postlarni hozir tekshirish\n"
        "Kanallar: bm=@bobolar.merosi, oy=@oybolauz, bfc=@beruniy.fcc, yt=YouTube")


def cmd(chat, text):
    parts = text.strip().split(maxsplit=1)
    c = parts[0].split("@")[0].lower()
    arg = parts[1] if len(parts) > 1 else ""
    if c == "/start":
        with db() as cn:
            if owner() is None:
                cn.execute("insert into owner values (%s)", (chat,))
                send(chat, "✅ Siz bot egasi sifatida ro'yxatdan o'tdingiz.\n\n" + HELP)
                return
        send(chat, HELP)
    elif c in ("/yordam", "/help"):
        send(chat, HELP)
    elif c == "/mavzu":
        if not arg:
            return send(chat, "Masalan: <code>/mavzu bm Ulug'bek rasadxonasi</code>")
        ch, rest = "", arg
        first = arg.split(maxsplit=1)
        if first[0].lower() in CHANNELS and len(first) > 1:
            ch, rest = first[0].lower(), first[1]
        with db() as cn:
            i = cn.execute("insert into ideas(channel,text) values (%s,%s) returning id", (ch, rest)).fetchone()[0]
        send(chat, f"📝 #{i} saqlandi{(' → ' + CHANNELS[ch]) if ch else ''}:\n{rest}")
    elif c == "/mavzular":
        with db() as cn:
            rows = cn.execute("select id,channel,text,status from ideas where status<>'bajarildi' order by id").fetchall()
        if not rows:
            return send(chat, "Navbat bo'sh. /mavzu bilan qo'shing.")
        send(chat, "\n".join(f"#{r[0]} [{CHANNELS.get(r[1], 'umumiy')}] {r[2]} — <i>{r[3]}</i>" for r in rows))
    elif c == "/reja":
        lines = []
        bp, err = buffer_posts(["scheduled"])
        if err:
            lines.append(f"Buffer: ⚠️ {err}")
        for p in sorted(bp or [], key=lambda x: x.get("dueAt") or ""):
            lines.append(f"🕒 {fmt_time(p.get('dueAt'))} · {p.get('channelService')} · {(p.get('text') or '')[:60]}")
        mp, err = metricool_posts(0, 7)
        if err:
            lines.append(f"Metricool: ⚠️ {err}")
        for p in mp or []:
            st = (p.get("providers") or [{}])[0].get("status", "")
            if st in ("PENDING", "PUBLISHING"):
                d = (p.get("publicationDate") or {}).get("dateTime", "")
                lines.append(f"🕒 {d.replace('T', ' ')[:16]} MSK · @beruniy.fcc · {(p.get('text') or '')[:60]}")
        send(chat, "<b>Rejadagi postlar</b>\n" + ("\n".join(lines) if lines else "Hech narsa yo'q"))
    elif c == "/stat":
        data, err = metricool_reels_stats()
        if err:
            return send(chat, f"⚠️ {err}")
        out = []
        for r in (data or [])[:10]:
            if isinstance(r, dict):
                out.append(f"🎬 {(r.get('content') or r.get('text') or '')[:40]}\n   👁 {r.get('views', r.get('plays', '?'))} · ❤️ {r.get('likes', '?')} · 💬 {r.get('comments', '?')} · 🔁 {r.get('shares', '?')}")
        send(chat, "<b>@beruniy.fcc Reels (14 kun)</b>\n" + ("\n".join(out) if out else json.dumps(data)[:800]))
    elif c == "/tekshir":
        n = tick()
        send(chat, f"Tekshirildi: {n} ta yangi chiqqan post.")
    else:
        send(chat, "Noma'lum buyruq. /yordam")


# ---------------- publish watcher
def tick():
    own = owner()
    if not own:
        return 0
    new = 0
    with _lock, db() as cn:
        bp, _ = buffer_posts(["sent"])
        for p in bp or []:
            key = "b:" + p["id"]
            if cn.execute("select 1 from seen where id=%s", (key,)).fetchone():
                continue
            cn.execute("insert into seen(id) values (%s)", (key,))
            new += 1
            vid = next((a.get("source") for a in (p.get("assets") or []) if a and a.get("source")), None)
            cap = f"✅ Chiqdi · {p.get('channelService')} · {fmt_time(p.get('sentAt'))}\n{(p.get('text') or '')[:300]}"
            send_video(own, vid, cap) if vid else send(own, cap)
        mp, _ = metricool_posts(1, 0)
        for p in mp or []:
            prov = (p.get("providers") or [{}])[0]
            if prov.get("status") != "PUBLISHED":
                continue
            key = f"m:{p.get('uuid') or p.get('id')}"
            if cn.execute("select 1 from seen where id=%s", (key,)).fetchone():
                continue
            cn.execute("insert into seen(id) values (%s)", (key,))
            new += 1
            url = prov.get("publicUrl", "")
            send(own, f"✅ Chiqdi · @beruniy.fcc\n{(p.get('text') or '')[:300]}\n{url}")
    return new


# ---------------- routes
@app.get("/")
def health():
    return "ok"


@app.post(f"/tg/<s>")
def hook(s):
    if s != SECRET:
        abort(403)
    u = request.get_json(silent=True) or {}
    m = u.get("message") or {}
    chat = (m.get("chat") or {}).get("id")
    text = m.get("text") or ""
    if not chat or not text.startswith("/"):
        return "ok"
    own = owner()
    if own and chat != own:
        send(chat, "Bu shaxsiy bot.")
        return "ok"
    try:
        cmd(chat, text)
    except Exception as e:
        traceback.print_exc()
        send(chat, f"⚠️ Xato: {str(e)[:200]}")
    return "ok"


@app.get("/tick/<s>")
def tick_route(s):
    if s != SECRET:
        abort(403)
    return {"new": tick()}


def setup():
    if DB:
        init_db()
    if TOKEN and BASE:
        requests.post(f"{API}/setWebhook", json={"url": f"{BASE}/tg/{SECRET}"}, timeout=20)
        requests.post(f"{API}/setMyCommands", json={"commands": [
            {"command": "mavzu", "description": "G'oya qo'shish"}, {"command": "mavzular", "description": "G'oyalar navbati"},
            {"command": "reja", "description": "Rejadagi postlar"}, {"command": "stat", "description": "Statistika"},
            {"command": "tekshir", "description": "Chiqqan postlarni tekshirish"}, {"command": "yordam", "description": "Yordam"}]},
            timeout=20)


try:
    setup()
except Exception:
    traceback.print_exc()
