"""Remote AI processing: another computer computes what this server cannot.

A server without a GPU catalogues uploads without AI (``IRIS_SYNC_AI_PROCESSING
=0``): no embeddings, OCR, taxonomy or faces, so search cannot reach them. A
worker on a computer with a GPU (``desktop/iris_ai_worker.py``) signs in as a
device of one account and pulls that library's items lacking AI: it claims a
batch, downloads the originals, runs the same indexer pipeline with the same
model, and posts back the columns and faces the server would have written.

The queue is not a separate list but the catalogue itself: an item without an
image embedding is pending. ``ai_jobs`` only holds leases (who is working on
what, until when) and failures, so a worker that disappears gives its items
back when the lease runs out, and a file the pipeline cannot read stops being
offered after a few attempts instead of looping forever.

Nothing a worker sends is trusted as-is: the item must be leased to that
device, the model must be this library's, vectors must have the declared
width and be finite, and only the AI columns are written.
"""
from __future__ import annotations

import base64
import binascii
import io
import math
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from core import ai_steps, model_migration

LEASE_SECONDS = 15 * 60
MAX_ATTEMPTS = 3
MAX_CLAIM = 32
_MAX_TEXT = 20_000
_MAX_FACES = 64
_MAX_FACE_THUMB = 256 * 1024
_FACE_DIM = 512

# Text columns the pipeline fills, and the integer ones; nothing else is written.
TEXT_COLUMNS = (
    "texto_extraido", "ocr_normalized", "descricao_ia", "tags", "visual_json",
    "objects", "style", "source_work", "humor", "context",
)
INT_COLUMNS = ("width", "height", "schema_version")


class AiJobError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


#: A job's work: the whole pipeline, or face detection alone on an item that has the rest.
STEPS_ALL = ("all",)
STEPS_FACES = (ai_steps.FACES,)


@dataclass(frozen=True)
class Job:
    media_id: int
    filename: str
    size: int
    sha256: str
    steps: tuple[str, ...] = STEPS_ALL
    #: Whether the library's owner lets faces be looked for: a worker skips detection when not.
    faces: bool = True


def ensure_table(conn: sqlite3.Connection) -> None:
    model_migration.ensure_tables(conn)
    ai_steps.ensure_table(conn)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ai_jobs (
               meme_id INTEGER PRIMARY KEY,
               device_id TEXT NOT NULL DEFAULT '',
               lease_expires_at REAL NOT NULL DEFAULT 0,
               attempts INTEGER NOT NULL DEFAULT 0,
               last_error TEXT NOT NULL DEFAULT '',
               FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
           )"""
    )
    # Who wrote an item's AI data from a worker (ADR 0002, decision 6). An
    # item without a row was processed by this server, or before this record
    # existed, and is the instance's own.
    conn.execute(
        """CREATE TABLE IF NOT EXISTS ai_producers (
               meme_id INTEGER PRIMARY KEY,
               producer TEXT NOT NULL,
               device_id TEXT NOT NULL,
               faces INTEGER NOT NULL DEFAULT 0,
               produced_at REAL NOT NULL,
               FOREIGN KEY (meme_id) REFERENCES memes(id) ON DELETE CASCADE
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_producers_device ON ai_producers(device_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ai_producers_time ON ai_producers(producer, produced_at)")


#: A worker signed in by an administrator: the instance's own processing.
PRODUCER_INSTANCE = "instance"
#: A worker signed in by the library's owner, a member: that member's claim.
PRODUCER_MEMBER = "member"

# What a member's worker may write into its library per rolling hour. Work is
# withheld at claim time once a limit is reached, never refused at result
# time: a refused result counts as a failed attempt, and three of those take
# the item out of the queue for good. A fast GPU does a few items a second.
MEMBER_ITEMS_PER_HOUR = 20_000
MEMBER_FACES_PER_HOUR = 40_000
_HOUR = 3600.0


_NO_AI = "(m.embedding IS NULL OR length(m.embedding) = 0)"


SELECTIONS = ("", "new", "processed")

# Without a real caption: nothing after "Visual:", or the "N/A" a pipeline
# without a caption model wrote. Those items were catalogued with
# caption_model="none" (uploads and workers alike) and, having an image
# embedding, were never offered again; search reads the caption.
_CAPTION = "trim(substr(m.descricao_ia, instr(m.descricao_ia, 'Visual:') + 7))"
_NO_CAPTION = (
    f"NOT (instr(COALESCE(m.descricao_ia, ''), 'Visual:') > 0 AND length({_CAPTION}) > 3"
    f" AND {_CAPTION} NOT LIKE 'N/A%')"
)
NO_CAPTION_ERROR = "sem legenda"


def has_caption(description: str | None) -> bool:
    """The Python side of _NO_CAPTION, for a description a worker sent."""
    text = description or ""
    if "Visual:" not in text:
        return False
    caption = text.partition("Visual:")[2].strip()
    return len(caption) > 3 and not caption.startswith("N/A")


def _pending_where(target: str, only: str = "", captions: bool = False) -> tuple[str, tuple]:
    """Items still to process: without AI or, while moving, without new vectors.

    With ``captions`` (a worker that writes them), also items that have AI but
    no caption; "new" still means no AI at all.

    While moving, ``only`` narrows a trial: "new" takes items with no AI at
    all (they gain the most), "processed" items that already have it (they
    can be compared with the current model side by side).
    """
    if only not in SELECTIONS:
        raise AiJobError(400, "Seleção inválida")
    if target:
        where = "NOT EXISTS (SELECT 1 FROM embedding_next n WHERE n.meme_id = m.id AND n.model_name = ?)"
        if only == "new":
            where = f"{where} AND {_NO_AI}"
        elif only == "processed":
            where = f"{where} AND NOT {_NO_AI}"
        return where, (target,)
    # No image embedding yet (NULL, or an empty placeholder), or asked again.
    if only == "new":
        return _NO_AI, ()
    asked = ai_steps.full_requested_sql()
    if captions:
        return f"({_NO_AI} OR {asked} OR {_NO_CAPTION})", ()
    return f"({_NO_AI} OR {asked})", ()


def pending_count(
    conn: sqlite3.Connection, target: str = "", only: str = "", captions: bool = False,
    faces: bool = False,
) -> int:
    """Items waiting for a worker; with ``faces``, also those waiting for face detection alone."""
    ensure_table(conn)
    where, params = _pending_where(target, only, captions)
    if faces and not target and only == "" and _faces_allowed(conn):
        where = f"({where} OR (NOT {_NO_AI} AND {ai_steps.faces_pending_sql()}))"
    return conn.execute(
        f"""SELECT COUNT(*) FROM memes m LEFT JOIN ai_jobs j ON j.meme_id = m.id
            WHERE {where} AND COALESCE(j.attempts, 0) < ?""",
        (*params, MAX_ATTEMPTS),
    ).fetchone()[0]


def claim(
    conn: sqlite3.Connection, device_id: str, limit: int, now: float | None = None, target: str = "",
    only: str = "", captions: bool = False, faces: bool = False, ahead: bool = False,
) -> list[Job]:
    """Lease up to ``limit`` pending items to this device.

    In tiers (ADR 0002): items with no AI at all, then items someone asked to
    analyse again, then items missing a caption, each newest first -- what was
    just synced is what someone is about to look for. With ``faces`` (a worker
    that can run face detection alone), items that have everything else but
    whose faces were never looked for come last, an item asked about before
    one never run, before a whole library asked again.

    An item leased to another device is skipped until its lease runs out; one
    already leased to this device is offered again (a worker that restarted),
    except with ``ahead``: a worker claiming its next batch while earlier ones
    are still being processed or sent, which would otherwise get them twice.
    """
    now = time.time() if now is None else now
    limit = max(1, min(MAX_CLAIM, int(limit)))
    ensure_table(conn)
    where, params = _pending_where(target, only, captions)
    free = "COALESCE(j.attempts, 0) < ? AND (j.meme_id IS NULL OR j.lease_expires_at < ?"
    free_params: tuple = (MAX_ATTEMPTS, now)
    if ahead:
        free += ")"
    else:
        free += " OR j.device_id = ?)"
        free_params += (device_id,)
    with conn:
        rows = conn.execute(
            f"""SELECT m.id, COALESCE(m.arquivo, ''), COALESCE(m.file_size, 0),
                       COALESCE(m.content_hash, '')
                FROM memes m LEFT JOIN ai_jobs j ON j.meme_id = m.id
                WHERE {where} AND {free}
                ORDER BY CASE WHEN {_NO_AI} THEN 0 WHEN {ai_steps.full_requested_sql()} THEN 1 ELSE 2 END,
                         COALESCE(m.file_mtime, 0) DESC, m.id DESC
                LIMIT ?""",
            (*params, *free_params, limit),
        ).fetchall()
        allowed = _faces_allowed(conn)
        jobs = [Job(int(r[0]), str(r[1]), int(r[2]), str(r[3]), faces=allowed) for r in rows]
        if faces and allowed and not target and only == "" and len(jobs) < limit:
            taken = {job.media_id for job in jobs}
            face_rows = conn.execute(
                f"""SELECT m.id, COALESCE(m.arquivo, ''), COALESCE(m.file_size, 0),
                           COALESCE(m.content_hash, '')
                    FROM memes m LEFT JOIN ai_jobs j ON j.meme_id = m.id
                    WHERE NOT {_NO_AI} AND {ai_steps.faces_pending_sql()} AND {free}
                    ORDER BY {ai_steps.faces_priority_sql()},
                             COALESCE(m.file_mtime, 0) DESC, m.id DESC
                    LIMIT ?""",
                (*free_params, limit),
            ).fetchall()
            jobs += [Job(int(r[0]), str(r[1]), int(r[2]), str(r[3]), STEPS_FACES)
                     for r in face_rows if int(r[0]) not in taken][: limit - len(jobs)]
        conn.executemany(
            """INSERT INTO ai_jobs (meme_id, device_id, lease_expires_at) VALUES (?, ?, ?)
               ON CONFLICT(meme_id) DO UPDATE SET device_id = excluded.device_id,
                   lease_expires_at = excluded.lease_expires_at""",
            [(job.media_id, device_id, now + LEASE_SECONDS) for job in jobs],
        )
    return jobs


def require_lease(conn: sqlite3.Connection, media_id: int, device_id: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    ensure_table(conn)
    row = conn.execute(
        "SELECT device_id, lease_expires_at FROM ai_jobs WHERE meme_id = ?", (media_id,)
    ).fetchone()
    if row is None or row[0] != device_id or row[1] < now:
        raise AiJobError(409, "Este item não está reservado para este dispositivo")


def record_failure(conn: sqlite3.Connection, media_id: int, device_id: str, error: str) -> None:
    """Count a failed attempt and give the item back; after a few it is skipped."""
    require_lease(conn, media_id, device_id)
    with conn:
        conn.execute(
            """UPDATE ai_jobs SET attempts = attempts + 1, lease_expires_at = 0,
                   device_id = '', last_error = ? WHERE meme_id = ?""",
            (str(error)[:500], media_id),
        )


def _vector(value: Any, dim: int, name: str) -> bytes:
    try:
        raw = base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AiJobError(400, f"{name}: base64 inválido") from exc
    if len(raw) != dim * 4:
        raise AiJobError(400, f"{name}: esperado {dim} valores float32")
    vector = np.frombuffer(raw, dtype=np.float32)
    if not np.all(np.isfinite(vector)):
        raise AiJobError(400, f"{name}: valores não finitos")
    return raw


_MAX_FACE_THUMB_SIDE = 1024


def _reencoded_face_thumbnail(raw: bytes) -> bytes:
    """A face thumbnail decoded and written again by this server.

    The bytes a worker sends are served to apps and browsers as a JPEG; stored
    as sent, a malformed or polyglot file would reach them unchanged. Only
    what decodes as a small image is kept, as a fresh JPEG.
    """
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise AiJobError(400, "miniatura de rosto inválida")
            width, height = image.size
            # Checked before decoding: the header alone gives the size.
            if not (0 < width <= _MAX_FACE_THUMB_SIDE and 0 < height <= _MAX_FACE_THUMB_SIDE):
                raise AiJobError(400, "miniatura de rosto inválida")
            rgb = image.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AiJobError(400, "miniatura de rosto inválida") from exc
    out = io.BytesIO()
    rgb.save(out, format="JPEG", quality=85)
    return out.getvalue()


def _validated(payload: Any, model_name: str) -> tuple[dict[str, Any], list[tuple]]:
    if not isinstance(payload, dict):
        raise AiJobError(400, "Resultado inválido")
    if payload.get("model_name") != model_name:
        raise AiJobError(409, f"Modelo diferente do da biblioteca ({model_name})")
    dim = payload.get("embedding_dim")
    if isinstance(dim, bool) or not isinstance(dim, int) or not 32 <= dim <= 4096:
        raise AiJobError(400, "embedding_dim inválido")
    columns: dict[str, Any] = {
        "model_name": model_name,
        "embedding_dim": dim,
        "embedding": _vector(payload.get("embedding"), dim, "embedding"),
    }
    if payload.get("desc_embedding"):
        columns["desc_embedding"] = _vector(payload["desc_embedding"], dim, "desc_embedding")
    for name in TEXT_COLUMNS:
        if name in payload:
            columns[name] = str(payload[name] or "")[:_MAX_TEXT]
    for name in INT_COLUMNS:
        value = payload.get(name)
        # Zero means "not measured" (the indexer leaves dimensions unset):
        # it must not erase what the catalogue already knows.
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 1_000_000:
            columns[name] = value

    return columns, _validated_faces(payload)


def _validated_faces(payload: dict) -> list[tuple]:
    faces = payload.get("faces") or []
    if not isinstance(faces, list) or len(faces) > _MAX_FACES:
        raise AiJobError(400, "faces inválido")
    face_rows: list[tuple] = []
    for face in faces:
        if not isinstance(face, dict):
            raise AiJobError(400, "faces inválido")
        score = face.get("det_score", 0)
        frame_time = face.get("frame_time")
        if not isinstance(score, (int, float)) or not math.isfinite(score):
            raise AiJobError(400, "det_score inválido")
        if frame_time is not None and (not isinstance(frame_time, (int, float)) or not math.isfinite(frame_time)):
            raise AiJobError(400, "frame_time inválido")
        thumbnail = None
        if face.get("thumbnail"):
            try:
                thumbnail = base64.b64decode(str(face["thumbnail"]), validate=True)
            except (binascii.Error, ValueError) as exc:
                raise AiJobError(400, "miniatura de rosto inválida") from exc
            if len(thumbnail) > _MAX_FACE_THUMB:
                raise AiJobError(400, "miniatura de rosto grande demais")
            thumbnail = _reencoded_face_thumbnail(thumbnail)
        face_rows.append((
            str(face.get("bbox", ""))[:200], float(score), frame_time,
            _vector(face.get("embedding"), _FACE_DIM, "rosto"), thumbnail,
        ))
    return face_rows


_VECTOR_COLUMNS = ("model_name", "embedding_dim", "embedding", "desc_embedding")
_OCR_COLUMNS = ("texto_extraido", "ocr_normalized")


def _current_vectors(value: Any, current_model: str) -> dict[str, Any]:
    """The current model's vectors a worker sent alongside, or nothing."""
    if not isinstance(value, dict) or value.get("model_name") != current_model:
        return {}
    try:
        raw = base64.b64decode(str(value.get("embedding", "")), validate=True)
    except (binascii.Error, ValueError):
        return {}
    dim = len(raw) // 4
    if not 32 <= dim <= 4096 or len(raw) != dim * 4:
        return {}
    vectors = {"model_name": current_model, "embedding_dim": dim,
               "embedding": _vector(value["embedding"], dim, "current_vectors")}
    if value.get("desc_embedding"):
        vectors["desc_embedding"] = _vector(value["desc_embedding"], dim, "current_vectors")
    return vectors


def store_result(
    conn: sqlite3.Connection, media_id: int, device_id: str, model_name: str, payload: Any,
    migrating: bool = False, current_model: str = "", producer: str = PRODUCER_INSTANCE,
) -> None:
    """Write one worker result: the AI columns, the faces, and release the lease.

    ``model_name`` is the model the vectors must be in. While the library is
    moving to it (``migrating``), they go to ``embedding_next`` and search
    keeps using the current ones; an item that already had AI keeps its
    taxonomy (computed by the same CLIP either way) and takes only the newer
    reading of its text. Faces are written only for an item that has none, so
    reprocessing never undoes the people someone named. An item that had no
    AI also takes the current model's vectors when the worker sent them
    (``current_vectors``), so it is searchable before the library switches.
    """
    require_lease(conn, media_id, device_id)
    columns, faces = _validated(payload, model_name)
    current = conn.execute(
        "SELECT content_hash, embedding IS NOT NULL AND length(embedding) > 0 FROM memes WHERE id = ?",
        (media_id,),
    ).fetchone()
    if current is None:
        raise AiJobError(404, "Item não existe mais")
    if payload.get("sha256") and current[0] and payload["sha256"] != current[0]:
        raise AiJobError(409, "O arquivo processado não é o desta biblioteca")
    had_ai = bool(current[1])
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn:
        if migrating:
            conn.execute(
                """INSERT OR REPLACE INTO embedding_next
                   (meme_id, model_name, embedding_dim, embedding, desc_embedding) VALUES (?, ?, ?, ?, ?)""",
                (media_id, model_name, columns["embedding_dim"], columns["embedding"],
                 columns.get("desc_embedding")),
            )
            keep = _OCR_COLUMNS if had_ai else tuple(c for c in columns if c not in _VECTOR_COLUMNS)
            columns = {name: value for name, value in columns.items() if name in keep}
            if not had_ai and current_model:
                columns.update(_current_vectors(payload.get("current_vectors"), current_model))
        if columns:
            assignments = ", ".join(f"{name} = ?" for name in columns)
            conn.execute(f"UPDATE memes SET {assignments} WHERE id = ?", [*columns.values(), media_id])
        has_faces = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'faces'"
        ).fetchone()
        faces_written = 0
        # A worker that reports on face detection says whether it ran; one that
        # does not (older) is believed only when it found faces: none from it
        # may mean detection failed unseen, so the step stays pending.
        faces_ran = payload.get("faces_done")
        # Faces are touched only where detection is still to run: an item
        # processed again for a caption keeps the faces and people it has.
        wanted = bool(has_faces) and _faces_allowed(conn) and bool(conn.execute(
            f"SELECT {ai_steps.faces_pending_sql()} FROM memes m WHERE m.id = ?", (media_id,)
        ).fetchone()[0])
        if not wanted:
            faces_ran = None
            faces = []
        if wanted and (faces_ran is True or (faces_ran is None and faces)):
            faces_written = _merge_faces(conn, media_id, faces, now)
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.DONE, producer=producer,
                            device_id=device_id, via="full", found=faces_written)
        elif faces_ran is False:
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.FAILED, producer=producer,
                            device_id=device_id, via="full",
                            error=str(payload.get("faces_error") or "a detecção de rostos falhou"))
        ai_steps.clear(conn, media_id, ai_steps.FULL)
        conn.execute(
            """INSERT OR REPLACE INTO ai_producers (meme_id, producer, device_id, faces, produced_at)
               VALUES (?, ?, ?, ?, ?)""",
            (media_id, producer, device_id, faces_written, time.time()),
        )
        if payload.get("captioned") and not has_caption(columns.get("descricao_ia")):
            # Captioning ran and gave nothing (audio, an unreadable frame): do
            # not offer the item again for it, or it would come back forever.
            conn.execute(
                """UPDATE ai_jobs SET attempts = ?, lease_expires_at = 0, device_id = '',
                       last_error = ? WHERE meme_id = ?""",
                (MAX_ATTEMPTS, NO_CAPTION_ERROR, media_id),
            )
        else:
            conn.execute("DELETE FROM ai_jobs WHERE meme_id = ?", (media_id,))


def _faces_allowed(conn: sqlite3.Connection) -> bool:
    from core.faces import faces_allowed

    return faces_allowed(conn)


def _merge_faces(conn: sqlite3.Connection, media_id: int, faces: list[tuple], now: str) -> int:
    """Put a new detection's faces on an item without losing the people someone named.

    Faces linked to a named person stay; the item's other faces are replaced by
    the new ones, except a new face that is the same as one that stays. The new
    faces are grouped into people on the next flush, the named ones included.
    Returns how many faces were added.
    """
    from core.faces import SAME_FACE_COSINE, create_face_tables

    create_face_tables(conn)  # the "confirmed" column, on a library opened before it existed
    kept = [
        np.frombuffer(row[0], dtype=np.float32)
        for row in conn.execute(
            """SELECT f.embedding FROM faces f JOIN persons p ON p.id = f.person_id
               WHERE f.meme_id = ? AND (COALESCE(p.name, '') != '' OR f.confirmed = 1)""",
            (media_id,),
        )
    ]
    # A face the owner confirmed by hand stays, as one of a named person does.
    conn.execute(
        """DELETE FROM faces WHERE meme_id = ? AND confirmed = 0 AND (person_id IS NULL OR person_id NOT IN
               (SELECT id FROM persons WHERE COALESCE(name, '') != ''))""",
        (media_id,),
    )

    def known(embedding: bytes) -> bool:
        vector = np.frombuffer(embedding, dtype=np.float32)
        norm = float(np.linalg.norm(vector)) or 1.0
        return any(float(np.dot(vector, other)) / (norm * (float(np.linalg.norm(other)) or 1.0))
                   >= SAME_FACE_COSINE for other in kept)

    new = [face for face in faces if not known(face[3])]
    conn.executemany(
        """INSERT INTO faces (meme_id, person_id, bbox, det_score, frame_time, embedding,
                              thumbnail, created_at) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)""",
        [(media_id, *face, now) for face in new],
    )
    return len(new)


def store_faces_result(
    conn: sqlite3.Connection, media_id: int, device_id: str, payload: Any,
    producer: str = PRODUCER_INSTANCE,
) -> None:
    """Write a face-detection-only result (a ``faces`` job) and release the lease."""
    require_lease(conn, media_id, device_id)
    if not isinstance(payload, dict):
        raise AiJobError(400, "Resultado inválido")
    faces = _validated_faces(payload)
    current = conn.execute("SELECT content_hash FROM memes WHERE id = ?", (media_id,)).fetchone()
    if current is None:
        raise AiJobError(404, "Item não existe mais")
    if payload.get("sha256") and current[0] and payload["sha256"] != current[0]:
        raise AiJobError(409, "O arquivo processado não é o desta biblioteca")
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn:
        if not _faces_allowed(conn):
            # Turned off while the job was out: what it found is not kept.
            conn.execute("DELETE FROM ai_jobs WHERE meme_id = ?", (media_id,))
            return
        if payload.get("faces_done") is False:
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.FAILED, producer=producer,
                            device_id=device_id, via=ai_steps.FACES,
                            error=str(payload.get("faces_error") or "a detecção de rostos falhou"))
        else:
            from core.faces import create_face_tables

            create_face_tables(conn)
            written = _merge_faces(conn, media_id, faces, now)
            ai_steps.record(conn, media_id, ai_steps.FACES, ai_steps.DONE, producer=producer,
                            device_id=device_id, via=ai_steps.FACES, found=written)
        conn.execute("DELETE FROM ai_jobs WHERE meme_id = ?", (media_id,))


def rebuild_vector_indices(db_path: Path) -> None:
    """Rewrite the image/description FAISS files from the catalogue.

    Search uses these files only when they hold one row per item, so filling
    in embeddings of existing items (same count) would leave an index that
    still answers with the old placeholders. Items still without a vector get
    a zero row, which scores nothing, so the row count stays aligned. Each
    file is written beside the old one and renamed over it.
    """
    import faiss

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT embedding, desc_embedding FROM memes ORDER BY id").fetchall()
    finally:
        conn.close()
    widths = [len(r[0]) // 4 for r in rows if r[0]]
    prefix = db_path.with_suffix("")
    if not widths:
        # No vectors left (all forgotten): an old index must not keep answering.
        for suffix in ("image", "desc"):
            prefix.with_name(f"{prefix.name}_{suffix}.faiss").unlink(missing_ok=True)
        return
    dim = max(set(widths), key=widths.count)

    def matrix(column: int) -> np.ndarray:
        out = np.zeros((len(rows), dim), dtype=np.float32)
        for i, row in enumerate(rows):
            blob = row[column]
            if blob and len(blob) == dim * 4:
                out[i] = np.frombuffer(blob, dtype=np.float32)
        return out

    for column, suffix in ((0, "image"), (1, "desc")):
        data = matrix(column)
        norms = np.linalg.norm(data, axis=1, keepdims=True)
        data = data / np.maximum(norms, 1e-12)
        index = faiss.IndexFlatIP(dim)
        index.add(data)
        target = prefix.with_name(f"{prefix.name}_{suffix}.faiss")
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        os.close(fd)
        try:
            faiss.write_index(index, temporary)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


# Columns the AI fills; forgetting a library's AI data empties them.
FORGET_COLUMNS = {
    "embedding": None, "desc_embedding": None, "embedding_dim": 0, "model_name": "",
    **{name: "" for name in TEXT_COLUMNS},
}


def forget(conn: sqlite3.Connection) -> int:
    """Erase what AI derived from a library's photos; the photos stay.

    Vectors, text read from images, taxonomy and descriptions, faces and the
    people grouped from them, pending new-model vectors and leases. Returns how
    many items had AI data.
    """
    ensure_table(conn)
    had = conn.execute(
        "SELECT COUNT(*) FROM memes WHERE embedding IS NOT NULL AND length(embedding) > 0"
    ).fetchone()[0]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    with conn:
        assignments = ", ".join(f"{name} = ?" for name in FORGET_COLUMNS)
        conn.execute(f"UPDATE memes SET {assignments}", list(FORGET_COLUMNS.values()))
        for table in ("faces", "persons", "embedding_next", "ai_jobs", "ai_producers", "ai_steps"):
            if table in tables:
                conn.execute(f"DELETE FROM {table}")
    return had


def member_limit_reached(conn: sqlite3.Connection, now: float | None = None) -> bool:
    """Whether this library's members' workers wrote their hourly share already."""
    ensure_table(conn)
    since = (time.time() if now is None else now) - _HOUR
    items, faces = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(faces), 0) FROM ai_producers WHERE producer = ? AND produced_at >= ?",
        (PRODUCER_MEMBER, since),
    ).fetchone()
    # Face-detection-only results are counted from the step they wrote.
    face_items, face_faces = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(found), 0) FROM ai_steps WHERE step = ? AND via = ?"
        " AND producer = ? AND updated_at >= ?",
        (ai_steps.FACES, ai_steps.FACES, PRODUCER_MEMBER, since),
    ).fetchone()
    return (items + face_items >= MEMBER_ITEMS_PER_HOUR
            or faces + face_faces >= MEMBER_FACES_PER_HOUR)


def produced_by_member(conn: sqlite3.Connection, media_id: int) -> bool:
    """Whether this item's AI data came from a member's own worker."""
    try:
        row = conn.execute("SELECT producer FROM ai_producers WHERE meme_id = ?", (media_id,)).fetchone()
    except sqlite3.OperationalError:  # a library no worker has touched
        return False
    return row is not None and row[0] == PRODUCER_MEMBER


def forget_device(conn: sqlite3.Connection, device_id: str) -> int:
    """Erase the AI data one worker wrote into this library; the items stay.

    They become pending again and are processed anew. Faces go with them, and
    a person left without faces disappears on the next grouping. Returns how
    many items were cleared.
    """
    ensure_table(conn)
    ids = [row[0] for row in conn.execute("SELECT meme_id FROM ai_producers WHERE device_id = ?", (device_id,))]
    # Faces it found on items whose other AI data is someone else's.
    face_only = [row[0] for row in conn.execute(
        "SELECT meme_id FROM ai_steps WHERE device_id = ? AND step = ? AND via = ?",
        (device_id, ai_steps.FACES, ai_steps.FACES),
    ) if row[0] not in set(ids)]
    if face_only:
        with conn:
            for start in range(0, len(face_only), 500):
                chunk = face_only[start:start + 500]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM faces WHERE meme_id IN ({marks})", chunk)
                conn.execute(f"DELETE FROM ai_steps WHERE step = 'faces' AND meme_id IN ({marks})", chunk)
    if not ids:
        return len(face_only)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assignments = ", ".join(f"{name} = ?" for name in FORGET_COLUMNS)
    with conn:
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" * len(chunk))
            conn.execute(f"UPDATE memes SET {assignments} WHERE id IN ({marks})",
                         [*FORGET_COLUMNS.values(), *chunk])
            for table in ("faces", "embedding_next", "ai_jobs", "ai_producers", "ai_steps"):
                if table in tables:
                    conn.execute(f"DELETE FROM {table} WHERE meme_id IN ({marks})", chunk)
    return len(ids) + len(face_only)
