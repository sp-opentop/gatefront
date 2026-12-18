#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GATEFRONT 枪火军团 —— 同源后端服务（零依赖，仅用 Python 标准库）
- 托管静态站点（index.html / assets / standings.json）
- GET/POST /api/v2/board      榜单查询 / 加入 / 改名
- POST      /api/v2/replay     战绩回执（兼容前端分段提交协议）
- GET       /standings.json    由数据库生成静态快照

运行: python3 server.py [端口]   默认 8124
"""
import json, os, re, secrets, sqlite3, sys, time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "data", "board.db")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8124

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
}

CST = timezone(timedelta(hours=8))


def now_ms():
    return int(time.time() * 1000)


def week_start_ms():
    """北京时间本周一 00:00 的毫秒时间戳"""
    n = datetime.now(CST)
    monday = n - timedelta(days=n.weekday())
    monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp() * 1000)


def period_of(ms):
    """与前端 Ba() 一致：周一为周期的序号"""
    return int((ms + 8 * 3600 * 1000 + 3 * 86400 * 1000) // (604800 * 1000))


# ---------------------------------------------------------------- 数据库
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS players(
        token    TEXT PRIMARY KEY,
        nickname TEXT NOT NULL DEFAULT '',
        best     INTEGER NOT NULL DEFAULT 0,
        meters   INTEGER NOT NULL DEFAULT 0,
        bosses   INTEGER NOT NULL DEFAULT 0,
        build    TEXT,
        updated  INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS runs(
        token   TEXT PRIMARY KEY,
        seed    INTEGER NOT NULL,
        state   TEXT NOT NULL,
        frame   INTEGER NOT NULL DEFAULT 0,
        saved   INTEGER NOT NULL DEFAULT 0,
        updated INTEGER NOT NULL DEFAULT 0
    );
    """)
    conn.commit()
    # 不做数据兜底：无榜单即为空
    conn.close()


# ---------------------------------------------------------------- 榜单
def board_rows(scope="all", limit=None, token=None):
    conn = db()
    sql = "SELECT token,nickname,best,meters,bosses,build,updated FROM players"
    args = []
    if scope == "week":
        sql += " WHERE updated>=?"
        args.append(week_start_ms())
    sql += " ORDER BY best DESC, updated ASC"
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    out = []
    for i, r in enumerate(rows):
        out.append({
            "nickname": r["nickname"],
            "best": int(r["best"]),
            "meters": int(r["meters"]),
            "bosses": int(r["bosses"]),
            "build": r["build"] or "",
            "mine": (token is not None and r["token"] == token),
            "rank": i + 1,
        })
    if limit:
        out = out[: int(limit)]
    return out


def standings_json():
    at = now_ms()
    all_rows = board_rows("all")
    week_rows = board_rows("week")
    def pack(rows):
        return [[r["nickname"], r["best"], r["meters"], r["bosses"], r["build"]] for r in rows]
    return {"all": pack(all_rows), "week": pack(week_rows), "at": at, "period": period_of(at)}


# ---------------------------------------------------------------- 回执
def make_ticket(seed):
    """v1.<45位随机><JSON([issued, seed, code, null, 794])>
    前端 Ll() 会 parse slice(48)，并要求第5项=794、seed 为正整数。"""
    payload = json.dumps([now_ms(), int(seed), secrets.token_hex(8), None, 794],
                         separators=(",", ":"))
    return "v1." + secrets.token_hex(23)[:45] + payload


def parse_state(s):
    """状态串格式: 帧/分数/... —— 与前端 ut() 一致"""
    frame, saved = 0, 0
    if isinstance(s, str) and "/" in s:
        p = s.split("/")
        try:
            frame = int(p[0])
        except (ValueError, IndexError):
            frame = 0
        try:
            saved = int(p[1])
        except (ValueError, IndexError):
            saved = 0
    return frame, saved


def handle_replay(headers, body):
    token = headers.get("x-run") or ""
    publish = headers.get("x-publish") == "1"
    guest = headers.get("x-guest") == "1"
    preview = headers.get("x-preview") == "1"
    if not re.fullmatch(r"[0-9a-f]{64}", token or ""):
        return 400, {"error": "invalid"}
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return 400, {"error": "invalid"}
    if not isinstance(data, list) or len(data) < 2:
        return 400, {"error": "invalid"}

    segments = data[2:]
    conn = db()
    row = conn.execute("SELECT * FROM runs WHERE token=?", (token,)).fetchone()
    seed = row["seed"] if row else secrets.randbelow(2 ** 31)

    if not segments:
        # 首次握手：返回 ready
        state = "0/0"
        frame, saved = 0, 0
        ticket = make_ticket(seed)
        conn.execute(
            "INSERT INTO runs(token,seed,state,frame,saved,updated) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(token) DO UPDATE SET seed=excluded.seed, updated=excluded.updated",
            (token, seed, state, frame, saved, now_ms()))
        conn.commit()
        conn.close()
        return 200, {
            "kind": "ready", "seed": seed, "state": state, "ticket": ticket,
            "ranked": True, "top": 0, "visitor": False, "saved": 0,
        }

    # 后续：原样回显前端最后一段的状态串，保证前端 "wrong receipt" 校验通过
    last = segments[-1]
    try:
        last_obj = json.loads(last) if isinstance(last, str) else last
    except Exception:
        last_obj = None
    state = ""
    if isinstance(last_obj, list) and last_obj:
        state = last_obj[-1] if isinstance(last_obj[-1], str) else ""
    frame, saved = parse_state(state)
    if not state:
        state = "%d/%d" % (frame, saved)

    # 发布时把成绩并入榜单
    if publish:
        score = saved
        conn.execute(
            "INSERT INTO players(token,nickname,best,meters,bosses,build,updated) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(token) DO UPDATE SET best=MAX(best,excluded.best), updated=excluded.updated",
            (token, "", score, 0, 0, "", now_ms()))
    conn.execute(
        "INSERT INTO runs(token,seed,state,frame,saved,updated) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(token) DO UPDATE SET state=excluded.state, frame=excluded.frame, "
        "saved=excluded.saved, updated=excluded.updated",
        (token, seed, state, frame, saved, now_ms()))
    conn.commit()
    conn.close()

    first = ""
    if isinstance(last_obj, list) and last_obj:
        first = last_obj[0] if isinstance(last_obj[0], str) else ""
    kind = "time" if first == "sync" else ("save" if first in ("pick", "refresh") else first or "time")
    ticket = make_ticket(seed)
    resp = {
        "kind": kind, "seed": seed, "state": state, "frame": frame,
        "ticket": ticket, "saved": saved,
        "result": {"best": saved, "meters": 0, "bosses": 0, "build": ""},
    }
    return 200, resp


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "GatefrontBackend/1.0"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.command, self.path))

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _static(self, path):
        rel = path.lstrip("/") or "index.html"
        if rel in ("", "index.html"):
            rel = "index.html"
        full = os.path.normpath(os.path.join(ROOT, rel))
        if not full.startswith(ROOT) or not os.path.isfile(full):
            return self._send(404, {"error": "not found"})
        ext = os.path.splitext(full)[1].lower()
        ctype = CONTENT_TYPES.get(ext, "application/octet-stream")
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        if p in ("/", "/index.html") or p.startswith("/assets/") or p == "/favicon.ico":
            return self._static(p)
        if p == "/standings.json":
            return self._send(200, standings_json())
        if p == "/api/v2/board":
            q = parse_qs(u.query)
            scope = (q.get("scope", ["all"])[0]) or "all"
            limit = q.get("limit", [None])[0]
            token = q.get("token", [None])[0]
            rows = board_rows(scope=scope, limit=limit, token=token)
            return self._send(200, {"rows": rows})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if p == "/api/v2/board":
            try:
                req = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                return self._send(400, {"error": "invalid"})
            action = req.get("action")
            token = req.get("token") or ""
            scope = req.get("scope") or "all"
            if action == "list":
                rows = board_rows(scope=scope, limit=req.get("limit"), token=token)
                return self._send(200, {"rows": rows})
            if action in ("join", "name"):
                nick = str(req.get("nickname") or "").strip()[:24]
                if not re.fullmatch(r"[0-9a-f]{64}", token or ""):
                    return self._send(400, {"error": "invalid"})
                conn = db()
                row = conn.execute("SELECT * FROM players WHERE token=?", (token,)).fetchone()
                best = int(req.get("best") or (row["best"] if row else 0))
                if row:
                    conn.execute("UPDATE players SET nickname=?, best=MAX(best,?), updated=? WHERE token=?",
                                 (nick, best, now_ms(), token))
                else:
                    conn.execute(
                        "INSERT INTO players(token,nickname,best,meters,bosses,build,updated) VALUES(?,?,?,?,?,?,?)",
                        (token, nick, best, 0, 0, "", now_ms()))
                conn.commit()
                conn.close()
                rows = board_rows(scope="all", token=token)
                me = next((r for r in rows if r["mine"]), None)
                return self._send(200, me or {"nickname": nick, "best": best, "rank": None, "mine": True})
            return self._send(400, {"error": "unknown action"})
        if p == "/api/v2/replay":
            code, payload = handle_replay(self.headers, body)
            return self._send(code, payload)
        return self._send(404, {"error": "not found"})


def main():
    init_db()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("GATEFRONT backend + static: http://127.0.0.1:%d  (root=%s)" % (PORT, ROOT))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
