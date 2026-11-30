"""Транспорт журнала операций напарника (opsdash.pair): общая папка или командный узел.

Общая папка (пилот, PAIR-1) — её синхронизирует Syncthing:

    <папка>/ops/<ключ>/profile.json      кто это: имя, версия PULSE
    <папка>/ops/<ключ>/<ГГГГ-ММ>.jsonl   операции этого PULSE, по одной строке; пишет только он
    <папка>/blobs/…                       тексты встреч и файлы задач

Каждый PULSE пишет только в свою папку и только дописывает, поэтому одновременной записи в один файл нет. Чужие
файлы читаются с запомненного места (курсор: файл → байт); строка без перевода строки в конце ещё дописывается —
её берём в следующий раз. База ops.db в общую папку не кладётся никогда.

Командный узел (PAIR-6) — тот же формат операций по HTTPS: opsdash.pair_node.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath


class TransportError(Exception):
    pass


def _safe_rel(rel: str) -> PurePosixPath:
    """Путь внутри хранилища: без «..», без абсолютных путей и пустых частей."""
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise TransportError(f"недопустимый путь: {rel}")
    return p


class FolderTransport:
    kind = "folder"

    def __init__(self, root: str | Path, key: str):
        self.root = Path(root).expanduser()
        self.key = key
        if not self.root.is_dir():
            raise TransportError(f"нет общей папки {self.root}")

    def _own(self) -> Path:
        d = self.root / "ops" / self.key
        d.mkdir(parents=True, exist_ok=True)
        return d

    def hello(self, profile: dict) -> None:
        tmp = self._own() / "profile.json.tmp"
        tmp.write_text(json.dumps(profile, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._own() / "profile.json")

    def push(self, ops: list[dict]) -> None:
        if not ops:
            return
        by_month: dict[str, list[str]] = {}
        for op in ops:
            by_month.setdefault((op.get("at") or "")[:7] or "0000-00", []).append(
                json.dumps(op, ensure_ascii=False, separators=(",", ":")) + "\n")
        for month, lines in by_month.items():
            path = self._own() / f"{month}.jsonl"
            with open(path, "a", encoding="utf-8") as f:
                f.write("".join(lines))
                f.flush()
                os.fsync(f.fileno())

    def peers(self) -> dict[str, dict]:
        out = {}
        base = self.root / "ops"
        if not base.is_dir():
            return out
        for d in base.iterdir():
            if not d.is_dir() or d.name == self.key:
                continue
            try:
                out[d.name] = json.loads((d / "profile.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                out[d.name] = {}
        return out

    def pull(self, key: str, cursor: dict) -> tuple[list[dict], dict]:
        """Новые операции напарника key после курсора и новый курсор."""
        d = self.root / "ops" / key
        cursor = dict(cursor or {})
        ops: list[dict] = []
        if not d.is_dir():
            return ops, cursor
        for path in sorted(d.glob("*.jsonl")):
            start = int(cursor.get(path.name, 0))
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    chunk = f.read()
            except OSError:
                continue
            end = chunk.rfind(b"\n")
            if end < 0:
                continue
            for line in chunk[:end].splitlines():
                if not line.strip():
                    continue
                try:
                    ops.append(json.loads(line.decode("utf-8")))
                except (UnicodeDecodeError, ValueError):
                    continue  # испорченная строка: Syncthing дописал файл частями — следующие не теряем
            cursor[path.name] = start + end + 1
        return ops, cursor

    def put_blob(self, rel: str, data: bytes) -> None:
        path = self.root / "blobs" / _safe_rel(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def get_blob(self, rel: str) -> bytes | None:
        path = self.root / "blobs" / _safe_rel(rel)
        try:
            return path.read_bytes()
        except OSError:
            return None


class NodeTransport:
    """Клиент командного узла (opsdash.pair_node): тот же интерфейс, что у папки. Входящих соединений нет — PULSE
    сам ходит к узлу."""
    kind = "node"

    def __init__(self, url: str, token: str, key: str, timeout: float = 30):
        if not url or not token:
            raise TransportError("не указан адрес узла или токен (Настройки → Совместная работа)")
        self.url = url.rstrip("/")
        self.token = token
        self.key = key
        self.timeout = timeout

    def _req(self, method: str, path: str, body: bytes | None = None, ctype: str = "application/json") -> bytes:
        req = urllib.request.Request(self.url + path, data=body, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if body is not None:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:  # noqa: S310 — адрес узла из настроек
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise FileNotFoundError(path) from e
            detail = e.read().decode("utf-8", "replace")[:300]
            raise TransportError(f"узел ответил {e.code}: {detail}") from e
        except (urllib.error.URLError, OSError) as e:
            raise TransportError(f"узел недоступен: {e}") from e

    def hello(self, profile: dict) -> None:
        self._req("POST", "/v1/hello", json.dumps(profile, ensure_ascii=False).encode("utf-8"))

    def push(self, ops: list[dict]) -> None:
        if ops:
            self._req("POST", "/v1/ops", json.dumps({"ops": ops}, ensure_ascii=False).encode("utf-8"))

    def peers(self) -> dict[str, dict]:
        data = json.loads(self._req("GET", "/v1/peers"))
        return {k: v for k, v in (data.get("peers") or {}).items() if k != self.key}

    def pull(self, key: str, cursor: dict) -> tuple[list[dict], dict]:
        after = int((cursor or {}).get("seq", 0))
        q = urllib.parse.urlencode({"author": key, "after": after})
        data = json.loads(self._req("GET", f"/v1/ops?{q}"))
        return data.get("ops") or [], {"seq": data.get("last", after)}

    def put_blob(self, rel: str, data: bytes) -> None:
        self._req("PUT", "/v1/blobs/" + urllib.parse.quote(str(_safe_rel(rel))), data, "application/octet-stream")

    def get_blob(self, rel: str) -> bytes | None:
        try:
            return self._req("GET", "/v1/blobs/" + urllib.parse.quote(str(_safe_rel(rel))))
        except FileNotFoundError:
            return None
