#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GATEFRONT 枪火军团 —— 同源后端服务
- 托管静态站点（index.html / assets / standings.json）
- GET/POST /api/v2/board      榜单查询 / 加入 / 改名
- POST      /api/v2/replay     战绩回执（兼容前端分段提交协议）
- GET       /standings.json    由数据库生成静态快照
- 数据库：MySQL（pymysql，纯 Python 驱动）

运行:
    pip install pymysql
    GATEFRONT_DB="mysql://user:pass@host:3306/gatefront" python3 server.py [端口]
默认端口 8124；默认连接串见 DB_URL。
"""
import json, os, re, secrets, sys, time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

import pymysql
from pymysql.cursors import DictCursor

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8124

# 例如: mysql://root:Dd7357046999%40@127.0.0.1:3306/gatefront
DB_URL = os.environ.get(
    "GATEFRONT_DB",
    "mysql://root:Dd7357046999%40@127.0.0.1:3306/gatefront",
)


def parse_db_url(u):
    p = urlparse(u)
    return {
        "host": p.hostname or "127.0.0.1",
        "port": p.port or 3306,
        "user": unquote(p.username or ""),
        "password": unquote(p.password or ""),
        "database": (p.path or "").lstrip("/") or None,
    }


DB_CONF = parse_db_url(DB_URL)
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
    n = datetime.now(CST)
    monday = n - timedelta(days=n.weekday())
    monday = monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp() * 1000)


def period_of(ms):
    return int((ms + 8 * 3600 * 1000 + 3 * 86400 * 1000) // (604800 * 1000))


# ---------------------------------------------------------------- 数据库
def db():
    return pymysql.connect(charset="utf8mb4", cursorclass=DictCursor,
                           autocommit=True, connect_timeout=10, **DB_CONF)


def init_db():
    """建库建表（不存在则创建）。不做数据兜底。"""
    conf = dict(DB_CONF)
    dbname = conf.pop("database", None)
    conn = pymysql.connect(charset="utf8mb4", autocommit=True, **conf)
    cur = conn.cursor()
    if dbname:
        cur.execute("CREATE DATABASE IF NOT EXISTS `%s` DEFAULT CHARACTER SET utf8mb4" % dbname)
    cur.execute("USE `%s`" % dbname)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS players(
        token    VARCHAR(64) PRIMARY KEY,
        nickname VARCHAR(64) NOT NULL DEFAULT '',
        best     BIGINT NOT NULL DEFAULT 0,
        meters   BIGINT NOT NULL DEFAULT 0,
        bosses   BIGINT NOT NULL DEFAULT 0,
        build    VARCHAR(64),
        updated  BIGINT NOT NULL DEFAULT 0,
        INDEX idx_best (best)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS runs(
        token   VARCHAR(64) PRIMARY KEY,
        seed    BIGINT NOT NULL,
        state   VARCHAR(255) NOT NULL,
        frame   BIGINT NOT NULL DEFAULT 0,
        saved   BIGINT NOT NULL DEFAULT 0,
        updated BIGINT NOT NULL DEFAULT 0
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    conn.close()


# ---------------------------------------------------------------- 榜单
def board_rows(scope="all", limit=None, token=None):
    conn = db()
    cur = conn.cursor()
    sql = "SELECT token,nickname,best,meters,bosses,build,updated FROM players"
    args = []
    if scope == "week":
        sql += " WHERE updated>=%s"
        args.append(week_start_ms())
    sql += " ORDER BY best DESC, updated ASC"
    cur.execute(sql, args)
    rows = cur.fetchall()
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
    payload = json.dumps([now_ms(), int(seed), secrets.token_hex(8), None, 794],
                         separators=(",", ":"))
    return "v1." + secrets.token_hex(23)[:45] + payload


def parse_state(s):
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
    cur = conn.cursor()
    cur.execute("SELECT * FROM runs WHERE token=%s", (token,))
    row = cur.fetchone()
    seed = row["seed"] if row else secrets.randbelow(2 ** 31)

    if not segments:
        state = "0/0"
        frame, saved = 0, 0
        ticket = make_ticket(seed)
        cur.execute(
            "INSERT INTO runs(token,seed,state,frame,saved,updated) VALUES(%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE seed=VALUES(seed), updated=VALUES(updated)",
            (token, seed, state, frame, saved, now_ms()))
        conn.close()
        return 200, {"kind": "ready", "seed": seed, "state": state, "ticket": ticket,
                     "ranked": True, "top": 0, "visitor": False, "saved": 0}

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

    is_end = isinstance(last_obj, list) and bool(last_obj) and last_obj[0] == "end"
    if publish or is_end:
        cur.execute("SELECT 1 FROM players WHERE token=%s", (token,))
        known = cur.fetchone() is not None
        if publish or known:
            cur.execute(
                "INSERT INTO players(token,nickname,best,meters,bosses,build,updated) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE best=GREATEST(best,VALUES(best)), updated=VALUES(updated)",
                (token, "", saved, 0, 0, "", now_ms()))
    cur.execute(
        "INSERT INTO runs(token,seed,state,frame,saved,updated) VALUES(%s,%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE state=VALUES(state), frame=VALUES(frame), "
        "saved=VALUES(saved), updated=VALUES(updated)",
        (token, seed, state, frame, saved, now_ms()))
    print("[replay] token=%s publish=%s end=%s frame=%d saved=%d" % (token[:8], publish, is_end, frame, saved))
    conn.close()

    first = ""
    if isinstance(last_obj, list) and last_obj:
        first = last_obj[0] if isinstance(last_obj[0], str) else ""
    kind = "time" if first == "sync" else ("save" if first in ("pick", "refresh") else first or "time")
    return 200, {
        "kind": kind, "seed": seed, "state": state, "frame": frame,
        "ticket": make_ticket(seed), "saved": saved,
        "result": {"best": saved, "meters": 0, "bosses": 0, "build": ""},
    }


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "GatefrontBackend/1.0"

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.command, self.path))

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _static(self, path):
        rel = path.lstrip("/") or "index.html"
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
        p = urlparse(self.path).path
        if p in ("/", "/index.html") or p.startswith("/assets/") or p == "/favicon.ico":
            return self._static(p)
        if p == "/standings.json":
            return self._send(200, standings_json())
        if p == "/api/v2/board":
            q = parse_qs(urlparse(self.path).query)
            scope = (q.get("scope", ["all"])[0]) or "all"
            limit = q.get("limit", [None])[0]
            token = q.get("token", [None])[0]
            return self._send(200, {"rows": board_rows(scope=scope, limit=limit, token=token)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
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
                return self._send(200, {"rows": board_rows(scope=scope, limit=req.get("limit"), token=token)})
            if action in ("join", "name"):
                nick = str(req.get("nickname") or "").strip()[:24]
                if not re.fullmatch(r"[0-9a-f]{64}", token or ""):
                    return self._send(400, {"error": "invalid"})
                conn = db()
                cur = conn.cursor()
                cur.execute("SELECT best FROM players WHERE token=%s", (token,))
                row = cur.fetchone()
                best = int(req.get("best") or (row["best"] if row else 0))
                cur.execute(
                    "INSERT INTO players(token,nickname,best,meters,bosses,build,updated) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE nickname=VALUES(nickname), best=GREATEST(best,VALUES(best)), updated=VALUES(updated)",
                    (token, nick, best, 0, 0, "", now_ms()))
                conn.close()
                me = next((r for r in board_rows("all", token=token) if r["mine"]), None)
                return self._send(200, me or {"nickname": nick, "best": best, "rank": None, "mine": True})
            return self._send(400, {"error": "unknown action"})
        if p == "/api/v2/replay":
            code, payload = handle_replay(self.headers, body)
            return self._send(code, payload)
        return self._send(404, {"error": "not found"})


def main():
    init_db()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("GATEFRONT backend + static: http://0.0.0.0:%d  db=%s@%s:%s/%s"
          % (PORT, DB_CONF["user"], DB_CONF["host"], DB_CONF["port"], DB_CONF["database"]))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
