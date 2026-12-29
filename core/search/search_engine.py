from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from deep_translator import GoogleTranslator
from PIL import Image

import core.search.phrase_index as phrase_index
import core.search.text_index as text_index
from core.ai import compute_device, model_host, model_process
from core.ai.embedding_models import DEFAULT_MODEL as DEFAULT_MODEL  # historical re-export
from core.ai.embedding_models import (
    EmbeddingEncoder,
    is_siglip,
    resolve_embedding_model,
)
from core.catalog import catalog_changes, catalog_views
from core.catalog.catalog_views import CatalogStep
from core.catalog.db_manager import DatabaseManager
from core.catalog.record_catalog import (
    COLD_AS_TEXT,
    COLD_COLUMNS,
    UNRESOLVED,
    AlignedVectors,
    AudioVectors,
    ColdStore,
    LazyPaths,
    RecordCatalog,
    RecordColumns,
    prefetch_page,
)
from core.catalog.record_text import SCORING_COLUMNS, TEXT_COLUMNS, TextStore
from core.search import query_translation, vector_sidecar
from core.search.search_types import (
    STOP_WORDS,
    IndexRecord,
    SearchOptions,
    SearchResult,
    normalize_text,
    parse_query_terms,
)
from core.search.vector_store import VectorStore

logger = logging.getLogger("iris")

# Fewer items than this on either side and the score statistics used to put
# descriptions on the image scale say little; see IrisEngine._on_image_scale.
_CALIBRATION_MIN = 50
# Iris's scale for text search scores. Each model places a query's similarities
# around its own level: on one real library CLIP ViT-L/14 put a query's mean
# image score at 0.08-0.16 with a spread of 0.025-0.036, SigLIP 2 at -0.03-0.07
# with 0.016-0.035, and a close match 4-8 spreads above the mean under both.
# The search thresholds (0.30 precise, 0.15 balanced), the text bonus and the
# lexical weight are numbers on one scale, so a text search's semantic scores
# are moved to this one: a score's standing among the whole catalogue's for
# that query (its distance from the mean, in spreads) placed around these.
# They are where CLIP already sat, so its users see the scores they knew.
_SEARCH_SCORE_MEAN = 0.12
_SEARCH_SCORE_SPREAD = 0.03
# Fewest candidates a first answer takes from each kind of vector. Measured on
# real vectors (similar search, 10% of the regions): 100 candidates put a
# median 90% of the final ten on the first screen and at worst none; 600, a
# median 100% and at worst six.
_FIRST_STAGE_POOL = 600

# Whether a description embedding was made from any text. Items processed
# without a caption model carry "Tags: N/A. Visual: N/A", an empty caption or
# taxonomy labels only, and the vector of that near-empty text sits about as
# close to every short query: measured on a real library it scored 0.79 for
# "pombo" on thousands of items, while a photo that matched by image scored
# 0.26 and fell out of the results. A description counts when it has a real
# caption after "Visual:" or the item has extracted text.
_INFORMATIVE_DESCRIPTION = vector_sidecar.INFORMATIVE_DESCRIPTION
# idx_media_loaded holds the informative flag as an expression. SQLite reads an
# expression from an index without the table only since 3.47; before that,
# using the index means reading the index and every row, so the whole-library
# read scans the table, as it did before the index existed.
_LOADED_FROM = "media" if sqlite3.sqlite_version_info >= (3, 47, 0) else "media NOT INDEXED"

# A smaller checkpoint for machines with few CPU cores and shared video memory.
# The index and query encoder must always use the same checkpoint.
LOW_RESOURCE_MODEL = "sentence-transformers/clip-ViT-B-32"
DEFAULT_WEIGHTS = {"balance": 0.5, "text_bonus": 2.0, "lexical_weight": 0.25}

VIDEO_EXTENSIONS = frozenset({".mp4", ".webm", ".mkv", ".mov", ".ogg"})
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"})
# The audio files the indexer accepts (core/indexing/indexer.py). ".ogg" stays a video:
# it has carried both, and the gallery always listed it with the videos.
AUDIO_EXTENSIONS = frozenset({".mp3", ".opus", ".flac", ".wav", ".aac", ".m4a"})
MEDIA_KIND_EXTENSIONS = {
    "image": IMAGE_EXTENSIONS,
    "video": VIDEO_EXTENSIONS,
    "audio": AUDIO_EXTENSIONS,
}


def media_kind(filename: str) -> str:
    """"image", "video" or "audio": what a client should show the file as."""
    ext = os.path.splitext(filename)[1].lower()
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    return "image"


def media_type_extensions(media_type: str) -> frozenset[str] | None:
    """The extensions a ``media_type`` filter keeps; None keeps everything."""
    return MEDIA_KIND_EXTENSIONS.get(media_type)


def queries_may_leave_the_machine() -> bool:
    """Se a consulta pode ser enviada ao tradutor externo.

    O modelo de busca (``clip-ViT-L-14``) foi treinado em inglês, então buscar
    em português sem traduzir degrada bastante o resultado. O preço é que o
    texto digitado sai da máquina rumo ao Google Translate — a mídia não sai, a
    consulta sim. Quem prefere privacidade a qualidade de busca desliga com
    ``IRIS_TRANSLATE_QUERIES=0``; antes disso não havia como, porque o
    interruptor na interface era ``checked hidden``.
    """
    return os.environ.get("IRIS_TRANSLATE_QUERIES", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


# Where each ranking column sits in the folded tuple, and what it is worth.
# Positions rather than names: this runs once per candidate per query.
_OCR = TEXT_COLUMNS.index("texto_extraido")
_TAGS = TEXT_COLUMNS.index("tags")
_LEXICAL_WEIGHTS: tuple[tuple[int, float], ...] = (
    (_TAGS, 1.4),
    (_OCR, 1.3),
    (TEXT_COLUMNS.index("descricao_ia"), 1.0),
    (TEXT_COLUMNS.index("objects"), 1.1),
    (TEXT_COLUMNS.index("style"), 1.1),
    (TEXT_COLUMNS.index("source_work"), 1.4),
    (TEXT_COLUMNS.index("humor"), 1.0),
    (TEXT_COLUMNS.index("context"), 1.1),
)
# Everything the caption pipeline produced, as opposed to what the image itself
# showed in text: the multiplier weighs the two differently.
_DESCRIPTIVE: tuple[int, ...] = tuple(
    position for position, _ in _LEXICAL_WEIGHTS if position not in (_TAGS, _OCR)
)
# The columns the multiplier counts as text, as bits of a column mask over
# SCORING_COLUMNS (the same positions as TEXT_COLUMNS).
_TEXT_BITS = sum(1 << position for position in (_OCR, *_DESCRIPTIVE))


@dataclass
class _WordHits:
    """Where a candidate holds the query's words, read from the word index instead of its text."""

    # Per query word, a bit per scoring column holding it.
    words: list[int]
    # Per pair of consecutive query words, whether it is held.
    pairs: list[bool]
    # Whether the whole query is held.
    whole: bool

@dataclass(frozen=True)
class _QueryText:
    """The folded query, prepared once and read by every candidate."""

    words: list[str]
    normalized: str
    bigrams: list[str]
    total_weight: int


# How many records are warmed at once when the whole catalogue is walked.
# Smaller than the store's cache so a chunk survives until it has been read.
_TEXT_CHUNK = 512


# Query words of up to this many letters match whole words only; longer ones
# also match the start of a word ("fuma" finds "fumando"). Matched anywhere, a
# word matched inside others: on a real library the translated "man" found
# "human" in nearly every tag list, "mar" found "smart" and "pro" "profile",
# and screenshots full of text outranked the item the query described.
_WHOLE_WORD_LENGTH = 3


def _has_term(text: str, term: str) -> bool:
    """Whether folded ``text`` holds ``term`` as a word, or a word starting with it."""
    whole = len(term) <= _WHOLE_WORD_LENGTH
    start = text.find(term)
    while start >= 0:
        end = start + len(term)
        if (start == 0 or not text[start - 1].isalnum()) and (
            not whole or end == len(text) or not text[end].isalnum()
        ):
            return True
        start = text.find(term, start + 1)
    return False


def _weighted_mean(signals: list[tuple[float, bool, float]]) -> float | None:
    """Weighted mean over the signals an item actually has.

    Ranking blends an image score and a description score, and not every item
    carries both. Substituting a value for the missing one puts absence into the
    arithmetic, where it becomes whatever that value happens to do: a zero
    outranks anything genuinely dissimilar, and a sentinel below the domain
    turns into a penalty scaled by a weight that means something else. Averaging
    only over what exists keeps absence out of the numbers.

    Returns None when no available signal carries weight -- balance 0 on an item
    with no description, say. That item has no score for this query rather than
    a score built from a signal the query asked to ignore.
    """
    total = 0.0
    weight_sum = 0.0
    for weight, available, value in signals:
        if not available or weight <= 0.0:
            continue
        total += weight * value
        weight_sum += weight
    if weight_sum <= 0.0:
        return None
    return total / weight_sum


def _folded_name_labels(records, positions: np.ndarray) -> list[str]:
    names = records.columns.arquivo
    return [normalize_text(Path(str(names[p])).name) for p in positions.tolist()]


def folded_file_names(holder, records) -> catalog_views.PositionTexts:
    """Each position's file name folded for matching, following the catalogue (core/catalog_views).

    Kept on ``holder``. Folding every name on each filename search was a pass
    of string work over the whole library; after a catch-up only the names
    that came in are folded.
    """
    followed = getattr(holder, "_iris_folded_names", None)
    if followed is None:
        followed = catalog_views.followed_texts(
            lambda recs, positions: _folded_name_labels(recs, positions)
        )
        try:
            holder._iris_folded_names = followed
        except AttributeError:
            pass
    return followed.get(None, records)


def _top_indices(scores: np.ndarray, limit: int) -> list[int]:
    """Positions of the ``limit`` highest finite scores, best first."""
    finite = np.flatnonzero(np.isfinite(scores))
    if finite.size == 0 or limit <= 0:
        return []
    if finite.size > limit:
        finite = finite[np.argpartition(-scores[finite], limit - 1)[:limit]]
    return finite[np.argsort(-scores[finite], kind="stable")].tolist()


# Below this many changes a catalogue is always followed change by change; above
# it, only while they are under a quarter of it (past that, reading it all again
# reads less than reading the changes one by one).
_FOLLOW_MIN = 10_000
_UNRESOLVED_PATH = UNRESOLVED


@dataclass
class _Rows:
    """Rows of ``media`` as aligned columns, in id order."""

    ids: np.ndarray
    arquivo: np.ndarray
    file_size: np.ndarray
    file_mtime: np.ndarray
    library_id: np.ndarray
    informative: np.ndarray
    stamps: np.ndarray

    @classmethod
    def from_fetched(cls, block: list[tuple]) -> _Rows:
        """Columns of one ``fetchmany`` block, so its row tuples can go at once."""
        if not block:
            return cls.empty()
        ids, names, sizes, mtimes, libraries, informative, stamps = zip(*block, strict=True)
        del block
        arquivo = np.empty(len(names), dtype=object)
        arquivo[:] = names
        return cls(
            ids=np.asarray(ids, dtype=np.int64),
            arquivo=arquivo,
            file_size=np.asarray(sizes, dtype=np.int64),
            # None becomes NaN in a float array.
            file_mtime=np.asarray(
                [np.nan if value is None else value for value in mtimes], dtype=np.float64
            ),
            library_id=np.asarray(libraries, dtype=np.int64),
            informative=np.asarray(informative, dtype=bool),
            stamps=np.asarray(stamps, dtype=np.int64),
        )

    @classmethod
    def concat(cls, parts: list[_Rows]) -> _Rows:
        if not parts:
            return cls.empty()
        if len(parts) == 1:
            return parts[0]
        return cls(
            **{
                field: np.concatenate([getattr(part, field) for part in parts])
                for field in cls.__dataclass_fields__
            }
        )

    @classmethod
    def read(cls, cursor, size: int = 20000) -> _Rows:
        """Every row of an executed cursor, converted block by block.

        Holding all row tuples until the end made the load's peak about twice
        the catalogue, and left the heap fragmented after they were freed.
        """
        parts = []
        while block := cursor.fetchmany(size):
            parts.append(cls.from_fetched(block))
            del block
        return cls.concat(parts)

    @classmethod
    def empty(cls) -> _Rows:
        return cls(
            ids=np.zeros(0, dtype=np.int64),
            arquivo=np.empty(0, dtype=object),
            file_size=np.zeros(0, dtype=np.int64),
            file_mtime=np.zeros(0, dtype=np.float64),
            library_id=np.zeros(0, dtype=np.int64),
            informative=np.zeros(0, dtype=bool),
            stamps=np.zeros(0, dtype=np.int64),
        )


def resolve_media_path(
    library_roots: dict[int, Path],
    media_root: Path,
    caminho: str,
    relative_path: str | None = None,
    *,
    storage_path: str | None = None,
    library_id: int | None = None,
) -> str | None:
    """Where an item's file is: the first candidate found on disk, else the first candidate."""
    candidates: list[Path] = []
    if storage_path and library_id is not None:
        library_root = library_roots.get(int(library_id))
        if library_root:
            candidates.append(library_root / storage_path)
    if relative_path:
        candidates.append(media_root / relative_path)
    if caminho:
        path = Path(caminho)
        candidates.append(path if path.is_absolute() else Path.cwd() / path)
        candidates.append(media_root / path.name)

    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return str(candidates[0]) if candidates else None


def stored_path_resolver(db_path: Path | str, media_root: Path | str) -> Callable[..., str | None]:
    """:func:`resolve_media_path` for a library whose catalogue is not loaded."""
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT id, root_path FROM media_libraries").fetchall()
    finally:
        conn.close()
    # As DatabaseManager reads them for a loaded catalogue.
    library_roots = {int(library_id): Path(str(root_path)).resolve() for library_id, root_path in rows}
    root = Path(media_root)
    return lambda *args, **kwargs: resolve_media_path(library_roots, root, *args, **kwargs)


def _positions_of(sorted_ids: np.ndarray, ids: np.ndarray) -> np.ndarray:
    """Where each of ``ids`` sits in ``sorted_ids``, or -1."""
    ids = np.asarray(ids, dtype=np.int64)
    if not len(sorted_ids) or not len(ids):
        return np.full(len(ids), -1, dtype=np.int64)
    found = np.minimum(np.searchsorted(sorted_ids, ids), len(sorted_ids) - 1)
    return np.where(sorted_ids[found] == ids, found, -1).astype(np.int64)


def _as_object(values) -> np.ndarray:
    out = np.empty(len(values), dtype=object)
    out[:] = list(values)
    return out


def _carry_vectors(vectors: AlignedVectors | None, carry):
    """The vector pointers of the current state moved to the next state's positions."""
    if vectors is None:
        return None
    extra_row = carry(vectors.extra_row, -1)
    return SimpleNamespace(
        width=vectors.width,
        base=vectors.base,
        base_norms=vectors.base_norms,
        base_identity=vectors.base_identity,
        base_row=carry(vectors.base_row, -1),
        extra=vectors.extra,
        extra_row=extra_row,
        extra_positions=np.flatnonzero(extra_row >= 0),
        present=carry(vectors.present, False),
    )


def _compact_extra(extra: np.ndarray, extra_row: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Drop rows held in memory that no position points at any more, once they are most of it."""
    used = np.flatnonzero(extra_row >= 0)
    if len(extra) <= 1024 or 2 * len(used) >= len(extra):
        return extra, extra_row
    rows = extra_row[used]
    extra_row = extra_row.copy()
    extra_row[used] = np.arange(len(used), dtype=np.int64)
    return np.ascontiguousarray(extra[rows]), extra_row


def _audio_column(audio) -> SimpleNamespace:
    """What VectorStore.build_audio_index reads: a catalogue-like holder of the audio column."""
    return SimpleNamespace(columns=SimpleNamespace(audio_embedding=audio))


def _follow_audio(
    before: AudioVectors | None,
    moved: np.ndarray | None,
    left: np.ndarray,
    entered: np.ndarray,
    audio: np.ndarray,
    changed: bool,
) -> AudioVectors | None:
    """The audio index of the next catalogue state, made from the last one's.

    Its rows keep their vectors: they only take their items' new positions;
    rows of items that left or changed go, and the vectors of the items that
    came in or changed are added. None to have it built from the whole column.
    """
    if before is None:
        return None
    old_positions = np.asarray(before.positions, dtype=np.int64)
    if not changed:
        if moved is None:
            return before
        return AudioVectors(before.matrix, moved[old_positions].tolist(), before.index)
    keep = ~np.isin(old_positions, left)
    kept = old_positions[keep]
    if moved is not None:
        kept = moved[kept]
    blocks = [before.matrix[keep]] if before.matrix is not None and keep.any() else []
    fresh = [p for p in entered.tolist() if audio[p] is not None and len(audio[p]) > 0]
    try:
        import faiss

        if fresh:
            vectors = np.array([audio[p] for p in fresh], dtype=np.float32)
            faiss.normalize_L2(vectors)
            blocks.append(vectors)
        positions = np.concatenate([kept, np.asarray(fresh, dtype=np.int64)])
        if not len(positions):
            return AudioVectors(None, [], None)
        matrix = np.vstack(blocks)
        order = np.argsort(positions, kind="stable")
        matrix, positions = np.ascontiguousarray(matrix[order]), positions[order]
        index = faiss.IndexFlatIP(matrix.shape[1])
        index.add(matrix)
    except ValueError:  # vectors of another width (a model change): built whole
        return None
    return AudioVectors(matrix, positions.tolist(), index)


# The different model names of a catalogue, each found by one search of their
# index from the one before: DISTINCT walks an entry of every item.
_MODEL_NAMES_SQL = """
WITH RECURSIVE names(name) AS (
    SELECT MIN(model_name) FROM media WHERE model_name > ''
    UNION ALL
    SELECT (SELECT MIN(model_name) FROM media WHERE model_name > names.name) FROM names WHERE names.name IS NOT NULL
)
SELECT name FROM names WHERE name IS NOT NULL
"""


def _once_more_if_ended(encode: Callable[[], Any]) -> Any:
    """``encode()``, tried again once if the model's process ended under it.

    A tower runs in a process of its own (core/ai/model_process); the kernel
    may end it for memory, or it may be let go between two calls of one
    search. The host loads it again on the next request.
    """
    try:
        return encode()
    except model_process.ChildDied:
        logger.warning("search model process ended during a search; loading it again")
        return encode()


class IrisEngine:
    # Defaults for an engine made without __init__ (tests build bare ones):
    # no model being read, no device chosen yet.
    _host: model_host.ModelHost | model_host.FixedHost | None = None
    _load_model = False
    _device: str | None = None
    _device_lock: threading.Lock = threading.Lock()
    _catch_up_lock: threading.Lock = threading.Lock()
    _face_lock: threading.Lock = threading.Lock()
    _face_index = None
    _face_ids: np.ndarray | None = None
    _faces_version: int | None = None
    _face_meme_ids: list[int] = []  # replaced, never mutated in place
    _loaded_version: int | None = None
    _dados_cache: list[dict[str, Any]] | None = None

    # The vectors belong to the catalogue state they were placed for, so one
    # swap of ``records`` moves all of them at once (see catch_up).
    @property
    def image_matrix(self) -> AlignedVectors | None:
        return getattr(self.records, "image_vectors", None)

    @property
    def desc_matrix(self) -> AlignedVectors | None:
        return getattr(self.records, "desc_vectors", None)

    @property
    def _desc_present(self) -> np.ndarray | None:
        desc = self.desc_matrix
        return None if desc is None else desc.present

    @property
    def _audio(self) -> AudioVectors | None:
        return getattr(self.records, "audio", None)

    @property
    def audio_index(self):
        audio = self._audio
        return None if audio is None else audio.index

    @property
    def audio_matrix(self) -> np.ndarray | None:
        audio = self._audio
        return None if audio is None else audio.matrix

    @property
    def audio_record_indices(self) -> list[int]:
        audio = self._audio
        return [] if audio is None else audio.positions

    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        model_name: str | None = None,
        media_root: str | os.PathLike[str] | None = None,
        weights_path: str | os.PathLike[str] = "data/best_weights.json",
        load_model: bool = True,
        device: str | None = None,
        encoder: EmbeddingEncoder | None = None,
    ):
        self.db_path = Path(db_path or self._default_db_path())
        self.db = DatabaseManager(self.db_path)
        self.vector_store = VectorStore(self.db_path)
        
        self.model_name = model_name or resolve_embedding_model()
        self.media_root = Path(media_root or ".").resolve()
        self._device = device
        self._device_lock = threading.Lock()
        # The model is held by core/model_host, shared by every library searched
        # with it, loaded a tower at a time when a search needs it. A given
        # encoder (tests, a shared fake) is used as it is.
        self._host = model_host.FixedHost(encoder) if encoder is not None else None
        self._load_model = load_model and encoder is None
        self.weights = self._load_weights(Path(weights_path))
        
        self.library_roots = self.db.get_library_roots()
        self._norm_cache: dict[str, np.ndarray] = {}
        self._last_scores: dict[str, tuple[tuple[str, bytes], np.ndarray]] = {}
        self._text_store: TextStore | None = None
        self._catch_up_lock = threading.Lock()
        self._face_lock = threading.Lock()
        self._install(self._load_records(), changed=None)

        if self._load_model and model_host.policy().mode == "always":
            # Kept ready for the first search: read after the catalogue, while the
            # server already answers. It starts last on purpose: importing torch
            # and assembling weights is Python work that holds the GIL, and
            # running it alongside the catalogue load made both slow.
            threading.Thread(target=self._preload_text_tower, name="iris-model", daemon=True).start()
        if self._load_model:
            threading.Thread(target=self._measure_read_costs, name="iris-read-costs", daemon=True).start()
        self._clap_model = None
        self._clap_processor = None

        self._catalog_model_checked = False

    @property
    def device(self) -> str:
        """The compute device, chosen the first time it is needed (it imports torch)."""
        if self._device is None:
            with self._device_lock:
                if self._device is None:
                    self._device = self._detect_device()
        return self._device

    @device.setter
    def device(self, value: str) -> None:
        self._device = value

    @property
    def host(self) -> model_host.ModelHost | model_host.FixedHost | None:
        """Where the model lives; None for an engine made without one."""
        if self._host is None and self._load_model:
            self._host = model_host.host_for(self.model_name, self.device)
        return self._host

    def tower(self, tower: str) -> EmbeddingEncoder:
        """The text or image tower, loaded if needed; raises ModelUnavailable."""
        host = self.host
        if host is None:
            raise model_host.ModelUnavailable("off", "Search model is not loaded.")
        return host.get(tower)

    @property
    def model(self) -> EmbeddingEncoder | None:
        """The text tower, or None when it cannot be had (turned off, no memory, failed)."""
        try:
            return self.tower(model_host.TEXT)
        except model_host.ModelUnavailable:
            return None

    @model.setter
    def model(self, value: EmbeddingEncoder | None) -> None:
        self._host = model_host.FixedHost(value) if value is not None else None
        self._load_model = False

    def warm_text_search(self) -> bool:
        """Start loading what a text search needs, in the background (core/ai/model_host).

        True if anything started; never raises.
        """
        if not self._load_model:
            return False
        try:
            return model_host.warm_text_search(self.host)
        except Exception:  # noqa: BLE001 - a warm-up must never fail the request
            logger.exception("search model warm-up failed")
            return False

    def _measure_read_costs(self) -> None:
        """Time the disk and the CPU a content search prices its reads with, ahead of it.

        The host is resolved first, as a search does: the CPU's rate is kept
        apart for when torch is loaded in this process (core/library/read_cost),
        so it is measured in the state the search will find.
        """
        try:
            _ = self.host
            for matrix in (self.image_matrix, self.desc_matrix):
                if isinstance(matrix, AlignedVectors):
                    matrix.measure_costs()
        except Exception:  # noqa: BLE001 - a search measures them itself
            logger.exception("measuring the read costs ahead failed")

    def _preload_text_tower(self) -> None:
        try:
            if self.host is None:
                raise model_host.ModelUnavailable("off", "Search model is not loaded.")
            model_host.load_text_tower_warm(self.host)
        except model_host.ModelUnavailable:
            # Searches say why; the upkeep retries (core/model_host.reap).
            logger.warning("search model %s not preloaded", self.model_name)

    @staticmethod
    def _detect_device() -> str:
        """Honours the instance's GPU choice; engines are rebuilt when it changes."""
        return compute_device.resolve("auto")

    @staticmethod
    def _default_db_path() -> str:
        if Path("data/teste_playground.db").exists():
            return "data/teste_playground.db"
        return "data/iris.db"

    def _load_weights(self, weights_path: Path) -> dict[str, float]:
        if not weights_path.exists():
            return dict(DEFAULT_WEIGHTS)
        try:
            with weights_path.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            return {
                "balance": float(loaded.get("balance", DEFAULT_WEIGHTS["balance"])),
                "text_bonus": float(
                    loaded.get("text_bonus", DEFAULT_WEIGHTS["text_bonus"])
                ),
                "lexical_weight": float(
                    loaded.get("lexical_weight", DEFAULT_WEIGHTS["lexical_weight"])
                ),
            }
        except (OSError, ValueError, TypeError):
            return dict(DEFAULT_WEIGHTS)

    def _load_records(self, use_sidecars: bool = True) -> RecordCatalog | list[IndexRecord]:
        self._loaded_version = None
        if not self.db_path.exists():
            return []

        conn = self.db.get_connection()
        columns = self.db.table_columns("media")
        if not columns:
            # DB file exists but was never indexed (no `media` table yet) —
            # treat as empty instead of crashing on the SELECT below.
            return []
        # Catalogues are moved to it by init_db; one opened without going
        # through it has no vectors to offer, rather than failing.
        vectors_table = bool(self.db.table_columns("media_vectors"))
        followed = (
            use_sidecars
            and vectors_table
            and {"id", "changed_seq"} <= columns
            and catalog_changes.current(conn) is not None
        )
        if followed:
            return self._load_followed(conn, columns)
        return self._load_whole(conn, columns, vectors_table)

    def _load_whole(self, conn, columns: set[str], vectors_table: bool) -> RecordCatalog | list[IndexRecord]:
        """Read a catalogue that keeps no change numbers, vectors included.

        Catalogues that went through init_db keep them and are loaded by
        _load_followed; this serves the rest (hand-built ones, very old ones),
        holding their vectors in memory as every catalogue once did.
        """
        try:
            select_columns = ["arquivo"]
            # Text is read by id when the catalogue has one. A schema without
            # `id` -- only very old ones -- has nothing to read it by, so there
            # the columns still come along with the row.
            text_columns = [name for name in TEXT_COLUMNS if name in columns]
            eager_text = "id" not in columns
            self._text_store = None if eager_text else TextStore(self.db, columns)
            if eager_text:
                select_columns.extend(text_columns)
            # Paths and hashes are read by id too (see ColdStore), for the same
            # reason and with the same exception.
            if eager_text:
                select_columns.extend(name for name in COLD_COLUMNS if name in columns)
            for optional in ["file_size", "file_mtime", "library_id"]:
                if optional in columns:
                    select_columns.append(optional)

            if "id" in columns:
                select_columns.append("id")
            if {"descricao_ia", "texto_extraido"} <= columns:
                select_columns.append(f"({_INFORMATIVE_DESCRIPTION}) AS desc_informative")
            if vectors_table:
                profile = vector_sidecar.catalogue_profile(conn)
                record_count = profile.records
                image_width, desc_width = profile.image_width, profile.desc_width
            else:
                record_count = image_width = desc_width = 0
            image_matrix = desc_matrix = None
            for column in ("embedding", "desc_embedding", "audio_embedding"):
                select_columns.append(f"v.{column} AS {column}" if vectors_table else f"NULL AS {column}")
            order_column = "id" if "id" in columns else "arquivo"
            source = "media"
            if vectors_table:
                source = "media LEFT JOIN media_vectors v ON v.media_id = media.rowid"
            sql = f"SELECT {', '.join(select_columns)} FROM {source} ORDER BY media.{order_column}"
            # Streamed, not fetched: fetchall held every row, blobs included,
            # while the matrices were filled from copies of the same bytes.
            rows = conn.execute(sql)
        finally:
            pass

        # Scalar metadata is kept columnar.  Retaining an IndexRecord for every
        # row costs an object plus a long run of pointers per item; the adapter
        # created below materialises one only when a caller asks for it.
        arquivos: list[str] = []
        eager_cold: list[tuple[Any, ...]] = []
        file_sizes: list[int] = []
        file_mtimes: list[float] = []
        library_ids: list[int] = []
        db_ids: list[int] = []
        audio_embeddings: list[np.ndarray | None] = []
        eager_text_values: list[tuple[str, ...] | None] = []
        image_present: list[bool] = []
        # Written straight into the matrices as rows stream past. Collecting the
        # vectors in a list first would have kept a second copy of every
        # embedding alive until the stacking finished, and a peak is not undone
        # by freeing it: the allocator keeps the arena.
        has_desc: list[bool] = []
        any_desc_vector = False
        for row in rows:
            position = len(arquivos)
            embedding_blob = row["embedding"]
            desc_blob = row["desc_embedding"]
            has_image = False
            vector = vector_sidecar.as_vector(embedding_blob, image_width)
            if vector is not None:
                if image_matrix is None:
                    image_matrix = np.zeros((record_count, image_width), dtype=np.float32)
                image_matrix[position] = vector
                has_image = True
            image_present.append(has_image)

            has_description = False
            desc_vector = vector_sidecar.as_vector(desc_blob, desc_width)
            if desc_vector is not None:
                if desc_matrix is None:
                    desc_matrix = np.zeros((record_count, desc_width), dtype=np.float32)
                desc_matrix[position] = desc_vector
                has_description = True
                any_desc_vector = True
            keys = row.keys()
            # A vector made from no text is not a description (see
            # _INFORMATIVE_DESCRIPTION); the item is judged on its image alone.
            if has_description and "desc_informative" in keys and not row["desc_informative"]:
                has_description = False
            has_desc.append(has_description)
            arquivos.append(row["arquivo"] or "")
            if eager_text:
                eager_cold.append(tuple(
                    ((row[name] if name in keys else None) or "") if name in COLD_AS_TEXT
                    else (row[name] if name in keys else None)
                    for name in COLD_COLUMNS
                ))
            file_sizes.append(int(row["file_size"]) if "file_size" in keys and row["file_size"] is not None else -1)
            file_mtimes.append(float(row["file_mtime"]) if "file_mtime" in keys and row["file_mtime"] is not None else float("nan"))
            library_ids.append(int(row["library_id"]) if "library_id" in keys and row["library_id"] is not None else -1)
            db_ids.append(int(row["id"]) if "id" in keys and row["id"] is not None else 0)
            audio_embeddings.append(
                np.frombuffer(row["audio_embedding"], dtype=np.float32).copy()
                if "audio_embedding" in keys and row["audio_embedding"]
                else None
            )
            eager_text_values.append(
                tuple(row[name] or "" if name in text_columns else "" for name in TEXT_COLUMNS)
                if eager_text
                else None
            )
        if not arquivos:
            return []
        # Kept even when some rows have no description embedding. Returning None
        # for the whole matrix, as this used to, silently switched off
        # description search for the entire catalogue because of one gap; a zero
        # row simply never matches.
        desc_matrix = desc_matrix if any_desc_vector else None
        desc_present = np.array(has_desc, dtype=bool) if any_desc_vector else None
        db_id_array = np.asarray(db_ids, dtype=np.int64)
        if eager_text:
            cold: dict[str, Sequence[Any]] = {
                name: tuple(row[position] for row in eager_cold)
                for position, name in enumerate(COLD_COLUMNS)
            }
        else:
            store = ColdStore(self.db, columns, db_id_array)
            cold = {name: store.view(name) for name in COLD_COLUMNS}
        columns = RecordColumns(
            arquivo=tuple(arquivos),
            caminho=cold["caminho"],
            # Found on disk when a request first needs the file, not here: one
            # stat per candidate for every item made it most of the load.
            resolved_path=LazyPaths(
                len(arquivos),
                lambda index: self.resolve_media_path(
                    cold["caminho"][index],
                    cold["relative_path"][index],
                    storage_path=cold["storage_path"][index],
                    library_id=library_ids[index] if library_ids[index] >= 0 else None,
                ),
            ),
            relative_path=cold["relative_path"],
            content_hash=cold["content_hash"],
            file_size=np.asarray(file_sizes, dtype=np.int64),
            file_mtime=np.asarray(file_mtimes, dtype=np.float64),  # None -> NaN
            library_id=np.asarray(library_ids, dtype=np.int64),
            storage_path=cold["storage_path"],
            source_path=cold["source_path"],
            db_id=db_id_array,
            audio_fingerprint=cold["audio_fingerprint"],
            audio_embedding=tuple(audio_embeddings),
            perceptual_hash=cold["perceptual_hash"],
            thumb_hash=cold["thumb_hash"],
            eager_text=tuple(eager_text_values),
            image_present=np.asarray(image_present, dtype=bool),
        )
        return RecordCatalog(
            columns,
            image_matrix=image_matrix,
            desc_matrix=desc_matrix,
            desc_present=desc_present,
            text_store=self._text_store,
            audio=self._audio_vectors(audio_embeddings),
        )


    # -- a catalogue that keeps change numbers ---------------------------------

    def _row_sql(self, columns: set[str]) -> str:
        """What is kept in memory of each item, in the order _Rows reads it."""
        informative = (
            f"({_INFORMATIVE_DESCRIPTION})" if {"descricao_ia", "texto_extraido"} <= columns else "1"
        )

        def column(name: str, empty: str) -> str:
            return f"IFNULL({name}, {empty})" if name in columns else empty

        mtime = "file_mtime" if "file_mtime" in columns else "NULL"
        return (
            f"SELECT id, {column('arquivo', "''")}, {column('file_size', '-1')}, {mtime},"
            f" {column('library_id', '-1')}, {informative}, changed_seq FROM {_LOADED_FROM}"
        )

    def _load_followed(self, conn, columns: set[str]) -> RecordCatalog | list[IndexRecord]:
        """Read the catalogue's rows, and take its vectors from the sidecars.

        Only ``media`` is scanned: which items have a vector the sidecars'
        flags say. Vectors written after the sidecars (items changed since
        their change number) are read by id, so a catalogue with uploads
        still waiting for their vectors loads like any other.
        """
        vector_sidecar.refresh(self.db_path)
        self._text_store = TextStore(self.db, columns)
        conn.execute("BEGIN")
        try:
            version = catalog_changes.current(conn)
            mapped = vector_sidecar.open_set(conn, self.db_path)
            cursor = conn.cursor()
            cursor.row_factory = None
            cursor.execute(f"{self._row_sql(columns)} ORDER BY id")
            rows = _Rows.read(cursor)
            # Few items have audio; the partial index finds them.
            audio_by_id = {
                int(media_id): np.frombuffer(blob, dtype=np.float32).copy()
                for media_id, blob in conn.execute(
                    "SELECT media_id, audio_embedding FROM media_vectors"
                    " WHERE audio_embedding IS NOT NULL AND LENGTH(audio_embedding) > 0"
                )
            }
        finally:
            conn.execute("COMMIT")
        self._loaded_version = version
        if not len(rows.ids):
            return []
        audio = np.empty(len(rows.ids), dtype=object)
        if audio_by_id:
            audio[:] = [audio_by_id.get(int(media_id)) for media_id in rows.ids]
        vectors = self._place_vectors(
            conn, rows.ids, rows.stamps, rows.informative, mapped, previous=None, place=None
        )
        store = ColdStore(self.db, columns, rows.ids)
        return self._catalog(
            rows, audio, vectors, store, LazyPaths.unresolved(len(rows.ids)), version, audio_index=None
        )

    def _catalog(
        self,
        rows: _Rows,
        audio: np.ndarray,
        vectors: dict[str, AlignedVectors | None],
        store: ColdStore,
        paths: np.ndarray,
        version: int | None,
        audio_index: AudioVectors | None,
    ) -> RecordCatalog:
        cold = {name: store.view(name) for name in COLD_COLUMNS}
        library_ids = rows.library_id
        image = vectors["embedding"]
        columns = RecordColumns(
            arquivo=rows.arquivo,
            caminho=cold["caminho"],
            # Found on disk when a request first needs the file, not here: one
            # stat per candidate for every item made it most of the load.
            resolved_path=LazyPaths(
                len(rows.ids),
                lambda index: self.resolve_media_path(
                    cold["caminho"][index],
                    cold["relative_path"][index],
                    storage_path=cold["storage_path"][index],
                    library_id=int(library_ids[index]) if library_ids[index] >= 0 else None,
                ),
                paths,
            ),
            relative_path=cold["relative_path"],
            content_hash=cold["content_hash"],
            file_size=rows.file_size,
            file_mtime=rows.file_mtime,
            library_id=rows.library_id,
            storage_path=cold["storage_path"],
            source_path=cold["source_path"],
            db_id=rows.ids,
            audio_fingerprint=cold["audio_fingerprint"],
            audio_embedding=audio,
            perceptual_hash=cold["perceptual_hash"],
            thumb_hash=cold["thumb_hash"],
            eager_text=None,
            image_present=(
                image.present if image is not None else np.zeros(len(rows.ids), dtype=bool)
            ),
            changed_seq=rows.stamps,
        )
        catalog = RecordCatalog(
            columns,
            image_matrix=image,
            desc_matrix=vectors["desc_embedding"],
            desc_present=None if vectors["desc_embedding"] is None else vectors["desc_embedding"].present,
            text_store=self._text_store,
            audio=audio_index if audio_index is not None else self._audio_vectors(audio),
            version=version,
        )
        catalog.cold_store = store
        return catalog

    def _audio_vectors(self, audio: Sequence[np.ndarray | None]) -> AudioVectors:
        matrix, positions = self.vector_store.build_audio_index(_audio_column(audio))
        return AudioVectors(matrix, positions, self.vector_store.audio_index)

    def _place_vectors(
        self,
        conn,
        ids: np.ndarray,
        stamps: np.ndarray,
        informative: np.ndarray,
        mapped: vector_sidecar.MappedSet | None,
        *,
        previous: dict[str, AlignedVectors | None] | None,
        place: np.ndarray | None,
    ) -> dict[str, AlignedVectors | None]:
        """Point each position at its vector: a sidecar row, or a row read into memory.

        ``previous`` is the state being followed, already carried over to
        these positions, and ``place`` the positions to look at again (the
        items that changed); without them every position is placed. Where
        the sidecars could not be opened, the previous rows are kept and only
        the positions placed are read.
        """
        size = len(ids)
        everything = previous is None or place is None
        place = np.arange(size, dtype=np.int64) if everything else np.asarray(place, dtype=np.int64)
        result: dict[str, AlignedVectors | None] = {}
        if mapped is not None:
            same_file = all(
                prior is None or prior.base_identity == mapped.identity
                for prior in (previous or {}).values()
            )
            if not same_file:
                # The files were written whole: rows may have moved, so every
                # position is placed again; the rows themselves are mapped, not read.
                place = np.arange(size, dtype=np.int64)
            # Rows held in memory because the files lagged can now come from them.
            for prior in (previous or {}).values():
                if prior is not None and len(prior.extra_positions):
                    place = np.union1d(place, prior.extra_positions)
            rows = mapped.rows_of(ids[place])
            trusted = (rows >= 0) & (stamps[place] <= mapped.seq)
        else:
            rows = np.full(len(place), -1, dtype=np.int64)
            trusted = np.zeros(len(place), dtype=bool)
        to_read = place[~trusted]
        widths = {}
        for column in vector_sidecar.COLUMNS:
            width = mapped.columns[column].width if mapped is not None else 0
            prior = (previous or {}).get(column)
            if width <= 1 and prior is not None:
                width = prior.width
            if width <= 1:
                # The files hold every trusted row, and a file written when its
                # column had no vector says that none of those rows has one: only
                # the rows read below can bring a width, so only they are looked
                # at. Taken from the whole column, it read every vector at each open.
                width = (
                    vector_sidecar.dominant_width(conn, column, ids[to_read])
                    if mapped is not None
                    else vector_sidecar.dominant_width(conn, column)
                )
            widths[column] = width
        read = self._read_vectors(conn, ids[to_read], widths)
        for column in vector_sidecar.COLUMNS:
            prior = (previous or {}).get(column)
            width = widths[column]
            if prior is not None and prior.width != width and width:
                prior = None  # another model's vectors: nothing to carry
            base_row = np.full(size, -1, dtype=np.int64) if prior is None else prior.base_row.copy()
            extra_row = np.full(size, -1, dtype=np.int64) if prior is None else prior.extra_row.copy()
            present = np.zeros(size, dtype=bool) if prior is None else prior.present.copy()
            base = base_norms = summary = None
            identity = None
            if mapped is not None:
                mapped_column = mapped.columns[column]
                if mapped_column.width == width:
                    base, base_norms, identity = mapped_column.vectors, mapped_column.norms, mapped.identity
                    summary = mapped_column.summary
                    valid = np.zeros(len(place), dtype=bool)
                    hit = trusted.copy()
                    valid[hit] = mapped_column.valid[rows[hit]]
                    base_row[place] = np.where(valid, rows, -1)
                    extra_row[place] = -1
                    present[place] = valid
                else:
                    base_row[:] = -1
            elif prior is not None:
                base, base_norms, identity = prior.base, prior.base_norms, prior.base_identity
                summary = prior.summary
                base_row[place] = -1
                extra_row[place] = -1
                present[place] = False
            else:
                base_row[:] = -1
            # Rows read from the catalogue, appended to what is kept in memory.
            extra = np.zeros((0, max(width, 1)), dtype=np.float32) if prior is None else prior.extra
            matrix, found = read[column]
            if len(found):
                positions = to_read[found]
                start = len(extra)
                extra = np.concatenate([extra, matrix]) if len(extra) else matrix
                extra_row[positions] = np.arange(start, start + len(found), dtype=np.int64)
                base_row[positions] = -1
                present[positions] = True
            if column == "desc_embedding":
                present[place] &= informative[place]
            extra, extra_row = _compact_extra(extra, extra_row)
            if base is None and not len(extra):
                result[column] = None
                continue
            if not present.any() and column == "desc_embedding":
                result[column] = None
                continue
            vectors = AlignedVectors(
                width or 1, present,
                base=base, base_norms=base_norms, base_row=base_row,
                extra=extra, extra_row=extra_row, summary=summary,
            )
            vectors.base_identity = identity
            result[column] = vectors
        return result

    def _read_vectors(
        self, conn, ids: np.ndarray, widths: dict[str, int]
    ) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        """The vectors of these items, from the catalogue: per column, the rows
        found and which of ``ids`` (by index) they belong to. Streamed into
        matrices sized for the request, never a list of blobs."""
        out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        matrices = {
            column: np.zeros((len(ids), max(width, 1)), dtype=np.float32)
            for column, width in widths.items()
        }
        found = {column: np.zeros(len(ids), dtype=bool) for column in widths}
        if len(ids):
            index_of = {int(media_id): index for index, media_id in enumerate(ids.tolist())}
            for start in range(0, len(ids), 500):
                chunk = [int(media_id) for media_id in ids[start : start + 500]]
                marks = ",".join("?" * len(chunk))
                for media_id, *blobs in conn.execute(
                    "SELECT media_id, embedding, desc_embedding FROM media_vectors"  # noqa: S608
                    f" WHERE media_id IN ({marks})",
                    chunk,
                ):
                    index = index_of[int(media_id)]
                    for column, blob in zip(vector_sidecar.COLUMNS, blobs, strict=True):
                        vector = vector_sidecar.as_vector(blob, widths[column])
                        if vector is not None:
                            matrices[column][index] = vector
                            found[column][index] = True
        for column in widths:
            hits = np.flatnonzero(found[column])
            out[column] = (matrices[column][hits], hits)
        return out

    # -- following the catalogue --------------------------------------------------

    def catch_up(self) -> bool:
        """Apply what changed in the catalogue since it was read. True when something did.

        Reads only the items that changed (core/catalog_changes) and swaps in
        a new state of the catalogue built from the current one; requests
        already running keep the state they started with. Reads it all again
        only when the changes cannot be told or are a large share of it.
        """
        if getattr(self, "_loaded_version", None) is None:
            return False
        with self._catch_up_lock:
            conn = self.db.get_connection()
            now = catalog_changes.current(conn)
            seen = self._loaded_version
            if now is None or seen is None or now == seen:
                return False
            vector_sidecar.refresh(self.db_path)
            records = self.records
            limit = max(_FOLLOW_MIN, len(records) // 4)
            changes = catalog_changes.since(conn, seen, limit=limit)
            if changes is None or not isinstance(records, RecordCatalog) or not len(records):
                self._install(self._load_records(), changed=None)
                return True
            self._install(self._apply(conn, records, changes), changed=changes)
            return True

    def _apply(self, conn, current: RecordCatalog, changes: catalog_changes.Changes) -> RecordCatalog:
        """The next state of the catalogue: the current one plus ``changes``."""
        columns = set(self.db.table_columns("media"))
        conn.execute("BEGIN")
        try:
            mapped = vector_sidecar.open_set(conn, self.db_path)
            parts = []
            for start in range(0, len(changes.changed), 500):
                chunk = changes.changed[start : start + 500]
                marks = ",".join("?" * len(chunk))
                cursor = conn.cursor()
                cursor.row_factory = None
                block = cursor.execute(
                    f"{self._row_sql(columns)} WHERE id IN ({marks}) ORDER BY id", chunk  # noqa: S608
                ).fetchall()
                if block:
                    parts.append(_Rows.from_fetched(block))
            audio_by_id: dict[int, np.ndarray] = {}
            for start in range(0, len(changes.changed), 500):
                chunk = changes.changed[start : start + 500]
                marks = ",".join("?" * len(chunk))
                for media_id, blob in conn.execute(
                    "SELECT media_id, audio_embedding FROM media_vectors"  # noqa: S608
                    f" WHERE media_id IN ({marks}) AND audio_embedding IS NOT NULL"
                    " AND LENGTH(audio_embedding) > 0",
                    chunk,
                ):
                    audio_by_id[int(media_id)] = np.frombuffer(blob, dtype=np.float32).copy()
        finally:
            conn.execute("COMMIT")
        fresh = _Rows.concat(parts)
        old = current.columns
        old_ids = np.asarray(old.db_id, dtype=np.int64)
        gone = np.setdiff1d(
            np.asarray(changes.removed + changes.changed, dtype=np.int64), fresh.ids
        )
        drop = _positions_of(old_ids, gone)
        drop = drop[drop >= 0]  # added and removed again since: never here
        update_old = _positions_of(old_ids, fresh.ids)
        is_new = update_old < 0
        new_ids = fresh.ids[is_new]
        size = len(old_ids)
        if not len(drop) and (not len(new_ids) or not size or new_ids[0] > old_ids[-1]):
            take = None  # only appended: every position keeps its place
        else:
            keep = np.ones(size, dtype=bool)
            keep[drop] = False
            kept = np.flatnonzero(keep)
            joined = np.concatenate([old_ids[kept], new_ids])
            order = np.argsort(joined, kind="stable")
            take = np.concatenate([kept, size + np.arange(len(new_ids), dtype=np.int64)])[order]

        def carry(values, fill) -> np.ndarray:
            values = np.asarray(values) if isinstance(values, np.ndarray) else _as_object(values)
            added = np.empty(len(new_ids), dtype=values.dtype)
            added[:] = fill
            joined = np.concatenate([values, added])
            return joined if take is None else joined[take]

        old_stamps = old.changed_seq if old.changed_seq is not None else np.zeros(size, dtype=np.int64)
        # The positions the new items land on, in id order like the items.
        new_slots = (
            np.arange(size, size + len(new_ids), dtype=np.int64)
            if take is None
            else np.flatnonzero(take >= size)
        )
        rows = _Rows(
            ids=carry(old_ids, 0),
            arquivo=carry(old.arquivo, ""),
            file_size=carry(old.file_size, -1),
            file_mtime=carry(old.file_mtime, np.nan),
            library_id=carry(old.library_id, -1),
            informative=np.zeros(0, dtype=bool),
            stamps=carry(old_stamps, 0),
        )
        rows.ids[new_slots] = new_ids
        # Where each fresh row now is, and its values written over.
        place = np.searchsorted(rows.ids, fresh.ids)
        rows.arquivo[place] = fresh.arquivo
        rows.file_size[place] = fresh.file_size
        rows.file_mtime[place] = fresh.file_mtime
        rows.library_id[place] = fresh.library_id
        rows.stamps[place] = fresh.stamps
        informative = np.zeros(len(rows.ids), dtype=bool)
        informative[place] = fresh.informative
        rows.informative = informative

        audio = carry(old.audio_embedding, None)
        audio_changed = False
        for offset, media_id in enumerate(fresh.ids.tolist()):
            before = audio[place[offset]]
            after = audio_by_id.get(media_id)
            if before is not None or after is not None:
                audio_changed = True
            audio[place[offset]] = after
        if len(drop) and any(old.audio_embedding[int(position)] is not None for position in drop):
            audio_changed = True

        previous = {
            "embedding": _carry_vectors(current.image_vectors, carry),
            "desc_embedding": _carry_vectors(current.desc_vectors, carry),
        }
        vectors = self._place_vectors(
            conn, rows.ids, rows.stamps, informative, mapped, previous=previous, place=place
        )
        changed_ids = np.concatenate([fresh.ids, gone])
        base_store = getattr(current, "cold_store", None)
        store = (
            base_store.rebind(rows.ids, changed_ids)
            if base_store is not None
            else ColdStore(self.db, columns, rows.ids)
        )
        paths = carry(current.columns.resolved_path.values, _UNRESOLVED_PATH) if isinstance(
            current.columns.resolved_path, LazyPaths
        ) else LazyPaths.unresolved(len(rows.ids))
        paths[place] = _UNRESOLVED_PATH
        if self._text_store is not None:
            self._text_store.forget(changed_ids.tolist())
        # Where each old position went (-1: left); None when none moved.
        if take is None:
            moved = None
        else:
            moved = np.full(size, -1, dtype=np.int64)
            from_old = take < size
            moved[take[from_old]] = np.flatnonzero(from_old)
        left = np.union1d(drop, update_old[~is_new]).astype(np.int64)
        entered = np.asarray(place, dtype=np.int64)
        audio_index = _follow_audio(current.audio, moved, left, entered, audio, audio_changed)
        catalog = self._catalog(
            rows, audio, vectors, store, paths, changes.seq, audio_index=audio_index
        )
        if current.version is not None:
            # How this state was made from the last one, for the values derived
            # from the catalogue (core/catalog_views) to follow it.
            catalog.step = CatalogStep(
                base_version=int(current.version),
                version=int(changes.seq),
                old_size=size,
                new_size=len(rows.ids),
                moved=moved,
                left=left,
                entered=entered,
            ).with_previous(getattr(current, "step", None))
        return catalog

    def _install(self, records, *, changed: catalog_changes.Changes | None) -> None:
        """Make ``records`` the catalogue searches see, dropping what was derived from the last one."""
        self.records = records
        if isinstance(records, RecordCatalog) and records.version is not None:
            self._loaded_version = records.version
        self._last_scores = {}
        self._norm_cache = {}
        self._dados_cache = None
        # The face index follows the faces' own change number (_ensure_face_index);
        # a catalogue read whole has it compare its faces again.
        if changed is None:
            self._face_built = False

    def invalidate_table_cache(self) -> None:
        self.db.invalidate_table_cache()

    def _has_concept_tables(self) -> bool:
        return self.db.has_concept_tables()

    def list_collections(self) -> list[dict[str, Any]]:
        return self.db.list_collections()

    def create_collection(self, name: str, description: str = "") -> int:
        return self.db.create_collection(name, description)

    def rename_collection(self, collection_id: int, new_name: str) -> bool:
        return self.db.rename_collection(collection_id, new_name)

    def set_collection_cover(self, collection_id: int, db_id: int | None) -> bool:
        return self.db.set_collection_cover(collection_id, db_id)

    def delete_collection(self, collection_id: int) -> bool:
        return self.db.delete_collection(collection_id)

    def add_records_to_collection(self, db_ids: list[int], collection_id: int) -> int:
        return self.db.add_records_to_collection(db_ids, collection_id)

    def remove_records_from_collection(self, db_ids: list[int], collection_id: int) -> None:
        self.db.remove_records_from_collection(db_ids, collection_id)

    def get_record_collections(self, db_id: int) -> list[dict[str, Any]]:
        return self.db.get_record_collections(db_id)

    def _db_id_to_idx(self) -> Mapping[int, int]:
        if isinstance(self.records, RecordCatalog):
            return self.records.id_positions
        return {
            record.db_id: position
            for position, record in enumerate(self.records)
            if record.db_id
        }

    def _record_db_id(self, index: int) -> int:
        if isinstance(self.records, RecordCatalog):
            return self.records.db_id_at(index)
        return self.records[index].db_id

    def _record_filename(self, index: int) -> str:
        if isinstance(self.records, RecordCatalog):
            return self.records.filename_at(index)
        return self.records[index].arquivo

    def _reference_vectors(self, references: list[dict]) -> list[bytes]:
        """The reference pictures' vectors this library's model can be compared with.

        References keep the vector of the model they were added under. After a
        change to a model of another width they cannot be compared, nor
        averaged with newer ones; the photos confirmed for the concept, which
        were indexed again, stand for it then.
        """
        vectors = [bytes(reference["embedding"]) for reference in references]
        if self.image_matrix is not None:
            size = self.image_matrix.shape[1] * np.dtype(np.float32).itemsize
        else:
            size = len(vectors[-1]) if vectors else 0
        return [vector for vector in vectors if len(vector) == size]

    def _concept_refined_centroid(self, concept_id: int) -> np.ndarray | None:
        from core.features.concepts import (
            compute_refined_centroid,
            get_confirmed_meme_ids,
            get_references,
            get_rejected_meme_ids,
        )

        conn = self.db.get_connection()
        try:
            refs = get_references(conn, concept_id)
            if not refs:
                return None
            confirmed_ids = get_confirmed_meme_ids(conn, concept_id)
            rejected_ids = get_rejected_meme_ids(conn, concept_id)
        finally:
            pass

        if self.image_matrix is None:
            from core.features.concepts import compute_centroid
            return compute_centroid(self._reference_vectors(refs))

        db_to_idx = self._db_id_to_idx()
        pos_extra = [
            self.image_matrix[db_to_idx[did]]
            for did in confirmed_ids
            if did in db_to_idx
        ]
        negatives = [
            self.image_matrix[db_to_idx[did]]
            for did in rejected_ids
            if did in db_to_idx
        ]
        return compute_refined_centroid(
            self._reference_vectors(refs), pos_extra, negatives
        )

    def _try_concept_embedding(self, query: str) -> np.ndarray | None:
        if not self._has_concept_tables():
            return None
        from core.features.concepts import (
            compute_refined_centroid,
            get_confirmed_meme_ids,
            get_references,
            get_rejected_meme_ids,
            list_concept_terms,
        )

        q = query.lower().strip()
        conn = self.db.get_connection()
        matched_id: int | None = None
        for cid, name, search_terms in list_concept_terms(conn):
            terms = [name.lower()] + [t.strip().lower() for t in search_terms.split(",") if t.strip()]
            if q in terms:
                matched_id = cid
                break
        if matched_id is None:
            return None
        refs = get_references(conn, matched_id)
        if not refs:
            return None
        if self.image_matrix is None:
            from core.features.concepts import compute_centroid
            return compute_centroid(self._reference_vectors(refs))
        confirmed_ids = get_confirmed_meme_ids(conn, matched_id)
        rejected_ids = get_rejected_meme_ids(conn, matched_id)

        db_to_idx = self._db_id_to_idx()
        pos_extra = [self.image_matrix[db_to_idx[did]] for did in confirmed_ids if did in db_to_idx]
        negatives = [self.image_matrix[db_to_idx[did]] for did in rejected_ids if did in db_to_idx]
        return compute_refined_centroid(self._reference_vectors(refs), pos_extra, negatives)

    def find_concept_matches(
        self, concept_id: int, top_k: int = 80, min_score: float = 0.65
    ) -> list[tuple[int, float]]:
        if self.image_matrix is None:
            return []
        from core.features.concepts import get_confirmed_meme_ids, get_rejected_meme_ids

        centroid = self._concept_refined_centroid(concept_id)
        if centroid is None:
            return []

        conn = self.db.get_connection()
        try:
            confirmed_db_ids = get_confirmed_meme_ids(conn, concept_id)
            rejected_db_ids = get_rejected_meme_ids(conn, concept_id)
        finally:
            pass

        already_decided = confirmed_db_ids | rejected_db_ids

        if self.image_matrix is not None and self.image_matrix.shape[1] == centroid.shape[-1]:
            limit = min(top_k * 4, len(self.records))
            candidates = self._nearest("image", centroid.reshape(1, -1), limit)
        else:
            candidates = list(range(len(self.records)))

        results: list[tuple[int, float]] = []
        for idx in candidates:
            if self._record_db_id(idx) in already_decided:
                continue
            score = float(np.dot(centroid.reshape(-1), self.image_matrix[idx].reshape(-1)))
            if score >= min_score:
                results.append((idx, score))

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:top_k]

    def prefetch_records(
        self, positions: Iterable[int | None], *, text: bool = True, files: bool | None = None
    ) -> None:
        """Read what showing these items needs from disk together (record_catalog.prefetch_page).

        ``text=False``: the items are shown without their text, which is left
        unread, and without their path, so their files are not looked for
        unless ``files`` is true.
        """
        positions = [p for p in positions if p is not None]
        if isinstance(self.records, RecordCatalog):
            prefetch_page(self.records, positions, text=text, files=files)
        elif text:
            self._prefetch_text(positions)

    def _result(
        self,
        position: int,
        score: float,
        details: dict[str, float | str],
        *,
        light: bool = False,
        record: IndexRecord | None = None,
    ) -> SearchResult:
        """The result showing the item at ``position``; ``light`` as in :class:`SearchOptions`."""
        record = self.records[position] if record is None else record
        return SearchResult(
            score=score,
            index=position,
            arquivo=record.arquivo,
            caminho=record.caminho,
            resolved_path=None if light else record.resolved_path,
            texto_extraido="" if light else record.texto_extraido,
            descricao_ia="" if light else record.descricao_ia,
            tags="" if light else record.tags,
            embedding=record.embedding,
            score_details=details,
        )

    def _in_batches(
        self, hits: Iterable[tuple[int, Any]], size: int, *, text: bool = True, files: bool = True
    ) -> Iterator[tuple[int, Any]]:
        """``(position, value)`` pairs of ``hits``, each batch's items read from disk together.

        A search that walks its hits one by one read each one's row and text on
        its own: a disk wait per result, in a row. Batches of the page's size
        keep the stop-when-enough of a lazy walk.
        """
        hits = iter(hits)
        while batch := list(itertools.islice(hits, max(size, 2))):
            positions = [position for position, _ in batch]
            # The walk ranks by the text it scores, not by the detail column
            # (visual_json, half the text bytes): the response reads that, and
            # only when it shows it.
            self.prefetch_records(positions, text=False, files=files)
            if text:
                self._prefetch_text(positions)
            yield from batch

    def ids_storing_path(self, path: str) -> list[int]:
        """Items whose stored columns can resolve to ``path`` (see :func:`resolve_media_path`).

        Candidates, found by index: the caller still compares the path each
        one resolves to. A path stored in another spelling is not found.
        """
        wanted: set[tuple[str, str]] = {("caminho", path)}
        for column, root in (
            ("caminho", Path.cwd()),
            ("relative_path", self.media_root),
            *(("storage_path", root) for root in self.library_roots.values()),
        ):
            with contextlib.suppress(ValueError):
                wanted.add((column, str(Path(path).relative_to(root))))
        present = self.db.table_columns("media")
        conn = self.db.get_connection()
        found: set[int] = set()
        for column, value in wanted:
            if column in present:
                found.update(int(row[0]) for row in conn.execute(
                    f"SELECT id FROM media WHERE {column} = ?", (value,)  # noqa: S608
                ))
        if Path(path).parent == self.media_root:  # found there by its name alone
            found.update(int(row[0]) for row in conn.execute(
                "SELECT id FROM media WHERE arquivo = ? COLLATE NOCASE", (Path(path).name,)
            ))
        return sorted(found)

    def resolve_media_path(
        self,
        caminho: str,
        relative_path: str | None = None,
        *,
        storage_path: str | None = None,
        library_id: int | None = None,
    ) -> str | None:
        return resolve_media_path(
            self.library_roots, self.media_root, caminho, relative_path,
            storage_path=storage_path, library_id=library_id,
        )

    def _on_image_scale(self, desc_scores: np.ndarray, query_embedding: np.ndarray) -> np.ndarray:
        """Description scores moved onto the image scores' scale for this query.

        A text query against text sits far higher than the same query against
        an image: on a real library, CLIP put unrelated captions at 0.6-0.8 and
        a photo of exactly what was asked at 0.26. Averaged as if they were one
        scale, any item with a description carried a quarter of a point over
        any item without one, and the top 50 of every query held only described
        items. Each description score is placed where the same standing (its
        distance from the mean, in standard deviations) falls among the image
        scores, so a blend compares like with like and scores keep the image
        scale the search threshold is set in.

        The statistics come from the whole catalogue, so they do not depend on
        the candidate pool or a filter. Below _CALIBRATION_MIN items on either
        side they mean little, and the scores are left as they are.
        """
        if self.image_matrix is None or self.desc_matrix is None or self._desc_present is None:
            return desc_scores
        image_present = self._image_present()
        if int(image_present.sum()) < _CALIBRATION_MIN or int(self._desc_present.sum()) < _CALIBRATION_MIN:
            return desc_scores
        moments = self._score_moments(query_embedding)
        if moments is not None:
            (image_mean, image_std), (desc_mean, desc_std) = moments
            if desc_std < 1e-6:
                return desc_scores
            scale = image_std / desc_std
            return ((desc_scores - desc_mean) * scale + image_mean).astype(np.float32)
        # The whole column of scores, then the rows that count: indexing the
        # matrix first would copy it on every search.
        image_all = self._full_scores("image", query_embedding)[image_present]
        desc_all = self._full_scores("desc", query_embedding)[self._desc_present]
        desc_std = float(desc_all.std())
        if desc_std < 1e-6:
            return desc_scores
        scale = float(image_all.std()) / desc_std
        return ((desc_scores - float(desc_all.mean())) * scale + float(image_all.mean())).astype(np.float32)

    def _on_search_scale(
        self, image_scores: np.ndarray, desc_scores: np.ndarray | None, query_embedding: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray | None]:
        """A text query's semantic scores moved onto Iris's search scale, whatever the model.

        Description scores arrive on the image scale (_on_image_scale), so one
        move serves both. The statistics come from the whole catalogue, as
        there; below _CALIBRATION_MIN images the scores are left as they are.
        """
        moments = self._image_moments(query_embedding)
        if moments is None:
            return image_scores, desc_scores
        mean, spread = moments
        if spread < 1e-6:
            return image_scores, desc_scores
        scale = _SEARCH_SCORE_SPREAD / spread

        def move(scores: np.ndarray) -> np.ndarray:
            return ((scores - mean) * scale + _SEARCH_SCORE_MEAN).astype(np.float32)

        return move(image_scores), None if desc_scores is None else move(desc_scores)

    def _image_moments(self, query_embedding: np.ndarray) -> tuple[float, float] | None:
        """Mean and spread of the query's image scores over the catalogue, or None below _CALIBRATION_MIN."""
        if self.image_matrix is None:
            return None
        image_present = self._image_present()
        if int(image_present.sum()) < _CALIBRATION_MIN:
            return None
        if isinstance(self.image_matrix, AlignedVectors) and self.image_matrix.summary is not None:
            query = np.asarray(query_embedding, dtype=np.float32).reshape(-1)
            moments = self.image_matrix.score_moments(query / max(float(np.linalg.norm(query)), 1e-12))
            if moments is not None:
                return moments
        scores = self._full_scores("image", query_embedding)[image_present]
        return float(scores.mean()), float(scores.std())

    def _score_moments(self, query_embedding: np.ndarray):
        """Mean and spread of the query's image and description scores, from the summaries' sums."""
        image, desc = self.image_matrix, self.desc_matrix
        if not (isinstance(image, AlignedVectors) and isinstance(desc, AlignedVectors)):
            return None
        if image.summary is None or desc.summary is None:
            return None
        query = np.asarray(query_embedding, dtype=np.float32).reshape(-1)
        query = query / max(float(np.linalg.norm(query)), 1e-12)
        image_moments, desc_moments = image.score_moments(query), desc.score_moments(query)
        if image_moments is None or desc_moments is None:
            return None
        return image_moments, desc_moments

    def _has_description(self, record_index: int) -> bool:
        """Whether this record actually has a description embedding.

        The matrix keeps a row for every record so it stays aligned with them,
        but a row of zeros is not a neutral score: cosine is signed, so zero
        outranks anything genuinely dissimilar. Measured, an item with no
        description ranked second against a query opposed to the catalogue,
        beating two real items whose scores were negative. Asking here, at the
        point where the score is used, keeps that out of the numbers entirely.
        """
        if self._desc_present is None:
            return True
        return bool(self._desc_present[record_index])

    def _has_image_embedding(self, record_index: int) -> bool:
        if isinstance(self.records, RecordCatalog):
            return self.records.has_image_embedding(record_index)
        embedding = self.records[record_index].embedding
        return embedding is not None and np.size(embedding) > 0

    def search_audio_text(self, query: str, top_k: int = 20) -> list[SearchResult]:
        if self.audio_index is None or not self.audio_record_indices:
            return []
        try:
            if self._clap_model is not None:
                import torch

                inputs = self._clap_processor(text=[query], return_tensors="pt", padding=True).to(self.device)
                with torch.no_grad():
                    text_emb = self._clap_model.get_text_features(**inputs)
                    text_emb = text_emb / text_emb.norm(dim=-1, keepdim=True)
                text_vec = text_emb.cpu().float().numpy().reshape(1, -1)
            else:
                # CLAP runs in a process of its own (core/model_host.ClapText).
                with model_host.clap_host(self.device).acquire() as clap:
                    text_vec = np.asarray(clap.encode_text(query), dtype=np.float32).reshape(1, -1)
            k = min(top_k, len(self.audio_record_indices))
            scores, indices = self.audio_index.search(text_vec, k)
            results = []
            self.prefetch_records([self.audio_record_indices[int(i)] for i in indices[0] if i >= 0])
            for score, idx in zip(scores[0], indices[0], strict=False):
                if idx < 0:
                    continue
                rec_idx = self.audio_record_indices[int(idx)]
                rec = self.records[rec_idx]
                results.append(SearchResult(
                    score=float(score),
                    index=rec_idx,
                    arquivo=rec.arquivo,
                    caminho=rec.caminho,
                    resolved_path=rec.resolved_path,
                    texto_extraido=rec.texto_extraido,
                    descricao_ia=rec.descricao_ia,
                    tags=rec.tags,
                    embedding=rec.embedding,
                    score_details={"clap_score": float(score)},
                ))
            return results
        except model_host.ModelUnavailable:
            raise
        except Exception:
            # Falha ao codificar/buscar com CLAP (modelo ausente, índice vazio,
            # erro de runtime): degrada para "sem resultados", mas registra para
            # não esconder a causa real.
            logger.warning("busca de áudio (CLAP) falhou para a query %r", query, exc_info=True)
            return []

    def _has_face_tables(self) -> bool:
        conn = self.db.get_connection()
        tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        return "faces" in tables and "persons" in tables

    def _ensure_face_index(self) -> None:
        """Bring the in-memory face FAISS index up to date, lazily on a face query.

        A face's embedding and media never change under its id (detecting
        again replaces the rows), so comparing the ids is enough: only new
        faces are read, gone ones are removed, and grouping (which only moves
        faces between people) leaves the index as it is.
        """
        # The faces' own change number: faces change without the catalogue
        # (a faces job, grouping), and checking costs one small read.
        try:
            faces_version = catalog_changes.current(self.db.get_connection(), "faces")
        except sqlite3.Error:
            faces_version = None
        if getattr(self, "_face_built", False) and (
            faces_version is None or faces_version == self._faces_version
        ):
            return
        with self._face_lock:
            if getattr(self, "_face_built", False) and (
                faces_version is None or faces_version == self._faces_version
            ):
                return
            self._face_built = True
            self._faces_version = faces_version
            try:
                if not self._has_face_tables():
                    self._reset_face_index()
                    return
                conn = self.db.get_connection()
                cursor = conn.cursor()
                cursor.row_factory = None
                ids = np.fromiter(
                    (row[0] for row in cursor.execute(
                        "SELECT id FROM faces WHERE length(embedding) > 0 ORDER BY id"
                    )),
                    dtype=np.int64,
                )
                known = getattr(self, "_face_ids", None)
                index = getattr(self, "_face_index", None)
                if index is None or known is None:
                    self._reset_face_index()
                    self._add_faces(conn, ids)
                    return
                gone = ~np.isin(known, ids)
                if gone.any():
                    index.remove_ids(np.flatnonzero(gone).astype(np.int64))
                    self._face_ids = known[~gone]
                    self._face_meme_ids = [m for m, g in zip(self._face_meme_ids, gone.tolist(), strict=True) if not g]
                self._add_faces(conn, np.setdiff1d(ids, self._face_ids))
                if not self._face_index.ntotal:
                    self._reset_face_index()
            except Exception:
                self._reset_face_index()

    def _reset_face_index(self) -> None:
        self._face_index = None
        self._face_ids = None
        self._face_meme_ids = []

    def _add_faces(self, conn, ids: np.ndarray) -> None:
        """Read these faces and add them to the index (made on the first face)."""
        if not len(ids):
            return
        import faiss

        cursor = conn.cursor()
        cursor.row_factory = None
        found_ids: list[int] = []
        meme_ids: list[int] = []
        vecs: list[np.ndarray] = []
        wanted = ids.tolist()
        for start in range(0, len(wanted), 500):
            chunk = wanted[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for face_id, meme_id, blob in cursor.execute(
                f"SELECT id, meme_id, embedding FROM faces WHERE id IN ({marks}) ORDER BY id",  # noqa: S608
                chunk,
            ):
                emb = np.frombuffer(blob, dtype=np.float32)
                if emb.size == 0:
                    continue
                found_ids.append(int(face_id))
                meme_ids.append(int(meme_id))
                vecs.append(emb)
        if not vecs:
            return
        matrix = np.array(vecs, dtype=np.float32)
        faiss.normalize_L2(matrix)
        if self._face_index is None:
            self._face_index = faiss.IndexFlatIP(matrix.shape[1])
            self._face_ids = np.zeros(0, dtype=np.int64)
            self._face_meme_ids = []
        self._face_index.add(matrix)
        self._face_ids = np.concatenate([self._face_ids, np.asarray(found_ids, dtype=np.int64)])
        self._face_meme_ids = list(self._face_meme_ids) + meme_ids

    def _face_results(self, ranked: list[tuple[int, float]], *, light: bool) -> list[SearchResult]:
        """The results of (media id, face score) pairs, in that order; media not in the catalogue left out."""
        db_id_to_idx = self._db_id_to_idx()
        found = [(idx, score) for meme_id, score in ranked if (idx := db_id_to_idx.get(meme_id)) is not None]
        self.prefetch_records([idx for idx, _ in found], text=not light)
        return [self._result(idx, score, {"face_score": score}, light=light) for idx, score in found]

    # ArcFace cosine floor below which two faces are almost certainly different
    # people. Kept low to favour recall ("find every photo of X"); clearly
    # unrelated faces (cosine ~0) are still dropped so results aren't padded.
    FACE_MATCH_MIN_SCORE = 0.20

    def search_face(
        self, query_embedding: np.ndarray, top_k: int = 50, min_score: float | None = None, *, light: bool = False
    ) -> list[SearchResult]:
        """Find media containing the person in ``query_embedding`` (best face per media)."""
        self._ensure_face_index()
        floor = self.FACE_MATCH_MIN_SCORE if min_score is None else min_score
        query = self._normalize_vector(query_embedding)
        best: dict[int, float] = {}
        # The index is updated in place: searched under the same lock.
        with self._face_lock:
            if self._face_index is None:
                return []
            # Over-fetch: many faces map to the same media, and we aggregate per media.
            k = min(max(top_k * 5, top_k), self._face_index.ntotal)
            scores, indices = self._face_index.search(query, k)
            for score, fi in zip(scores[0], indices[0], strict=False):
                if fi < 0 or score < floor:
                    continue
                meme_id = self._face_meme_ids[int(fi)]
                if score > best.get(meme_id, -1.0):
                    best[meme_id] = float(score)
        known = self._db_id_to_idx()
        ranked = [kv for kv in sorted(best.items(), key=lambda kv: kv[1], reverse=True) if kv[0] in known]
        return self._face_results(ranked[:top_k], light=light)

    def _face_embedding_by_id(self, face_id: int) -> np.ndarray | None:
        conn = self.db.get_connection()
        row = conn.execute("SELECT embedding FROM faces WHERE id = ?", (face_id,)).fetchone()
        if not row or not row["embedding"]:
            return None
        return np.frombuffer(row["embedding"], dtype=np.float32)

    def _best_face_embedding_for_record(self, record_index: int) -> np.ndarray | None:
        if record_index < 0 or record_index >= len(self.records):
            return None
        db_id = self._record_db_id(record_index)
        if not db_id:
            return None
        conn = self.db.get_connection()
        row = conn.execute(
            "SELECT embedding FROM faces WHERE meme_id = ? ORDER BY det_score DESC LIMIT 1",
            (db_id,),
        ).fetchone()
        if not row or not row["embedding"]:
            return None
        return np.frombuffer(row["embedding"], dtype=np.float32)

    def search_face_by_face(self, face_id: int, top_k: int = 50, *, light: bool = False) -> list[SearchResult]:
        """Find media containing the person of a specific detected face (gallery reference)."""
        emb = self._face_embedding_by_id(face_id)
        if emb is None:
            return []
        return self.search_face(emb, top_k=top_k, light=light)

    def search_face_by_record(
        self, record_index: int, top_k: int = 50, *, light: bool = False
    ) -> list[SearchResult] | None:
        """Find media with the person in an already-indexed item (its strongest face).

        Returns ``None`` when the item has no detected face, so callers can tell
        "no people here" apart from "no matches".
        """
        emb = self._best_face_embedding_for_record(record_index)
        if emb is None:
            return None
        return self.search_face(emb, top_k=top_k, light=light)

    def get_person_media(self, person_id: int, top_k: int = 500, *, light: bool = False) -> list[SearchResult]:
        """All media of a person, ranked by similarity to the person's face centroid."""
        if not self._has_face_tables():
            return []
        conn = self.db.get_connection()
        rows = conn.execute(
            "SELECT meme_id, embedding FROM faces WHERE person_id = ?", (person_id,)
        ).fetchall()
        best: dict[int, float] = {}
        if rows:
            embs = [np.frombuffer(r["embedding"], dtype=np.float32) for r in rows]
            centroid = self._normalize_vector(np.stack(embs).mean(axis=0)).reshape(-1)
            for r, emb in zip(rows, embs, strict=False):
                score = float(np.dot(emb, centroid))
                meme_id = int(r["meme_id"])
                if score > best.get(meme_id, -1.0):
                    best[meme_id] = score
        # Media the owner marked this person on by hand (no face detected there).
        has_marks = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'person_media'"
        ).fetchone()
        if has_marks:
            for (meme_id,) in conn.execute(
                "SELECT meme_id FROM person_media WHERE person_id = ?", (person_id,)
            ).fetchall():
                best.setdefault(int(meme_id), 1.0)
        if not best:
            return []
        ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
        return self._face_results(ranked[:top_k], light=light)

    @staticmethod
    def _record_to_dict(record: IndexRecord) -> dict[str, Any]:
        return {
            "arquivo": record.arquivo,
            "caminho": record.caminho,
            "resolved_path": record.resolved_path,
            "texto_extraido": record.texto_extraido,
            "descricao_ia": record.descricao_ia,
            "tags": record.tags,
            "embedding": record.embedding,
            "desc_embedding": record.desc_embedding,
            "relative_path": record.relative_path,
            "visual_json": record.visual_json,
            "objects": record.objects,
            "style": record.style,
            "source_work": record.source_work,
            "humor": record.humor,
            "context": record.context,
            "content_hash": record.content_hash,
            "file_size": record.file_size,
            "file_mtime": record.file_mtime,
            "library_id": record.library_id,
            "storage_path": record.storage_path,
            "source_path": record.source_path,
        }

    @property
    def dados(self) -> list[dict[str, Any]]:
        """Lazy list-of-dicts for eval/benchmark scripts. Computed once on first read."""
        if self._dados_cache is None:
            # Chunked against the store's cache: warming all of it at once would
            # evict the start of the catalogue before the first dict is built,
            # turning one bulk read back into a query per item.
            rows: list[dict[str, Any]] = []
            for start in range(0, len(self.records), _TEXT_CHUNK):
                block = self.records[start : start + _TEXT_CHUNK]
                self._prefetch_text(range(start, start + len(block)))
                rows.extend(self._record_to_dict(record) for record in block)
            self._dados_cache = rows
        return self._dados_cache

    def encode_text(self, query: str, translate: bool = True) -> tuple[np.ndarray, str]:
        """Unit vector for ``query`` and the text shown for it.

        The last answer is kept: "load more", a changed filter or another
        ordering search the same words again, and encoding them anew cost the
        tower one or two passes each time. An engine is rebuilt when its model
        or device changes, so the answer cannot outlive the tower that gave it.
        A query searched untranslated because the translator was not available
        is not kept, so the next search tries the translation again.
        """
        key = (query, translate, translate and query_translation.enabled())
        last = getattr(self, "_last_query", None)
        if last is not None and last[0] == key:
            return last[1].copy(), last[2]
        vector, shown = _once_more_if_ended(lambda: self._encode_text(query, translate))
        if not key[2] or query_translation.cached(query):
            self._last_query = (key, vector.copy(), shown)
        return vector, shown

    def _encode_text(self, query: str, translate: bool) -> tuple[np.ndarray, str]:
        if translate and query and self._load_model:
            # The translator loads while the tower does, not after it.
            model_host.prefetch_query_translator(self.host, query)
        model = self.tower(model_host.TEXT)
        if is_siglip(self.model_name):
            return self._encode_multilingual(model, query, translate)
        vector, shown, _english = self._encode_english_only(query, translate, model)
        return vector, shown

    def _encode_english_only(
        self, query: str, translate: bool, model: EmbeddingEncoder | None = None
    ) -> tuple[np.ndarray, str, str]:
        """Vector, text shown and English rendering ("" if none) for CLIP.

        CLIP reads English only, so a translated query is searched by its English
        rendering alone. The typed words are not averaged in, as they are for
        SigLIP: to CLIP a non-English query is close to noise, and the mean ranked
        below the translation alone (Flickr30k, Portuguese queries: R@1 40% against
        57.5%). The query as typed is searched only when there is no translation.
        """
        model = model if model is not None else self.tower(model_host.TEXT)
        english = ""
        if translate and query:
            english = query_translation.english_for(
                query, allow_online=queries_may_leave_the_machine(), translator_cls=GoogleTranslator
            )
        text = english if english and english.casefold() != query.casefold() else query
        vector = self._normalize_vector(model.encode(text).astype("float32"))
        return vector, english or query, english

    def _encode_multilingual(self, model: EmbeddingEncoder, query: str, translate: bool) -> tuple[np.ndarray, str]:
        """A multilingual model needs no translation service: nothing leaves
        the machine (see core/query_translation.encode_multilingual)."""
        return query_translation.encode_multilingual(model, query, translate)

    def encode_image(self, image: Image.Image) -> np.ndarray:
        embedding = _once_more_if_ended(
            lambda: self.tower(model_host.IMAGE).encode(image.convert("RGB")).astype("float32")
        )
        return self._normalize_vector(embedding)

    def _normalize_vector(self, vector: np.ndarray) -> np.ndarray:
        return self.vector_store.normalize_vector(vector)

    def search_text(self, query: str, options: SearchOptions | None = None) -> list[SearchResult]:
        options = options or SearchOptions()
        positive_query, negative_terms = parse_query_terms(query)
        if not positive_query:
            return []

        concept_embedding = self._try_concept_embedding(positive_query)
        if concept_embedding is not None:
            return self.search_by_embedding(
                query_embedding=concept_embedding,
                options=options,
                text_query=positive_query,
                translated_query=positive_query,
                negative_terms=negative_terms,
            )

        if is_siglip(self.model_name):
            query_embedding, translated_query = self.encode_text(
                positive_query, translate=options.translate
            )
        else:
            query_embedding, translated_query, english = self._encode_english_only(
                positive_query, options.translate
            )
            options.untranslated = options.translate and not english
        return self.search_by_embedding(
            query_embedding=query_embedding,
            options=options,
            text_query=positive_query,
            translated_query=translated_query,
            negative_terms=negative_terms,
        )

    def search_words(
        self, query: str, options: SearchOptions | None = None, fields: str = text_index.ALL
    ) -> list[SearchResult]:
        """Items whose text holds the query's words, best first; no model involved.

        Reads the full-text index (core/text_index) over the text written on
        the image, the annotations, the tags and the file name, or only the
        written text and the name (``fields="written"``). The index also ranks
        them, so no item's text is read to order the results. The score is the
        share of the query's words the item holds, again as the index has them.
        With ``options.light`` the results carry no text and no path: a grid
        shows neither, and each hit's text is a disk wait of its own.
        """
        options = options or SearchOptions()
        positive, _folded = parse_query_terms(query)
        words = text_index.query_words(positive, normalize_text, STOP_WORDS)
        if not words or not self.records:
            return []
        excluded = text_index.query_words(
            " ".join(word[1:] for word in query.split() if word.startswith("-")), normalize_text, STOP_WORDS
        )
        conn = self.db.get_connection()
        if not text_index.exists(conn):
            with conn:
                text_index.ensure(conn)
        # What changed since the last search (an import, an AI result): only those items.
        text_index.follow(conn, catalog_changes.current, catalog_changes.since)
        positions = self._id_positions()
        allowed_ids = self._allowed_db_ids(options)
        if allowed_ids is not None and not allowed_ids:
            return []
        keep = self._word_filter(options)
        word_hits = (
            text_index.search(conn, words, fields, excluded)
            if allowed_ids is None
            else text_index.search(conn, words, fields, excluded, allowed_ids=allowed_ids)
        )
        hits = (
            (db_id, position, relevance)
            for db_id, relevance in word_hits
            if (position := positions.get(db_id)) is not None and keep(position)
        )
        page = list(itertools.islice(hits, max(options.top_k, 1)))
        matched = dict.fromkeys((db_id for db_id, _, _ in page), 1)
        if len(words) > 1:  # with one word, every hit holds it
            held = [text_index.holders(conn, list(matched), word) for word in words]
            matched = {db_id: sum(db_id in holding for holding in held) for db_id in matched}
        light = options.light
        shown = [position for _, position, _ in page]
        self.prefetch_records(shown, text=False, files=not light)
        if not light:
            self._prefetch_text(shown)  # not the detail column: the response reads it if it shows it
        return [
            self._result(
                position,
                matched[db_id] / len(words),
                {"kind": "words", "fields": fields, "matched": matched[db_id], "relevance": relevance},
                light=light,
            )
            for db_id, position, relevance in page
        ]

    def search_phrases(
        self, query: str, vector: np.ndarray, options: SearchOptions | None = None, floor: float = phrase_index.CLOSE
    ) -> list[SearchResult]:
        """Items whose annotation means about the same as the query, closest first.

        ``vector`` is the query's (core/phrase_encoder), from the caller: the
        engine needs no model for it. Words the query excludes ("-word") are
        looked for in the items' text, as in the other searches.
        """
        options = options or SearchOptions()
        if not self.records:
            return []
        _positive, negative = parse_query_terms(query)
        positions = self._id_positions()
        allowed_ids = self._allowed_db_ids(options)
        if allowed_ids is not None and not allowed_ids:
            return []
        keep = self._word_filter(options)
        results: list[SearchResult] = []
        phrase_hits = (
            phrase_index.search(self.db.get_connection(), vector, floor)
            if allowed_ids is None
            else phrase_index.search(self.db.get_connection(), vector, floor, allowed_ids=allowed_ids)
        )
        hits = (
            (position, closeness)
            for db_id, closeness in phrase_hits
            if (position := positions.get(db_id)) is not None and keep(position)
        )
        light = options.light
        read_text = bool(negative) or not light
        for position, closeness in self._in_batches(hits, options.top_k, text=read_text, files=not light):
            record = self.records[position]
            if negative and self._matches_negative(record, negative):
                continue
            results.append(self._result(position, closeness, {"kind": "phrases"}, light=light, record=record))
            if len(results) >= options.top_k:
                break
        return results

    def _allowed_db_ids(self, options: SearchOptions) -> frozenset[int] | None:
        """Db ids that satisfy all active filters in ``options`` (None when unrestricted)."""
        restricted = (
            options.collection_ids or options.concept_ids or options.media_type != "all"
            or options.allowed_db_ids is not None or options.excluded_db_ids
        )
        if not restricted:
            return None
        mask = self._restriction_mask(options)
        if mask is not None:
            cols = self.records.columns
            return frozenset(int(x) for x in cols.db_id[mask])
        allowed = options.allowed_db_ids
        if options.collection_ids:
            ids = self.db.get_collection_db_ids(options.collection_ids)
            allowed = ids if allowed is None else allowed & ids
        if options.concept_ids:
            from core.features.concepts import get_concept_meme_ids_for_filter

            ids = frozenset(get_concept_meme_ids_for_filter(self.db.get_connection(), options.concept_ids))
            allowed = ids if allowed is None else allowed & ids
        if options.media_type != "all":
            extensions = media_type_extensions(options.media_type) or IMAGE_EXTENSIONS
            media_ids = frozenset(
                self._record_db_id(i)
                for i in range(len(self.records))
                if os.path.splitext(self._record_filename(i))[1].lower() in extensions
            )
            allowed = media_ids if allowed is None else allowed & media_ids
        if options.excluded_db_ids:
            if allowed is None:
                allowed = frozenset(
                    self._record_db_id(i)
                    for i in range(len(self.records))
                    if self._record_db_id(i) not in options.excluded_db_ids
                )
            else:
                allowed = allowed - options.excluded_db_ids
        return allowed

    def _id_positions(self) -> Mapping[int, int]:
        if isinstance(self.records, RecordCatalog):
            return self.records.id_positions
        return {self._record_db_id(i): i for i in range(len(self.records))}

    def _word_filter(self, options: SearchOptions) -> Callable[[int], bool]:
        """Whether a position passes the filters of ``options``."""
        restricted = (
            options.collection_ids or options.concept_ids or options.media_type != "all"
            or options.allowed_db_ids is not None or options.excluded_db_ids
        )
        if not restricted:
            return lambda _position: True
        mask = self._restriction_mask(options)
        if mask is not None:
            return lambda position: bool(mask[position])
        allowed = options.allowed_db_ids
        if options.collection_ids:
            ids = self.db.get_collection_db_ids(options.collection_ids)
            allowed = ids if allowed is None else allowed & ids
        if options.concept_ids:
            from core.features.concepts import get_concept_meme_ids_for_filter

            ids = frozenset(get_concept_meme_ids_for_filter(self.db.get_connection(), options.concept_ids))
            allowed = ids if allowed is None else allowed & ids
        extensions = (
            media_type_extensions(options.media_type) or IMAGE_EXTENSIONS
            if options.media_type != "all" else None
        )

        def keep(position: int) -> bool:
            db_id = self._record_db_id(position)
            if allowed is not None and db_id not in allowed:
                return False
            if db_id in options.excluded_db_ids:
                return False
            return extensions is None or os.path.splitext(self._record_filename(position))[1].lower() in extensions

        return keep

    def search_image(
        self, image: Image.Image, options: SearchOptions | None = None
    ) -> list[SearchResult]:
        return self.search_by_embedding(self.encode_image(image), options or SearchOptions())

    def search_similar(
        self, record_index: int, options: SearchOptions | None = None
    ) -> list[SearchResult]:
        if record_index < 0 or record_index >= len(self.records):
            return []
        if not self._has_image_embedding(record_index):
            return []
        embedding = self._normalize_vector(self.records[record_index].embedding)
        return self.search_by_embedding(embedding, options or SearchOptions())

    def search_by_embedding(
        self,
        query_embedding: np.ndarray,
        options: SearchOptions,
        text_query: str = "",
        translated_query: str = "",
        negative_terms: Iterable[str] = (),
    ) -> list[SearchResult]:
        if not self.records:
            return []
        if self.image_matrix is None and not text_query:
            return []

        query_embedding = self._normalize_vector(query_embedding)
        self._validate_dimension(query_embedding)
        # A restricting filter is applied to the whole catalogue: taking the
        # nearest neighbours first and filtering them afterwards dropped every
        # match that fell outside the pool, often leaving nothing at all.
        restricted = bool(
            options.collection_ids or options.concept_ids or options.media_type != "all"
            or options.allowed_db_ids is not None
        )
        mask = self._restriction_mask(options) if restricted else None
        visual = self._visual_only(options, text_query, negative_terms)
        # Ranked by the image alone, only the top_k nearest images can be shown:
        # a larger pool rereads thousands of rows, one disk seek each on a hard disk.
        pool = min(self._pool(options), max(options.top_k, 1)) if visual else self._pool(options)
        if restricted and mask is None:
            candidate_indices = list(range(len(self.records)))
        elif mask is not None:
            # The nearest items *within* the filter, so a filter never empties
            # the pool; scoring every item that passes it (the previous way)
            # gathered their vectors and text and cost the library's size.
            candidate_indices = self._candidate_indices(
                query_embedding, pool, mask, first=options.first_stage, visual=visual
            )
            if text_query and not visual:
                # Items without vectors are found by their text alone; bound the
                # pool when many items lack vectors so TextStore's LRU isn't thrashed.
                unvectored = mask & ~self._vector_present()
                unvectored_count = int(unvectored.sum())
                if unvectored_count > 0:
                    if unvectored_count <= pool:
                        extra = np.flatnonzero(unvectored).tolist()
                    else:
                        names = folded_file_names(self, self.records)
                        tokens = [tok for tok in text_query.lower().split() if len(tok) >= 2]
                        hits: set[int] = set()
                        for tok in tokens or [text_query.lower().strip()]:
                            if not tok:
                                continue
                            for pos in names.containing(tok):
                                if unvectored[pos]:
                                    hits.add(int(pos))
                                    if len(hits) >= pool:
                                        break
                            if len(hits) >= pool:
                                break
                        extra = list(hits)
                    if extra:
                        candidate_indices = sorted(set(candidate_indices) | set(extra))
        else:
            # Exclusions remove items from the pool, so ask for that many more.
            candidate_indices = self._candidate_indices(
                query_embedding, pool + len(options.excluded_db_ids),
                first=options.first_stage, visual=visual,
            )
        if not candidate_indices:
            return []

        if mask is None:
            if options.collection_ids:
                allowed_db_ids = self.db.get_collection_db_ids(options.collection_ids)
                candidate_indices = [
                    idx for idx in candidate_indices
                    if self._record_db_id(idx) in allowed_db_ids
                ]
                if not candidate_indices:
                    return []

            if options.concept_ids:
                from core.features.concepts import get_concept_meme_ids_for_filter
                conn = self.db.get_connection()
                allowed_db_ids = get_concept_meme_ids_for_filter(conn, options.concept_ids)
                candidate_indices = [
                    idx for idx in candidate_indices
                    if self._record_db_id(idx) in allowed_db_ids
                ]
                if not candidate_indices:
                    return []

            if options.media_type != "all":
                allowed_exts = media_type_extensions(options.media_type) or IMAGE_EXTENSIONS
                candidate_indices = [
                    idx for idx in candidate_indices
                    if os.path.splitext(self._record_filename(idx))[1].lower() in allowed_exts
                ]
                if not candidate_indices:
                    return []

            if options.allowed_db_ids is not None:
                candidate_indices = [
                    idx for idx in candidate_indices
                    if self._record_db_id(idx) in options.allowed_db_ids
                ]
                if not candidate_indices:
                    return []

            if options.excluded_db_ids:
                candidate_indices = [
                    idx for idx in candidate_indices
                    if self._record_db_id(idx) not in options.excluded_db_ids
                ]
                if not candidate_indices:
                    return []

        scores, details = self._score_candidates(
            query_embedding=query_embedding,
            candidate_indices=candidate_indices,
            options=options,
            text_query=text_query,
            translated_query=translated_query,
            negative_terms=list(negative_terms),
            visual=visual,
        )
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        kept: list[tuple[int, float]] = []
        for idx, score in ranked:
            if score < options.threshold:
                continue
            kept.append((idx, score))
            if len(kept) >= options.top_k:
                break
        # What is returned, read in one batch rather than a read per result.
        light = options.light
        self.prefetch_records([idx for idx, _ in kept], text=not light)

        results: list[SearchResult] = []
        for idx, score in kept:
            detail = details.get(idx)
            record = self.records[idx]
            if detail is not None and not light:
                detail.update(
                    style=record.style, source_work=record.source_work,
                    context=record.context, humor=record.humor,
                )
            results.append(self._result(idx, float(score), detail or {}, light=light, record=record))
        return results

    def _validate_dimension(self, query_embedding: np.ndarray) -> None:
        self._validate_catalog_model()
        expected = self.image_matrix.shape[1] if self.image_matrix is not None else None
        if expected and query_embedding.shape[1] != expected:
            raise ValueError(
                f"Model dimension mismatch: query has {query_embedding.shape[1]}, "
                f"index expects {expected}."
            )

    def _validate_catalog_model(self) -> None:
        """Reject catalogs containing embeddings from any other model."""
        if self._catalog_model_checked:
            return
        # The models named in the catalogue first, then, for any other than
        # this one, whether one of its items has a vector at all. Joining the
        # vectors to every row read all of them (gigabytes at a million items)
        # to answer the first search after a start.
        try:
            conn = self.db.get_connection()
            named = [row[0] for row in conn.execute(_MODEL_NAMES_SQL)]
            catalog_models = {self.model_name} & set(named)
            for model in named:
                if model != self.model_name and conn.execute(
                    "SELECT 1 FROM media JOIN media_vectors v ON v.media_id = media.id "
                    "WHERE media.model_name = ? AND v.embedding IS NOT NULL LIMIT 1",
                    (model,),
                ).fetchone():
                    catalog_models.add(model)
        except sqlite3.OperationalError as exc:
            if "no such" not in str(exc).lower():
                raise
            self._catalog_model_checked = True
            return
        if catalog_models and catalog_models != {self.model_name}:
            raise ValueError(
                f"The catalog contains embeddings from {', '.join(sorted(catalog_models))}, "
                f"but search is configured for {self.model_name}. Embeddings from different "
                "models are not comparable. Reindex the library or restore IRIS_MODEL to "
                "the original model."
            )
        self._catalog_model_checked = True

    def _restriction_mask(self, options: SearchOptions) -> np.ndarray | None:
        """The positions every filter of ``options`` keeps; None for a catalogue without columns."""
        records = self.records
        if not isinstance(records, RecordCatalog):
            return None
        mask = np.ones(len(records), dtype=bool)
        if options.collection_ids:
            mask &= catalog_views.id_mask(records, self.db.get_collection_db_ids(options.collection_ids))
        if options.concept_ids:
            from core.features.concepts import get_concept_meme_ids_for_filter

            ids = get_concept_meme_ids_for_filter(self.db.get_connection(), options.concept_ids)
            mask &= catalog_views.id_mask(records, ids)
        if options.media_type != "all":
            extensions = media_type_extensions(options.media_type) or IMAGE_EXTENSIONS
            mask &= catalog_views.extension_mask(self, records, extensions)
        if options.allowed_db_ids is not None:
            mask &= catalog_views.id_mask(records, options.allowed_db_ids)
        if options.excluded_db_ids:
            mask &= ~catalog_views.id_mask(records, options.excluded_db_ids)
        return mask

    def _vector_present(self) -> np.ndarray:
        """Positions with an image or a description vector."""
        present = np.asarray(self._image_present(), dtype=bool).copy()
        desc = self._desc_present
        if desc is not None:
            present |= np.asarray(desc, dtype=bool)
        elif self.desc_matrix is not None:
            present[:] = True
        return present

    @staticmethod
    def _pool(options: SearchOptions) -> int:
        """Candidates taken by each kind of vector: fewer for a first answer, which shows one screen."""
        if options.first_stage:
            return min(options.candidate_pool, max(2 * options.top_k, _FIRST_STAGE_POOL))
        return options.candidate_pool

    @staticmethod
    def _visual_only(options: SearchOptions, text_query: str, negative_terms: Iterable[str]) -> bool:
        """Whether only the image vectors can move this search's ranking (the Scene search).

        With the whole balance on the image, no word weight and no word bonus,
        an item's score is its image score: the description vectors and the
        item text cannot change it. Excluded words still need the text.
        """
        if options.balance < 1.0:
            return False
        if not text_query:
            return True
        return options.lexical_weight == 0.0 and options.text_bonus == 0.0 and not any(negative_terms)

    def _candidate_indices(
        self, query_embedding: np.ndarray, candidate_pool: int, mask: np.ndarray | None = None,
        first: bool = False, visual: bool = False,
    ) -> list[int]:
        """The nearest items by image, joined with the nearest by description.

        A ``visual`` search ranks by the image alone, so an item found only by its
        description would score below every image candidate: that scan is skipped.

        Exact cosine over the catalogue's matrices, the same answer a flat FAISS
        index gave. The matrices are memory maps the kernel owns; a FAISS index
        was a second, private copy of the same vectors, costing about 6 KB per
        item of process memory for a scan every search already makes (see
        _full_scores).
        """
        if self.image_matrix is None or self.image_matrix.shape[1] != query_embedding.shape[1]:
            return list(range(len(self.records))) if mask is None else np.flatnonzero(mask).tolist()
        limit = min(max(candidate_pool, 1), len(self.records))

        candidates = set(self._nearest("image", query_embedding, limit, mask, first))
        if not visual and self.desc_matrix is not None and self.desc_matrix.shape[1] == query_embedding.shape[1]:
            candidates.update(self._nearest("desc", query_embedding, limit, mask, first))
        return sorted(candidates)

    def _nearest(
        self, kind: str, query_embedding: np.ndarray, limit: int, mask: np.ndarray | None = None,
        first: bool = False,
    ) -> list[int]:
        """The ``limit`` positions nearest the query in one matrix, best first.

        A matrix with a summary (core/vector_sidecar) answers without reading
        every vector, with the same positions; otherwise every row is scored.
        ``first`` asks only the regions nearest the query, for a quick guess.
        """
        matrix = self.image_matrix if kind == "image" else self.desc_matrix
        if isinstance(matrix, AlignedVectors) and matrix.summary is not None:
            query = np.ascontiguousarray(query_embedding.reshape(-1), dtype=np.float32)
            query = query / max(float(np.linalg.norm(query)), 1e-12)
            if first:
                return matrix.nearest_first(query, limit, mask).tolist()
            return matrix.nearest(query, limit, mask).tolist()
        scores = self._full_scores(kind, query_embedding)
        return _top_indices(scores if mask is None else np.where(mask, scores, -np.inf), limit)

    def _full_scores(self, kind: str, query_embedding: np.ndarray) -> np.ndarray:
        """Cosine of the query with every row of the image or description matrix.

        Rows with no vector (no image embedding, no informative description)
        score -inf, so they are never taken as nearest. Kept for the last query:
        choosing candidates and calibrating the description scale both need the
        whole column, and one pass over the map serves both.
        """
        query = np.ascontiguousarray(query_embedding[0], dtype=np.float32)
        key = (kind, query.tobytes())
        cached = self._last_scores.get(kind)
        if cached is not None and cached[0] == key:
            return cached[1]
        matrix = self.image_matrix if kind == "image" else self.desc_matrix
        query = query / max(float(np.linalg.norm(query)), 1e-12)
        scores = matrix.scores(query)
        self._last_scores[kind] = (key, scores)
        return scores

    def _image_present(self) -> np.ndarray:
        """Which positions hold a real image embedding."""
        if isinstance(self.records, RecordCatalog):
            return self.records._image_present
        return np.array(
            [self._has_image_embedding(i) for i in range(len(self.records))], dtype=bool
        )

    def _score_candidates(
        self,
        query_embedding: np.ndarray,
        candidate_indices: list[int],
        options: SearchOptions,
        text_query: str,
        translated_query: str,
        negative_terms: list[str],
        visual: bool = False,
    ) -> tuple[dict[int, float], dict[int, dict[str, float | str]]]:
        # A few thousand rows: plain numpy, whatever the device. Choosing the
        # device imported torch on the first search (about a second) to save
        # a millisecond.
        query_vector = np.asarray(query_embedding[0], dtype=np.float32)
        query_norm = np.linalg.norm(query_vector)
        image_scores = np.zeros(len(candidate_indices), dtype=np.float32)
        desc_scores: np.ndarray | None = None
        if self.image_matrix is not None:
            candidate_image_matrix = np.asarray(self.image_matrix[candidate_indices], dtype=np.float32)
            image_scores = (candidate_image_matrix @ query_vector) / np.maximum(
                np.linalg.norm(candidate_image_matrix, axis=1) * query_norm, 1e-12
            )
            if self.desc_matrix is not None and not visual:
                candidate_desc_matrix = np.asarray(self.desc_matrix[candidate_indices], dtype=np.float32)
                desc_scores = (candidate_desc_matrix @ query_vector) / np.maximum(
                    np.linalg.norm(candidate_desc_matrix, axis=1) * query_norm, 1e-12
                )

        if desc_scores is not None:
            desc_scores = self._on_image_scale(np.asarray(desc_scores, dtype=np.float32), query_embedding)
        if text_query and self.image_matrix is not None:
            image_scores, desc_scores = self._on_search_scale(image_scores, desc_scores, query_embedding)

        query_text = self._prepare_query_text(text_query, translated_query)
        # The word score from the word index when it can answer; otherwise
        # from the text, read in batches, one statement each. A visual search
        # gives words no weight, so neither is read.
        hits = {} if visual else self._word_hits(candidate_indices, query_text, negative_terms)
        if hits is None:
            self._prefetch_text(candidate_indices)

        scores: dict[int, float] = {}
        details: dict[int, dict[str, float | str]] = {}
        text_record = getattr(self.records, "text_record", self.records.__getitem__)
        for local_idx, record_idx in enumerate(candidate_indices):
            record = text_record(record_idx) if hits is None else None
            if record is not None and self._matches_negative(record, negative_terms):
                continue

            image_score = float(image_scores[local_idx])
            has_description = desc_scores is not None and self._has_description(record_idx)
            desc_score = float(desc_scores[local_idx]) if has_description else 0.0
            has_image = self._has_image_embedding(record_idx)
            semantic_score = _weighted_mean(
                [
                    (options.balance, has_image, image_score),
                    (1.0 - options.balance, has_description, desc_score),
                ]
            )
            if not text_query or visual:
                lexical_score = 0.0
            elif record is not None:
                lexical_score = self._lexical_score(record, query_text)
            else:
                lexical_score = self._lexical_from_hits(hits.get(record_idx), query_text)
            if semantic_score is None:
                # Media accepted while AI indexing is paused still participates
                # in filename/metadata search, but never receives a fabricated
                # zero-vector semantic score.
                if not text_query or lexical_score <= 0.0:
                    continue
                score = lexical_score * options.lexical_weight
            else:
                score = semantic_score
            if text_query:
                if semantic_score is not None:
                    score += lexical_score * options.lexical_weight
                score *= (
                    1.0 if visual
                    else self._text_multiplier(record, query_text, options.text_bonus) if record is not None
                    else self._multiplier_from_hits(hits.get(record_idx), query_text, options.text_bonus)
                )
            scores[record_idx] = score
            details[record_idx] = {
                "image": image_score,
                "description": desc_score,
                "semantic": semantic_score,
                "lexical": lexical_score,
                "image_available": has_image,
                "balance": options.balance,
                "lexical_weight": options.lexical_weight,
            }
        return scores, details

    def _word_hits(
        self, candidate_indices: list[int], query: _QueryText, negative_terms: list[str]
    ) -> dict[int, _WordHits] | None:
        """Which candidates hold each word of the query, and where, from the word index; None to read their text.

        The word score needs only that: in which ranking columns each query
        word is, and whether each pair of words and the whole query are there.
        The index (core/text_index) answers it from the words, read in order,
        instead of the text of every candidate read from the catalogue, which
        was most of a search's time on a hard disk. A candidate missing from
        the answer holds no word of the query.

        The text is read instead when it is in memory anyway, when an excluded
        word is to be found inside other words (the index finds words, not
        parts of them), when the query has something the index does not
        tokenize as it is, or when the index cannot answer.
        """
        if self._text_store is None or negative_terms:
            return None
        if not query.words:
            return {}
        phrases = [*query.words, *query.bigrams, *([query.normalized] if query.normalized else [])]
        if not all(text_index.searchable(phrase) for phrase in phrases):
            return None
        ids = [self._record_db_id(idx) for idx in candidate_indices]
        try:
            conn = self.db.get_connection()
            text_index.ensure(conn)
            text_index.follow(conn, catalog_changes.current, catalog_changes.since)
            held = [text_index.held(conn, ids, phrase, SCORING_COLUMNS) for phrase in phrases]
        except sqlite3.Error:
            logger.warning("word index unavailable; reading the text of every candidate", exc_info=True)
            return None
        position_of = dict(zip(ids, candidate_indices, strict=True))
        words, pairs = len(query.words), len(query.bigrams)
        hits: dict[int, _WordHits] = {}
        for k, found in enumerate(held):
            for db_id, columns in found.items():
                position = position_of.get(db_id)
                if position is None:
                    continue
                hit = hits.get(position)
                if hit is None:
                    hit = hits[position] = _WordHits([0] * words, [False] * pairs, False)
                if k < words:
                    hit.words[k] = columns
                elif k < words + pairs:
                    hit.pairs[k - words] = True
                else:
                    hit.whole = True
        return hits

    @staticmethod
    def _lexical_from_hits(hit: _WordHits | None, query: _QueryText) -> float:
        """_lexical_score, from where the words are instead of the text."""
        if not query.words or hit is None:
            return 0.0
        score = 0.0
        max_score = 0.0
        for position, weight in _LEXICAL_WEIGHTS:
            for columns in hit.words:
                max_score += weight
                if columns >> position & 1:
                    score += weight
        if query.normalized and hit.whole:
            score += 2.0
            max_score += 2.0
        return score / max(max_score, 1.0)

    @staticmethod
    def _multiplier_from_hits(hit: _WordHits | None, query: _QueryText, text_bonus: float) -> float:
        """_text_multiplier, from where the words are instead of the text."""
        if not query.words or hit is None:
            return 1.0
        in_tags = [word for word, columns in zip(query.words, hit.words, strict=True) if columns >> _TAGS & 1]
        in_text = [word for word, columns in zip(query.words, hit.words, strict=True) if columns & _TEXT_BITS]
        match_score = (
            sum(len(word) for word in in_tags) * 1.5 + sum(len(word) for word in in_text)
        ) / (query.total_weight * 1.5)
        multiplier = 1.0 + min(1.0, match_score) * text_bonus
        if query.bigrams:
            multiplier += (sum(hit.pairs) / len(query.bigrams)) * text_bonus * 0.3
        if query.normalized and hit.whole:
            multiplier += text_bonus * 0.2
        return multiplier

    def _prefetch_text(self, record_indices: Iterable[int]) -> None:
        """Warm the text store for a set of records, if there is one."""
        if self._text_store is None:
            return
        self._text_store.prefetch(
            self._record_db_id(index)
            for index in record_indices
            if 0 <= index < len(self.records)
        )

    def _matches_negative(self, record: IndexRecord, negative_terms: Iterable[str]) -> bool:
        if not negative_terms:
            return False
        _, content = record.normalized_text()
        return any(term and term in content for term in negative_terms)

    def _prepare_query_text(self, text_query: str, translated_query: str) -> _QueryText:
        """Everything about the query that does not depend on the item.

        Folding the query inside the per-candidate loop meant normalising the
        same handful of words once per candidate -- ten to twelve calls each,
        the largest remaining cost in a search once the item text was cached.
        """
        words = self._query_words(text_query) + self._query_words(translated_query)
        q_words = list(dict.fromkeys(words))
        return _QueryText(
            words=q_words,
            normalized=normalize_text(text_query),
            bigrams=[" ".join(q_words[i : i + 2]) for i in range(len(q_words) - 1)],
            total_weight=max(sum(len(word) for word in q_words), 1),
        )

    def _lexical_score(self, record: IndexRecord, query: _QueryText) -> float:
        q_words = query.words
        if not q_words:
            return 0.0

        fields, full_content = record.normalized_text()
        score = 0.0
        max_score = 0.0
        for position, weight in _LEXICAL_WEIGHTS:
            normalized = fields[position]
            for word in q_words:
                max_score += weight
                if _has_term(normalized, word):
                    score += weight

        if query.normalized and _has_term(full_content, query.normalized):
            score += 2.0
            max_score += 2.0
        return score / max(max_score, 1.0)

    def _text_multiplier(
        self, record: IndexRecord, query: _QueryText, text_bonus: float
    ) -> float:
        q_words = query.words
        if not q_words:
            return 1.0

        fields, joined = record.normalized_text()
        tags_content = fields[_TAGS]
        ocr_content = fields[_OCR]
        desc_content = " ".join(fields[position] for position in _DESCRIPTIVE)

        matched_tags = [word for word in q_words if _has_term(tags_content, word)]
        matched_text = [
            word for word in q_words
            if _has_term(ocr_content, word) or _has_term(desc_content, word)
        ]
        match_score = (
            sum(len(word) for word in matched_tags) * 1.5
            + sum(len(word) for word in matched_text)
        ) / (query.total_weight * 1.5)

        multiplier = 1.0 + min(1.0, match_score) * text_bonus
        if query.bigrams:
            matched = sum(1 for bigram in query.bigrams if _has_term(joined, bigram))
            multiplier += (matched / len(query.bigrams)) * text_bonus * 0.3

        if query.normalized and _has_term(joined, query.normalized):
            multiplier += text_bonus * 0.2
        return multiplier

    @staticmethod
    def _query_words(query: str) -> list[str]:
        words: list[str] = []
        for raw_word in query.replace(",", " ").replace(".", " ").split():
            word = normalize_text(raw_word)
            if len(word) > 2 and word not in STOP_WORDS:
                words.append(word)
        return words

    def random_results(self, top_k: int, *, light: bool = False) -> list[SearchResult]:
        indices = np.random.permutation(len(self.records))[:top_k].tolist()
        self.prefetch_records(indices, text=not light)
        return [self._result(idx, 1.0, {"mode": "random"}, light=light) for idx in indices]

    def buscar(
        self,
        termo: str,
        top_k: int = 5,
        translate: bool = True,
        custom_weights: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        weights = custom_weights or self.weights
        options = SearchOptions(
            top_k=top_k,
            threshold=-1.0,
            balance=float(weights.get("balance", DEFAULT_WEIGHTS["balance"])),
            text_bonus=float(weights.get("text_bonus", DEFAULT_WEIGHTS["text_bonus"])),
            lexical_weight=float(weights.get("lexical_weight", 0.25)),
            translate=translate,
        )
        return [
            {"score": result.score, "arquivo": result.arquivo, "index": result.index}
            for result in self.search_text(termo, options)
        ]
