"""Напарник, PAIR-6: командный узел — общий журнал операций на сервере (docs/07-совместная-работа.md).

Узел хранит операции и файлы обмена, проверяет токены и отдаёт каждому операции напарника. ИИ, источников, ops.db
и чужих секретов на узле нет: если его взломать, наружу уйдёт только общее. Личный PULSE ходит к узлу сам
(opsdash.pair_transport.NodeTransport), входящих соединений у него нет.

Запуск: `./ops team serve --data <папка узла> --port 8787` — за HTTPS-прокси (Caddy, nginx) на сервере. Токен
участника: `./ops team node-token --data <папка> --name «Имя»` — печатается один раз, на узле хранится только хеш.
Токен привязывается к ключу PULSE при первом обращении: чужим ключом с ним писать нельзя.
"""


import hashlib
import json
import secrets
import sqlite3
import threading
from pathlib import Path

PROTOCOL = 1
MIN_PROTOCOL = 1
MAX_BLOB = 60 * 1024 * 1024
PAGE = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (token_hash TEXT PRIMARY KEY, name TEXT, key TEXT, created TEXT, revoked INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS ops (seq INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT UNIQUE, author TEXT, body TEXT, received TEXT);
CREATE INDEX IF NOT EXISTS ix_ops_author ON ops(author, seq);
CREATE TABLE IF NOT EXISTS profiles (key TEXT PRIMARY KEY, body TEXT, seen TEXT);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Node:
    def __init__(self, data_dir: str | Path):
        self.dir = Path(data_dir).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "blobs").mkdir(exist_ok=True)
        self._lock = threading.Lock()
        self.db = sqlite3.connect(self.dir / "node.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone

        return datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def add_user(self, name: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self.db.execute("INSERT INTO users(token_hash, name, created) VALUES(?,?,?)",
                            (_hash(token), name, self._now()))
            self.db.commit()
        return token

    def revoke(self, name: str) -> int:
        with self._lock:
            n = self.db.execute("UPDATE users SET revoked=1 WHERE name=?", (name,)).rowcount
            self.db.commit()
        return n

    def users(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT name, key, created, revoked FROM users")]

    def auth(self, token: str) -> dict | None:
        r = self.db.execute("SELECT * FROM users WHERE token_hash=? AND revoked=0", (_hash(token or ""),)).fetchone()
        return dict(r) if r else None

    def hello(self, user: dict, profile: dict) -> None:
        key = str(profile.get("key") or "")
        if not key:
            raise PermissionError("нет ключа PULSE")
        if int(profile.get("protocol") or 0) < MIN_PROTOCOL:
            raise ValueError("обновите PULSE: узел не понимает эту версию обмена")
        with self._lock:
            if user.get("key") and user["key"] != key:
                raise PermissionError("этот токен уже привязан к другому PULSE")
            taken = self.db.execute("SELECT 1 FROM users WHERE key=? AND token_hash<>?",
                                    (key, user["token_hash"])).fetchone()
            if taken:
                raise PermissionError("этот ключ PULSE уже у другого участника")
            self.db.execute("UPDATE users SET key=? WHERE token_hash=?", (key, user["token_hash"]))
            self.db.execute("INSERT INTO profiles(key, body, seen) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                            "body=excluded.body, seen=excluded.seen", (key, json.dumps(profile, ensure_ascii=False),
                                                                       self._now()))
            self.db.commit()

    def push(self, user: dict, ops: list[dict]) -> int:
        if not user.get("key"):
            raise PermissionError("сначала hello")
        n = 0
        with self._lock:
            for op in ops:
                if op.get("author") != user["key"]:
                    raise PermissionError("операция от чужого имени")
                if not op.get("op"):
                    continue
                cur = self.db.execute("INSERT OR IGNORE INTO ops(op, author, body, received) VALUES(?,?,?,?)",
                                      (op["op"], op["author"], json.dumps(op, ensure_ascii=False), self._now()))
                n += cur.rowcount
            self.db.commit()
        return n

    def pull(self, user: dict, author: str, after: int) -> dict:
        if not user.get("key"):
            raise PermissionError("сначала hello")
        rows = self.db.execute("SELECT seq, body FROM ops WHERE author=? AND seq>? ORDER BY seq LIMIT ?",
                               (author, int(after), PAGE)).fetchall()
        return {"ops": [json.loads(r["body"]) for r in rows], "last": rows[-1]["seq"] if rows else int(after)}

    def peers(self) -> dict:
        return {r["key"]: json.loads(r["body"]) for r in self.db.execute("SELECT key, body FROM profiles")}

    def _blob_path(self, rel: str) -> Path:
        from opsdash.pair_transport import _safe_rel

        return self.dir / "blobs" / _safe_rel(rel)

    def put_blob(self, rel: str, data: bytes) -> None:
        if len(data) > MAX_BLOB:
            raise ValueError("файл больше 60 МБ")
        p = self._blob_path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def get_blob(self, rel: str) -> bytes | None:
        p = self._blob_path(rel)
        return p.read_bytes() if p.is_file() else None


def app(node: Node):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import JSONResponse, Response

    api = FastAPI(title="PULSE team node", docs_url=None, redoc_url=None, openapi_url=None)

    def user_of(request: Request) -> dict:
        auth = request.headers.get("authorization") or ""
        token = auth[7:] if auth.lower().startswith("bearer ") else ""
        u = node.auth(token)
        if not u:
            raise HTTPException(401, "неверный токен")
        return u

    def guard(fn):
        try:
            return fn()
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

    @api.get("/v1/health")
    def health():
        return {"ok": True, "protocol": PROTOCOL}

    @api.post("/v1/hello")
    async def hello(request: Request):
        u = user_of(request)
        body = await request.json()
        guard(lambda: node.hello(u, body))
        return {"ok": True}

    @api.post("/v1/ops")
    async def push(request: Request):
        u = user_of(request)
        body = await request.json()
        n = guard(lambda: node.push(u, body.get("ops") or []))
        return {"stored": n}

    @api.get("/v1/ops")
    def pull(request: Request, author: str, after: int = 0):
        u = user_of(request)
        return guard(lambda: node.pull(u, author, after))

    @api.get("/v1/peers")
    def peers(request: Request):
        user_of(request)
        return {"peers": node.peers()}

    @api.put("/v1/blobs/{rel:path}")
    async def put_blob(rel: str, request: Request):
        u = user_of(request)
        if not u.get("key"):
            raise HTTPException(403, "сначала hello")
        data = await request.body()
        guard(lambda: node.put_blob(rel, data))
        return {"ok": True}

    @api.get("/v1/blobs/{rel:path}")
    def get_blob(rel: str, request: Request):
        user_of(request)
        data = guard(lambda: node.get_blob(rel))
        if data is None:
            return JSONResponse({"detail": "нет файла"}, status_code=404)
        return Response(data, media_type="application/octet-stream")

    return api


def serve(data_dir: str, host: str = "127.0.0.1", port: int = 8787) -> None:
    import uvicorn

    uvicorn.run(app(Node(data_dir)), host=host, port=port, log_level="warning")
