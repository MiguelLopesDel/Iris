"""Search data types and text utilities — dataclasses, normalization, query parsing."""
from __future__ import annotations

import string
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

# ``normalize_text`` is called for every lexical-search candidate.  Asking
# ``unicodedata.category`` once per character made a cold query spend most of
# its time crossing the Python/C boundary.  ``str.translate`` performs the
# same removal in C.  Build the map from the interpreter's own Unicode table so
# its behaviour stays exactly aligned with the previous category-based rule.
_NORMALIZATION_TRANSLATION = {ord(char): None for char in string.punctuation}
_NORMALIZATION_TRANSLATION.update(
    {
        codepoint: None
        for codepoint in range(0x110000)
        if unicodedata.category(chr(codepoint)) == "Mn"
    }
)


# A record's path not looked up yet (see IndexRecord.resolved_path).
_UNREAD = object()


@dataclass
class SearchOptions:
    top_k: int = 50
    threshold: float = 0.15
    balance: float = 0.5
    text_bonus: float = 1.0
    lexical_weight: float = 0.25
    translate: bool = True
    candidate_pool: int = 3000
    collection_ids: frozenset[int] = frozenset()
    concept_ids: frozenset[int] = frozenset()
    media_type: str = "all"
    excluded_db_ids: frozenset[int] = frozenset()
    # Only these media ids (the search filters: period, place, origin, person); None = all.
    allowed_db_ids: frozenset[int] | None = None
    # A quick first answer, read from the regions of the vector summary nearest
    # the query, for a screen to show while the exact one is worked out.
    first_stage: bool = False
    # Set by the search: an English-only model searched a query that no
    # translator could render (the page says the results may suffer).
    untranslated: bool = False
    # The answer shows a grid: the results carry no text ("", nor in the score
    # details) and no path (None), so what ranking does not need is not read.
    light: bool = False


class IndexRecord:
    """One catalogued item, holding only what the hot path reads.

    ``__slots__`` rather than a dataclass: an instance with a ``__dict__``
    carries a hash table per item, which at tens of millions of items is not a
    detail. The nine text columns are not attributes at all -- they are
    properties that ask a :class:`~core.catalog.record_text.TextStore`, so the string
    exists while an item is being scored or serialised and not for the lifetime
    of the process.

    A record built without a store (a detached one, from a search result) keeps
    whatever text it was given, so nothing that constructs one by hand needs to
    know a store exists.

    ``resolved_path`` is looked for on disk only when it is read: given
    ``paths`` (the catalogue's resolved paths, by position) instead of a value,
    a record answers it from there. A grid page reads no path, so listing it
    stats no original.
    """

    __slots__ = (
        "index",
        "arquivo",
        "caminho",
        "_resolved_path",
        "_paths",
        "embedding",
        "desc_embedding",
        "relative_path",
        "content_hash",
        "file_size",
        "file_mtime",
        "library_id",
        "storage_path",
        "source_path",
        "db_id",
        "audio_fingerprint",
        "audio_embedding",
        "perceptual_hash",
        "thumb_hash",
        "_text",
        "_normal",
        "_detail",
        "_text_store",
    )

    def __init__(
        self,
        *,
        index: int,
        arquivo: str,
        caminho: str,
        resolved_path: str | None,
        embedding: np.ndarray,
        desc_embedding: np.ndarray | None,
        texto_extraido: str | None = None,
        descricao_ia: str | None = None,
        tags: str | None = None,
        objects: str | None = None,
        style: str | None = None,
        source_work: str | None = None,
        humor: str | None = None,
        context: str | None = None,
        visual_json: str | None = None,
        text_store: Any | None = None,
        relative_path: str | None = None,
        content_hash: str = "",
        file_size: int | None = None,
        file_mtime: float | None = None,
        library_id: int | None = None,
        storage_path: str | None = None,
        source_path: str | None = None,
        db_id: int = 0,
        audio_fingerprint: str = "",
        audio_embedding: np.ndarray | None = None,
        perceptual_hash: str = "",
        thumb_hash: str = "",
        paths: Sequence[str | None] | None = None,
    ):
        self.index = index
        self.arquivo = arquivo
        self.caminho = caminho
        self._resolved_path = _UNREAD if paths is not None and resolved_path is None else resolved_path
        self._paths = paths
        self.embedding = embedding
        self.desc_embedding = desc_embedding
        self.relative_path = relative_path
        self.content_hash = content_hash
        self.file_size = file_size
        self.file_mtime = file_mtime
        self.library_id = library_id
        self.storage_path = storage_path
        self.source_path = source_path
        self.db_id = db_id
        self.audio_fingerprint = audio_fingerprint
        self.audio_embedding = audio_embedding
        self.perceptual_hash = perceptual_hash
        self.thumb_hash = thumb_hash

        given = (
            texto_extraido,
            descricao_ia,
            tags,
            objects,
            style,
            source_work,
            humor,
            context,
        )
        self._text_store = text_store
        # Text passed in wins over the store, and a record with neither reads as
        # empty rather than as an error: absence of text is a normal state.
        lazy = text_store is not None
        self._text: tuple[str, ...] | None = (
            None if lazy and all(value is None for value in given)
            else tuple(value or "" for value in given)
        )
        self._detail: str | None = (
            None if lazy and visual_json is None else (visual_json or "")
        )
        self._normal: tuple[tuple[str, ...], str] | None = None

    @property
    def resolved_path(self) -> str | None:
        value = self._resolved_path
        if value is _UNREAD:
            value = self._resolved_path = self._paths[self.index]
        return value

    @resolved_path.setter
    def resolved_path(self, value: str | None) -> None:
        self._resolved_path = value

    def _text_values(self) -> tuple[str, ...]:
        values = self._text
        if values is None:
            values = self._text_store.fetch(self.db_id)
            # Not memoised on the record: holding it here would rebuild the
            # resident catalogue one search at a time. The store's bounded cache
            # is what makes the repeated reads within one request cheap.
        return values

    @property
    def texto_extraido(self) -> str:
        return self._text_values()[0]

    @property
    def descricao_ia(self) -> str:
        return self._text_values()[1]

    @property
    def tags(self) -> str:
        return self._text_values()[2]

    @property
    def objects(self) -> str:
        return self._text_values()[3]

    @property
    def style(self) -> str:
        return self._text_values()[4]

    @property
    def source_work(self) -> str:
        return self._text_values()[5]

    @property
    def humor(self) -> str:
        return self._text_values()[6]

    @property
    def context(self) -> str:
        return self._text_values()[7]

    @property
    def visual_json(self) -> str:
        """Read on its own: nothing ranks by it, and it is half the text bytes."""
        if self._detail is None:
            return self._text_store.fetch_detail(self.db_id)
        return self._detail

    def normalized_text(self) -> tuple[tuple[str, ...], str]:
        """The ranking columns folded for matching, and all of them joined.

        Served by the store when there is one, so the folding is shared between
        the records of a catalogue instead of repeated per query. A detached
        record folds its own text and keeps it: it lives for one response.
        """
        if self._text_store is not None and self._text is None:
            return self._text_store.fetch_normalized(self.db_id)
        if self._normal is None:
            self._normal = normalize_fields(self._text_values())
        return self._normal

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"IndexRecord(index={self.index}, db_id={self.db_id}, arquivo={self.arquivo!r})"


@dataclass(frozen=True)
class SearchResult:
    score: float
    index: int
    arquivo: str
    caminho: str
    resolved_path: str | None
    texto_extraido: str
    descricao_ia: str
    tags: str
    embedding: np.ndarray
    score_details: dict[str, float | str]


STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "da", "de", "do", "dos", "das",
    "e", "em", "for", "in", "is", "na", "no", "of", "on", "or",
    "para", "the", "to", "um", "uma", "with",
    # Portuguese contractions: "pro mar" is "para o mar".
    "pra", "pras", "pro", "pros", "num", "numa", "com", "por", "que",
}


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    return unicodedata.normalize("NFD", text.lower()).translate(_NORMALIZATION_TRANSLATION).strip()


def normalize_fields(values: Sequence[str]) -> tuple[tuple[str, ...], str]:
    """Fold each field for matching and join them.

    Joining the folded fields is the same text as folding the joined fields:
    normalisation is per character and the fields are already separated by a
    space. Doing it this way means the join costs nothing extra.
    """
    folded = tuple(normalize_text(value) for value in values)
    return folded, " ".join(field for field in folded if field)


def parse_query_terms(query: str) -> tuple[str, list[str]]:
    positive: list[str] = []
    negative: list[str] = []
    for word in query.split():
        if word.startswith("-") and len(word) > 1:
            negative.append(normalize_text(word[1:]))
        else:
            positive.append(word)
    return " ".join(positive).strip(), [term for term in negative if term]


# The short columns a page of items reads, held by this index of the catalogue
# (core/indexer_db, core/record_catalog.ColdStore).
COLD_INDEX = "idx_media_cold"
COLD_INDEX_COLUMNS = (
    "caminho", "relative_path", "storage_path", "source_path",
    "content_hash", "perceptual_hash", "thumb_hash",
)
# The items that have an audio fingerprint (few: audio only), by id. Named in
# the query: asked by id, SQLite otherwise goes to the table row of every item.
AUDIO_FINGERPRINT_INDEX = "idx_media_audio_fingerprint"

# Whether an item's description says something: the description vector of an
# item without one is not searched, and not counted in its statistics.
INFORMATIVE_DESCRIPTION = (
    "(instr(coalesce(descricao_ia, ''), 'Visual:') > 0"
    " AND length(trim(substr(descricao_ia, instr(descricao_ia, 'Visual:') + 7))) > 3"
    " AND trim(substr(descricao_ia, instr(descricao_ia, 'Visual:') + 7)) NOT LIKE 'N/A%')"
    " OR length(trim(coalesce(texto_extraido, ''))) >= 10"
)

# An item's place name, as the location index stores it; queries must spell it
# the same way to use the index.
LOCATION_LABEL_SQL = (
    "(CASE WHEN json_valid(metadata_json)"
    " THEN json_extract(metadata_json, '$.location_label') END)"
)

# Cosine similarity thresholds for visually grouping image-search results.
# Calibrated per model family because SigLIP embeddings occupy a narrower
# raw-cosine range than CLIP ViT-L-14.
_SIGLIP_PREFIXES = ("google/siglip-", "google/siglip2-")
_CLIP_GROUP_THRESHOLDS: dict[str, float] = {"strict": 0.94, "balanced": 0.90, "broad": 0.84}
_SIGLIP_GROUP_THRESHOLDS: dict[str, float] = {"strict": 0.88, "balanced": 0.82, "broad": 0.75}


def image_group_threshold(model_name: str | None, mode: str = "balanced") -> float:
    """Return a model-calibrated cosine similarity threshold for grouping image results."""
    normalized = (model_name or "").strip().lower()
    table = _SIGLIP_GROUP_THRESHOLDS if normalized.startswith(_SIGLIP_PREFIXES) else _CLIP_GROUP_THRESHOLDS
    return table.get((mode or "balanced").strip().lower(), table["balanced"])


def position_for_db_id(records: Sequence[IndexRecord], db_id: int) -> int | None:
    """Resolve a stable database id to its current catalogue position, or None if absent."""
    positions = getattr(records, "id_positions", None)
    if positions is not None:
        return positions.get(db_id)
    for position, record in enumerate(records):
        if getattr(record, "db_id", None) == db_id:
            return position
    return None
