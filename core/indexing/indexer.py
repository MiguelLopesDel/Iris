from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import faiss
import numpy as np
import torch
import whisper
from deep_translator import GoogleTranslator
from PIL import Image, ImageStat
from tqdm import tqdm
from transformers import AutoProcessor, Florence2ForConditionalGeneration
from transformers import logging as transformers_logging

from core.ai import compute_device, memory_release
from core.ai.embedding_models import (
    DEFAULT_MODEL,
    EmbeddingEncoder,
    is_siglip,
    load_encoder,
    max_text_tokens,
    resolve_embedding_model,
)
from core.ai.florence_decoder import FlorenceGenerator
from core.ai.gpu_batch import BatchSizer, CudaMemory, is_out_of_memory
from core.ai.taxonomy import (
    build_taxonomy_prompt_rows,
    classify_embedding,
    merge_taxonomy_into_profile,
    values_for_field,
)
from core.ai.text_reader import TextReader
from core.catalog import media_vectors
from core.catalog.indexer_db import (
    ensure_unique_destination,
    find_or_create_collection,
    get_or_create_library,
    init_db,
    now_iso,
)
from core.catalog.media_inventory import (
    file_sha256,
    iter_media_files,
    read_manifest,
)
from core.imaging.thumb_hash import encode_thumb_hash
from core.indexing import import_review
from core.indexing.media_dates import metadata_capture_timestamp
from core.indexing.media_metadata import extract_metadata
from core.library import read_cost
from core.search import fingerprint_index, vector_sidecar
from core.search.search_engine import LOW_RESOURCE_MODEL, normalize_text

os.environ["PYTORCH_CUDA_ALLOC_CONF"] = "expandable_segments:True"
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")   # suppress mmco/unref ffmpeg noise
os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
torch.backends.cudnn.benchmark = True
warnings.filterwarnings("ignore", category=UserWarning)
transformers_logging.set_verbosity_error()

SCHEMA_VERSION = 4

# Name the perceptual hash carries in the persistent index.
_PHASH_KIND = "phash"

# Embeddings read per block when building the duplicate gate's index.
_CLIP_LOAD_BLOCK = 4096

# Whether an embedding match alone may hold a file out of the library. Off: the
# signal is a resemblance, not an identity, and the quarantine is where a file
# waits to be judged a duplicate. Kept as a switch so the old behaviour can be
# measured rather than argued about.
_EMBEDDING_QUARANTINE = False

# O repositório da microsoft depende de código remoto que não acompanhou o
# transformers 5.x: carregá-lo hoje falha com "'Florence2LanguageConfig' object
# has no attribute 'forced_bos_token_id'". O repositório da comunidade traz os
# mesmos pesos por trás da classe nativa Florence2ForConditionalGeneration, o
# que dispensa trust_remote_code — ou seja, deixa de executar código baixado do
# repositório do modelo durante a indexação.
DEFAULT_CAPTION_MODEL = "florence-community/Florence-2-large"
_LEGACY_CAPTION_MODELS = {
    "microsoft/Florence-2-large": DEFAULT_CAPTION_MODEL,
    "microsoft/Florence-2-base": "florence-community/Florence-2-base",
}


def resolve_caption_model(nome: str) -> str:
    """Aponta ids antigos para o repositório equivalente da comunidade.

    Quem tem o id da microsoft salvo em script ou atalho receberia um
    AttributeError obscuro em vez de uma explicação; melhor redirecionar e
    dizer o motivo.
    """
    destino = _LEGACY_CAPTION_MODELS.get(nome)
    if destino:
        print(f"  -> {nome} não roda no transformers 5.x; usando {destino}")
        return destino
    return nome
DEFAULT_LIBRARY_NAME = "default"
DEFAULT_LIBRARY_ROOT = Path("data/library")


@dataclass(frozen=True)
class IndexerConfig:
    media_dir: Path
    db_path: Path
    model_name: str
    batch_size: int
    device: str
    recursive: bool
    limit: int | None
    rebuild_faiss_only: bool
    caption_model: str
    whisper_model: str
    sample_manifest: Path | None
    library_name: str
    library_root: Path
    copy_to_library: bool
    collection_name: str | None = None
    clap_model: str = "none"
    force_reimport_video_audio: bool = False
    extract_faces: bool = True
    # Also read text with Florence-2 and keep what the text reader missed (see extract_text).
    florence_ocr: bool = False


@dataclass
class LoadedModels:
    reader: TextReader
    florence_model: Florence2ForConditionalGeneration | None
    florence_processor: AutoProcessor | None
    clip_model: EmbeddingEncoder
    whisper_model: whisper.Whisper | None
    dtype: torch.dtype
    taxonomy_rows: list[dict[str, str]]
    taxonomy_embeddings: np.ndarray | None
    clap_model: object | None = None
    clap_processor: object | None = None
    # Florence-2 may be loaded only for OCR; captions are a separate choice.
    florence_captions: bool = True
    florence_ocr: bool = False
    # Set when the search model is not the one the taxonomy was calibrated on
    # (CLIP): images are then also encoded with this one, for taxonomy only.
    taxonomy_encoder: EmbeddingEncoder | None = None
    # How many images go into one Florence-2 call (core/gpu_batch): one at a
    # time unless load_models put the model on a GPU.
    florence_batches: BatchSizer = field(default_factory=lambda: BatchSizer(None))
    # What writes Florence-2's text (core/florence_decoder), one per loaded model.
    florence_generator: FlorenceGenerator | None = None

    def __post_init__(self) -> None:
        if self.florence_model is not None and self.florence_generator is None:
            self.florence_generator = FlorenceGenerator(self.florence_model)


def parse_arguments() -> IndexerConfig:
    parser = argparse.ArgumentParser(
        description="Indexador de midia do Iris",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--dir", "-d", default="./media", help="Pasta com imagens e videos.")
    parser.add_argument("--db", "-b", default="iris.db", help="Banco SQLite de saida.")
    parser.add_argument(
        "--model",
        "-m",
        default=None,
        help="Embedding model (defaults to IRIS_MODEL, then the standard CLIP model).",
    )
    parser.add_argument("--batch-size", "-bs", type=int, default=8, help="Tamanho do lote.")
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "mps", "cpu"])
    parser.add_argument(
        "--low-resource", action="store_true",
        help="Perfil CPU/iGPU fraca: modelo menor, lote 1 e sem recursos extras.",
    )
    parser.add_argument("--recursive", action="store_true", help="Indexa subpastas.")
    parser.add_argument("--limit", type=int, default=None, help="Limita a quantidade de arquivos.")
    parser.add_argument(
        "--sample-manifest",
        type=Path,
        default=None,
        help="Indexa somente os arquivos listados em um manifest gerado por sample_media.py.",
    )
    parser.add_argument(
        "--rebuild-faiss-only",
        action="store_true",
        help="Nao processa midias; apenas recria os indices FAISS do banco.",
    )
    parser.add_argument(
        "--caption-model",
        default=DEFAULT_CAPTION_MODEL,
        help="Modelo de legenda. Use 'none' para desativar.",
    )
    parser.add_argument(
        "--whisper-model",
        default="tiny",
        help="Modelo Whisper. Use 'none' para desativar transcricao.",
    )
    parser.add_argument(
        "--library",
        default=DEFAULT_LIBRARY_NAME,
        help="Nome da biblioteca alvo para armazenamento portatil.",
    )
    parser.add_argument(
        "--library-root",
        default=str(DEFAULT_LIBRARY_ROOT),
        help="Raiz onde as bibliotecas sao armazenadas.",
    )
    parser.add_argument(
        "--copy-to-library",
        action="store_true",
        help="Copia os arquivos processados para a biblioteca antes de indexar.",
    )
    parser.add_argument(
        "--collection",
        default=None,
        help="Adiciona os arquivos indexados a esta colecao (cria se nao existir).",
    )
    parser.add_argument(
        "--clap-model",
        default="none",
        help="Modelo CLAP para embeddings de audio. Use 'none' para desativar.",
    )
    parser.add_argument(
        "--no-faces",
        action="store_true",
        help="Desativa a detecção/embedding de rostos (economiza VRAM e tempo).",
    )
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = Path("data") / db_path

    if args.low_resource:
        args.model = LOW_RESOURCE_MODEL
        args.batch_size = 1
        args.device = "cpu"
        args.caption_model = "none"
        args.whisper_model = "none"
        args.no_faces = True
    elif args.model is None:
        args.model = resolve_embedding_model()

    return IndexerConfig(
        media_dir=Path(args.dir),
        db_path=db_path,
        model_name=args.model,
        batch_size=args.batch_size,
        device=resolve_device(args.device),
        recursive=args.recursive,
        limit=args.limit,
        rebuild_faiss_only=args.rebuild_faiss_only,
        caption_model=args.caption_model,
        whisper_model=args.whisper_model,
        sample_manifest=args.sample_manifest,
        library_name=args.library,
        library_root=Path(args.library_root),
        copy_to_library=args.copy_to_library,
        collection_name=args.collection,
        clap_model=args.clap_model,
        extract_faces=not args.no_faces,
    )


def resolve_device(requested: str) -> str:
    """Kept for callers and the CLI; the decision lives in core.ai.compute_device."""
    return compute_device.resolve(requested)



def load_models(config: IndexerConfig) -> LoadedModels:
    print(f"Carregando modelos no dispositivo: {config.device}")
    dtype = torch.float16 if config.device == "cuda" else torch.float32

    print("  -> RapidOCR")
    # The instance's thread limit is set on torch (server.py); ONNX Runtime has its own.
    reader = TextReader(
        config.device, threads=None if config.device == "cuda" else torch.get_num_threads()
    )

    florence_model = None
    florence_processor = None
    captions = config.caption_model.lower() != "none"
    if captions or config.florence_ocr:
        caption_model_id = resolve_caption_model(
            config.caption_model if captions else DEFAULT_CAPTION_MODEL
        )
        print(f"  -> Caption: {caption_model_id}")
        try:
            florence_model = Florence2ForConditionalGeneration.from_pretrained(
                caption_model_id,
                torch_dtype=dtype,
            ).to(config.device)
            florence_processor = AutoProcessor.from_pretrained(caption_model_id)
            florence_model.eval()
        except Exception as exc:
            print(f"  ! Falha ao carregar caption model: {exc}")
            print("  -> Continuando sem legendas detalhadas.")

    print(f"  -> CLIP: {config.model_name}")
    clip_model = load_encoder(config.model_name, device=config.device, half=True)
    # The taxonomy's thresholds were calibrated on CLIP similarities; another
    # model's scores sit on a different scale. With SigLIP the search vectors
    # come from SigLIP and the taxonomy keeps running on CLIP, so it needs no
    # recalibration.
    taxonomy_encoder = None
    if is_siglip(config.model_name):
        print(f"  -> Taxonomia: {DEFAULT_MODEL}")
        taxonomy_encoder = load_encoder(DEFAULT_MODEL, device=config.device, half=True)
    taxonomy_rows = build_taxonomy_prompt_rows()
    taxonomy_embeddings = (taxonomy_encoder or clip_model).encode(
        [row["prompt"] for row in taxonomy_rows],
        batch_size=32,
        show_progress_bar=False,
    ).astype(np.float32)

    whisper_model = None
    if config.whisper_model.lower() != "none":
        print(f"  -> Whisper: {config.whisper_model}")
        try:
            whisper_model = whisper.load_model(config.whisper_model, device=config.device)
        except Exception as exc:
            print(f"  ! Falha ao carregar Whisper: {exc}")
            print("  -> Videos serao indexados sem transcricao.")

    clap_model_inst = None
    clap_processor_inst = None
    if config.clap_model.lower() != "none":
        print(f"  -> CLAP: {config.clap_model}")
        try:
            from transformers import ClapModel, ClapProcessor
            clap_model_inst = ClapModel.from_pretrained(
                config.clap_model, torch_dtype=torch.float32
            ).to(config.device).eval()
            clap_processor_inst = ClapProcessor.from_pretrained(config.clap_model)
        except Exception as exc:
            print(f"  ! CLAP nao disponivel: {exc}")

    return LoadedModels(
        reader=reader,
        florence_model=florence_model,
        florence_processor=florence_processor,
        clip_model=clip_model,
        whisper_model=whisper_model,
        dtype=dtype,
        taxonomy_rows=taxonomy_rows,
        taxonomy_embeddings=taxonomy_embeddings,
        clap_model=clap_model_inst,
        clap_processor=clap_processor_inst,
        florence_captions=captions,
        florence_ocr=config.florence_ocr and florence_model is not None,
        taxonomy_encoder=taxonomy_encoder,
        # On the CPU one image per call stays the path it always ran.
        florence_batches=BatchSizer(
            CudaMemory() if florence_model is not None and config.device == "cuda" else None
        ),
    )


class _IndexedLookup:
    """Whether a value is in one indexed column, asked of SQLite per value.

    Importing one photo used to read every path and every content hash of the
    library into sets first; each file now costs an index probe. Rows the
    import itself writes or deletes on the same connection are seen at once.
    """

    def __init__(self, conn: sqlite3.Connection, sql: str) -> None:
        self._conn = conn
        self._sql = sql

    def __contains__(self, value: object) -> bool:
        if not value:
            return False
        try:
            return self._conn.execute(self._sql, (value,)).fetchone() is not None
        except sqlite3.OperationalError:  # an older catalogue without the table
            return False


def _processed_lookup(conn: sqlite3.Connection) -> _IndexedLookup:
    """Which relative paths (or, on an old schema, file names) are already in the catalogue."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    column = "relative_path" if "relative_path" in columns else "arquivo"
    return _IndexedLookup(conn, f"SELECT 1 FROM media WHERE {column} = ? LIMIT 1")  # noqa: S608


_PHASH_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tiff"})
_DEDUP_CLIP_THRESHOLD = 0.985
_DEDUP_PHASH_THRESHOLD = 8
_CANDIDATE_THUMB_SIZE = (320, 320)


def _phash_to_u64(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value, 16) & 0xFFFFFFFFFFFFFFFF
    except (ValueError, TypeError):
        return None


def _hamming_to_array(arr: np.ndarray, value: int) -> np.ndarray:
    """Vectorized Hamming distance between each uint64 in arr and a scalar value."""
    xor = (arr ^ np.uint64(value)).astype(np.uint64)
    bits = np.unpackbits(xor.view(np.uint8))
    return bits.reshape(-1, 64).sum(axis=1)


# Luminance spread below which a perceptual hash stops meaning anything.
# Measured on 400 real photos from the library: the least detailed scored 6.5
# and the first percentile 22.7, while solid colours score 0.0 and a black JPEG
# with compression noise scores 1.5. Three sits in the gap with room to spare.
_LOW_DETAIL_STDDEV = 3.0


def _is_low_detail(image: Image.Image) -> bool:
    """Whether the image carries too little structure for a frequency hash.

    A perceptual hash describes how brightness *varies*. A solid colour has no
    variation, so every solid colour produces the same hash: measured here, a
    solid red and a solid blue are zero bits apart, as are black and white.
    Anything uniform therefore matches everything else uniform.

    That is the dangerous direction of error. Missing a duplicate leaves a
    second copy on disk; a wrong match puts an unrelated image in front of a
    delete button, and blank screenshots, exported placeholders and solid
    backgrounds are common enough to make that routine.
    """
    try:
        probe = image.convert("L")
        probe.thumbnail((256, 256))
        return ImageStat.Stat(probe).stddev[0] < _LOW_DETAIL_STDDEV
    except Exception:
        return False


def _compute_phash(image: Image.Image) -> str | None:
    try:
        import imagehash
        if _is_low_detail(image):
            # No hash rather than a meaningless one. These files still dedupe by
            # exact content hash, and one uniform image simply stops being
            # offered as a duplicate of a differently-coloured one.
            return None
        return str(imagehash.phash(image))
    except Exception:
        return None


def _candidate_thumb_bytes(image: Image.Image) -> bytes | None:
    """Small JPEG of the candidate, stored so the review panel survives source moves."""
    try:
        import io
        thumb = image.convert("RGB")
        thumb.thumbnail(_CANDIDATE_THUMB_SIZE, Image.LANCZOS)
        buffer = io.BytesIO()
        thumb.save(buffer, format="JPEG", quality=80, optimize=True)
        return buffer.getvalue()
    except Exception:
        return None


def _phash_score(distance: int) -> float:
    """Map Hamming distance (0..8) to a 0.99..1.0 confidence for display."""
    return round(1.0 - (distance / 640.0), 4)


@dataclass
class _DedupContext:
    """What the import's duplicate gates compare a new file with.

    Content hash -> item, perceptual hashes and the CLIP vectors. Normally
    none of it is held: hashes are asked of SQLite indexes and the vectors are
    scored on the mapped sidecar (``_MappedClip``). Without those, a snapshot of
    the library is read into memory. Updated as new files are inserted so
    candidates also dedup against each other within the same run.
    """

    hash_to_meme: dict[str, int] | _HashToMeme
    phash_u64: np.ndarray
    phash_ids: np.ndarray
    deleted_phash_u64: np.ndarray
    deleted_phash_ids: np.ndarray
    clip_index: object | None
    clip_ids: list[int]
    clip_threshold: float = _DEDUP_CLIP_THRESHOLD
    phash_threshold: int = _DEDUP_PHASH_THRESHOLD
    # Set when a persistent index is available. With it, a lookup probes a few
    # hundred buckets instead of scanning every stored hash, and adding an item
    # is one row instead of reallocating an array that grows with the catalogue.
    index_conn: sqlite3.Connection | None = None

    def nearest_phash(self, phash: str | None) -> tuple[int, int] | None:
        if self.index_conn is not None:
            found = fingerprint_index.find_neighbours(
                self.index_conn,
                phash or "",
                kind=_PHASH_KIND,
                max_distance=self.phash_threshold,
            )
            return (found[0].item_id, found[0].distance) if found else None
        # Fallback for callers without a catalogue connection (tests, tools).
        u = _phash_to_u64(phash)
        if u is None or self.phash_u64.size == 0:
            return None
        dist = _hamming_to_array(self.phash_u64, u)
        j = int(dist.argmin())
        if int(dist[j]) <= self.phash_threshold:
            return int(self.phash_ids[j]), int(dist[j])
        return None

    def nearest_deleted_phash(self, phash: str | None) -> int | None:
        u = _phash_to_u64(phash)
        if u is None or self.deleted_phash_u64.size == 0:
            return None
        dist = _hamming_to_array(self.deleted_phash_u64, u)
        j = int(dist.argmin())
        if int(dist[j]) <= self.phash_threshold:
            return int(self.deleted_phash_ids[j])
        return None

    def nearest_clip(self, embedding: np.ndarray) -> tuple[int, float] | None:
        if self.clip_index is None:
            return None
        if isinstance(self.clip_index, _MappedClip):
            found = self.clip_index.nearest(embedding)
            if found is not None and found[1] >= self.clip_threshold:
                return found
            return None
        query = np.asarray(embedding, dtype=np.float32).reshape(1, -1).copy()
        faiss.normalize_L2(query)
        scores, indices = self.clip_index.search(query, 1)
        j = int(indices[0][0])
        score = float(scores[0][0])
        if j >= 0 and score >= self.clip_threshold:
            return int(self.clip_ids[j]), score
        return None

    def add(
        self,
        meme_id: int,
        content_hash: str | None,
        phash: str | None,
        embedding: np.ndarray | None,
    ) -> None:
        if content_hash:
            self.hash_to_meme.setdefault(content_hash, meme_id)
        if self.index_conn is not None and phash:
            fingerprint_index.index_fingerprints(
                self.index_conn, [(meme_id, phash)], kind=_PHASH_KIND
            )
        elif (u := _phash_to_u64(phash)) is not None:
            # np.append reallocates the whole array, so this is linear per item
            # and quadratic over an import. Only reached without an index, where
            # the arrays are small by construction.
            self.phash_u64 = np.append(self.phash_u64, np.uint64(u))
            self.phash_ids = np.append(self.phash_ids, np.int64(meme_id))
        if isinstance(self.clip_index, _MappedClip) and embedding is not None:
            self.clip_index.add(meme_id, embedding)
        elif self.clip_index is not None and embedding is not None:
            query = np.asarray(embedding, dtype=np.float32).reshape(1, -1).copy()
            faiss.normalize_L2(query)
            self.clip_index.add(query)
            self.clip_ids.append(meme_id)


class _HashToMeme:
    """content hash -> the first item holding it, asked of SQLite per hash (indexed)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def get(self, content_hash: str | None, default: int | None = None) -> int | None:
        if not content_hash:
            return default
        row = self._conn.execute(
            "SELECT id FROM media WHERE content_hash = ? ORDER BY id LIMIT 1", (content_hash,)
        ).fetchone()
        return int(row[0]) if row else default

    def setdefault(self, content_hash: str, meme_id: int) -> int | None:
        # Rows the import writes are on the same connection: already found by get.
        return self.get(content_hash, meme_id)


class _MappedClip:
    """Nearest stored image embedding, scored on the mapped vector sidecar.

    The sidecar already holds every image vector with its norm, mapped from
    disk and kept up to date in place; copying all of them into a FAISS index
    for each import read and held the whole library to dedupe a few files.
    Items added during the import are kept beside it.
    """

    _BLOCK = 65536

    def __init__(self, vectors: np.ndarray, norms: np.ndarray, valid: np.ndarray, ids: np.ndarray):
        self._vectors, self._norms, self._valid, self._ids = vectors, norms, valid, ids
        self._added_ids: list[int] = []
        self._added: list[np.ndarray] = []

    @property
    def width(self) -> int:
        return int(self._vectors.shape[1])

    def _unit(self, embedding: np.ndarray) -> np.ndarray | None:
        query = np.asarray(embedding, dtype=np.float32).reshape(-1)
        if query.shape[0] != self.width:
            return None
        norm = float(np.linalg.norm(query))
        return query / norm if norm > 0 else None

    def nearest(self, embedding: np.ndarray) -> tuple[int, float] | None:
        query = self._unit(embedding)
        if query is None:
            return None
        best_id, best = None, -np.inf
        for start in range(0, len(self._ids), self._BLOCK):
            stop = start + self._BLOCK
            norms = self._norms[start:stop]
            usable = self._valid[start:stop] & (norms > 0)
            if not usable.any():
                continue
            scores = np.where(usable, (read_cost.widened(np.asarray(self._vectors[start:stop])) @ query) / np.where(usable, norms, 1), -np.inf)
            j = int(scores.argmax())
            if scores[j] > best:
                best_id, best = int(self._ids[start + j]), float(scores[j])
        if self._added:
            scores = np.stack(self._added) @ query
            j = int(scores.argmax())
            if scores[j] > best:
                best_id, best = self._added_ids[j], float(scores[j])
        return (best_id, best) if best_id is not None else None

    def add(self, meme_id: int, embedding: np.ndarray) -> None:
        unit = self._unit(embedding)
        if unit is not None:
            self._added_ids.append(int(meme_id))
            self._added.append(unit.astype(np.float32))


def _mapped_clip(conn: sqlite3.Connection) -> _MappedClip | None:
    """The image sidecar, brought up to date and mapped; None when there is none to use."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_path = Path(row[2]) if row and row[2] else None
        if db_path is None:
            return None
        vector_sidecar.refresh(db_path, conn)
        mapped = vector_sidecar.open_set(conn, db_path)
    except Exception:
        return None
    if mapped is None or "embedding" not in mapped.columns:
        return None
    column = mapped.columns["embedding"]
    if not len(mapped) or not column.valid.any():
        return None
    return _MappedClip(column.vectors, column.norms, column.valid, mapped.ids)


def _phash_index_ready(conn: sqlite3.Connection) -> bool:
    """Whether the persistent fingerprint index already holds every stored perceptual hash."""
    try:
        stored = fingerprint_index.indexed_count(conn, kind=_PHASH_KIND)
        present = conn.execute(
            "SELECT COUNT(*) FROM media WHERE COALESCE(perceptual_hash, '') != ''"
        ).fetchone()[0]
    except sqlite3.Error:
        return False
    return stored >= int(present)


def _add_clip_block(index, block: np.ndarray, filled: int) -> None:
    """Normalise and add one block, copied because FAISS reads a contiguous array."""
    chunk = block[:filled].copy()
    faiss.normalize_L2(chunk)
    index.add(chunk)


def _build_dedup_context(conn: sqlite3.Connection, *, include_clip: bool = True) -> _DedupContext:
    """Snapshot existing media (hash → id, phash array, CLIP FAISS) for the dedup gates.

    Built once at the start of an import. Pass ``include_clip=False`` when
    embedding quarantine is disabled to skip reading ``media_vectors``.
    """
    deleted_u64, deleted_ids = _deleted_phashes(conn)
    row = conn.execute("PRAGMA database_list").fetchone()
    has_db_file = bool(row and row[2])
    mapped = _mapped_clip(conn) if include_clip else None
    if has_db_file and _phash_index_ready(conn) and (not include_clip or mapped is not None):
        # Nothing of the library is read here: exact hashes are asked of an
        # index, perceptual ones of the persistent fingerprint index, and the
        # CLIP gate scores the mapped sidecar (only when enabled).
        return _DedupContext(
            hash_to_meme=_HashToMeme(conn),
            phash_u64=np.array([], dtype=np.uint64),
            phash_ids=np.array([], dtype=np.int64),
            index_conn=conn,
            deleted_phash_u64=deleted_u64,
            deleted_phash_ids=deleted_ids,
            clip_index=mapped,
            clip_ids=[],
        )
    hash_to_meme: dict[str, int] = {}
    ph_u64: list[int] = []
    ph_ids: list[int] = []
    clip_ids: list[int] = []
    clip_index = None
    clip_block = np.empty((_CLIP_LOAD_BLOCK, 0), dtype=np.float32)
    clip_filled = 0
    # Tolerate older schemas missing perceptual_hash/embedding columns.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(media)")}
    chash_col = "content_hash" if "content_hash" in cols else "NULL"
    phash_col = "perceptual_hash" if "perceptual_hash" in cols else "NULL"
    if include_clip:
        query = (
            f"SELECT id, {chash_col}, {phash_col}, v.embedding FROM media"  # noqa: S608
            " LEFT JOIN media_vectors v ON v.media_id = media.id"
        )
    else:
        query = f"SELECT id, {chash_col}, {phash_col}, NULL FROM media"  # noqa: S608
    for mid, chash, phash, embedding in conn.execute(query):
        if chash:
            hash_to_meme.setdefault(chash, int(mid))
        u = _phash_to_u64(phash)
        if u is not None:
            ph_u64.append(u)
            ph_ids.append(int(mid))
        if embedding:
            vector = np.frombuffer(embedding, dtype=np.float32)
            if clip_index is None:
                clip_index = faiss.IndexFlatIP(vector.shape[0])
                clip_block = np.empty((_CLIP_LOAD_BLOCK, vector.shape[0]), dtype=np.float32)
            if vector.shape[0] == clip_block.shape[1]:
                clip_block[clip_filled] = vector
                clip_filled += 1
                clip_ids.append(int(mid))
                if clip_filled == _CLIP_LOAD_BLOCK:
                    _add_clip_block(clip_index, clip_block, clip_filled)
                    clip_filled = 0

    if clip_index is not None and clip_filled:
        _add_clip_block(clip_index, clip_block, clip_filled)
    del clip_block

    index_conn = _ensure_phash_index(conn, ph_ids, ph_u64)
    return _DedupContext(
        hash_to_meme=hash_to_meme,
        # Kept for the fallback path and for tools that build a context without
        # a catalogue connection; unused once the index is available.
        phash_u64=np.array([] if index_conn else ph_u64, dtype=np.uint64),
        phash_ids=np.array([] if index_conn else ph_ids, dtype=np.int64),
        index_conn=index_conn,
        deleted_phash_u64=deleted_u64,
        deleted_phash_ids=deleted_ids,
        clip_index=clip_index,
        clip_ids=clip_ids,
    )


def _deleted_phashes(conn: sqlite3.Connection) -> tuple[np.ndarray, np.ndarray]:
    """Perceptual hashes of deleted items (the deleted registry), as arrays."""
    del_u64: list[int] = []
    del_ids: list[int] = []
    try:
        for did, dphash in conn.execute(
            "SELECT id, perceptual_hash FROM deleted_media WHERE perceptual_hash IS NOT NULL"
        ):
            u = _phash_to_u64(dphash)
            if u is not None:
                del_u64.append(u)
                del_ids.append(int(did))
    except sqlite3.OperationalError:
        pass
    return np.array(del_u64, dtype=np.uint64), np.array(del_ids, dtype=np.int64)


def _ensure_phash_index(
    conn: sqlite3.Connection, ids: list[int], values: list[int]
) -> sqlite3.Connection | None:
    """Fill the persistent index from the catalogue the first time it is needed.

    A catalogue indexed before this existed has no rows, and rebuilding on every
    import would defeat the purpose, so the bridge runs once: if the index holds
    fewer fingerprints than the catalogue does, the missing ones are written.
    Returns None when the index cannot be used, so the caller falls back to the
    in-memory scan rather than silently skipping the duplicate gate.
    """
    if not ids:
        return None
    try:
        stored = fingerprint_index.indexed_count(conn, kind=_PHASH_KIND)
        if stored < len(ids):
            fingerprint_index.index_fingerprints(
                conn,
                ((mid, f"{value:016x}") for mid, value in zip(ids, values, strict=True)),
                kind=_PHASH_KIND,
            )
            conn.commit()
        return conn
    except Exception as exc:
        print(f"  -> indice persistente indisponivel ({exc}); usando varredura em memoria")
        return None


class ImportSourceUnavailable(OSError):
    """Raised when an import source folder is missing/unreadable (e.g. unmounted).

    Signals a *pausable* condition: the job should be marked interrupted (not failed)
    and resumed later, picking up where it stopped via the dedup/ledger skip-sets.
    """


# Where an item is and what it is called: kept when it is processed again.
_LOCATION_COLUMNS = ("arquivo", "caminho", "relative_path", "storage_path", "source_path", "library_id")


def process_images(
    config: IndexerConfig,
    progress_callback: Callable[[int, int, str], None] | None = None,
    *,
    job_id: str | None = None,
    dedup_enabled: bool = True,
    explicit_files: list[Path] | None = None,
    models: LoadedModels | None = None,
) -> dict[str, int]:
    """Index media into ``config.db_path``.

    ``models`` lets a caller that indexes batch after batch (the AI worker)
    load the models once instead of on every call.
    """
    if not config.media_dir.exists():
        # Don't sys.exit: this runs in a server background thread. Signal an
        # unavailable source so the caller can pause (not fail) and resume later
        # — e.g. the folder was unmounted mid-import.
        raise ImportSourceUnavailable(str(config.media_dir))

    conn = init_db(config.db_path)
    named_models = [
        row[0] for row in conn.execute(
            "SELECT DISTINCT model_name FROM media WHERE model_name IS NOT NULL AND model_name != ''"
        )
    ]
    existing_models = {config.model_name} & set(named_models)
    for model in named_models:
        if model != config.model_name and conn.execute(
            "SELECT 1 FROM media JOIN media_vectors v ON v.media_id = media.id "
            "WHERE media.model_name = ? AND v.embedding IS NOT NULL LIMIT 1",
            (model,),
        ).fetchone():
            existing_models.add(model)
    if existing_models and existing_models != {config.model_name}:
        conn.close()
        raise ValueError(
            "O catalogo ja usa outro modelo CLIP ("
            f"{', '.join(sorted(existing_models))}). Use o mesmo modelo ou reindexe."
        )
    processed = _processed_lookup(conn)
    known_hashes = _IndexedLookup(conn, "SELECT 1 FROM media WHERE content_hash = ? LIMIT 1")
    _deleted_hashes = _IndexedLookup(
        conn, "SELECT 1 FROM deleted_media WHERE content_hash = ? LIMIT 1"
    )

    # Dedup gates: disabled when importing into a named album (everything is wanted
    # there) or when forcing an explicit re-index of specific files.
    dedup = (
        _build_dedup_context(conn, include_clip=_EMBEDDING_QUARANTINE)
        if (dedup_enabled and config.collection_name is None and explicit_files is None)
        else None
    )
    quarantined_paths = import_review.pending_paths(conn) if dedup is not None else set()

    if explicit_files is not None:
        media_files = [p for p in explicit_files if p.exists()]
    else:
        media_files = media_files_from_config(config)
        if config.limit:
            media_files = media_files[: config.limit]

    if explicit_files is not None:
        # Forced re-index of specific files (e.g. "import anyway" from the review panel).
        pending = media_files
    elif config.copy_to_library:
        if config.force_reimport_video_audio:
            # Video/audio: always included (force re-process even if already indexed).
            # Images: only new ones (not already in processed) — don't re-process existing.
            pending = [
                path for path in media_files
                if path.suffix.lower() in _FORCE_REIMPORT_EXTS
                or (path.relative_to(config.media_dir).as_posix() not in processed
                    and path.name not in processed)
            ]
        else:
            pending = media_files
    else:
        pending = [
            path for path in media_files
            if (path.relative_to(config.media_dir).as_posix() not in processed
                and path.name not in processed)
            or (config.force_reimport_video_audio
                and path.suffix.lower() in _FORCE_REIMPORT_EXTS)
        ]

    # Resume: skip files already sitting in the review queue.
    if quarantined_paths:
        pending = [path for path in pending if str(path.resolve()) not in quarantined_paths]

    print(f"Diretorio: {config.media_dir}")
    print(f"Arquivos encontrados: {len(media_files)}")
    print(f"Arquivos novos: {len(pending)}")

    _imported = 0
    _quarantined = 0
    _skipped_ledger = 0

    def _record_ledger(src: Path, st, chash: str | None, outcome: str, detection: str = "") -> None:
        # Remember this file's fate so a future re-import skips it after one stat().
        if dedup is None or st is None:
            return
        import_review.ledger_record(
            conn, path=str(src), name=src.name, size=st.st_size, mtime=st.st_mtime,
            content_hash=chash, outcome=outcome, detection=detection,
        )

    if not pending:
        conn.close()
        if job_id is not None:
            with sqlite3.connect(config.db_path) as _jc:
                import_review.update_job(_jc, job_id, total=0, done=0)
        return {"imported": 0, "quarantined": 0, "processed": 0, "skipped": 0}

    # Log de falhas — ao lado do banco de dados
    _failed_log: Path = config.db_path.with_name(config.db_path.stem + "_failed.txt")
    _failed_entries: list[str] = []

    # Configura o álbum antes do loop — assim cada batch é atribuído imediatamente ao commit
    _collection_id: int | None = None
    _last_assigned_id: int = 0
    if config.collection_name:
        row = conn.execute("SELECT MAX(id) FROM media").fetchone()
        _last_assigned_id = int(row[0]) if row and row[0] is not None else 0
        _collection_id = find_or_create_collection(conn, config.collection_name)

    library_root = (config.library_root / config.library_name).resolve()
    library_id = get_or_create_library(conn, config.library_name, library_root)
    models = models or load_models(config)
    cursor = conn.cursor()

    _proc_done = 0
    _proc_total = len(pending)

    try:
        with torch.inference_mode():
            for start in tqdm(range(0, _proc_total, config.batch_size), desc="Indexando"):
                batch_files = pending[start : start + config.batch_size]
                batch_images: list[Image.Image] = []
                batch_metadata: list[dict[str, object]] = []
                _existing_col_ids: list[int] = []  # IDs já indexados a adicionar ao álbum

                for path in batch_files:
                    if progress_callback is not None:
                        progress_callback(_proc_done, _proc_total, path.name)
                    _proc_done += 1
                    try:
                        source_path = path.resolve()
                        _is_force = (
                            config.force_reimport_video_audio
                            and source_path.suffix.lower() in _FORCE_REIMPORT_EXTS
                        )
                        # Fast ledger short-circuit: a single stat() decides whether
                        # we've already handled this exact file (same path/size/mtime).
                        # Skips the full SHA-256 read + decode for unchanged re-imports.
                        _st = source_path.stat() if dedup is not None else None
                        if dedup is not None and not _is_force and _st is not None:
                            _led = import_review.ledger_lookup(conn, str(source_path))
                            if (
                                _led is not None
                                and int(_led["size"]) == int(_st.st_size)
                                and int(_led["mtime"]) == int(_st.st_mtime)
                            ):
                                _skipped_ledger += 1
                                continue
                        content_hash = file_sha256(source_path)
                        _kept: tuple[int, Path] | None = None
                        if content_hash in known_hashes:
                            if _is_force:
                                # Processed again in place: albums, favourites and
                                # faces refer to the item by its id.
                                row = conn.execute(
                                    "SELECT id, caminho FROM media WHERE content_hash = ? ORDER BY id",
                                    (content_hash,),
                                ).fetchone()
                                if row:
                                    _kept = (int(row[0]), Path(row[1] or ""))
                            elif _collection_id is not None:
                                # Importing into an album: register the existing meme, don't quarantine.
                                row = conn.execute(
                                    "SELECT id FROM media WHERE content_hash = ?", (content_hash,)
                                ).fetchone()
                                if row:
                                    _existing_col_ids.append(int(row[0]))
                                continue
                            elif dedup is not None:
                                # Exact byte-for-byte copy → review queue (not silent skip).
                                import_review.quarantine_candidate(
                                    conn, job_id=job_id, candidate_path=str(source_path),
                                    candidate_hash=content_hash, candidate_phash=None,
                                    candidate_thumb=None, detection="exact_hash",
                                    match_meme_id=dedup.hash_to_meme.get(content_hash), score=1.0,
                                )
                                _record_ledger(source_path, _st, content_hash, "quarantined", "exact_hash")
                                _quarantined += 1
                                continue
                            else:
                                continue
                        # Files named by the caller are wanted, also one whose content was
                        # deleted before; only a folder scan must not bring it back.
                        if (
                            content_hash in _deleted_hashes
                            and not _is_force
                            and explicit_files is None
                        ):
                            if dedup is not None:
                                import_review.quarantine_candidate(
                                    conn, job_id=job_id, candidate_path=str(source_path),
                                    candidate_hash=content_hash, candidate_phash=None,
                                    candidate_thumb=None, detection="deleted_registry", score=1.0,
                                )
                                _record_ledger(source_path, _st, content_hash, "quarantined", "deleted_registry")
                                _quarantined += 1
                            continue

                        # Perceptual-hash gates (images) BEFORE the expensive pipeline + copy.
                        candidate_phash: str | None = None
                        candidate_thumb: bytes | None = None
                        if (
                            dedup is not None
                            and not _is_force
                            and source_path.suffix.lower() in _PHASH_IMAGE_EXTS
                        ):
                            try:
                                from core.imaging.image_orientation import apply_exif_orientation

                                with Image.open(source_path) as _opened:
                                    _probe_img = apply_exif_orientation(_opened).convert("RGB")
                            except Exception:
                                _probe_img = None
                            if _probe_img is not None:
                                candidate_phash = _compute_phash(_probe_img)
                                _ph_hit = dedup.nearest_phash(candidate_phash)
                                if _ph_hit is not None:
                                    _mid, _dist = _ph_hit
                                    import_review.quarantine_candidate(
                                        conn, job_id=job_id, candidate_path=str(source_path),
                                        candidate_hash=content_hash, candidate_phash=candidate_phash,
                                        candidate_thumb=_candidate_thumb_bytes(_probe_img),
                                        detection="perceptual", match_meme_id=_mid,
                                        score=_phash_score(_dist),
                                    )
                                    _record_ledger(source_path, _st, content_hash, "quarantined", "perceptual")
                                    _quarantined += 1
                                    continue
                                _del_hit = dedup.nearest_deleted_phash(candidate_phash)
                                if _del_hit is not None:
                                    import_review.quarantine_candidate(
                                        conn, job_id=job_id, candidate_path=str(source_path),
                                        candidate_hash=content_hash, candidate_phash=candidate_phash,
                                        candidate_thumb=_candidate_thumb_bytes(_probe_img),
                                        detection="deleted_registry", match_deleted_id=_del_hit,
                                        score=1.0,
                                    )
                                    _record_ledger(source_path, _st, content_hash, "quarantined", "deleted_registry")
                                    _quarantined += 1
                                    continue
                                candidate_thumb = _candidate_thumb_bytes(_probe_img)

                        try:
                            relative_from_source = source_path.relative_to(config.media_dir.resolve()).as_posix()
                        except ValueError:
                            relative_from_source = source_path.name

                        indexed_path = source_path
                        storage_path: str | None = None
                        _kept_file = _kept is not None and _kept[1].is_file()
                        if _kept is not None and _kept_file:
                            indexed_path = _kept[1]  # its own file: no second copy
                        elif config.copy_to_library:
                            destination = ensure_unique_destination(
                                library_root=library_root,
                                relative_path=relative_from_source,
                                content_hash=content_hash,
                            )
                            if not destination.exists():
                                shutil.copy2(source_path, destination)
                            indexed_path = destination.resolve()
                            storage_path = indexed_path.relative_to(library_root).as_posix()
                        image, audio_text = load_media_preview(indexed_path, models, config)
                        # The text reader now; Florence-2 reads and describes the
                        # batch's images below (add_florence_texts).
                        read = read_text(indexed_path, image, audio_text, models)
                        stat = path.stat()
                        # Videos: pre-compute multi-frame embedding instead of batching
                        # the single midpoint frame. Audio files use the placeholder image
                        # (all same embedding) and are added to the batch as-is.
                        _file_suffix = indexed_path.suffix.lower()
                        _audio_fp: str | None = None
                        _audio_emb: np.ndarray | None = None
                        if _file_suffix in (_AUDIO_ONLY_EXTS | frozenset({".ogg", ".og"})):
                            _audio_fp = _chromaprint_file(indexed_path)
                            if models.clap_model is not None and models.clap_processor is not None:
                                _audio_emb = _compute_clap_embedding(
                                    indexed_path, models.clap_model,
                                    models.clap_processor, config.device,
                                )
                        _is_video_file = _file_suffix in _MULTI_FRAME_EXTS
                        _precomp = video_search_vector(indexed_path, models.clip_model)

                        # Perceptual hash — images only (not video/audio).
                        # Reuse the one already computed by the dedup gate when available.
                        _perceptual_hash: str | None = candidate_phash
                        _is_audio = _file_suffix in (_AUDIO_ONLY_EXTS | frozenset({".ogg", ".og"}))
                        if _perceptual_hash is None and not _is_video_file and not _is_audio:
                            _perceptual_hash = _compute_phash(image)

                        # Inline gallery placeholder — computed here because the
                        # decoded image is already in hand.
                        _thumb_hash = encode_thumb_hash(image)

                        if _precomp is None:
                            # Image, audio, or video with no useful frames → normal batch
                            batch_images.append(image)
                        else:
                            # Video with multi-frame embedding: add a sentinel so batch
                            # index stays aligned; real embedding comes from _precomp
                            batch_images.append(None)

                        try:
                            _media_meta = extract_metadata(source_path)
                            _metadata_json = json.dumps(_media_meta, ensure_ascii=False)
                        except Exception:
                            _media_meta = {}
                            _metadata_json = ""
                        # The gallery dates an item by when it was taken; the
                        # file's own mtime (kept for the import ledger) is the
                        # copy day for a copied library.
                        _shown_mtime = (
                            metadata_capture_timestamp(_media_meta, str(source_path))
                            or stat.st_mtime
                        )

                        batch_metadata.append(
                            {
                                "path": indexed_path,
                                "kept_id": _kept[0] if _kept is not None else None,
                                "kept_file": _kept_file,
                                "source_path": str(source_path),
                                "relative_path": relative_from_source,
                                "storage_path": storage_path,
                                "library_id": library_id if config.copy_to_library else None,
                                "pending_path": str(path),
                                "read_text": read,
                                "audio_text": audio_text,
                                "content_hash": content_hash,
                                "file_size": stat.st_size,
                                "file_mtime": stat.st_mtime,
                                "shown_mtime": _shown_mtime,
                                "precomp_embedding": _precomp,
                                "audio_fingerprint": _audio_fp,
                                "audio_embedding": _audio_emb,
                                "perceptual_hash": _perceptual_hash,
                                "thumb_hash": _thumb_hash,
                                "candidate_thumb": candidate_thumb,
                                "metadata_json": _metadata_json,
                                "face_image": image,
                                "is_video": _is_video_file,
                                "is_audio": _is_audio,
                            }
                        )
                    except ImportSourceUnavailable:
                        raise
                    except Exception as exc:
                        # If the source folder vanished (e.g. unmounted mid-import),
                        # pause instead of logging thousands of per-file errors.
                        if not config.media_dir.exists():
                            raise ImportSourceUnavailable(str(config.media_dir)) from exc
                        msg = f"{path.name}: {exc}"
                        print(f"\nErro ao processar {msg}")
                        _failed_entries.append(str(path))
                    finally:
                        if config.device == "cuda":
                            torch.cuda.empty_cache()

                models.reader.release()  # its GPU memory is room for Florence-2's batches
                for _failed, _exc in add_florence_texts(batch_metadata, models, config):
                    print(f"\nErro ao processar {Path(_failed['pending_path']).name}: {_exc}")
                    _failed_entries.append(_failed["pending_path"])
                    _at = next(i for i, item in enumerate(batch_metadata) if item is _failed)
                    del batch_metadata[_at], batch_images[_at]
                if config.device == "cuda":
                    # What the Florence-2 calls cached goes back before the face
                    # detector (onnxruntime, outside torch's cache) needs memory.
                    torch.cuda.empty_cache()

                if not batch_images:
                    # Whole batch was duplicates and/or already-indexed: nothing to encode,
                    # but the quarantine rows (and album links) written above MUST be flushed.
                    # Critical when most files are dupes — otherwise their review rows are lost.
                    if _collection_id is not None and _existing_col_ids:
                        conn.executemany(
                            "INSERT OR IGNORE INTO media_collections"
                            " (meme_id, collection_id, added_at) VALUES (?,?,?)",
                            [(_id, _collection_id, now_iso()) for _id in _existing_col_ids],
                        )
                    conn.commit()
                    if job_id is not None:
                        import_review.update_job(
                            conn, job_id, total=_proc_total, done=_proc_done,
                            imported=_imported, quarantined=_quarantined,
                            message=f"Importadas {_imported} · em revisão {_quarantined}",
                        )
                    continue

                # Encode only non-sentinel images (videos use pre-computed embeddings)
                _batch_real = [(i, img) for i, img in enumerate(batch_images) if img is not None]
                if _batch_real:
                    _real_indices, _real_imgs = zip(*_batch_real, strict=True)
                    _clip_out = models.clip_model.encode(
                        list(_real_imgs),
                        batch_size=len(_real_imgs),
                        show_progress_bar=False,
                    )
                    _clip_map: dict[int, np.ndarray] = dict(zip(_real_indices, _clip_out, strict=True))
                    _taxonomy_map: dict[int, np.ndarray] = (
                        dict(zip(_real_indices, models.taxonomy_encoder.encode(
                            list(_real_imgs), batch_size=len(_real_imgs), show_progress_bar=False,
                        ), strict=True))
                        if models.taxonomy_encoder is not None
                        else _clip_map
                    )
                else:
                    _clip_map = {}
                    _taxonomy_map = {}

                # Merge: use pre-computed for videos, CLIP batch output for the rest
                image_embeddings_list: list[np.ndarray] = []
                for i, item in enumerate(batch_metadata):
                    if item.get("precomp_embedding") is not None:
                        image_embeddings_list.append(item["precomp_embedding"])
                    else:
                        image_embeddings_list.append(_clip_map[i].astype(np.float32))
                image_embeddings = np.array(image_embeddings_list, dtype=np.float32)

                del batch_images, _clip_map

                text_inputs = [
                    build_embedding_text(
                        visual=str(item["visual"]),
                        ocr=str(item["ocr_en"]),
                        tags=str(item["tags"]),
                        model=models.clip_model,
                    )
                    for item in batch_metadata
                ]
                desc_embeddings = models.clip_model.encode(
                    text_inputs,
                    batch_size=len(text_inputs),
                    show_progress_bar=False,
                )
                # With a separate taxonomy encoder (CLIP), its description
                # vectors are kept too: see secondary_vectors below.
                _secondary_desc = (
                    models.taxonomy_encoder.encode(
                        [
                            build_embedding_text(
                                visual=str(item["visual"]), ocr=str(item["ocr_en"]),
                                tags=str(item["tags"]), model=models.taxonomy_encoder,
                            )
                            for item in batch_metadata
                        ],
                        batch_size=len(batch_metadata),
                        show_progress_bar=False,
                    )
                    if models.taxonomy_encoder is not None
                    else None
                )

                for idx, item in enumerate(batch_metadata):
                    path = Path(item["path"])
                    image_embedding = image_embeddings[idx].astype(np.float32)
                    desc_embedding = desc_embeddings[idx].astype(np.float32)

                    # Embedding similarity is recorded, not acted on. CLIP
                    # measures what a picture is *about*, so two different
                    # photographs of the same kind of thing score as high as two
                    # copies of one photograph -- the CLIP paper reports exactly
                    # this from its own attempt to use the space as a duplicate
                    # detector, and it is why the grouping stopped treating it as
                    # identity. Holding an import back under the same signal was
                    # the same mistake in a different place: it kept a file out of
                    # the library on the strength of a resemblance.
                    #
                    # The match is still worth knowing, so it is saved as evidence
                    # the similarity views can use, and the file goes in.
                    if dedup is not None and _EMBEDDING_QUARANTINE:
                        _clip_hit = dedup.nearest_clip(image_embedding)
                        if _clip_hit is not None:
                            _mid, _score = _clip_hit
                            import_review.quarantine_candidate(
                                conn, job_id=job_id, candidate_path=item["source_path"],
                                candidate_hash=item["content_hash"],
                                candidate_phash=item.get("perceptual_hash"),
                                candidate_thumb=item.get("candidate_thumb"),
                                detection="clip_similarity", match_meme_id=_mid, score=_score,
                            )
                            if dedup is not None:
                                import_review.ledger_record(
                                    conn, path=str(item["source_path"]),
                                    name=os.path.basename(str(item["source_path"])),
                                    size=int(item["file_size"]), mtime=item["file_mtime"],
                                    content_hash=str(item["content_hash"]),
                                    outcome="quarantined", detection="clip_similarity",
                                )
                            _quarantined += 1
                            continue

                    # A video's frames were encoded for search only; with a
                    # separate taxonomy encoder it goes without taxonomy.
                    _taxonomy_vector = (
                        _taxonomy_map.get(idx) if models.taxonomy_encoder is not None
                        else image_embedding
                    )
                    taxonomy_matches = (
                        classify_embedding(
                            np.asarray(_taxonomy_vector, dtype=np.float32),
                            models.taxonomy_embeddings,
                            models.taxonomy_rows,
                            text_content=(
                                f"{path.name} {item['ocr']} {item['ocr_en']} "
                                f"{item['visual']} {item['tags']}"
                            ),
                        )
                        if models.taxonomy_embeddings is not None and _taxonomy_vector is not None
                        else []
                    )
                    visual_profile = merge_taxonomy_into_profile(
                        json.dumps(item["visual_profile"], ensure_ascii=False),
                        taxonomy_matches,
                    )
                    style = values_for_field(
                        taxonomy_matches,
                        "style",
                        str(visual_profile.get("style", "")),
                    )
                    source_work = values_for_field(
                        taxonomy_matches,
                        "source_work",
                        str(visual_profile.get("source_work", "")),
                    )
                    humor = values_for_field(
                        taxonomy_matches,
                        "humor",
                        str(visual_profile.get("humor", "")),
                    )
                    context = values_for_field(
                        taxonomy_matches,
                        "context",
                        str(visual_profile.get("context", "")),
                    )
                    tags = values_for_field(taxonomy_matches, "style", str(item["tags"]))
                    tags = values_for_field(taxonomy_matches, "source_work", tags)
                    tags = values_for_field(taxonomy_matches, "context", tags)
                    # `tags` (acima) já passou pela taxonomia; item["tags"] é o
                    # valor cru do Florence. Ler o cru aqui era o motivo de a
                    # descrição sair pior que a coluna de tags.
                    full_description = compose_description(tags, str(item["visual"]))
                    _row = {
                        "arquivo": item["relative_path"],
                        "caminho": str(path.resolve()),
                        "relative_path": item["relative_path"],
                        "storage_path": item["storage_path"],
                        "source_path": item["source_path"],
                        "library_id": item["library_id"],
                        "imported_at": now_iso(),
                        "file_size": item["file_size"],
                        "file_mtime": item["shown_mtime"],
                        "texto_extraido": item["ocr"],
                        "descricao_ia": full_description,
                        "tags": tags,
                        "content_hash": item["content_hash"],
                        "ocr_normalized": visual_profile["ocr_normalized"],
                        "visual_json": json.dumps(visual_profile, ensure_ascii=False),
                        "objects": visual_profile["objects"],
                        "style": style,
                        "source_work": source_work,
                        "humor": humor,
                        "context": context,
                        "error_message": "",
                        "model_name": config.model_name,
                        "embedding_dim": int(image_embedding.shape[0]),
                        "schema_version": SCHEMA_VERSION,
                        "audio_fingerprint": item.get("audio_fingerprint"),
                        "perceptual_hash": item.get("perceptual_hash"),
                        "metadata_json": item.get("metadata_json", ""),
                        "thumb_hash": item.get("thumb_hash", ""),
                    }
                    if item["kept_id"] is None:
                        cursor.execute(
                            f"INSERT INTO media ({', '.join(_row)}) VALUES ({', '.join('?' * len(_row))})",  # noqa: S608
                            tuple(_row.values()),
                        )
                        _meme_id = int(cursor.lastrowid)
                    else:
                        _meme_id = int(item["kept_id"])
                        # When it came in stays, and its place and name while its file is there.
                        for _name in ("imported_at", *(_LOCATION_COLUMNS if item["kept_file"] else ())):
                            del _row[_name]
                        cursor.execute(
                            f"UPDATE media SET {', '.join(f'{name} = ?' for name in _row)} WHERE id = ?",  # noqa: S608
                            (*_row.values(), _meme_id),
                        )
                        if _collection_id is not None:
                            _existing_col_ids.append(_meme_id)
                    _imported += 1
                    media_vectors.store(conn, _meme_id, {
                        "embedding": image_embedding.tobytes(),
                        "desc_embedding": desc_embedding.tobytes(),
                        "audio_embedding": (
                            item["audio_embedding"].tobytes()
                            if item.get("audio_embedding") is not None else None
                        ),
                    })
                    if _secondary_desc is not None and _taxonomy_vector is not None:
                        # The CLIP vectors the taxonomy was computed from, kept
                        # beside the SigLIP ones: while a library moves from CLIP
                        # to SigLIP, an item that had no AI can be searched with
                        # the current model right away (see core/ai/ai_jobs.py).
                        cursor.execute(
                            "CREATE TABLE IF NOT EXISTS secondary_vectors (meme_id INTEGER PRIMARY KEY,"
                            " model_name TEXT NOT NULL, embedding BLOB NOT NULL, desc_embedding BLOB)"
                        )
                        cursor.execute(
                            "INSERT OR REPLACE INTO secondary_vectors VALUES (?, ?, ?, ?)",
                            (_meme_id, DEFAULT_MODEL,
                             np.asarray(_taxonomy_vector, dtype=np.float32).tobytes(),
                             np.asarray(_secondary_desc[idx], dtype=np.float32).tobytes()),
                        )
                    if config.extract_faces and not item.get("is_audio"):
                        _extract_faces_safe(conn, _meme_id, item, config.device)
                    if dedup is not None:
                        import_review.ledger_record(
                            conn, path=str(item["source_path"]),
                            name=os.path.basename(str(item["source_path"])),
                            size=int(item["file_size"]), mtime=item["file_mtime"],
                            content_hash=str(item["content_hash"]), outcome="imported",
                        )
                        dedup.add(
                            _meme_id, str(item["content_hash"]),
                            item.get("perceptual_hash"), image_embedding,
                        )
                    elif item.get("perceptual_hash"):
                        fingerprint_index.index_fingerprints(
                            conn, [(_meme_id, item["perceptual_hash"])], kind=_PHASH_KIND
                        )
                conn.commit()

                if job_id is not None:
                    import_review.update_job(
                        conn, job_id, total=_proc_total, done=_proc_done,
                        imported=_imported, quarantined=_quarantined,
                        message=f"Importadas {_imported} · em revisão {_quarantined}",
                    )

                # Atribui ao álbum — novos indexados + já existentes que foram pulados
                if _collection_id is not None:
                    batch_new_ids = [
                        row[0]
                        for row in conn.execute(
                            "SELECT id FROM media WHERE id > ?", (_last_assigned_id,)
                        )
                    ]
                    all_for_collection = batch_new_ids + _existing_col_ids
                    if all_for_collection:
                        conn.executemany(
                            "INSERT OR IGNORE INTO media_collections"
                            " (meme_id, collection_id, added_at) VALUES (?,?,?)",
                            [(mid, _collection_id, now_iso()) for mid in all_for_collection],
                        )
                        conn.commit()
                    if batch_new_ids:
                        _last_assigned_id = max(batch_new_ids)

                if config.device == "cuda":
                    torch.cuda.empty_cache()
    finally:
        conn.close()
        # Release all model weights from VRAM now that indexing is done.
        # Critical when indexing runs in a background thread beside the application server.
        del models
        memory_release.release_freed_memory()
        if _failed_entries:
            with _failed_log.open("a", encoding="utf-8") as fh:
                fh.write(f"\n# Sessao {dt.datetime.now().isoformat(timespec='seconds')}\n")
                fh.writelines(f"{p}\n" for p in _failed_entries)
            print(f"\n{len(_failed_entries)} arquivo(s) com erro gravado(s) em: {_failed_log}")

    return {
        "imported": _imported,
        "quarantined": _quarantined,
        "processed": _proc_done,
        "skipped": _skipped_ledger,
    }


def media_files_from_config(config: IndexerConfig) -> list[Path]:
    if not config.sample_manifest:
        return iter_media_files(config.media_dir, config.recursive)

    manifest_media_dir, items = read_manifest(config.sample_manifest)
    config_root = config.media_dir.resolve()
    manifest_root = manifest_media_dir.resolve()
    media_root = manifest_root if manifest_root.exists() else config_root
    paths = []
    for item in items:
        path = Path(item.path)
        if not path.exists():
            path = media_root / item.relative_path
        if path.exists():
            paths.append(path)
    return sorted(paths)


def has_audio_stream(path: Path) -> bool:
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a",
                "-show_entries", "stream=codec_type",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return bool(result.stdout.strip())
    except Exception:
        return True


_AUDIO_ONLY_EXTS = frozenset({".mp3"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mkv", ".mov"})
# Searched by the mean of several frames (an .ogg without a real frame falls back).
_MULTI_FRAME_EXTS = _VIDEO_EXTS | frozenset({".ogg"})
# Extensions eligible for force-reimport (video + audio — images are excluded by design)
_FORCE_REIMPORT_EXTS = frozenset({
    ".mp4", ".webm", ".mkv", ".mov", ".avi", ".flv", ".ogg", ".og",
    ".mp3", ".opus", ".flac", ".wav", ".aac", ".m4a",
})


def _load_svg_as_image(path: Path) -> Image.Image:
    """Rasteriza SVG para PIL Image usando cairosvg (ou fallback cinza)."""
    try:
        import io as _io

        import cairosvg  # type: ignore[import-untyped]
        png_bytes = cairosvg.svg2png(url=str(path), output_width=512, output_height=512)
        return Image.open(_io.BytesIO(png_bytes)).convert("RGB")
    except Exception:
        pass
    return Image.new("RGB", (512, 512), color=(200, 200, 210))


def _audio_placeholder() -> Image.Image:
    """Imagem placeholder 224x224 para arquivos de áudio sem vídeo."""
    img = Image.new("RGB", (224, 224), color=(25, 25, 45))
    return img


def _extract_faces_safe(conn, meme_id: int, item: dict, device: str) -> None:
    """Detecta e grava rostos de uma mídia recém-indexada. Nunca quebra a indexação.

    Records the outcome as the item's ``faces`` step (core/ai/ai_steps.py): done,
    even with no face found, or failed with why. A failure used to be only
    printed, and the item then looked processed and was never tried again.
    """
    from core.ai import ai_steps

    try:
        from core.features import faces as faces_mod

        if not faces_mod.faces_allowed(conn):
            return  # the owner turned face grouping off: nothing is looked for or recorded
        if item.get("is_video"):
            sampled = _sample_video_frames(Path(item["path"]), 6)
            images = [img for img, _t in sampled]
            times: list[float | None] = [t for _img, t in sampled]
        else:
            face_image = item.get("face_image")
            images, times = ([face_image], [None]) if face_image is not None else ([], [])
        if not images:
            ai_steps.record(conn, meme_id, ai_steps.FACES, ai_steps.FAILED, error="sem imagem para ler")
            conn.commit()
            return
        found = faces_mod.extract_faces_for_record(
            conn, meme_id, images, frame_times=times, device=device
        )
        ai_steps.record(conn, meme_id, ai_steps.FACES, ai_steps.DONE, found=found)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — face extraction is best-effort
        print(f"\n! Falha ao extrair rostos (meme {meme_id}): {exc}")
        try:
            ai_steps.record(conn, meme_id, ai_steps.FACES, ai_steps.FAILED,
                            error=f"{type(exc).__name__}: {exc}")
            conn.commit()
        except sqlite3.Error:
            pass


def _sample_video_frames(path: Path, n_frames: int = 6) -> list[tuple[Image.Image, float]]:
    """Amostra N frames significativos uniformemente (pula 10% inicial/final).

    Retorna pares ``(imagem, tempo_em_segundos)``. Reusado pela embedding multi-frame e
    pela extração de rostos em vídeo.
    """
    cap = cv2.VideoCapture(str(path))
    total = max(int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), 1)
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    # Sample evenly, skip first/last 10 % to avoid title cards and fade-outs
    margin = max(int(total * 0.10), 1)
    positions = [
        margin + int((total - 2 * margin) * i / max(n_frames - 1, 1))
        for i in range(n_frames)
    ]
    frames: list[tuple[Image.Image, float]] = []
    for pos in positions:
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(pos, 0))
        ok, frame = cap.read()
        if ok and _is_meaningful_frame(frame):
            img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            _cap_image_size(img)
            frame_time = (pos / fps) if fps > 0 else float(pos)
            frames.append((img, frame_time))
    cap.release()
    return frames


def _compute_video_multi_frame_embedding(
    path: Path,
    clip_model: EmbeddingEncoder,
    n_frames: int = 6,
) -> np.ndarray | None:
    """Average CLIP embedding of N evenly-spaced meaningful frames.

    More robust than single-frame for:
    - Videos where the midpoint is dark/black (ads, intros)
    - Trimmed copies of the same video (shifted timeline)
    - Re-encoded copies (same frames, different container/bitrate)

    Returns None if no meaningful frames are found (video will fall back to placeholder).
    """
    frames = [img for img, _t in _sample_video_frames(path, n_frames)]
    if not frames:
        return None
    embeddings = clip_model.encode(frames, batch_size=len(frames), show_progress_bar=False)
    avg = np.array(embeddings, dtype=np.float32).mean(axis=0)
    norm = float(np.linalg.norm(avg))
    if norm > 0:
        avg /= norm
    return avg


def video_search_vector(path: Path, encoder: EmbeddingEncoder) -> np.ndarray | None:
    """A video's image vector, the mean of its frames.

    None for any other file, and for a video without a meaningful frame: those
    are searched by their preview image (load_media_preview).
    """
    if path.suffix.lower() not in _MULTI_FRAME_EXTS:
        return None
    return _compute_video_multi_frame_embedding(path, encoder)


class _Untranscribed:
    """Stands in for the loaded models where only pictures and frames are read."""

    whisper_model = None


def search_vectors(
    paths: list[Path], texts: list[dict[str, str]], encoder: EmbeddingEncoder, model_name: str,
) -> dict[Path, tuple[np.ndarray, np.ndarray]]:
    """Both search vectors of files whose text is already known, as process_images computes them.

    For an item that has its AI and only needs the vectors of another model (a
    model change, core/ai/model_migration.py). The image vector is computed from
    the same preview (a GIF's first frame, an SVG rasterised, the audio
    placeholder) or a video's frames, and the description vector from
    ``texts``: each the ``visual`` caption, the ``ocr`` text and the ``tags``
    the pipeline wrote (core/ai_jobs.embedding_text). No OCR, caption,
    transcription or face model runs. A file that cannot be read is left out.
    """
    read: list[tuple[Path, Image.Image | None, np.ndarray | None, dict[str, str]]] = []
    with torch.inference_mode():
        for path, text in zip(paths, texts, strict=True):
            try:
                image, _audio = load_media_preview(path, _Untranscribed(), None)  # type: ignore[arg-type]
                precomputed = video_search_vector(path, encoder)
            except Exception as exc:  # noqa: BLE001 -- reported per item, like process_images
                print(f"\nErro ao processar {path.name}: {exc}")
                continue
            read.append((path, None if precomputed is not None else image, precomputed, text))
        if not read:
            return {}
        pictures = [(index, image) for index, (_p, image, _v, _t) in enumerate(read) if image is not None]
        encoded: dict[int, np.ndarray] = {}
        if pictures:
            indices, images = zip(*pictures, strict=True)
            out = encoder.encode(list(images), batch_size=len(images), show_progress_bar=False)
            encoded = dict(zip(indices, out, strict=True))
        descriptions = encoder.encode(
            [
                build_embedding_text(
                    visual=str(text.get("visual") or ""),
                    ocr=ocr_for_search(str(text.get("ocr") or ""), model_name),
                    tags=str(text.get("tags") or ""),
                    model=encoder,
                )
                for _p, _i, _v, text in read
            ],
            batch_size=len(read),
            show_progress_bar=False,
        )
    return {
        path: (
            np.asarray(precomputed if precomputed is not None else encoded[index], dtype=np.float32),
            np.asarray(descriptions[index], dtype=np.float32),
        )
        for index, (path, _image, precomputed, _text) in enumerate(read)
    }


def _is_meaningful_frame(frame_bgr: object) -> bool:
    """True if the frame has real visual content — not a blank/uniform/noise frame.
    OGG OPUS audio files often report CAP_PROP_FRAME_COUNT > 0 in cv2 but return
    a blank or garbage frame. Reject those so they fall back to _audio_placeholder(),
    giving them the same CLIP embedding as other audio-only files.
    """
    try:
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
        mean = float(gray.mean())
        std = float(gray.std())
        return std > 5.0 and 5.0 < mean < 250.0
    except Exception:
        return False


def _chromaprint_file(path: Path) -> str | None:
    """Generate Chromaprint fingerprint. Returns None if acoustid/fpcalc unavailable."""
    try:
        import acoustid
        _dur, fp = acoustid.fingerprint_file(str(path))
        return fp.decode("ascii") if isinstance(fp, bytes) else fp
    except Exception:
        return None


def _compute_clap_embedding(
    path: Path,
    clap_model: object,
    clap_processor: object,
    device: str,
) -> np.ndarray | None:
    """Compute 512-dim CLAP audio embedding. Uses whisper.load_audio for format support."""
    try:
        import whisper as _whisper
        audio_arr = _whisper.load_audio(str(path))  # mono float32 at 16kHz
        inputs = clap_processor(
            audios=[audio_arr],
            sampling_rate=16000,
            return_tensors="pt",
        ).to(device)
        import torch as _torch
        with _torch.no_grad():
            emb = clap_model.get_audio_features(**inputs)
            emb = emb / emb.norm(dim=-1, keepdim=True)
        return emb.cpu().float().numpy()[0]
    except Exception:
        return None


def _whisper_transcribe(path: Path, models: LoadedModels, config: IndexerConfig) -> str:
    if not models.whisper_model:
        return ""
    try:
        result = models.whisper_model.transcribe(str(path), fp16=(config.device == "cuda"))
        return result["text"].strip()
    except Exception as exc:
        print(f"  ! Whisper falhou em {path.name}: {exc}")
        return ""


def load_media_preview(
    path: Path, models: LoadedModels, config: IndexerConfig
) -> tuple[Image.Image, str]:
    suffix = path.suffix.lower()

    if suffix == ".svg":
        img = _load_svg_as_image(path)
        _cap_image_size(img)
        return img, ""

    if suffix in _AUDIO_ONLY_EXTS:
        text = _whisper_transcribe(path, models, config)
        return _audio_placeholder(), f"[Audio: {text}]" if text else "[Audio]"

    if suffix in _VIDEO_EXTS:
        cap = cv2.VideoCapture(str(path))
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        cap.set(cv2.CAP_PROP_POS_FRAMES, max(total_frames // 2, 0))
        ok, frame = cap.read()
        cap.release()
        if not ok:
            raise ValueError("falha ao ler frame do video")
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        _cap_image_size(image)
        audio_text = ""
        if models.whisper_model and has_audio_stream(path):
            text = _whisper_transcribe(path, models, config)
            if text:
                audio_text = f" [Audio: {text}]"
        return image, audio_text

    if suffix == ".ogg":
        cap = cv2.VideoCapture(str(path))
        has_video = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) > 0
        if has_video:
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) // 2, 0))
            ok, frame = cap.read()
            cap.release()
            # OGG OPUS audio files report non-zero frame count but return blank/garbage
            # frames — reject those so all audio-only OGGs use the same placeholder
            if ok and _is_meaningful_frame(frame):
                image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                _cap_image_size(image)
                text = _whisper_transcribe(path, models, config) if models.whisper_model else ""
                return image, f" [Audio: {text}]" if text else ""
        else:
            cap.release()
        text = _whisper_transcribe(path, models, config)
        return _audio_placeholder(), f"[Audio: {text}]" if text else "[Audio]"

    # Imagens estáticas e GIFs — abre apenas o frame 0
    try:
        from core.imaging.image_orientation import apply_exif_orientation

        with Image.open(path) as opened:
            if hasattr(opened, "n_frames") and opened.n_frames > 1:
                opened.seek(0)
            img = apply_exif_orientation(opened).convert("RGB")
    except Exception:
        # Fallback: alguns WebP/GIF com codificação incomum abrem via cv2
        frame = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if frame is None:
            raise ValueError(f"PIL e cv2 nao conseguiram abrir {path.name}") from None
        img = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    _cap_image_size(img)
    return img, ""


class _NoAudioModels:
    whisper_model = None


def face_source_image(path: Path, frame_time: float | None) -> Image.Image | None:
    """The picture faces were found on, as the indexer read it: a face box is in its pixels.

    A photo as ``load_media_preview`` gives it (upright, capped); a video's
    frame at ``frame_time`` capped like ``_sample_video_frames``'s.
    """
    if path.suffix.lower() not in _VIDEO_EXTS:
        image, _audio = load_media_preview(path, _NoAudioModels(), None)  # type: ignore[arg-type]
        return image
    cap = cv2.VideoCapture(str(path))
    try:
        if frame_time is not None:
            cap.set(cv2.CAP_PROP_POS_MSEC, float(frame_time) * 1000.0)
        ok, frame = cap.read()
    finally:
        cap.release()
    if not ok:
        return None
    image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
    _cap_image_size(image)
    return image


_MAX_DIM = 1024  # limite para evitar OOM — reduzido para suportar GPU compartilhada com o engine


def _cap_image_size(img: Image.Image) -> None:
    """Redimensiona in-place se maior que _MAX_DIM (modifica o objeto PIL)."""
    if max(img.size) > _MAX_DIM:
        img.thumbnail((_MAX_DIM, _MAX_DIM), Image.LANCZOS)


def extract_text(path: Path, image: Image.Image, audio_text: str, models: LoadedModels) -> str:
    text = read_text(path, image, audio_text, models)
    florence_text = florence_ocr(image, models) if florence_reads_too(text, models) else None
    return join_text(text, audio_text, florence_text)


def read_text(path: Path, image: Image.Image, audio_text: str, models: LoadedModels) -> str | None:
    """The text reader's view of the image, or None for a file whose text is its audio alone."""
    suffix = path.suffix.lower()
    if suffix in _AUDIO_ONLY_EXTS:
        return None
    if suffix == ".ogg" and audio_text.startswith("[Audio"):
        return None
    # Sempre usa o numpy array da imagem já carregada (RGB, frame único).
    # Isso evita que o leitor tente abrir SVG/GIF animado/imagens de 2 canais.
    return models.reader.read(np.array(image))


def join_text(text: str | None, audio_text: str, florence_text: str | None) -> str:
    """The text of a file: the text reader's (plus Florence-2's, when it read too) and the audio's."""
    if text is None:
        return audio_text.strip()
    if text and florence_text is not None:
        text = merge_ocr(text, florence_text)
    return (text + audio_text).strip()


def add_florence_texts(
    items: list[dict[str, object]], models: LoadedModels, config: IndexerConfig
) -> list[tuple[dict[str, object], Exception]]:
    """Finish the text of a batch's items, Florence-2 reading and describing them together.

    Each item holds its picture ("face_image"), the text reader's reading
    ("read_text", see read_text) and the audio's ("audio_text"); this adds
    what extract_text, ocr_for_search, describe_image and build_visual_profile
    gave one file at a time: "ocr", "ocr_en", "visual", "tags",
    "visual_profile". The items it could not finish come back with their error.
    """
    images = [item["face_image"] for item in items]
    seen: _Seen = {}  # the tasks below are about the same images
    with_text = [i for i, item in enumerate(items) if florence_reads_too(item["read_text"], models)]
    florence_texts = dict(zip(
        with_text, florence_ocr_images([images[i] for i in with_text], models, seen), strict=True
    ))
    described = describe_images(images, models, config, seen)
    failed: list[tuple[dict[str, object], Exception]] = []
    for i, item in enumerate(items):
        try:
            ocr = join_text(item["read_text"], str(item["audio_text"]), florence_texts.get(i))
            ocr_en = ocr_for_search(ocr, config.model_name)
            visual, tags = described[i]
            item.update(
                ocr=ocr, ocr_en=ocr_en, visual=visual, tags=tags,
                visual_profile=build_visual_profile(
                    image=images[i], ocr=ocr, ocr_en=ocr_en, visual=visual, tags=tags
                ),
            )
        except Exception as exc:
            failed.append((item, exc))
    return failed


def florence_ocr(image: Image.Image, models: LoadedModels) -> str:
    """Florence-2's reading of the text in an image, or "" if it fails."""
    return florence_ocr_images([image], models)[0]


def florence_ocr_images(
    images: list[Image.Image], models: LoadedModels, seen: _Seen | None = None
) -> list[str]:
    """Florence-2's reading of the text in each image, or "" for one it fails on."""
    seen = {} if seen is None else seen

    def read(chunk: list[Image.Image]) -> list[str]:
        return [text.strip() for text in _ask_florence(chunk, _OCR, models, seen, special=False)]

    return _florence_in_batches(images, _OCR, models, read)


# Words the text reader may find before Florence-2 is not asked to read as well. On pages of
# known text with more words than this, every word Florence-2 added was wrong (202 of them),
# and writing them out took over a quarter of the indexing time.
FLORENCE_OCR_MAX_WORDS = 60


def florence_reads_too(text: str | None, models: LoadedModels) -> bool:
    """Whether Florence-2 also reads an image in which the text reader found ``text``.

    It helps with the few words of a sign or a meme. An image without text has nothing to
    read, and a page full of it is what the text reader does best.
    """
    return bool(text) and models.florence_ocr and len(text.split()) <= FLORENCE_OCR_MAX_WORDS


def merge_ocr(text: str, florence_text: str) -> str:
    """Keep the text reader's reading and add Florence-2's when it found other words.

    Each misses what the other gets. On 300 photos with text in them RapidOCR
    found 53% of the words, Florence-2 61% and the two together 67%; on documents
    and screenshots RapidOCR reads nearly everything, where Florence-2 stops early
    or makes words up. Search only needs the words to be present, so both
    readings are kept when they differ.
    """
    florence_text = " ".join(florence_text.split())
    if not florence_text:
        return text
    known = set(normalize_text(text).split())
    new = [w for w in normalize_text(florence_text).split() if w not in known and len(w) > 1]
    return f"{text}\n{florence_text}" if new else text


def ocr_for_search(text: str, model_name: str) -> str:
    """The text read from a file as its description vector reads it.

    A multilingual model reads the text as it is; only CLIP needs it in
    English (and that may go to Google, see translate_text).
    """
    return text if is_siglip(model_name) else translate_text(text)


def translate_text(text: str) -> str:
    if not text:
        return text
    from core.search import query_translation
    from core.search.search_engine import queries_may_leave_the_machine

    # Locally first (core/query_translation.text_to_english); the web service
    # only when the local model is unavailable and text may leave the machine.
    return query_translation.text_to_english(
        text, allow_online=queries_may_leave_the_machine(), translator_cls=GoogleTranslator
    )


def build_visual_profile(
    *,
    image: Image.Image,
    ocr: str,
    ocr_en: str,
    visual: str,
    tags: str,
) -> dict[str, str | int]:
    width, height = image.size
    tags_clean = "" if tags == "N/A" else tags
    visual_clean = "" if visual == "N/A" else visual
    joined = normalize_text(f"{tags_clean} {visual_clean} {ocr} {ocr_en}")

    style = infer_style(joined, width, height)
    humor = infer_humor(joined)
    context = infer_context(joined)
    source_work = infer_source_work(joined)
    objects = infer_objects(joined, tags_clean, visual_clean)

    return {
        "schema_version": SCHEMA_VERSION,
        "width": width,
        "height": height,
        "ocr_normalized": normalize_text(ocr),
        "ocr_translated": ocr_en,
        "caption": visual_clean,
        "tags": tags_clean,
        "objects": objects,
        "style": style,
        "source_work": source_work,
        "humor": humor,
        "context": context,
    }


def infer_style(content: str, width: int, height: int) -> str:
    if any(word in content for word in ["screenshot", "youtube", "shorts", "subscribe"]):
        return "screenshot/social-video"
    if any(word in content for word in ["anime", "manga", "jujutsu", "chainsaw", "gojo"]):
        return "anime/manga"
    if any(word in content for word in ["cartoon", "comic", "illustration"]):
        return "cartoon/comic"
    if width and height and height / max(width, 1) > 1.7:
        return "vertical-phone"
    return "unknown"


def infer_humor(content: str) -> str:
    if any(word in content for word in ["ironia", "sarcasm", "sarcastic"]):
        return "sarcasm"
    if any(word in content for word in ["reaction", "reacao", "disappointed", "angry"]):
        return "reaction"
    if any(word in content for word in ["meme", "kkkk", "lol"]):
        return "meme"
    return "unknown"


def infer_context(content: str) -> str:
    if any(word in content for word in ["politica", "regime", "guerra", "imperio"]):
        return "history/politics"
    if any(word in content for word in ["youtube", "shorts", "subscribe"]):
        return "youtube"
    if any(word in content for word in ["music", "track", "song", "banda"]):
        return "music"
    return "unknown"


def infer_source_work(content: str) -> str:
    candidates = {
        "jujutsu kaisen": ["jujutsu", "sukuna", "gojo"],
        "chainsaw man": ["chainsaw", "makima", "denji", "power"],
        "minecraft": ["minecraft"],
        "youtube": ["youtube", "shorts", "subscribe"],
    }
    for source, needles in candidates.items():
        if any(needle in content for needle in needles):
            return source
    return "unknown"


def infer_objects(content: str, tags: str, visual: str) -> str:
    candidates = [
        "person",
        "text",
        "phone",
        "screenshot",
        "cat",
        "dog",
        "car",
        "character",
        "table",
        "chart",
        "game",
        "weapon",
    ]
    found = [word for word in candidates if word in content]
    if found:
        return ", ".join(found)
    combined = ", ".join(part for part in [tags, visual] if part).strip()
    return combined[:180] if combined else "unknown"


def describe_image(
    image: Image.Image, models: LoadedModels, config: IndexerConfig
) -> tuple[str, str]:
    return describe_images([image], models, config)[0]


def describe_images(
    images: list[Image.Image], models: LoadedModels, config: IndexerConfig,
    seen: _Seen | None = None,
) -> list[tuple[str, str]]:
    """Caption and tags of each image, as many per call as the GPU holds."""
    seen = {} if seen is None else seen
    if not models.florence_model or not models.florence_processor or not models.florence_captions:
        return [("N/A", "N/A")] * len(images)

    def describe(task: str) -> list[str]:
        return _florence_in_batches(
            images, task, models, lambda chunk: _run_florence_task(chunk, task, models, seen)
        )

    visual = describe(_CAPTION)
    # <OD> devolve rótulos de objeto — que é o que uma tag deveria ser. O que
    # havia aqui era "<VQA>...", e <VQA> não existe nos pesos liberados do
    # Florence-2-large: o modelo ecoava o próprio prompt e o pós-processamento
    # tratava a saída como grounding, produzindo tokens <loc_*>. A categoria
    # ("reaction, comic, photo, art") que aquele prompt tentava obter já é
    # resolvida pela taxonomia zero-shot em core/ai/taxonomy.py, então pedi-la
    # aqui era, além de quebrado, redundante.
    tags = describe(_OBJECTS)
    return list(zip(visual, tags, strict=True))


# CLIP accepts 77 text tokens, including its two marker tokens.
def compose_description(tags: str, visual: str) -> str:
    """Descrição legível a partir das partes que existirem.

    Concatenar rótulos fixos produzia "Tags: . Visual: N/A" quando faltava
    conteúdo — texto que não informa nada e ainda ia para a exibição.
    """
    partes = []
    limpo_tags = (tags or "").strip()
    limpo_visual = (visual or "").strip()
    if limpo_tags and limpo_tags != "N/A":
        partes.append(f"Tags: {limpo_tags}")
    if limpo_visual and limpo_visual != "N/A":
        partes.append(f"Visual: {limpo_visual}")
    return ". ".join(partes)


_TEXT_ENCODER_LIMIT = 77


def build_embedding_text(*, visual: str, ocr: str, tags: str, model: object) -> str:
    """Compose balanced searchable text within the encoder's token budget."""
    token_limit = max_text_tokens(model)
    sections = [
        (visual, max(round(token_limit * 40 / 77), 1)),
        (ocr, max(round(token_limit * 24 / 77), 1)),
        (tags, max(round(token_limit * 9 / 77), 1)),
    ]
    composed: list[str] = []
    for text, budget in sections:
        cleaned = (text or "").strip()
        if not cleaned or cleaned == "N/A":
            continue
        composed.append(_truncate_to_tokens(cleaned, budget, model))
    return ". ".join(part for part in composed if part)


def _truncate_to_tokens(texto: str, limite: int, model: object) -> str:
    """Corta em fronteira de palavra, sem exceder `limite` tokens do encoder."""
    tokenizer = getattr(model, "tokenizer", None)
    if tokenizer is None:
        # Sem tokenizador acessível, aproxima: ~4 caracteres por token.
        return texto[: limite * 4]
    palavras = texto.split()
    if not palavras:
        return ""
    baixo, alto = 0, len(palavras)
    while baixo < alto:
        meio = (baixo + alto + 1) // 2
        candidato = " ".join(palavras[:meio])
        if len(tokenizer(candidato)["input_ids"]) <= limite:
            baixo = meio
        else:
            alto = meio - 1
    return " ".join(palavras[:baixo])


def _readable_florence_output(parsed: object) -> str:
    """Reduz a saída do Florence a texto exibível, ou "" se não houver.

    Tarefas de legenda devolvem string; <OD> devolve
    {"labels": [...], "bboxes": [...]}. Só os rótulos interessam como tag — as
    caixas não significam nada para busca e foram exatamente o que poluiu o
    catálogo quando vazaram como texto.
    """
    if isinstance(parsed, dict):
        labels = parsed.get("labels") or []
        vistos: list[str] = []
        for label in labels:
            limpo = str(label).strip()
            if limpo and limpo not in vistos:
                vistos.append(limpo)
        return ", ".join(vistos[:8])
    if isinstance(parsed, str):
        limpo = parsed.strip()
        # Uma saída ainda cheia de tokens especiais não é conteúdo.
        return "" if "<loc_" in limpo or limpo.startswith("<") else limpo
    return ""


_CAPTION, _OBJECTS, _OCR = "<MORE_DETAILED_CAPTION>", "<OD>", "<OCR>"

# What Florence-2's vision tower made of each image, by id(image): every task on an image
# starts from it. Lives no longer than the list of images it is about.
_Seen = dict[int, torch.Tensor]


def _florence_in_batches(
    images: list[Image.Image], task: str, models: LoadedModels,
    ask: Callable[[list[Image.Image]], list[str]],
) -> list[str]:
    """``ask`` about every image, several per call; "" for an image it fails on.

    core/gpu_batch sizes the calls, each task measured on its own. Every task
    gains from a batch while core/florence_decoder writes the text. With
    transformers' generate only captions do: the other outputs are short or
    very uneven, and it runs a batch until its longest one ends.
    """
    def call(chunk: list[Image.Image]) -> list[str]:
        gains = task == _CAPTION or models.florence_generator.why_library is None
        if len(chunk) > 1 and gains:
            try:
                return ask(chunk)
            except Exception as exc:
                if is_out_of_memory(exc):
                    raise  # BatchSizer runs them again in halves
                # One bad image must not cost the others their text.
                print(
                    f"  ! Florence falhou em {task} com {len(chunk)} imagens juntas, "
                    f"uma a uma: {exc}"
                )
        results: list[str] = []
        for image in chunk:
            try:
                results += ask([image])
            except Exception as exc:
                print(f"  ! Florence falhou em {task}: {exc}")
                results.append("")
        return results

    return models.florence_batches.run(task, images, call)


def _ask_florence(
    images: list[Image.Image], task: str, models: LoadedModels, seen: _Seen, *, special: bool
) -> list[str]:
    """What Florence-2 writes about each image, in one call (errors are raised).

    ``special`` keeps the special tokens the post-processing needs, except the
    <pad> that fills a shorter output up to the longest: it knows <s> and
    </s>, not <pad>, which would reach the text.
    """
    processor = models.florence_processor
    inputs = processor(text=[task] * len(images), images=images, return_tensors="pt").to(
        models.florence_model.device, models.florence_model.dtype
    )
    pixels = inputs["pixel_values"]
    new = [i for i, image in enumerate(images) if id(image) not in seen]
    if new:
        looked = models.florence_generator.look(pixels[new])
        if looked is not None:
            seen.update((id(images[i]), one) for i, one in zip(new, looked, strict=True))
    known = all(id(image) in seen for image in images)
    ids = models.florence_generator.generate(
        inputs["input_ids"], pixels, attention_mask=inputs.get("attention_mask"),
        max_new_tokens=512, num_beams=3,
        features=torch.stack([seen[id(image)] for image in images]) if known else None,
    )
    texts = processor.batch_decode(ids, skip_special_tokens=not special)
    pad = getattr(getattr(processor, "tokenizer", None), "pad_token", None) or "<pad>"
    return [text.replace(pad, "") for text in texts] if special else texts


def _run_florence_task(
    images: list[Image.Image], task: str, models: LoadedModels, seen: _Seen
) -> list[str]:
    """A describing task on several images in one call, post-processed (errors are raised)."""
    results = []
    texts = _ask_florence(images, task, models, seen, special=True)
    for image, text in zip(images, texts, strict=True):
        parsed = models.florence_processor.post_process_generation(
            text, task=task, image_size=(image.width, image.height)
        )
        # Nunca devolver text: ele foi decodificado com os tokens especiais,
        # então o fallback gravava esses tokens e o eco do prompt no banco como
        # se fossem conteúdo. Um texto vazio é honesto; um texto sujo contamina
        # busca e exibição em silêncio.
        results.append(_readable_florence_output(parsed.get(task)))
    return results


def create_faiss_indices(db_path: Path, model_name: str | None = None) -> None:
    """Refresh the search index after the vectors changed.

    The name is kept for its many callers. Search reads the vector sidecars
    (core/vector_sidecar), not FAISS files, so this brings the sidecars up to
    date; *_image.faiss, *_desc.faiss and their manifest are no longer written.
    ``model_name`` is unused and kept for compatibility.
    """
    print(f"Atualizando o indice de busca de '{db_path}'")
    vector_sidecar.refresh(Path(db_path))


def run_index_pipeline(config: IndexerConfig) -> None:
    process_images(config)
    create_faiss_indices(config.db_path, config.model_name)
    if config.extract_faces:
        cluster_indexed_faces(config.db_path)


def cluster_indexed_faces(db_path: Path) -> None:
    """Agrupa os rostos extraídos em pessoas (idempotente, incremental)."""
    try:
        from core.features import faces as faces_mod

        conn = sqlite3.connect(db_path)
        try:
            if faces_mod.has_face_tables(conn):
                faces_mod.cluster_faces(conn)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — clustering is best-effort
        print(f"\n! Falha ao agrupar rostos: {exc}")


def main() -> None:
    config = parse_arguments()
    if config.rebuild_faiss_only:
        create_faiss_indices(config.db_path, config.model_name)
        return
    try:
        run_index_pipeline(config)
    except KeyboardInterrupt:
        print("\nInterrompido. Atualizando indices com o progresso salvo...")
        create_faiss_indices(config.db_path, config.model_name)
        sys.exit(130)


if __name__ == "__main__":
    main()
