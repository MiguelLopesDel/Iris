"""Computers that keep folders in sync (iris-sync), driven from the web.

iris-sync runs on the person's computer and the server cannot reach it, so the
two meet here: the computer checks in every few seconds (``check_in``) with its
folders, how its sync is going, and the answer to any folder listing asked for;
the web reads that (``agents_of``) and leaves what the person chose for the
computer to pick up on its next check-in: the folders to sync, a folder to list
("browse"), or "sync now".

It lives in the accounts database, next to the devices it describes.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Checked in within this long: the computer is on and iris-sync is running.
ONLINE_SECONDS = 30
MAX_FOLDERS = 50
MAX_PATH = 1024
MAX_ENTRIES = 1000
MAX_FAILURES = 50
MAX_SUGGESTIONS = 12
MAX_TEXT = 300


class AgentNotFound(Exception):
    """No such computer of this account."""


def _now() -> datetime:
    return datetime.now(UTC)


_ready_databases: set[tuple[str, int, int]] = set()
_ready_lock = threading.Lock()


def _db_identity(path: Path) -> tuple[str, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), stat.st_dev, stat.st_ino)


def _connect(path: Path) -> sqlite3.Connection:
    identity = _db_identity(path)
    if identity is not None and identity in _ready_databases:
        conn = sqlite3.connect(path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS desktop_agents (
                device_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                os TEXT NOT NULL DEFAULT '',
                roots TEXT NOT NULL DEFAULT '[]',
                -- NULL until set: the computer's own list (iris-sync add) seeds it.
                folders TEXT,
                status TEXT NOT NULL DEFAULT '{}',
                browse_id TEXT,
                browse_path TEXT,
                browse_result TEXT,
                sync_now INTEGER NOT NULL DEFAULT 0,
                checked_in_at TEXT
            )
            """
        )
        columns = {row[1] for row in conn.execute("PRAGMA table_info(desktop_agents)")}
        for name, decl in (
            # The same computer's iris-sync and AI worker share it: shown as one.
            ("machine", "TEXT NOT NULL DEFAULT ''"),
            # "sync" (iris-sync) or "ai" (iris-ai-worker).
            ("role", "TEXT NOT NULL DEFAULT 'sync'"),
            # The computer's clock, for "only at night".
            ("utc_offset", "INTEGER NOT NULL DEFAULT 0"),
            # When the AI worker may work: "" always, "night" 22h to 7h there.
            ("ai_hours", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE desktop_agents ADD COLUMN {name} {decl}")
    identity = _db_identity(path)
    if identity is not None:
        with _ready_lock:
            _ready_databases.add(identity)
    return conn


def clean_folders(folders: Any) -> list[str]:
    """A list of distinct non-empty paths, or ValueError."""
    if not isinstance(folders, list) or len(folders) > MAX_FOLDERS:
        raise ValueError(f"Envie até {MAX_FOLDERS} pastas")
    out: list[str] = []
    for folder in folders:
        if not isinstance(folder, str) or not folder.strip() or len(folder) > MAX_PATH:
            raise ValueError("Pasta inválida")
        if folder not in out:
            out.append(folder)
    return out


def _row(conn: sqlite3.Connection, device_id: str, user_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM desktop_agents WHERE device_id = ? AND user_id = ?", (device_id, user_id)
    ).fetchone()
    if row is None:
        raise AgentNotFound(device_id)
    return row


AI_HOURS = {"": "Sempre", "night": "Só à noite (22h às 7h)"}
NIGHT = (22, 7)


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _bounded_status(status: Any) -> dict[str, Any]:
    """What a computer says of its sync, kept to the fields the web reads and to their sizes.

    Free-form fields (state, version, errors...) stay as sent, cut short; the
    lists the folder view draws (``folders``, ``failures``, ``suggestions``)
    are rebuilt from their known keys.
    """
    if not isinstance(status, dict):
        return {}
    out = {key: (_text(value, MAX_PATH if key.startswith("current") else MAX_TEXT)
                 if isinstance(value, str) else value)
           for key, value in status.items()
           if key not in ("folders", "failures", "suggestions") and isinstance(value, str | int | float | bool)}
    if "eta_seconds" in status and status["eta_seconds"] is None:
        out["eta_seconds"] = None
    if isinstance(status.get("folders"), list):
        out["folders"] = [
            {"path": _text(f.get("path"), MAX_PATH), "missing": bool(f.get("missing")),
             **{key: _count(f.get(key)) for key in ("files", "in_iris", "pending", "failed")}}
            for f in status["folders"][:MAX_FOLDERS] if isinstance(f, dict)
        ]
    if isinstance(status.get("failures"), list):
        out["failures"] = [
            {"path": _text(f.get("path"), MAX_PATH), "folder": _text(f.get("folder"), MAX_PATH),
             "error": _text(f.get("error")), "code": _text(f.get("code"), 20)}
            for f in status["failures"][:MAX_FAILURES] if isinstance(f, dict)
        ]
    if isinstance(status.get("suggestions"), list):
        out["suggestions"] = [
            {"path": _text(f.get("path"), MAX_PATH), "kind": _text(f.get("kind"), 20),
             "media": _count(f.get("media")), "more": bool(f.get("more"))}
            for f in status["suggestions"][:MAX_SUGGESTIONS] if isinstance(f, dict)
        ]
    return out


def check_in(path: Path, user_id: int, device_id: str, report: dict[str, Any],
             role: str = "sync") -> dict[str, Any]:
    """The computer reports in and learns what the web asked of it.

    ``report`` carries ``os``, ``roots`` (where browsing starts), ``folders``
    (its own list), ``status`` (progress and failures) and, when it answers a
    listing, ``browse`` (``id``, ``path``, ``entries`` or ``error``).
    Returns the folders to sync, the listing to do (if any) and whether to sync now.
    """
    own = clean_folders(report.get("folders") or [])
    roots = clean_folders(report.get("roots") or [])
    status = _bounded_status(report.get("status"))
    with closing(_connect(path)) as conn, conn:
        conn.execute(
            """INSERT INTO desktop_agents (device_id, user_id) VALUES (?, ?)
               ON CONFLICT(device_id) DO NOTHING""",
            (device_id, user_id),
        )
        row = _row(conn, device_id, user_id)
        folders = json.loads(row["folders"]) if row["folders"] is not None else own
        answer = report.get("browse")
        browse_result = row["browse_result"]
        if isinstance(answer, dict) and answer.get("id") and answer.get("id") == row["browse_id"]:
            entries = answer.get("entries") if isinstance(answer.get("entries"), list) else []
            browse_result = json.dumps({
                "path": str(answer.get("path") or ""),
                "parent": answer.get("parent"),
                "entries": entries[:MAX_ENTRIES],
                "error": str(answer.get("error") or ""),
            })
        try:
            offset = max(-14 * 60, min(14 * 60, int(report.get("utc_offset") or 0)))
        except (TypeError, ValueError):
            offset = 0
        conn.execute(
            """UPDATE desktop_agents SET os = ?, roots = ?, folders = ?, status = ?,
                   browse_result = ?, sync_now = 0, checked_in_at = ?, machine = ?, role = ?, utc_offset = ?
               WHERE device_id = ?""",
            (str(report.get("os") or "")[:32], json.dumps(roots),
             json.dumps(folders) if role == "sync" else None,
             json.dumps(status), browse_result, _now().isoformat(),
             str(report.get("machine") or "")[:64], role, offset, device_id),
        )
        pending = row["browse_id"] if row["browse_id"] and browse_result is None else None
        return {
            "folders": folders,
            "browse": {"id": pending, "path": row["browse_path"] or ""} if pending else None,
            "sync_now": bool(row["sync_now"]),
            "ai_hours": row["ai_hours"],
        }


def agents_of(path: Path, user_id: int, devices: list[Any]) -> list[dict[str, Any]]:
    """This account's computers, as the web shows them; ``devices`` are its live devices."""
    names = {d.id: d.name for d in devices if d.platform == "desktop" and not d.revoked_at}
    if not names:
        return []
    with closing(_connect(path)) as conn:
        rows = {
            row["device_id"]: row
            for row in conn.execute("SELECT * FROM desktop_agents WHERE user_id = ?", (user_id,))
        }
    out = []
    for device_id, name in names.items():
        row = rows.get(device_id)
        seen = row["checked_in_at"] if row else None
        online = bool(seen) and _now() - datetime.fromisoformat(seen) < timedelta(seconds=ONLINE_SECONDS)
        out.append({
            "device_id": device_id,
            "name": name,
            "online": online,
            "checked_in_at": seen,
            "os": row["os"] if row else "",
            "roots": json.loads(row["roots"]) if row else [],
            "folders": json.loads(row["folders"]) if row and row["folders"] is not None else [],
            "status": json.loads(row["status"]) if row else {},
        })
    return sorted(out, key=lambda agent: (not agent["online"], agent["name"].lower()))


def set_folders(path: Path, user_id: int, device_id: str, folders: Any) -> list[str]:
    folders = clean_folders(folders)
    with closing(_connect(path)) as conn, conn:
        _row(conn, device_id, user_id)
        conn.execute(
            "UPDATE desktop_agents SET folders = ?, sync_now = 1 WHERE device_id = ?",
            (json.dumps(folders), device_id),
        )
    return folders


def sync_now(path: Path, user_id: int, device_id: str) -> None:
    with closing(_connect(path)) as conn, conn:
        _row(conn, device_id, user_id)
        conn.execute("UPDATE desktop_agents SET sync_now = 1 WHERE device_id = ?", (device_id,))


def request_browse(path: Path, user_id: int, device_id: str, folder: str) -> str:
    """Ask the computer to list ``folder`` ("" = where browsing starts); returns the request id."""
    if not isinstance(folder, str) or len(folder) > MAX_PATH:
        raise ValueError("Pasta inválida")
    request_id = secrets.token_urlsafe(9)
    with closing(_connect(path)) as conn, conn:
        _row(conn, device_id, user_id)
        conn.execute(
            "UPDATE desktop_agents SET browse_id = ?, browse_path = ?, browse_result = NULL WHERE device_id = ?",
            (request_id, folder, device_id),
        )
    return request_id


def browse_result(path: Path, user_id: int, device_id: str, request_id: str) -> dict[str, Any]:
    """The listing asked for, once the computer answered (``pending`` until then)."""
    with closing(_connect(path)) as conn:
        row = _row(conn, device_id, user_id)
    if row["browse_id"] != request_id:
        return {"state": "superseded"}
    if row["browse_result"] is None:
        return {"state": "pending"}
    return {"state": "done", **json.loads(row["browse_result"])}


# ── Setting up a computer without typing a password ─────────────────────────

# A setup code is good this long, and once: the installer uses it at once.
SETUP_CODE_HOURS = 2


def _setup_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS desktop_setup_codes (
            code_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            made_by TEXT
        )
        """
    )
    if "made_by" not in {row[1] for row in conn.execute("PRAGMA table_info(desktop_setup_codes)")}:
        conn.execute("ALTER TABLE desktop_setup_codes ADD COLUMN made_by TEXT")


def _hash(code: str) -> str:
    import hashlib

    return hashlib.sha256(code.encode()).hexdigest()


def create_setup_code(path: Path, user_id: int, made_by: str | None = None) -> str:
    """A one-time code a computer's installer signs in with, on behalf of this account.

    ``made_by`` is the device whose session asked for it: signing that device
    out also ends the codes it made.
    """
    code = secrets.token_urlsafe(24)
    with closing(_connect(path)) as conn, conn:
        _setup_table(conn)
        conn.execute("DELETE FROM desktop_setup_codes WHERE expires_at < ?", (_now().isoformat(),))
        conn.execute(
            "INSERT INTO desktop_setup_codes (code_hash, user_id, expires_at, made_by) VALUES (?, ?, ?, ?)",
            (_hash(code), user_id, (_now() + timedelta(hours=SETUP_CODE_HOURS)).isoformat(), made_by),
        )
    return code


def claim_setup_code(path: Path, code: str) -> int | None:
    """The account the code was made for, once; None when unknown, used, expired or its maker was signed out."""
    if not isinstance(code, str) or not code:
        return None
    with closing(_connect(path)) as conn, conn:
        _setup_table(conn)
        row = conn.execute(
            "SELECT user_id, expires_at, used_at, made_by FROM desktop_setup_codes WHERE code_hash = ?", (_hash(code),)
        ).fetchone()
        if row is None or row["used_at"] or datetime.fromisoformat(row["expires_at"]) < _now():
            return None
        if row["made_by"] is not None and conn.execute(
            "SELECT 1 FROM devices WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
            (row["made_by"], row["user_id"]),
        ).fetchone() is None:
            return None
        # The update decides who used it: two claims at once both read it unused.
        used = conn.execute(
            "UPDATE desktop_setup_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL",
            (_now().isoformat(), _hash(code)),
        )
        return int(row["user_id"]) if used.rowcount == 1 else None


# ── One card per computer: its folder sync and its AI worker together ───────


def _online(seen: str | None) -> bool:
    return bool(seen) and _now() - datetime.fromisoformat(seen) < timedelta(seconds=ONLINE_SECONDS)


def computers_of(path: Path, user_id: int, devices: list[Any]) -> list[dict[str, Any]]:
    """This account's computers, each with ``sync`` (iris-sync) and ``ai`` (AI worker), either may be None.

    The two programs of one computer report the same ``machine``; a worker
    that never checked in (an older one) is a computer of its own.
    """
    live = {d.id: d for d in devices if d.platform in ("desktop", "ai-worker") and not d.revoked_at}
    if not live:
        return []
    with closing(_connect(path)) as conn:
        rows = {
            row["device_id"]: row
            for row in conn.execute("SELECT * FROM desktop_agents WHERE user_id = ?", (user_id,))
        }
        paused = {
            row[0]: bool(row[1])
            for row in conn.execute(
                f"SELECT id, ai_paused_at FROM devices WHERE id IN ({','.join('?' * len(live))})", list(live)
            )
        }
    sync_agents = {a["device_id"]: a for a in agents_of(path, user_id, devices)}
    computers: dict[str, dict[str, Any]] = {}

    def order(item):
        # iris-sync first, the most recently heard first: it names the card. A
        # second iris-sync on the same machine (reinstalled without signing the
        # old one out) gets a card of its own instead of hiding the first.
        device_id, device = item
        row = rows.get(device_id)
        return (device.platform != "desktop", -(datetime.fromisoformat(row["checked_in_at"]).timestamp()
                                                if row and row["checked_in_at"] else 0))

    for device_id, device in sorted(live.items(), key=order):
        row = rows.get(device_id)
        key = (row["machine"] if row and row["machine"] else "") or device_id
        part = "sync" if device.platform == "desktop" else "ai"
        if key in computers and computers[key][part] is not None:
            key = device_id
        computer = computers.setdefault(key, {
            "key": key, "name": device.name, "os": row["os"] if row else "", "sync": None, "ai": None,
        })
        if device.platform == "desktop":
            computer["sync"] = sync_agents.get(device_id)
            computer["name"] = device.name
        else:
            computer["ai"] = {
                "device_id": device_id,
                "name": device.name,
                "online": _online(row["checked_in_at"] if row else None),
                "checked_in_at": row["checked_in_at"] if row else None,
                "paused": paused.get(device_id, False),
                "hours": row["ai_hours"] if row else "",
                "status": json.loads(row["status"]) if row else {},
            }
        if row and row["os"] and not computer["os"]:
            computer["os"] = row["os"]
    out = list(computers.values())
    for computer in out:
        computer["online"] = any(part and part["online"] for part in (computer["sync"], computer["ai"]))
    return sorted(out, key=lambda c: (not c["online"], c["name"].lower()))


def set_ai_hours(path: Path, user_id: int, device_id: str, hours: Any) -> str:
    if hours not in AI_HOURS:
        raise ValueError("Horário inválido")
    with closing(_connect(path)) as conn, conn:
        conn.execute(
            """INSERT INTO desktop_agents (device_id, user_id, role) VALUES (?, ?, 'ai')
               ON CONFLICT(device_id) DO NOTHING""",
            (device_id, user_id),
        )
        _row(conn, device_id, user_id)
        conn.execute("UPDATE desktop_agents SET ai_hours = ? WHERE device_id = ?", (hours, device_id))
    return hours


def outside_hours(path: Path, device_id: str, now: datetime | None = None) -> bool:
    """Whether this AI worker's chosen hours exclude the present moment, on the computer's clock."""
    try:
        with closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT ai_hours, utc_offset FROM desktop_agents WHERE device_id = ?", (device_id,)
            ).fetchone()
    except sqlite3.Error:
        return False
    if row is None or row["ai_hours"] != "night":
        return False
    local = (now or _now()) + timedelta(minutes=row["utc_offset"])
    start, end = NIGHT
    return not (local.hour >= start or local.hour < end)
