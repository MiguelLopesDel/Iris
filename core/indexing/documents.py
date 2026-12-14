"""Which photos are documents, and of what kind.

People photograph their ID card, a bill to pay, a payment receipt, a doctor's
prescription, and then cannot find them among thousands of pictures. This
sorts them out without any new processing: it compares the CLIP embedding each
item already has with short descriptions of each kind of document, and reads
the OCR text the indexer already extracted for the cues that settle a kind
(a CPF, "CARTEIRA NACIONAL DE HABILITAÇÃO", a boleto's digit line).

An item counts as a document only when it looks more like a document than like
any of the usual non-documents a phone fills with -- media, screenshots of
posts and chats, people, food -- because text on a picture is not enough: a
meme has text too.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import numpy as np

TABLE = "document_kinds"
STATE = "document_kinds_state"
_SQL_CHUNK = 500


@dataclass(frozen=True)
class DocumentKind:
    key: str
    title: str
    # English: CLIP was trained on English captions.
    prompts: tuple[str, ...]
    # On accent-free, upper-case OCR text. One hit settles the kind.
    patterns: tuple[str, ...] = ()


KINDS: tuple[DocumentKind, ...] = (
    DocumentKind(
        "identidade",
        "Identidade",
        (
            "a photo of a national identity card",
            "a photo of a driver's license card",
            "a photo of a passport page with a portrait",
            "an id card with a portrait photo and personal data",
        ),
        (
            r"CARTEIRA DE IDENTIDADE",
            r"CARTEIRA NACIONAL DE HABILITACAO",
            r"REGISTRO GERAL",
            r"REPUBLICA FEDERATIVA DO BRASIL.*(IDENTIDADE|HABILITACAO|PASSAPORTE)",
        ),
    ),
    DocumentKind(
        "boletos",
        "Boletos e contas",
        (
            "a photo of a bank payment slip with a barcode",
            "a photo of a utility bill",
            "a printed bill with a barcode and a due date",
        ),
        (
            r"\d{5}\.?\d{5} ?\d{5}\.?\d{6} ?\d{5}\.?\d{6} ?\d ?\d{14}",
            r"LINHA DIGITAVEL",
            r"\bBENEFICIARIO\b.*\bVENCIMENTO\b|\bVENCIMENTO\b.*\bBENEFICIARIO\b",
        ),
    ),
    DocumentKind(
        "comprovantes",
        "Comprovantes",
        (
            "a screenshot of a bank transfer receipt",
            "a payment confirmation receipt",
            "a screenshot of a banking app showing a completed payment",
        ),
        (
            r"COMPROVANTE DE (PAGAMENTO|TRANSFERENCIA|PIX)",
            r"\bCOMPROVANTE\b.*\bPIX\b|\bPIX\b.*\bCOMPROVANTE\b",
            r"TRANSFERENCIA (REALIZADA|EFETUADA|ENVIADA)",
        ),
    ),
    DocumentKind(
        "notas",
        "Notas fiscais",
        (
            "a printed store receipt",
            "a photo of an invoice",
            "a long thermal paper receipt from a shop",
        ),
        (
            r"NOTA FISCAL",
            r"\bNFC?-?E\b",
            r"CUPOM FISCAL",
            r"\bDANFE\b",
        ),
    ),
    DocumentKind(
        "saude",
        "Saúde",
        (
            "a medical prescription on paper",
            "a printed medical exam result",
            "a doctor's note on a clinic letterhead",
        ),
        (
            r"\bRECEITUARIO\b",
            r"\bCRM\b.{0,12}\d{4,}",
            r"RESULTADO DE EXAME|LAUDO (MEDICO|DE EXAME)|HEMOGRAMA",
        ),
    ),
    DocumentKind(
        "outros",
        "Outros documentos",
        (
            "a photo of a paper document",
            "a scanned printed page with text",
            "a filled paper form",
            "a contract with a signature",
        ),
    ),
)

# What a phone is otherwise full of. A document must look more like a document
# than like any of these, which keeps memes and screenshots of posts out.
CONTRAST_PROMPTS: tuple[str, ...] = (
    "a meme with a caption",
    "a screenshot of a social media post",
    "a screenshot of a chat conversation",
    "a screenshot of a video",
    "a photo of people",
    "a selfie",
    "a photo of food",
    "a landscape photo",
    "a cartoon or anime drawing",
    "a photo of a pet",
    "a portrait photo of a person",
    "an emoji or an icon",
    "a logo on a plain background",
)

# The lowest similarity a document prompt must reach at all, so that a picture
# unlike everything (a black frame) is not called a document by elimination.
MIN_SCORE = 0.17
# How much more a document prompt must score than the best contrast. Measured
# on a real library: at 0.01 portraits and icons slipped in; at 0.02, with
# readable text required as well, the picks were camera shots of paper and
# screenshots of apps.
MARGIN = 0.02
# A document has text on it. Requiring some OCR text keeps out what merely
# looks formal -- a portrait, an emoji, a logo -- which the image alone let in.
MIN_TEXT = 20

_BY_KEY = {kind.key: kind for kind in KINDS}
_COMPILED = [(kind.key, [re.compile(p) for p in kind.patterns]) for kind in KINDS]


def _rules_version() -> str:
    payload = json.dumps(
        {
            "kinds": [(k.key, k.prompts, k.patterns) for k in KINDS],
            "contrast": CONTRAST_PROMPTS,
            "min_score": MIN_SCORE,
            "margin": MARGIN,
            "min_text": MIN_TEXT,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


RULES_VERSION = _rules_version()


@dataclass(frozen=True)
class DocumentKindsState:
    """Catalogue change number and classification settings persisted in SQLite."""

    seq: int
    model_key: str
    rules_version: str


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone()
        is not None
    )


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Create the persisted document-kind tables if absent. Idempotent."""
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {TABLE} ("
        " media_id INTEGER PRIMARY KEY,"
        " kind TEXT NOT NULL"
        ")"
    )
    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {STATE} ("
        " id INTEGER PRIMARY KEY CHECK (id = 1),"
        " seq INTEGER NOT NULL,"
        " model_key TEXT NOT NULL DEFAULT '',"
        " rules_version TEXT NOT NULL DEFAULT ''"
        ")"
    )


def read_state(conn: sqlite3.Connection) -> DocumentKindsState | None:
    """Persisted classification state, or None when absent (read-only)."""
    if not (_has_table(conn, TABLE) and _has_table(conn, STATE)):
        return None
    row = conn.execute(f"SELECT seq, model_key, rules_version FROM {STATE} WHERE id = 1").fetchone()
    if row is None:
        return None
    return DocumentKindsState(seq=int(row[0]), model_key=str(row[1]), rules_version=str(row[2]))


def load_all(conn: sqlite3.Connection) -> dict[int, str]:
    """Read all persisted (media_id -> document kind) rows."""
    return {int(row[0]): str(row[1]) for row in conn.execute(f"SELECT media_id, kind FROM {TABLE}")}


def replace_all(
    conn: sqlite3.Connection,
    kinds: dict[int, str],
    *,
    seq: int,
    model_key: str,
    rules_version: str = RULES_VERSION,
) -> None:
    """Atomically replace all persisted document kinds and record ``seq``."""
    ensure_tables(conn)
    try:
        conn.execute(f"DELETE FROM {TABLE}")
        if kinds:
            conn.executemany(
                f"INSERT INTO {TABLE} (media_id, kind) VALUES (?, ?)",
                ((int(media_id), kind) for media_id, kind in kinds.items()),
            )
        conn.execute(
            f"INSERT OR REPLACE INTO {STATE} (id, seq, model_key, rules_version) VALUES (1, ?, ?, ?)",
            (int(seq), model_key, rules_version),
        )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def apply_delta(
    conn: sqlite3.Connection,
    *,
    updated: dict[int, str | None],
    removed: Iterable[int],
    seq: int,
    model_key: str,
    rules_version: str = RULES_VERSION,
) -> None:
    """Persist incremental document-kind updates and removals, advancing ``seq``."""
    ensure_tables(conn)
    to_delete = sorted({int(i) for i in removed} | {int(i) for i, kind in updated.items() if kind is None})
    to_upsert = [(int(i), kind) for i, kind in updated.items() if kind is not None]
    try:
        for start in range(0, len(to_delete), _SQL_CHUNK):
            chunk = to_delete[start : start + _SQL_CHUNK]
            marks = ",".join("?" * len(chunk))
            conn.execute(f"DELETE FROM {TABLE} WHERE media_id IN ({marks})", chunk)  # noqa: S608
        if to_upsert:
            conn.executemany(
                f"INSERT OR REPLACE INTO {TABLE} (media_id, kind) VALUES (?, ?)",
                to_upsert,
            )
        conn.execute(
            f"INSERT OR REPLACE INTO {STATE} (id, seq, model_key, rules_version) VALUES (1, ?, ?, ?)",
            (int(seq), model_key, rules_version),
        )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def kind_titles() -> list[tuple[str, str]]:
    return [(kind.key, kind.title) for kind in KINDS]


def _plain(text: str) -> str:
    """Upper case without accents, which is how OCR text is compared."""
    decomposed = unicodedata.normalize("NFD", text.upper())
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def kind_from_text(text: str | None) -> str | None:
    """The kind the OCR text settles, or None when it settles none."""
    if not text:
        return None
    plain = " ".join(_plain(text).split())
    for key, patterns in _COMPILED:
        if any(p.search(plain) for p in patterns):
            return key
    return None


@dataclass(frozen=True)
class PromptMatrix:
    """Every prompt's embedding, row by row, and which kind each row stands for
    (None for a contrast prompt)."""

    vectors: np.ndarray
    owners: tuple[str | None, ...]


def build_prompts(encode: Callable[[str], np.ndarray]) -> PromptMatrix:
    rows: list[np.ndarray] = []
    owners: list[str | None] = []
    for kind in KINDS:
        for prompt in kind.prompts:
            rows.append(np.asarray(encode(prompt), dtype=np.float32).reshape(-1))
            owners.append(kind.key)
    for prompt in CONTRAST_PROMPTS:
        rows.append(np.asarray(encode(prompt), dtype=np.float32).reshape(-1))
        owners.append(None)
    vectors = np.vstack(rows)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True).clip(min=1e-12)
    return PromptMatrix(vectors, tuple(owners))


def classify(
    image_matrix: np.ndarray | None,
    present: np.ndarray | None,
    prompts: PromptMatrix | None,
    texts: dict[int, str],
) -> dict[int, str]:
    """Position → document kind, for every position that is a document.

    ``texts`` holds each position's OCR text. Its cues are specific enough to
    settle a kind on their own, whatever the picture looks like -- a Pix
    receipt is a screenshot to the eye. For the rest that carry some text, the
    image decides: a
    embedding row (where ``present``; any scale) that looks more like a
    document than like any contrast is one, of the kind of its closest prompt.
    """
    result: dict[int, str] = {}
    for position, text in texts.items():
        kind = kind_from_text(text)
        if kind is not None:
            result[position] = kind
    if image_matrix is None or prompts is None or not len(image_matrix):
        return result
    # Only items with enough readable OCR text, an image vector, and no kind
    # already settled by text cues need visual scoring: skip reading every
    # other photo's embedding from disk.
    limit = len(image_matrix)
    candidates = sorted(
        position
        for position, text in texts.items()
        if position not in result
        and 0 <= position < limit
        and len(text.strip()) >= MIN_TEXT
        and (present is None or bool(present[position]))
    )
    if not candidates:
        return result
    indices = np.asarray(candidates, dtype=np.int64)
    sample = (
        image_matrix.gather(indices)
        if hasattr(image_matrix, "gather")
        else np.asarray(image_matrix[indices], dtype=np.float32)
    )
    norms_fn = getattr(image_matrix, "norms", None)
    all_norms = None if norms_fn is None else norms_fn()
    if all_norms is not None:
        norms = np.asarray(all_norms, dtype=np.float32)[indices].copy()
    else:
        norms = np.linalg.norm(sample, axis=1)
    norms[norms == 0] = 1.0
    scores = (sample @ prompts.vectors.T) / norms[:, None]
    owners = np.array([o if o is not None else "" for o in prompts.owners])
    is_doc = owners != ""
    doc_scores = np.where(is_doc, scores, -np.inf)
    best_doc = doc_scores.max(axis=1)
    best_contrast = np.where(is_doc, -np.inf, scores).max(axis=1)
    mask = (best_doc >= MIN_SCORE) & (best_doc - best_contrast >= MARGIN)
    closest = doc_scores.argmax(axis=1)
    for offset in np.flatnonzero(mask).tolist():
        result[candidates[offset]] = str(owners[closest[offset]])
    return result
