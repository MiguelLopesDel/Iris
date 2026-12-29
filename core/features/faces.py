"""Reconhecimento facial — detecção, embedding (ArcFace/InsightFace), agrupamento.

Pipeline paralelo ao CLIP: cada mídia pode conter vários rostos; cada rosto vira uma linha
em ``faces`` (embedding 512-d normalizado + thumbnail recortado). O agrupamento por
similaridade preenche ``persons`` para a aba "Pessoas". O detector fica atrás de um seam
(``FaceDetector``) para que os testes injetem um fake sem baixar modelos/onnxruntime.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
from PIL import Image

from core.catalog.timestamps import UtcTimestamp
from core.features.concepts import make_thumbnail

FACE_EMBED_DIM = 512
# Detecções abaixo deste score são descartadas (ruído / falsos positivos).
MIN_DET_SCORE = 0.60
# Rostos menores que isto (largura ou altura, em pixels) são descartados. Em
# prints de redes sociais e chats, boa parte dos rostos detectados são avatares
# de 16-30 px: cada um virava uma "pessoa" de uma foto só, soterrando as reais.
MIN_FACE_PX = 40
# Dois rostos da MESMA mídia com cosseno >= isto são o mesmo rosto (dedup de frames de vídeo).
SAME_FACE_COSINE = 0.92
# Rostos com cosseno >= isto pertencem à mesma pessoa (ArcFace ~0.45–0.55 típico).
CLUSTER_COSINE = 0.50


def _normalize(vec: np.ndarray) -> np.ndarray:
    vec = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosseno de dois vetores já normalizados."""
    return float(np.dot(a, b))


@dataclass
class DetectedFace:
    bbox: list[float]  # [x, y, w, h] em pixels
    det_score: float
    embedding: np.ndarray  # float32 512-d, normalizado
    thumbnail: bytes  # recorte JPEG do rosto
    frame_time: float | None = None


# ---------------------------------------------------------------------------
# Detector (seam) — default InsightFace, injetável nos testes
# ---------------------------------------------------------------------------
class FaceDetector(Protocol):
    def detect(self, image: Image.Image) -> list[DetectedFace]: ...


class InsightFaceDetector:
    """Detector padrão: SCRFD (detecção) + ArcFace (embedding) do pacote ``buffalo_l``.

    Carregado preguiçosamente — os modelos (~300 MB) só baixam/abrem no primeiro uso.
    """

    def __init__(self, device: str | None = None, det_size: int = 640):
        self._app = None
        self._device = device
        self._det_size = det_size

    def _providers(self) -> list[str]:
        try:
            import onnxruntime as ort

            available = set(ort.get_available_providers())
        except Exception:
            available = set()
        if self._device == "cuda" and "CUDAExecutionProvider" in available:
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]
        return ["CPUExecutionProvider"]

    def _ensure(self):
        if self._app is None:
            from insightface.app import FaceAnalysis

            app = FaceAnalysis(name="buffalo_l", providers=self._providers())
            ctx_id = 0 if self._device == "cuda" else -1
            app.prepare(ctx_id=ctx_id, det_size=(self._det_size, self._det_size))
            self._app = app
        return self._app

    def detect(self, image: Image.Image) -> list[DetectedFace]:
        app = self._ensure()
        rgb = image.convert("RGB")
        # InsightFace espera BGR (convenção OpenCV).
        bgr = np.array(rgb)[:, :, ::-1]
        out: list[DetectedFace] = []
        for face in app.get(bgr):
            score = float(getattr(face, "det_score", 0.0))
            if score < MIN_DET_SCORE:
                continue
            emb = _normalize(np.asarray(face.normed_embedding, dtype=np.float32))
            x1, y1, x2, y2 = (float(v) for v in face.bbox)
            out.append(
                DetectedFace(
                    bbox=[x1, y1, x2 - x1, y2 - y1],
                    det_score=score,
                    embedding=emb,
                    thumbnail=_crop_thumb(rgb, x1, y1, x2, y2),
                )
            )
        return out


_detector: FaceDetector | None = None


def get_detector(device: str | None = None) -> FaceDetector:
    """Singleton do detector padrão (lazy)."""
    global _detector
    if _detector is None:
        _detector = InsightFaceDetector(device=device)
    return _detector


def set_detector(detector: FaceDetector | None) -> None:
    """Seam de teste: injeta um detector fake (ou ``None`` para resetar)."""
    global _detector
    _detector = detector


def detector_loaded() -> bool:
    """Whether the default detector model is currently held in memory."""
    return isinstance(_detector, InsightFaceDetector)


def release_detector() -> None:
    """Let the default detector's model go (its GPU memory with it); a fake one injected stays."""
    global _detector
    if isinstance(_detector, InsightFaceDetector):
        _detector = None


def crop_stored_face(image: Image.Image, bbox: str) -> bytes | None:
    """The thumbnail of a face as stored (``bbox`` its JSON [x, y, w, h]), cropped from ``image`` again."""
    try:
        x, y, w, h = (float(v) for v in json.loads(bbox))
    except (TypeError, ValueError):
        return None
    return _crop_thumb(image.convert("RGB"), x, y, x + w, y + h)


def _crop_thumb(rgb: Image.Image, x1: float, y1: float, x2: float, y2: float, pad: float = 0.25) -> bytes:
    w, h = rgb.size
    bw, bh = x2 - x1, y2 - y1
    cx1 = max(0, int(x1 - pad * bw))
    cy1 = max(0, int(y1 - pad * bh))
    cx2 = min(w, int(x2 + pad * bw))
    cy2 = min(h, int(y2 + pad * bh))
    if cx2 <= cx1 or cy2 <= cy1:
        return make_thumbnail(rgb, size=128)
    return make_thumbnail(rgb.crop((cx1, cy1, cx2, cy2)), size=128)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
def create_face_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS persons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            cover_face_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS faces (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meme_id INTEGER NOT NULL,
            person_id INTEGER,
            bbox TEXT NOT NULL DEFAULT '',
            det_score REAL NOT NULL DEFAULT 0,
            frame_time REAL,
            embedding BLOB NOT NULL,
            thumbnail BLOB,
            created_at TEXT NOT NULL,
            FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE,
            FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_meme ON faces(meme_id)")
    # Person first, then media: counting a person's photos reads this index
    # alone, without visiting face rows that each carry kilobytes of embedding
    # and thumbnail. It serves every lookup by person the old one did.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_faces_person_media ON faces(person_id, meme_id)")
    conn.execute("DROP INDEX IF EXISTS idx_faces_person")
    # A face the owner put on a person by hand: grouping never moves it, and
    # "regroup from scratch" keeps it.
    if "confirmed" not in {row[1] for row in conn.execute("PRAGMA table_info(faces)")}:
        conn.execute("ALTER TABLE faces ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 0")
    # "This is not that person". The face's embedding, so the refusal survives
    # the face being detected again ("Analisar de novo" replaces face rows), and
    # the person's average face then, so it survives the person being regrouped
    # under a new id ("Reagrupar do zero").
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS face_rejections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            person_id INTEGER,
            face_id INTEGER,
            embedding BLOB NOT NULL,
            person_embedding BLOB,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_face_rejections_person ON face_rejections(person_id)")
    # A person marked on a media by hand, where no face was detected (in
    # profile, far away, from behind).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS person_media (
            person_id INTEGER NOT NULL,
            meme_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (person_id, meme_id),
            FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE CASCADE,
            FOREIGN KEY (meme_id) REFERENCES media(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_person_media_meme ON person_media(meme_id)")
    # The sum of a person's face embeddings, so grouping new faces does not
    # reread every face of the library. NULL means "not known": the triggers
    # below clear it whenever a face joins, leaves or changes, whoever writes
    # (manual corrections, re-analysis, media deleted), and grouping recomputes
    # only those. An empty blob is a person with no face.
    if "embedding_sum" not in {row[1] for row in conn.execute("PRAGMA table_info(persons)")}:
        conn.execute("ALTER TABLE persons ADD COLUMN embedding_sum BLOB")
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS faces_person_sum_insert AFTER INSERT ON faces
        WHEN NEW.person_id IS NOT NULL
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id = NEW.person_id;
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS faces_person_sum_delete AFTER DELETE ON faces
        WHEN OLD.person_id IS NOT NULL
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id = OLD.person_id;
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS faces_person_sum_update AFTER UPDATE OF person_id, embedding ON faces
        WHEN OLD.person_id IS NOT NEW.person_id OR OLD.embedding IS NOT NEW.embedding
        BEGIN
            UPDATE persons SET embedding_sum = NULL WHERE id IN (OLD.person_id, NEW.person_id);
        END
        """
    )


def has_face_tables(conn: sqlite3.Connection) -> bool:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    return "faces" in tables and "persons" in tables


# ---------------------------------------------------------------------------
# Extração
# ---------------------------------------------------------------------------
def _dedup_faces(faces: list[DetectedFace]) -> list[DetectedFace]:
    """Remove rostos quase idênticos da mesma mídia (ex.: mesmo rosto em 6 frames de vídeo)."""
    kept: list[DetectedFace] = []
    for face in sorted(faces, key=lambda f: f.det_score, reverse=True):
        if all(_cosine(face.embedding, k.embedding) < SAME_FACE_COSINE for k in kept):
            kept.append(face)
    return kept


def is_significant(bbox: list[float] | str, det_score: float) -> bool:
    """Whether a detection is a face worth grouping: big and confident enough."""
    if isinstance(bbox, str):
        try:
            bbox = json.loads(bbox)
        except ValueError:
            return False
    try:
        width, height = float(bbox[2]), float(bbox[3])
    except (TypeError, IndexError, ValueError):
        return False
    return det_score >= MIN_DET_SCORE and min(width, height) >= MIN_FACE_PX


def extract_faces_for_record(
    conn: sqlite3.Connection,
    meme_id: int,
    images: list[Image.Image],
    *,
    frame_times: list[float | None] | None = None,
    detector: FaceDetector | None = None,
    device: str | None = None,
    replace: bool = True,
) -> int:
    """Detecta rostos em 1+ imagens (vídeo = vários frames), deduplica e grava em ``faces``.

    Função única usada tanto no indexer quanto no backfill. Retorna o nº de rostos gravados.
    """
    detector = detector or get_detector(device)
    detected: list[DetectedFace] = []
    for i, img in enumerate(images):
        ft = frame_times[i] if frame_times is not None and i < len(frame_times) else None
        for face in detector.detect(img):
            face.frame_time = ft
            detected.append(face)

    detected = [face for face in detected if is_significant(face.bbox, face.det_score)]
    unique = _dedup_faces(detected)
    if replace:
        # Faces the owner confirmed by hand stay; the same face found again is not added twice.
        confirmed = [
            np.frombuffer(row[0], dtype=np.float32)
            for row in conn.execute("SELECT embedding FROM faces WHERE meme_id = ? AND confirmed = 1", (meme_id,))
        ]
        conn.execute("DELETE FROM faces WHERE meme_id = ? AND confirmed = 0", (meme_id,))
        unique = [
            face for face in unique
            if all(_cosine(face.embedding, other) < SAME_FACE_COSINE for other in confirmed)
        ]
    now = UtcTimestamp.now_iso_seconds()
    conn.executemany(
        "INSERT INTO faces (meme_id, person_id, bbox, det_score, frame_time, embedding, thumbnail, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        [
            (
                meme_id,
                None,
                json.dumps(f.bbox),
                f.det_score,
                f.frame_time,
                f.embedding.astype(np.float32).tobytes(),
                f.thumbnail,
                now,
            )
            for f in unique
        ],
    )
    conn.commit()
    return len(unique)


# ---------------------------------------------------------------------------
# Agrupamento (clustering) → persons
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Consent (ADR 0002, decision 5)
# ---------------------------------------------------------------------------
# Faces are biometric data, so grouping them has its own choice per account,
# on by default. It is kept in the library itself: every place that detects or
# groups faces (the indexer, processing computers, grouping) has the library's
# connection, not necessarily its account.


def faces_allowed(conn: sqlite3.Connection) -> bool:
    """Whether this library's owner lets faces be detected and grouped (yes by default)."""
    try:
        row = conn.execute("SELECT value FROM library_preferences WHERE key = 'faces'").fetchone()
    except sqlite3.OperationalError:  # no preference stored yet
        return True
    return row is None or row[0] != "off"


def set_faces_allowed(conn: sqlite3.Connection, allowed: bool) -> None:
    with conn:
        conn.execute("CREATE TABLE IF NOT EXISTS library_preferences (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO library_preferences (key, value) VALUES ('faces', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("on" if allowed else "off",),
        )


def erase_faces(conn: sqlite3.Connection) -> int:
    """Erase every face and person of this library, and the record that faces were looked for.

    Returns how many faces there were. Turning face grouping on again looks
    for them anew.
    """
    if not has_face_tables(conn):
        return 0
    with conn:
        count = conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0]
        conn.execute("DELETE FROM faces")
        conn.execute("DELETE FROM face_rejections")
        conn.execute("DELETE FROM person_media")
        conn.execute("DELETE FROM persons")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_steps'").fetchone():
            conn.execute("DELETE FROM ai_steps WHERE step = 'faces'")
    return count


def cluster_faces(
    conn: sqlite3.Connection, threshold: float = CLUSTER_COSINE, recluster: bool = False
) -> dict[str, int]:
    """Agrupa rostos por similaridade (vizinho-de-centróide) preenchendo ``faces.person_id``.

    Incremental por padrão: rostos sem pessoa casam no centróide de pessoas existentes ou
    formam pessoas novas; nomes já dados são preservados. ``recluster=True`` refaz do zero
    what the grouping decided, but keeps what the owner did by hand: confirmed faces,
    refusals, people marked on a media, and the people (and names) they hold.
    A face never goes to a person the owner said it is not.
    Nothing is grouped while the library's owner turned face grouping off.

    Only the faces without a person are read: each person's average face comes
    from ``persons.embedding_sum``, recomputed just for the people whose faces
    changed since the last grouping.
    """
    if not faces_allowed(conn):
        return {"persons": 0, "assigned": 0}
    conn.row_factory = sqlite3.Row
    if recluster:
        conn.execute("UPDATE faces SET person_id = NULL WHERE confirmed = 0")
        _refresh_persons(conn)
        conn.commit()
    # One write transaction from reading the sums to storing them, so a face
    # changed meanwhile by another process cannot leave a stale sum behind.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    refused = _rejections(conn)
    sums, stale = _person_sums(conn)
    centroids = _Centroids(sums)

    rows = conn.execute(
        "SELECT id, det_score, bbox FROM faces WHERE person_id IS NULL ORDER BY det_score DESC"
    ).fetchall()
    # Faces stored before the size filter existed stay out of new people.
    candidates = [int(r["id"]) for r in rows if is_significant(r["bbox"], float(r["det_score"]))]

    now = UtcTimestamp.now_iso_seconds()
    assignments: list[tuple[int, int]] = []
    for face_id, emb in _face_embeddings(conn, candidates):
        maybe_refused = [
            refusal for refusal in refused
            if refusal.face_id == face_id or _cosine(emb, refusal.embedding) >= SAME_FACE_COSINE
        ]
        pid = centroids.best(face_id, emb, threshold, maybe_refused)
        if pid is None:
            cur = conn.execute(
                "INSERT INTO persons (name, cover_face_id, created_at, updated_at) VALUES (NULL, ?, ?, ?)",
                (face_id, now, now),
            )
            pid = int(cur.lastrowid)
        sums[pid] = sums[pid] + emb if pid in sums else emb.copy()
        centroids.put(pid, sums[pid])
        assignments.append((face_id, pid))

    conn.executemany(
        "UPDATE faces SET person_id = ? WHERE id = ?", [(p, f) for f, p in assignments]
    )
    touched = stale | {pid for _face, pid in assignments}
    _refresh_persons(conn, touched)
    # After the faces moved: the triggers have just cleared these sums.
    conn.executemany(
        "UPDATE persons SET embedding_sum = ? WHERE id = ?",
        [(sums[pid].astype(np.float32).tobytes() if pid in sums else b"", pid) for pid in touched],
    )
    conn.commit()
    return {"persons": _count_persons(conn), "assigned": len(assignments)}


def _person_sums(conn: sqlite3.Connection) -> tuple[dict[int, np.ndarray], set[int]]:
    """Each person's sum of face embeddings, and the people whose stored sum was out of date."""
    stale = {int(row[0]) for row in conn.execute("SELECT id FROM persons WHERE embedding_sum IS NULL")}
    sums: dict[int, np.ndarray] = {}
    if stale:
        for pid, blob in conn.execute(
            "SELECT f.person_id, f.embedding FROM faces f JOIN persons p ON p.id = f.person_id"
            " WHERE p.embedding_sum IS NULL"
        ):
            vec = np.frombuffer(blob, dtype=np.float32)
            sums[pid] = sums[pid] + vec if pid in sums else vec.copy()
    for pid, blob in conn.execute(
        "SELECT id, embedding_sum FROM persons WHERE length(embedding_sum) > 0"
    ):
        sums[int(pid)] = np.frombuffer(blob, dtype=np.float32).copy()
    return sums, stale


def _face_embeddings(conn: sqlite3.Connection, face_ids: list[int]):
    """Yield ``(face_id, embedding)`` in the order of ``face_ids``, reading a chunk at a time."""
    for start in range(0, len(face_ids), 500):
        chunk = face_ids[start:start + 500]
        marks = ",".join("?" * len(chunk))
        found = {
            int(fid): np.frombuffer(blob, dtype=np.float32)
            for fid, blob in conn.execute(f"SELECT id, embedding FROM faces WHERE id IN ({marks})", chunk)
        }
        for fid in chunk:
            yield fid, found[fid]


class _Centroids:
    """The people's normalised average faces, as rows of one matrix that grows."""

    def __init__(self, sums: dict[int, np.ndarray]):
        self.ids: list[int] = []
        self.row: dict[int, int] = {}
        self.matrix: np.ndarray | None = None
        for pid in sorted(sums):
            self.put(pid, sums[pid])

    def put(self, pid: int, vsum: np.ndarray) -> None:
        cen = vsum / max(float(np.linalg.norm(vsum)), 1e-8)
        if self.matrix is None:
            self.matrix = np.empty((16, cen.shape[0]), dtype=np.float32)
        idx = self.row.get(pid)
        if idx is None:
            idx = len(self.ids)
            if idx == self.matrix.shape[0]:
                grown = np.empty((idx * 2, self.matrix.shape[1]), dtype=np.float32)
                grown[:idx] = self.matrix
                self.matrix = grown
            self.ids.append(pid)
            self.row[pid] = idx
        self.matrix[idx] = cen

    def best(
        self, face_id: int, emb: np.ndarray, threshold: float, refused: list[_Refusal]
    ) -> int | None:
        """The most similar person the face may join, if similar enough.

        ``refused`` holds only the refusals about this face, usually none.
        """
        if not self.ids:
            return None
        sims = self.matrix[: len(self.ids)] @ emb
        if not refused:
            idx = int(np.argmax(sims))
            return self.ids[idx] if sims[idx] >= threshold else None
        for idx in np.argsort(-sims, kind="stable"):
            if sims[idx] < threshold:
                return None
            pid = self.ids[int(idx)]
            if not _is_refused(refused, pid, self.matrix[idx], face_id, emb):
                return pid
        return None


@dataclass
class _Refusal:
    person_id: int | None
    face_id: int | None
    embedding: np.ndarray
    person_embedding: np.ndarray | None


def _rejections(conn: sqlite3.Connection) -> list[_Refusal]:
    """What the owner said is not who."""
    return [
        _Refusal(
            int(person_id) if person_id is not None else None,
            int(face_id) if face_id is not None else None,
            np.frombuffer(embedding, dtype=np.float32),
            np.frombuffer(person_embedding, dtype=np.float32) if person_embedding else None,
        )
        for person_id, face_id, embedding, person_embedding in conn.execute(
            "SELECT person_id, face_id, embedding, person_embedding FROM face_rejections"
        )
    ]


def _is_refused(
    refused: list[_Refusal], person_id: int, centroid: np.ndarray, face_id: int, emb: np.ndarray
) -> bool:
    """Whether the owner said this face (or the same face found again) is not this person.

    The person is the one refused, or one whose average face is that one's:
    regrouping gives people new ids.
    """
    for refusal in refused:
        same_face = refusal.face_id == face_id or _cosine(emb, refusal.embedding) >= SAME_FACE_COSINE
        if not same_face:
            continue
        if refusal.person_id == person_id:
            return True
        if refusal.person_embedding is not None and _cosine(centroid, refusal.person_embedding) >= CLUSTER_COSINE:
            return True
    return False


def _refresh_persons(conn: sqlite3.Connection, person_ids: set[int] | None = None) -> None:
    """Atualiza a capa (rosto de maior score) de cada pessoa e remove pessoas vazias.

    A person with no face but marked on some media by hand stays, without a cover face.
    ``person_ids`` limits the work to those people; by default, everyone.
    """
    if person_ids is None:
        person_ids = [pid for (pid,) in conn.execute("SELECT id FROM persons").fetchall()]
    for pid in person_ids:
        row = conn.execute(
            "SELECT id FROM faces WHERE person_id = ? ORDER BY confirmed DESC, det_score DESC LIMIT 1",
            (pid,),
        ).fetchone()
        if row is not None:
            conn.execute("UPDATE persons SET cover_face_id = ? WHERE id = ?", (row[0], pid))
        elif conn.execute("SELECT 1 FROM person_media WHERE person_id = ? LIMIT 1", (pid,)).fetchone():
            conn.execute("UPDATE persons SET cover_face_id = NULL WHERE id = ?", (pid,))
        else:
            # Refusals outlive the person: their average face still says who it was.
            conn.execute("UPDATE face_rejections SET person_id = NULL WHERE person_id = ?", (pid,))
            conn.execute("DELETE FROM persons WHERE id = ?", (pid,))


def _count_persons(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM persons").fetchone()[0])


# ---------------------------------------------------------------------------
# Consultas / CRUD de pessoas
# ---------------------------------------------------------------------------
def list_persons(
    conn: sqlite3.Connection, include_single: bool = True, *, named_only: bool = False
) -> list[dict[str, Any]]:
    """People, most photographed first.

    Without ``include_single``, someone seen in a single photo and never named
    is left out: in a library of screenshots and memes those are mostly
    strangers, and they buried the people who matter.

    With ``named_only``, only named people are scanned so filter pickers do not
    count thousands of unnamed single-photo clusters.
    """
    if not has_face_tables(conn):
        return []
    conn.row_factory = sqlite3.Row
    # Counted per person through idx_faces_person_media: a union of every face
    # with a person, grouped and counted distinct, read the whole face table.
    person_filter = "WHERE COALESCE(TRIM(p.name), '') != ''" if named_only else ""
    outer_filter = "" if named_only else "WHERE ? OR media_count >= 2 OR COALESCE(TRIM(name), '') != ''"
    params: tuple[int, ...] = () if named_only else (1 if include_single else 0,)
    rows = conn.execute(
        f"""
        SELECT * FROM (
            SELECT p.id, p.name, p.cover_face_id,
                   (SELECT COUNT(*) FROM (
                        SELECT meme_id FROM faces WHERE person_id = p.id
                        UNION SELECT meme_id FROM person_media WHERE person_id = p.id
                   )) AS media_count,
                   (SELECT COUNT(*) FROM faces f WHERE f.person_id = p.id) AS face_count,
                   (SELECT MIN(meme_id) FROM person_media pm WHERE pm.person_id = p.id) AS cover_media_id
            FROM persons p
            {person_filter}
        )
        {outer_filter}
        ORDER BY media_count DESC, id
        """,  # noqa: S608
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def get_person_meme_ids(conn: sqlite3.Connection, person_id: int) -> list[int]:
    rows = conn.execute(
        "SELECT meme_id FROM faces WHERE person_id = ? UNION SELECT meme_id FROM person_media WHERE person_id = ?",
        (person_id, person_id),
    ).fetchall()
    return [r[0] for r in rows]


def rename_person(conn: sqlite3.Connection, person_id: int, name: str) -> None:
    clean = name.strip() or None
    conn.execute(
        "UPDATE persons SET name = ?, updated_at = ? WHERE id = ?", (clean, UtcTimestamp.now_iso_seconds(), person_id)
    )
    conn.commit()


def merge_persons(conn: sqlite3.Connection, source_id: int, target_id: int) -> None:
    """Everything of ``source`` becomes ``target``'s. Raises ``ValueError`` if either is missing."""
    if source_id == target_id:
        return
    names = dict(
        conn.execute("SELECT id, name FROM persons WHERE id IN (?, ?)", (source_id, target_id)).fetchall()
    )
    for person_id in (source_id, target_id):
        if person_id not in names:
            # A target that is gone (merged or regrouped meanwhile) would take
            # the faces with it: nobody left to show them under.
            raise ValueError(f"person {person_id} not found")
    if not (names[target_id] or "").strip() and (names[source_id] or "").strip():
        # The name was typed by someone; a group without one keeps nothing.
        conn.execute("UPDATE persons SET name = ? WHERE id = ?", (names[source_id], target_id))
    conn.execute("UPDATE faces SET person_id = ? WHERE person_id = ?", (target_id, source_id))
    conn.execute(
        "INSERT OR IGNORE INTO person_media (person_id, meme_id, created_at)"
        " SELECT ?, meme_id, created_at FROM person_media WHERE person_id = ?",
        (target_id, source_id),
    )
    conn.execute("DELETE FROM person_media WHERE person_id = ?", (source_id,))
    conn.execute("UPDATE face_rejections SET person_id = ? WHERE person_id = ?", (target_id, source_id))
    conn.execute("DELETE FROM persons WHERE id = ?", (source_id,))
    conn.execute("UPDATE persons SET updated_at = ? WHERE id = ?", (UtcTimestamp.now_iso_seconds(), target_id))
    _refresh_persons(conn, {target_id})
    conn.commit()


def delete_person(conn: sqlite3.Connection, person_id: int) -> None:
    """Remove a pessoa e desvincula seus rostos (os rostos continuam no catálogo)."""
    conn.execute("UPDATE faces SET person_id = NULL, confirmed = 0 WHERE person_id = ?", (person_id,))
    conn.execute("DELETE FROM person_media WHERE person_id = ?", (person_id,))
    conn.execute("UPDATE face_rejections SET person_id = NULL WHERE person_id = ?", (person_id,))
    conn.execute("DELETE FROM persons WHERE id = ?", (person_id,))
    conn.commit()


def create_person(conn: sqlite3.Connection, name: str) -> int:
    """Create a (possibly unnamed) person and return its id.

    Note: persons without faces are garbage-collected by ``_refresh_persons`` during
    cluster/merge, so callers should assign a face right after creating.
    """
    now = UtcTimestamp.now_iso_seconds()
    cur = conn.execute(
        "INSERT INTO persons (name, cover_face_id, created_at, updated_at) VALUES (?, NULL, ?, ?)",
        (name.strip() or None, now, now),
    )
    conn.commit()
    return int(cur.lastrowid)


def set_face_person(conn: sqlite3.Connection, face_id: int, person_id: int | None) -> None:
    """Assign a face to a person by hand (``None``: "not this person"). Raises ``ValueError`` if either is missing.

    A face put on a person by hand is confirmed: grouping never moves it again.
    Moving it away from a person also tells grouping it is not that person.
    Refreshes person covers afterwards; a person left empty is removed.
    """
    face = conn.execute("SELECT id, person_id FROM faces WHERE id = ?", (face_id,)).fetchone()
    if face is None:
        raise ValueError(f"face {face_id} not found")
    if person_id is not None:
        person = conn.execute("SELECT id FROM persons WHERE id = ?", (person_id,)).fetchone()
        if person is None:
            raise ValueError(f"person {person_id} not found")
    previous = face[1]
    if previous is not None and previous != person_id:
        _refuse(conn, face_id, int(previous))
    if person_id is not None:
        conn.execute(
            "DELETE FROM face_rejections WHERE face_id = ? AND person_id = ?", (face_id, person_id)
        )
    conn.execute(
        "UPDATE faces SET person_id = ?, confirmed = ? WHERE id = ?",
        (person_id, 1 if person_id is not None else 0, face_id),
    )
    if person_id is not None:
        conn.execute(
            "UPDATE persons SET updated_at = ? WHERE id = ?", (UtcTimestamp.now_iso_seconds(), person_id)
        )
    _refresh_persons(conn, {pid for pid in (previous, person_id) if pid is not None})
    conn.commit()


def _refuse(conn: sqlite3.Connection, face_id: int, person_id: int) -> None:
    row = conn.execute("SELECT embedding FROM faces WHERE id = ?", (face_id,)).fetchone()
    if row is None:
        return
    exists = conn.execute(
        "SELECT 1 FROM face_rejections WHERE face_id = ? AND person_id = ?", (face_id, person_id)
    ).fetchone()
    if exists:
        return
    others = [
        np.frombuffer(other[0], dtype=np.float32)
        for other in conn.execute(
            "SELECT embedding FROM faces WHERE person_id = ? AND id != ?", (person_id, face_id)
        )
    ]
    average = _normalize(np.stack(others).mean(axis=0)).tobytes() if others else None
    conn.execute(
        "INSERT INTO face_rejections (person_id, face_id, embedding, person_embedding, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (person_id, face_id, row[0], average, UtcTimestamp.now_iso_seconds()),
    )


def add_person_media(conn: sqlite3.Connection, person_id: int, meme_ids: list[int]) -> int:
    """Mark a person on media by hand (no detected face needed). Returns how many were added.

    A media where one of its faces is already that person is skipped: the face
    says it already.
    """
    if conn.execute("SELECT 1 FROM persons WHERE id = ?", (person_id,)).fetchone() is None:
        raise ValueError(f"person {person_id} not found")
    now = UtcTimestamp.now_iso_seconds()
    added = 0
    for meme_id in dict.fromkeys(int(m) for m in meme_ids):
        if conn.execute("SELECT 1 FROM media WHERE id = ?", (meme_id,)).fetchone() is None:
            continue
        if conn.execute(
            "SELECT 1 FROM faces WHERE meme_id = ? AND person_id = ?", (meme_id, person_id)
        ).fetchone():
            continue
        cur = conn.execute(
            "INSERT OR IGNORE INTO person_media (person_id, meme_id, created_at) VALUES (?, ?, ?)",
            (person_id, meme_id, now),
        )
        added += cur.rowcount
    _refresh_persons(conn, {person_id})
    conn.commit()
    return added


def remove_person_media(conn: sqlite3.Connection, person_id: int, meme_ids: list[int]) -> int:
    """"Not this person" for whole media: their faces leave the person (refused) and marks go.

    Returns how many media changed. The person goes away when nothing is left.
    """
    changed = 0
    for meme_id in dict.fromkeys(int(m) for m in meme_ids):
        faces = conn.execute(
            "SELECT id FROM faces WHERE meme_id = ? AND person_id = ?", (meme_id, person_id)
        ).fetchall()
        for (face_id,) in faces:
            _refuse(conn, int(face_id), person_id)
            conn.execute("UPDATE faces SET person_id = NULL, confirmed = 0 WHERE id = ?", (face_id,))
        marked = conn.execute(
            "DELETE FROM person_media WHERE person_id = ? AND meme_id = ?", (person_id, meme_id)
        ).rowcount
        if faces or marked:
            changed += 1
    _refresh_persons(conn, {person_id})
    conn.commit()
    return changed


def get_media_persons(
    conn: sqlite3.Connection, meme_ids: list[int]
) -> dict[int, list[dict[str, Any]]]:
    """Map ``meme_id -> [{id, name, face_id}]`` of persons present in each media (single query).

    ``face_id`` is that person's most confident face in that media, so a
    client can show who it is (``/api/faces/{face_id}/thumb``).
    """
    if not meme_ids or not has_face_tables(conn):
        return {}
    placeholders = ",".join("?" * len(meme_ids))
    rows = conn.execute(
        f"""
        SELECT meme_id, person_id, name, face_id FROM (
            SELECT f.meme_id, p.id AS person_id, p.name, f.id AS face_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY f.meme_id, p.id ORDER BY f.det_score DESC, f.id
                   ) AS rank
            FROM faces f
            JOIN persons p ON p.id = f.person_id
            WHERE f.meme_id IN ({placeholders})
        )
        WHERE rank = 1
        ORDER BY meme_id, name IS NULL, name, person_id
        """,
        list(meme_ids),
    ).fetchall()
    out: dict[int, list[dict[str, Any]]] = {}
    for meme_id, pid, name, face_id in rows:
        out.setdefault(int(meme_id), []).append(
            {"id": int(pid), "name": name or "", "face_id": int(face_id), "marked": False}
        )
    # People marked by hand where no face of theirs was detected: no face_id.
    for meme_id, pid, name in conn.execute(
        f"""SELECT pm.meme_id, p.id, p.name FROM person_media pm JOIN persons p ON p.id = pm.person_id
            WHERE pm.meme_id IN ({placeholders}) ORDER BY p.name IS NULL, p.name, p.id""",
        list(meme_ids),
    ):
        listed = out.setdefault(int(meme_id), [])
        if all(entry["id"] != pid for entry in listed):
            listed.append({"id": int(pid), "name": name or "", "face_id": None, "marked": True})
    return out


def get_media_faces(conn: sqlite3.Connection, meme_id: int) -> list[dict[str, Any]]:
    if not has_face_tables(conn):
        return []
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, person_id, bbox, det_score, frame_time, confirmed FROM faces"
        " WHERE meme_id = ? ORDER BY det_score DESC",
        (meme_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def embed_query_face(
    image: Image.Image, detector: FaceDetector | None = None, device: str | None = None
) -> np.ndarray | None:
    """Embedding do rosto principal (maior área) de uma foto de consulta. ``None`` se não houver."""
    detector = detector or get_detector(device)
    faces = detector.detect(image)
    if not faces:
        return None
    best = max(faces, key=lambda f: f.bbox[2] * f.bbox[3])
    return best.embedding
