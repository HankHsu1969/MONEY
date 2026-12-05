# -*- coding: utf-8 -*-
import io, sys
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

"""日日帳本 本機伺服器：把 ledger.html 的資料存進 SQLite。

只用 Python 內建模組，不需要安裝任何套件。
    python server.py              # 開在 http://127.0.0.1:8765
    python server.py --open       # 同時用瀏覽器打開
    python server.py --db D:\\backup\\ledger.db --port 9000
"""
import argparse
import datetime
import json
import re
import sqlite3
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

BASE = Path(__file__).resolve().parent
HTML_FILE = BASE / "ledger.html"

CATS = {
    "expense": {"food", "transport", "shopping", "home", "fun", "health", "learn", "misc"},
    "income": {"salary", "bonus", "invest", "side", "otherin"},
}
PAYS = {"cash", "card", "easycard", "mobile", "transfer"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_BODY = 8 * 1024 * 1024
MAX_AMOUNT = 99_999_999
MAX_BUDGET = 999_999_999

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id      TEXT PRIMARY KEY,
    date    TEXT NOT NULL,
    type    TEXT NOT NULL CHECK (type IN ('expense','income')),
    cat     TEXT NOT NULL,
    amount  INTEGER NOT NULL CHECK (amount > 0),
    pay     TEXT NOT NULL,
    note    TEXT NOT NULL DEFAULT '',
    ts      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_entries_date ON entries(date);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DB_PATH = BASE / "ledger.db"
ALLOWED_HOSTS = set()


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = connect()
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


def clean_entry(raw, entry_id):
    """驗證並整理一筆紀錄，格式不對就丟 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("紀錄必須是物件")
    if not ID_RE.match(entry_id or ""):
        raise ValueError("id 格式不對")
    etype = raw.get("type")
    if etype not in CATS:
        raise ValueError("type 只能是 expense 或 income")
    try:
        amount = int(round(float(raw.get("amount"))))
    except (TypeError, ValueError):
        raise ValueError("金額不是數字")
    if not 0 < amount <= MAX_AMOUNT:
        raise ValueError("金額超出範圍")
    date = raw.get("date")
    try:
        if not isinstance(date, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
            raise ValueError
        datetime.date.fromisoformat(date)
    except ValueError:
        raise ValueError("日期格式要是 YYYY-MM-DD")
    cat = raw.get("cat")
    if cat not in CATS[etype]:
        raise ValueError("分類和類型不符")
    pay = raw.get("pay")
    if pay not in PAYS:
        raise ValueError("支付方式不正確")
    note = raw.get("note", "")
    note = note[:60] if isinstance(note, str) else ""
    try:
        ts = int(raw.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0
    return (entry_id, date, etype, cat, amount, pay, note, ts)


UPSERT = (
    "INSERT INTO entries (id, date, type, cat, amount, pay, note, ts) VALUES (?,?,?,?,?,?,?,?) "
    "ON CONFLICT(id) DO UPDATE SET date=excluded.date, type=excluded.type, cat=excluded.cat, "
    "amount=excluded.amount, pay=excluded.pay, note=excluded.note, ts=excluded.ts"
)


class Handler(BaseHTTPRequestHandler):
    server_version = "LedgerServer/1.0"

    # ---------- helpers ----------
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    def send_json(self, status, payload=None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def fail(self, status, message):
        self.send_json(status, {"error": message})

    def guard(self, write):
        """擋掉其他網站對本機伺服器的跨站請求（CSRF）與 DNS rebinding。"""
        host = (self.headers.get("Host") or "").lower()
        if host not in ALLOWED_HOSTS:
            self.fail(403, "不允許的 Host")
            return False
        origin = self.headers.get("Origin")
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            if origin_host != host:
                self.fail(403, "不允許跨網站請求")
                return False
        if write:
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self.fail(415, "Content-Type 必須是 application/json")
                return False
        return True

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.fail(413, "內容太大")
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "null")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.fail(400, "不是正確的 JSON")
            return None

    def route(self):
        return [unquote(p) for p in urlparse(self.path).path.strip("/").split("/") if p]

    # ---------- methods ----------
    def do_GET(self):
        if not self.guard(False):
            return
        parts = self.route()
        if parts in ([], ["index.html"], ["ledger.html"]):
            try:
                body = HTML_FILE.read_bytes()
            except OSError:
                return self.fail(404, "找不到 ledger.html")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if parts == ["api", "ping"]:
            return self.send_json(200, {"app": "ledger", "db": DB_PATH.name})
        if parts == ["api", "data"]:
            con = connect()
            try:
                entries = [dict(r) for r in con.execute(
                    "SELECT id, date, type, cat, amount, pay, note, ts FROM entries ORDER BY date, ts, id")]
                settings = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}
            finally:
                con.close()
            try:
                budget = int(settings.get("budget", 30000))
            except ValueError:
                budget = 30000
            return self.send_json(200, {"entries": entries, "settings": {"budget": budget}})
        self.fail(404, "找不到")

    def do_PUT(self):
        if not self.guard(True):
            return
        parts = self.route()
        if len(parts) == 3 and parts[:2] == ["api", "entries"] and parts[2] != "bulk":
            body = self.read_json()
            if body is None:
                return
            try:
                row = clean_entry(body, parts[2])
            except ValueError as err:
                return self.fail(400, str(err))
            con = connect()
            try:
                con.execute(UPSERT, row)
                con.commit()
            finally:
                con.close()
            return self.send_json(200, {"ok": True})
        if parts == ["api", "settings"]:
            body = self.read_json()
            if body is None:
                return
            try:
                budget = int(round(float(body.get("budget"))))
                if not 0 <= budget <= MAX_BUDGET:
                    raise ValueError
            except (AttributeError, TypeError, ValueError):
                return self.fail(400, "預算必須是 0 以上的數字")
            con = connect()
            try:
                con.execute(
                    "INSERT INTO settings (key, value) VALUES ('budget', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(budget),))
                con.commit()
            finally:
                con.close()
            return self.send_json(200, {"ok": True})
        self.fail(404, "找不到")

    def do_POST(self):
        if not self.guard(True):
            return
        if self.route() == ["api", "entries", "bulk"]:
            body = self.read_json()
            if body is None:
                return
            items = body.get("entries") if isinstance(body, dict) else None
            if not isinstance(items, list) or len(items) > 50000:
                return self.fail(400, "entries 必須是陣列，且不超過 50000 筆")
            rows, skipped = [], 0
            for item in items:
                try:
                    rows.append(clean_entry(item, str(item.get("id", "")) if isinstance(item, dict) else ""))
                except ValueError:
                    skipped += 1
            con = connect()
            try:
                con.executemany(UPSERT, rows)
                con.commit()
            finally:
                con.close()
            return self.send_json(200, {"ok": True, "saved": len(rows), "skipped": skipped})
        self.fail(404, "找不到")

    def do_DELETE(self):
        if not self.guard(False):
            return
        parts = self.route()
        if len(parts) == 3 and parts[:2] == ["api", "entries"] and ID_RE.match(parts[2]):
            con = connect()
            try:
                con.execute("DELETE FROM entries WHERE id = ?", (parts[2],))
                con.commit()
            finally:
                con.close()
            return self.send_json(200, {"ok": True})
        self.fail(404, "找不到")


class LedgerServer(ThreadingHTTPServer):
    # 預設的 SO_REUSEADDR 在 Windows 上會讓兩個程式同時佔用同一個埠，
    # 請求就可能被別的程式接走。關掉它，埠被占用時會直接報錯。
    allow_reuse_address = False
    daemon_threads = True


def main():
    global DB_PATH
    parser = argparse.ArgumentParser(description="日日帳本 SQLite 伺服器")
    parser.add_argument("--port", type=int, default=None, help="連接埠。不指定時從 8765 開始，被占用就自動換下一個")
    parser.add_argument("--db", default=str(BASE / "ledger.db"), help="SQLite 檔案路徑，預設與本檔同資料夾的 ledger.db")
    parser.add_argument("--open", action="store_true", help="啟動後自動用瀏覽器打開")
    args = parser.parse_args()

    DB_PATH = Path(args.db).expanduser().resolve()
    init_db()

    # 只綁在本機，區域網路上的其他裝置連不進來。
    explicit = args.port is not None
    candidates = [args.port] if explicit else range(8765, 8785)
    httpd, last_err = None, None
    for port in candidates:
        try:
            httpd = LedgerServer(("127.0.0.1", port), Handler)
            break
        except OSError as err:
            last_err = err
    if httpd is None:
        shown = args.port if explicit else "8765-8784"
        print(f"無法使用連接埠 {shown}：{last_err}")
        print("這個埠可能已被其他程式占用，請改用其他埠，例如：python server.py --port 8800")
        sys.exit(1)
    port = httpd.server_address[1]
    ALLOWED_HOSTS.update({f"127.0.0.1:{port}", f"localhost:{port}"})
    url = f"http://127.0.0.1:{port}/"
    print(f"日日帳本已啟動：{url}")
    print(f"資料庫檔案：{DB_PATH}")
    print("關閉這個視窗（或按 Ctrl+C）就會停止。")
    if args.open:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
