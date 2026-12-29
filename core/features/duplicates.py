from __future__ import annotations

import base64
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import faiss
import numpy as np

from core.catalog.catalog_views import FollowedValue
from core.search.fingerprint_index import FingerprintProbeMasks
from core.search.search_engine import IndexRecord, IrisEngine

_VIDEO_EXTS_DUP = frozenset({".mp4", ".webm", ".mkv", ".mov", ".avi", ".flv"})
_AUDIO_EXTS_DUP = frozenset({".mp3", ".ogg", ".og", ".opus", ".flac", ".wav", ".aac", ".m4a"})


def _media_type(arquivo: str) -> str:
    """Classify a file as 'image', 'video', or 'audio' for duplicate grouping purposes.
    Files of different media types should never be placed in the same duplicate group.
    """
    ext = os.path.splitext(arquivo)[1].lower()
    if ext in _VIDEO_EXTS_DUP:
        return "video"
    if ext in _AUDIO_EXTS_DUP:
        return "audio"
    return "image"


@dataclass(frozen=True)
class DuplicateItem:
    index: int
    arquivo: str
    resolved_path: str | None
    score_to_anchor: float
    # The item's lasting id, read from the same state of the catalogue as its
    # position: the catalogue may have moved on by the time this is shown.
    db_id: int | None = None


@dataclass(frozen=True)
class DuplicateGroup:
    group_id: int
    kind: str
    score: float
    items: list[DuplicateItem]


class DisjointSet:
    def __init__(self, size: int):
        self.parent = list(range(size))
        self.rank = [0] * size

    def find(self, value: int) -> int:
        root = value
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[value] != value:
            parent = self.parent[value]
            self.parent[value] = root
            value = parent
        return root

    def union(self, left: int, right: int) -> None:
        left_root = self.find(left)
        right_root = self.find(right)
        if left_root == right_root:
            return
        if self.rank[left_root] < self.rank[right_root]:
            self.parent[left_root] = right_root
        elif self.rank[left_root] > self.rank[right_root]:
            self.parent[right_root] = left_root
        else:
            self.parent[right_root] = left_root
            self.rank[left_root] += 1


def _peek_path(paths: Any, position: int) -> str | None:
    """Read a resolved path without pinning all N path strings in LazyPaths' cache."""
    if hasattr(paths, "peek"):
        return paths.peek(position)
    return paths[position]


def _db_id_at(catalog: Any, position: int) -> int | None:
    columns = getattr(catalog, "columns", None)
    ids = getattr(columns, "db_id", None) if columns is not None else None
    if ids is not None:
        return int(ids[position]) or None
    return getattr(catalog[position], "db_id", None) or None


def _filter_existing_groups(groups: list[DuplicateGroup], paths: Any) -> list[DuplicateGroup]:
    live_groups: list[DuplicateGroup] = []
    for group in groups:
        live_items = [
            it for it in group.items
            if (p := _peek_path(paths, it.index)) and os.path.exists(p)
        ]
        if len(live_items) >= 2:
            live_groups.append(
                DuplicateGroup(
                    group_id=group.group_id,
                    kind=group.kind,
                    score=group.score,
                    items=live_items,
                )
            )
    return live_groups


def find_duplicate_groups(
    engine: IrisEngine,
    *,
    threshold: float = 0.985,
    max_neighbors: int = 50,
    include_exact_hash: bool = True,
    require_existing_files: bool = True,
    include_embedding_similarity: bool = False,
) -> list[DuplicateGroup]:
    """Group items that are the same file, by signals that mean identity.

    Embedding similarity is excluded by default, and the parameter exists for
    measurement rather than for use. CLIP encodes what a picture is *about*, so
    two different photographs of the same kind of thing score as high as two
    copies of one photograph -- a problem the CLIP paper itself reports when it
    describes trying to use the embedding space as a duplicate detector.

    Union-find makes that worse by being transitive. Measured on the real
    catalogue: with embedding edges the largest group grew from 8 members to 23,
    and 22% of the components holding three or more items contained a pair below
    the threshold, one of them as low as 0.574. The existing post-filter softens
    this without fixing it, because it compares each member to the anchor rather
    than to every other member: 14% of delivered groups still contained a pair
    under the 0.955 the code itself requires.

    Identity signals do not have that problem. A recompression of a
    recompression is still the same photograph, so chaining them is sound.

    Embedding similarity is still worth showing -- it catches crops and angles
    that a frequency hash cannot -- but as ``find_similar_pairs``, which returns
    pairs and asserts nothing transitive.
    """
    catalog = engine.records
    if (
        getattr(catalog, "columns", None) is not None
        and require_existing_files
        and not include_embedding_similarity
    ):
        followed = getattr(engine, "_iris_duplicate_groups", None)
        if followed is None:
            def _scan(records, eng, *args):
                followed._build_count += 1
                return _find_duplicate_groups_scan(eng, records, *args)

            followed = FollowedValue(_scan)
            followed._build_count = 0
            try:
                engine._iris_duplicate_groups = followed
            except AttributeError:
                return _find_duplicate_groups_scan(
                    engine, catalog, threshold, max_neighbors, include_exact_hash, True, False
                )
        before = followed._build_count
        cached = followed.get(
            (threshold, max_neighbors, include_exact_hash),
            catalog,
            engine,
            threshold,
            max_neighbors,
            include_exact_hash,
            True,
            False,
        )
        return (
            cached
            if followed._build_count != before
            else _filter_existing_groups(cached, catalog.columns.resolved_path)
        )
    return _find_duplicate_groups_scan(
        engine,
        catalog,
        threshold,
        max_neighbors,
        include_exact_hash,
        require_existing_files,
        include_embedding_similarity,
    )


def _find_duplicate_groups_scan(
    engine: IrisEngine,
    catalog: Any,
    threshold: float,
    max_neighbors: int,
    include_exact_hash: bool,
    require_existing_files: bool,
    include_embedding_similarity: bool,
) -> list[DuplicateGroup]:
    image_matrix = getattr(catalog, "image_vectors", None)
    if image_matrix is None and not hasattr(catalog, "image_vectors"):
        image_matrix = engine.image_matrix
    if not catalog or image_matrix is None:
        return []

    # Only consider records whose files actually exist on disk.
    # Trashed files linger in SQLite until the next sync; without this filter they
    # participate in FAISS clustering and show as broken X images in the UI.
    signals = (
        None if include_embedding_similarity else _identity_candidates(engine, catalog, require_existing_files)
    )
    if signals is not None:
        # Identity groups only: the items that can be in one are read from
        # SQLite and only they are checked on disk (see _identity_candidates).
        live_eng = [signal.position for signal in signals]
        records_live = signals
    else:
        if require_existing_files:
            live_eng = [
                i for i, r in enumerate(catalog)
                if r.resolved_path and os.path.exists(r.resolved_path)
            ]
        else:
            live_eng = list(range(len(catalog)))
        records_live = [catalog[i] for i in live_eng]
    n_live = len(live_eng)
    if n_live < 2:
        return []

    if include_embedding_similarity:
        # Build the full normalized matrix indexed by engine position.
        # Centroid / cosine computations later index into it by engine index, while
        # the FAISS search operates on the live-only slice for performance.
        matrix = np.asarray(image_matrix, dtype=np.float32).copy()
        faiss.normalize_L2(matrix)
    else:
        # Rows normalised as they are read: copying and normalising the whole
        # library to score the members of a few groups cost its size.
        matrix = _UnitRows(image_matrix)

    # DSU and pair_scores use live-local indices (0 … n_live-1)
    pair_scores: dict[tuple[int, int], float] = {}
    dsu = DisjointSet(n_live)

    # Membership, not pairs. Every member of one of these groups is directly
    # connected to every other, so writing the pairs out is quadratic for no
    # gain: 5,000 copies of one file produced 12.5 million entries and about a
    # gigabyte of dictionary, and only the pairs involving the anchor are ever
    # read back. Recording which group a position belongs to answers the same
    # question exactly -- two positions share a direct edge when they share a
    # group -- without inflating the score of a merely transitive pair.
    exact_group_of: dict[int, int] = {}
    phash_group_of: dict[int, int] = {}
    audio_group_of: dict[int, int] = {}

    if include_exact_hash:
        # exact_hash_groups returns positions within the passed list → live-local indices
        for group_key, indices in enumerate(exact_hash_groups(records_live).values()):
            for position in indices:
                exact_group_of[position] = group_key
            for other in indices[1:]:
                dsu.union(indices[0], other)

    # pHash grouping for images — Hamming distance ≤ 8 means near-identical copy
    for group_key, indices in enumerate(phash_groups(records_live).values()):
        for position in indices:
            phash_group_of[position] = group_key
        for other in indices[1:]:
            dsu.union(indices[0], other)

    def signal_score(left: int, right: int) -> float | None:
        """Score from a direct exact/perceptual edge, or None if there is none."""
        exact = exact_group_of.get(left)
        if exact is not None and exact == exact_group_of.get(right):
            return 1.0
        perceptual = phash_group_of.get(left)
        if perceptual is not None and perceptual == phash_group_of.get(right):
            return 0.99
        audio = audio_group_of.get(left)
        if audio is not None and audio == audio_group_of.get(right):
            return 1.0
        return None

    # Chromaprint fingerprint grouping for audio files
    for group_key, indices in enumerate(chromaprint_groups(records_live).values()):
        for position in indices:
            audio_group_of[position] = group_key
        for other in indices[1:]:
            dsu.union(indices[0], other)

    # Pre-compute media types once to avoid repeated os.path.splitext in the inner loop
    media_types = [_media_type(r.arquivo) for r in records_live]

    # Every item against every other only when resemblance may join groups.
    # Identity groups do not depend on it, and it cost the square of the
    # library for the score shown next to each member, which is measured
    # directly below instead.
    neighbors = np.empty((0, 0), dtype=np.int64)
    if include_embedding_similarity:
        live_matrix = matrix[live_eng]
        faiss_idx = faiss.IndexFlatIP(live_matrix.shape[1])
        faiss_idx.add(live_matrix)
        limit = min(max_neighbors + 1, n_live)
        scores, neighbors = faiss_idx.search(live_matrix, limit)

    for row_local, row_neighbors in enumerate(neighbors):
        mt_row = media_types[row_local]
        for nb_pos, nb_local in enumerate(row_neighbors.tolist()):
            if nb_local < 0 or nb_local == row_local:
                continue
            score = float(scores[row_local][nb_pos])
            if score < threshold:
                continue
            # Never group files of different media types (image ≠ video ≠ audio)
            if media_types[nb_local] != mt_row:
                continue
            left, right = sorted((row_local, nb_local))
            pair_scores[(left, right)] = max(score, pair_scores.get((left, right), -1.0))
            if include_embedding_similarity and mt_row != "audio":
                dsu.union(left, right)

    grouped: dict[int, list[int]] = defaultdict(list)
    for loc_i in range(n_live):
        grouped[dsu.find(loc_i)].append(loc_i)

    # Post-filter: remove items whose direct cosine to the anchor is too low.
    # This prevents transitive false positives (e.g. a cat photo joining a cluster of
    # black images because it happened to be similar to one dark image in the chain).
    _min_direct = max(threshold - 0.03, 0.90)

    duplicate_groups: list[DuplicateGroup] = []
    for local_indices in grouped.values():
        if len(local_indices) < 2:
            continue
        local_indices = sorted(local_indices)
        anchor_local = local_indices[0]
        anchor_eng = live_eng[anchor_local]
        items: list[DuplicateItem] = []
        group_score = 1.0
        for loc_i in local_indices:
            eng_i = live_eng[loc_i]
            if loc_i == anchor_local:
                score = 1.0
            else:
                left, right = sorted((anchor_local, loc_i))
                score = pair_scores.get((left, right))
                if score is None and not include_embedding_similarity:
                    direct = float(np.dot(matrix[anchor_eng], matrix[eng_i]))
                    if direct >= threshold and media_types[left] == media_types[right]:
                        score = direct
                score = score or signal_score(left, right)
                if score is None:
                    score = cosine(matrix[anchor_eng], matrix[eng_i])
                if score < _min_direct:
                    continue
            group_score = min(group_score, score)
            record = records_live[loc_i]
            items.append(
                DuplicateItem(
                    index=eng_i,  # engine index — used by UI to reference engine.records[idx]
                    arquivo=record.arquivo,
                    resolved_path=record.resolved_path,
                    score_to_anchor=score,
                    db_id=_db_id_at(catalog, eng_i),
                )
            )
        if len(items) < 2:
            continue

        # Centroid filter: remove items far from the cluster's own centroid.
        # The anchor filter catches items just below threshold, but items connected
        # only by a transitive chain of edges (e.g. a cat photo that joined via one
        # dark image) can still pass that filter while being genuine outliers.
        # Comparing against the centroid (mean embedding of all current members) is
        # more robust: the centroid "points toward" the dense core of the cluster.
        if len(items) >= 3:
            member_eng = [it.index for it in items]  # engine indices
            centroid = matrix[member_eng].mean(axis=0).astype(np.float32)
            c_norm = float(np.linalg.norm(centroid))
            if c_norm > 0:
                centroid /= c_norm
            items = [
                it for it in items
                if it.index == anchor_eng
                or float(np.dot(centroid, matrix[it.index])) >= _min_direct
            ]
            if len(items) < 2:
                continue
            group_score = min(it.score_to_anchor for it in items)

        duplicate_groups.append(
            DuplicateGroup(
                group_id=len(duplicate_groups) + 1,
                kind="exact_or_visual",
                score=group_score,
                items=items,
            )
        )

    # Second pass: consolidate fragments. Two complementary criteria, applied in a
    # loop until the group count stabilises (one merge can expose another):
    #   • _merge_by_centroid  — clusters whose mean embeddings are mutually similar.
    #   • _merge_by_best_pair — clusters whose closest cross-group *item* pair is itself
    #     a duplicate (≥ threshold). The main FAISS pass only inspects each item's top
    #     `max_neighbors` neighbours, so in a dense collection an item's above-threshold
    #     twin in another cluster can fall outside that window and the clusters never get
    #     linked — even though, by the tool's own threshold, they are duplicates.
    # matrix is the full normalized engine matrix; item.index values are engine indices.
    # Both criteria join groups by resemblance, so they only run when embedding
    # similarity was asked for; otherwise two identity groups that merely look
    # alike were fused, undoing the identity-only default above.
    prev_count = -1
    while (
        include_embedding_similarity
        and len(duplicate_groups) != prev_count
        and len(duplicate_groups) > 1
    ):
        prev_count = len(duplicate_groups)
        duplicate_groups = _merge_by_centroid(duplicate_groups, matrix, threshold)
        duplicate_groups = _merge_by_best_pair(duplicate_groups, matrix, threshold)

    # Split any remaining mixed-type groups (safety net for already-indexed data
    # where the FAISS type filter wasn't applied yet).
    duplicate_groups = _split_by_media_type(duplicate_groups)

    return sorted(
        duplicate_groups,
        key=lambda group: (len(group.items), group.score),
        reverse=True,
    )


def _all_audio_group(group: DuplicateGroup) -> bool:
    """True if every item in the group is an audio file."""
    return all(_media_type(item.arquivo) == "audio" for item in group.items)


def _merge_by_centroid(
    groups: list[DuplicateGroup],
    matrix: np.ndarray,
    threshold: float,
) -> list[DuplicateGroup]:
    """Merge groups whose cluster centroids are mutually similar.

    Anchor-based comparison fails when the two anchors (chosen by smallest index,
    not by centrality) happen to be slightly different from each other. The centroid
    (mean of all normalized member embeddings) is a stable, representative point:
    two clusters of near-identical images will have very close centroids even when
    their individual anchors differ.

    The merge threshold is slightly relaxed (threshold * 0.97) because centroids
    are "pulled toward the average" and thus less extreme than individual points.
    Items merged from a second cluster are NOT re-filtered by min_direct — they
    were already filtered in the main pass and are legitimate group members.
    """
    n = len(groups)
    if n < 2:
        return groups

    # Build L2-normalised centroid for each group
    dim = matrix.shape[1]
    centroids = np.zeros((n, dim), dtype=np.float32)
    for i, g in enumerate(groups):
        idx_arr = np.array([item.index for item in g.items])
        c = matrix[idx_arr].mean(axis=0).astype(np.float32)
        norm = float(np.linalg.norm(c))
        if norm > 0:
            c /= norm
        centroids[i] = c

    ai = faiss.IndexFlatIP(dim)
    ai.add(centroids)
    k = min(50, n)
    # Slightly lower threshold: centroids are "averaged toward center", so two
    # fragmented clusters of near-identical images have centroids that are even
    # more similar than individual points.
    centroid_thresh = threshold * 0.97
    a_scores, a_neighbors = ai.search(centroids, k)

    audio_only = [_all_audio_group(g) for g in groups]
    dsu = DisjointSet(n)
    for i, row in enumerate(a_neighbors):
        for j, nb in enumerate(row.tolist()):
            if nb < 0 or nb == i:
                continue
            # CLIP embeddings of audio files come from a placeholder or a
            # garbage frame, so they say nothing about whether two sounds match.
            if audio_only[i] or audio_only[nb]:
                continue
            if float(a_scores[i][j]) >= centroid_thresh:
                dsu.union(i, nb)

    return _apply_unions(groups, dsu, matrix)


def _rebuild_group(items: list[DuplicateItem], matrix: np.ndarray) -> DuplicateGroup:
    """Re-anchor a combined item list and recompute scores vs the new anchor.

    No min_direct filter — items being combined already survived the first-pass filter.
    """
    all_items = sorted(items, key=lambda it: it.index)
    anchor_idx = all_items[0].index
    anchor_vec = matrix[anchor_idx]
    new_items: list[DuplicateItem] = []
    min_score = 1.0
    for item in all_items:
        score = 1.0 if item.index == anchor_idx else float(np.dot(anchor_vec, matrix[item.index]))
        min_score = min(min_score, score)
        new_items.append(
            DuplicateItem(
                index=item.index,
                arquivo=item.arquivo,
                resolved_path=item.resolved_path,
                score_to_anchor=score,
                db_id=item.db_id,
            )
        )
    return DuplicateGroup(group_id=0, kind="exact_or_visual", score=min_score, items=new_items)


def _apply_unions(
    groups: list[DuplicateGroup],
    dsu: DisjointSet,
    matrix: np.ndarray,
) -> list[DuplicateGroup]:
    """Collapse ``groups`` according to ``dsu`` (one entry per group), rebuilding merged
    clusters and renumbering group ids."""
    merged: dict[int, list[int]] = defaultdict(list)
    for i in range(len(groups)):
        merged[dsu.find(i)].append(i)

    result: list[DuplicateGroup] = []
    for gis in merged.values():
        if len(gis) == 1:
            result.append(groups[gis[0]])
            continue
        combined = _rebuild_group(
            [item for gi in gis for item in groups[gi].items], matrix
        )
        if len(combined.items) >= 2:
            result.append(combined)

    return [
        DuplicateGroup(group_id=i + 1, kind=g.kind, score=g.score, items=g.items)
        for i, g in enumerate(result)
    ]


def _merge_by_best_pair(
    groups: list[DuplicateGroup],
    matrix: np.ndarray,
    threshold: float,
) -> list[DuplicateGroup]:
    """Single-linkage completion: merge two groups whose closest cross-group pair of
    items is itself a duplicate (cosine ≥ ``threshold``).

    The main FAISS pass only inspects each item's top ``max_neighbors`` neighbours, so in
    a dense collection an item's above-threshold match in *another* cluster can fall
    outside that window and the clusters never get linked. Centroid merging doesn't
    rescue every such case: when the two clusters' means are pulled apart by their other
    members, the centroids stay distant even though one cross pair is near-identical.

    This pass re-checks neighbours over only the already-grouped items — a small set, so
    an effectively unbounded ``k`` is affordable — and links the groups the top-k window
    missed. It adds no edge below ``threshold``, so it cannot create matches the
    threshold wouldn't already allow.
    """
    n = len(groups)
    if n < 2:
        return groups

    item_eng: list[int] = []
    item_group: list[int] = []
    item_type: list[str] = []
    for gi, g in enumerate(groups):
        for it in g.items:
            item_eng.append(it.index)
            item_group.append(gi)
            item_type.append(_media_type(it.arquivo))
    if len(item_eng) < 2:
        return groups

    sub = matrix[np.array(item_eng)]
    idx = faiss.IndexFlatIP(sub.shape[1])
    idx.add(sub)
    k = min(len(item_eng), 256)  # unbounded enough for the grouped subset
    scores, neighbors = idx.search(sub, k)

    dsu = DisjointSet(n)
    for p, row in enumerate(neighbors):
        gp = item_group[p]
        for jpos, q in enumerate(row.tolist()):
            if q < 0 or q == p:
                continue
            if float(scores[p][jpos]) < threshold:
                break  # neighbours are sorted by descending score
            if item_group[q] == gp:
                continue
            # Never bridge different media types (image ≠ video ≠ audio).
            if item_type[q] != item_type[p] or item_type[p] == "audio":
                continue
            dsu.union(gp, item_group[q])

    return _apply_unions(groups, dsu, matrix)


def _split_by_media_type(groups: list[DuplicateGroup]) -> list[DuplicateGroup]:
    """Split any group that contains files of different media types.

    Needed as a safety net for already-indexed data where the type filter wasn't
    applied during the FAISS search pass. Also catches any cross-type connections
    that may survive the merge phase (e.g. an MP4 whose frame is visually identical
    to a PNG, which gets score 1.000 via exact-hash or near-identical CLIP embedding).
    """
    result: list[DuplicateGroup] = []
    for group in groups:
        by_type: dict[str, list[DuplicateItem]] = defaultdict(list)
        for item in group.items:
            by_type[_media_type(item.arquivo)].append(item)
        if len(by_type) == 1:
            result.append(group)
            continue
        for type_items in by_type.values():
            if len(type_items) < 2:
                continue
            min_score = min(it.score_to_anchor for it in type_items)
            result.append(
                DuplicateGroup(group_id=0, kind=group.kind, score=min_score, items=type_items)
            )
    return [
        DuplicateGroup(group_id=i + 1, kind=g.kind, score=g.score, items=g.items)
        for i, g in enumerate(result)
    ]


_POPCOUNT_LUT = np.array([i.bit_count() for i in range(256)], dtype=np.uint8)


# Sub-fingerprints come 8 a second. Below this many two unrelated sounds can
# differ in few enough bits by chance: only an equal fingerprint counts there.
_AUDIO_MIN_WORDS = 40
# A clip is not a duplicate of the longer sound it is the beginning of; copies
# in other formats differ by a moment of silence at the end.
_AUDIO_MIN_LENGTH_RATIO = 0.9


def _fingerprint_text(stored: str | bytes) -> str:
    """The fingerprint as text: rows of older versions hold its bytes, or their repr (b'AQAA...')."""
    if isinstance(stored, bytes):
        return stored.decode("ascii", "replace")
    return stored[2:-1] if stored.startswith("b'") else stored


def _chromaprint_words(text: str) -> np.ndarray | None:
    """The 32-bit sub-fingerprints inside a compressed Chromaprint text, or None if it is not one.

    The text is URL-safe base64 of: the algorithm (1 byte), the count (3
    bytes), then each word XORed with the one before as the distances between
    its set bits, 3 bits each and ending in 0; a distance of 7 or more has the
    rest in the 5-bit values that follow. Read here because libchromaprint is
    not present wherever the library is.
    """
    try:
        data = np.frombuffer(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)), dtype=np.uint8)
    except (ValueError, TypeError):
        return None
    if data.size < 5:
        return None
    count = int(data[1]) << 16 | int(data[2]) << 8 | int(data[3])
    if count == 0:
        return None

    def packed(source: np.ndarray, width: int) -> np.ndarray:
        bits = np.unpackbits(source, bitorder="little")
        bits = bits[: bits.size // width * width].reshape(-1, width)
        return bits @ (1 << np.arange(width))

    distances = packed(data[4:], 3)
    ends = np.flatnonzero(distances == 0)
    if ends.size < count:
        return None
    distances = distances[: ends[count - 1] + 1].astype(np.int64)
    escaped = np.flatnonzero(distances == 7)
    if escaped.size:
        rest = packed(data[4 + (distances.size * 3 + 7) // 8 :], 5)
        if rest.size < escaped.size:
            return None
        distances[escaped] += rest[: escaped.size]

    is_end = distances == 0
    word_of = np.cumsum(is_end) - is_end
    total = np.cumsum(distances)
    before = np.concatenate(([0], total[ends[: count - 1]]))
    position = (total - before[word_of])[~is_end]
    if position.size and position.max() > 32:
        return None
    changed = np.zeros(count, dtype=np.uint32)
    np.bitwise_or.at(changed, word_of[~is_end], np.uint32(1) << (position - 1).astype(np.uint32))
    return np.bitwise_xor.accumulate(changed)


def chromaprint_groups(records: list[IndexRecord]) -> dict[str, list[int]]:
    """Group records whose Chromaprint fingerprints are similar (normalized Hamming < 0.2).

    Returns groups in the same format as exact_hash_groups: {representative_key: [indices]}.
    Only considers records with non-empty audio_fingerprint.
    """
    # Collapse identical fingerprints first so duplicate copies don't
    # participate in pairwise comparisons.
    by_fp: dict[str, list[int]] = defaultdict(list)
    for idx, rec in enumerate(records):
        fp = getattr(rec, "audio_fingerprint", "")
        if fp:
            by_fp[_fingerprint_text(fp)].append(idx)

    unique_fps: list[tuple[int, np.ndarray]] = []
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[rx] = ry

    all_indices: list[int] = []
    for fp, indices in by_fp.items():
        decoded = _chromaprint_words(fp)
        if decoded is None:
            continue
        rep = indices[0]
        for idx in indices:
            parent[idx] = rep
            all_indices.append(idx)
        if decoded.size >= _AUDIO_MIN_WORDS:
            unique_fps.append((rep, decoded))

    if len(all_indices) < 2:
        return {}

    n_unique = len(unique_fps)
    if n_unique >= 2:
        unique_fps.sort(key=lambda item: item[1].shape[0], reverse=True)
        reps = [item[0] for item in unique_fps]
        arrs = [item[1] for item in unique_fps]
        lengths = np.array([a.shape[0] for a in arrs], dtype=np.int64)
        for i in range(n_unique):
            rep_i = reps[i]
            arr_i = arrs[i]
            j = i + 1
            while j < n_unique and lengths[j] == lengths[i]:
                j += 1
            if j > i + 1:
                block = np.stack(arrs[i + 1 : j])
                xor_bytes = np.bitwise_xor(block, arr_i).view(np.uint8).reshape(j - i - 1, -1)
                diffs = _POPCOUNT_LUT[xor_bytes].sum(axis=1)
                threshold_bits = 0.20 * 32 * int(lengths[i])
                for offset in np.flatnonzero(diffs < threshold_bits).tolist():
                    union(rep_i, reps[i + 1 + offset])
            for k in range(j, n_unique):
                rep_k = reps[k]
                if find(rep_i) == find(rep_k):
                    continue
                n = int(lengths[k])
                if n < _AUDIO_MIN_LENGTH_RATIO * lengths[i]:
                    break  # sorted by length: the rest are shorter still
                xor_bytes = np.bitwise_xor(arr_i[:n], arrs[k]).view(np.uint8)
                diff = int(_POPCOUNT_LUT[xor_bytes].sum())
                if diff < 0.20 * 32 * n:
                    union(rep_i, rep_k)

    grouped: dict[int, list[int]] = {}
    for idx in all_indices:
        root = find(idx)
        grouped.setdefault(root, []).append(idx)

    return {str(root): indices for root, indices in grouped.items() if len(indices) >= 2}


_PHASH_MAX_DISTANCE = 8
_PHASH_BITS = 64
# Number of bit slices the hash is split into for indexing. Three is what makes
# the index sparse: see FingerprintProbeMasks.
_PHASH_SLICES = 3


def _phash_linking_pairs(hashes: list[str], max_distance: int) -> list[tuple[int, int]]:
    """Position pairs that connect exactly the groups every close pair would.

    Deliberately not *all* close pairs. Grouping is union-find, which needs
    enough edges to connect each component, not every edge inside it. The
    distinction is the difference between linear and quadratic on real
    libraries: blank screenshots and solid-colour images share one hash, and
    5,000 of them produce 12.5 million identical-pair edges to build a single
    group. Collapsing equal hashes first turns that into 5,000 edges.

    Candidate selection is multi-index hashing. Split each hash into
    ``_PHASH_SLICES`` slices: if two hashes differ by at most ``max_distance``
    bits in total, some slice carries at most
    ``max_distance // _PHASH_SLICES`` of those differences, because they cannot
    all exceed their share. Indexing each slice and probing every value within
    that small per-slice radius therefore misses no pair, and the exact distance
    check then discards the rest.

    Both directions stated plainly, because they are easy to invert: within the
    radius this loses **nothing** -- the pigeonhole makes that a proof, not a
    measurement -- and it produces spurious candidates that the popcount
    rejects. It is the exactness of the final check, not the index, that keeps
    unrelated hashes apart.

    And that check is exact about the stored fingerprints, not about the images.
    Two photographs can sit within eight bits of each other and not be the same
    picture; solid colours used to do exactly that, which is why they no longer
    reach this function at all.

    Three slices of ~21 bits give two million buckets each, which stays sparse
    well past any realistic library, so a probe usually lands on nothing and the
    cost tracks the number of distinct hashes rather than the number of pairs.

    A tree is the obvious alternative and it lost badly in the one measurement
    made here, for a reason specific to this metric rather than to trees. Two unrelated 64-bit hashes
    are almost always about 32 bits apart, so a radius of 8 admits nearly every
    branch under the triangle inequality and the prune collapses. Measured on
    this data, a BK-tree visited about half its nodes per lookup: roughly 160
    seconds at 25k hashes against 0.8 here.

    Where this stops working, stated so nobody has to rediscover it. Slicing
    reduces the pairs examined, it does not change their order of growth: a
    random pair becomes a candidate with probability 2.8e-4, so the candidate
    count is still proportional to the square of the catalogue. Measured, the
    candidates per hash double whenever the catalogue doubles -- 7 at 25k, 28 at
    100k, 112 at 400k -- and only 27 of the 45 million candidates at 400k were
    real pairs. The constant is roughly 3,500x better than all-pairs: 0.9 s at
    25k, seconds at 100k, minutes at a million, hours beyond that.

    That matters, because one account is not one person. A studio that edits
    images for a living accumulates hundreds of thousands to millions of files
    in a single library, and an ordinary phone user reaches tens of thousands
    in a few years. Sharding per account does not bound this the way it bounds
    storage. Treat the numbers above as the budget this index actually has:
    past roughly a million hashes in one catalogue it needs replacing, not
    tuning. What that replacement should be is open: a wider fingerprint, a
    probabilistic index, or another signal entirely. The measurements here rule
    out this configuration at that size, not every configuration.

    The diagnostic that reveals it early, without waiting for a huge benchmark:
    plot candidates per hash against catalogue size. Flat means the index scales;
    proportional means quadratic, whatever the wall-clock says at small sizes.
    """
    positions_by_value: dict[int, list[int]] = {}
    for position, digest in enumerate(hashes):
        positions_by_value.setdefault(int(digest, 16), []).append(position)

    pairs: list[tuple[int, int]] = []
    for shared in positions_by_value.values():
        # A chain is enough to put identical hashes in one group.
        pairs.extend((shared[0], other) for other in shared[1:])

    values = list(positions_by_value)
    representative = [positions_by_value[value][0] for value in values]
    radius = max_distance // _PHASH_SLICES
    edges = [(index * _PHASH_BITS) // _PHASH_SLICES for index in range(_PHASH_SLICES + 1)]

    linked: set[tuple[int, int]] = set()
    for slice_index in range(_PHASH_SLICES):
        start, end = edges[slice_index], edges[slice_index + 1]
        shift = _PHASH_BITS - end
        mask = (1 << (end - start)) - 1
        table: dict[int, list[int]] = {}
        for index, value in enumerate(values):
            table.setdefault((value >> shift) & mask, []).append(index)

        # Hoisted: the masks depend only on the slice width, and rebuilding them
        # per bucket cost more than the rest of the scan put together.
        probes = FingerprintProbeMasks.generate(end - start, radius)
        for key, members in table.items():
            for probe in probes:
                neighbours = table.get(key ^ probe)
                if not neighbours:
                    continue
                same_bucket = probe == 0
                for left in members:
                    for right in neighbours:
                        # Within one bucket every pair would be visited twice.
                        if same_bucket and right <= left:
                            continue
                        edge = (left, right) if left < right else (right, left)
                        if edge in linked:
                            continue
                        if bin(values[left] ^ values[right]).count("1") <= max_distance:
                            linked.add(edge)
    pairs.extend(
        (representative[left], representative[right]) for left, right in sorted(linked)
    )
    return pairs


def phash_groups(records: list[IndexRecord]) -> dict[str, list[int]]:
    """Group image records by perceptual hash similarity (Hamming distance ≤ 8).

    Detects near-identical copies: resized, recompressed, minor cropped variants.
    Ignores video and audio files — they are handled by CLIP / Chromaprint.
    Returns {representative_key: [local_indices]} for groups with ≥ 2 members.

    This compared every pair, which is fine until it is not: the cost grows with
    the square of the library, so 3.6k hashes took 2.7 s and the 25k-per-user
    target of the sync design would have taken minutes. Candidates now come from
    matching bit slices (see ``_phash_candidate_buckets``) and the distance is
    still measured exactly, so the groups are unchanged — 38x faster on the real
    catalog, 25k hashes in under two seconds.
    """
    ph_records: list[tuple[int, str]] = []
    for idx, rec in enumerate(records):
        ph = getattr(rec, "perceptual_hash", "")
        # Only full-width hashes take part. Non-hex text already never matched
        # (it scored distance 64), but a short hex string used to be widened
        # with leading zeros and compared anyway, so "1" could be grouped with
        # "0000000000000001" -- two hashes of different bit widths are not
        # comparable, and every hash this project writes is 16 characters.
        if ph and _media_type(rec.arquivo) == "image" and _is_phash(ph):
            ph_records.append((idx, ph))

    if len(ph_records) < 2:
        return {}

    parent = {idx: idx for idx, _ in ph_records}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        parent[find(x)] = find(y)

    hashes = [digest for _, digest in ph_records]
    for left, right in _phash_linking_pairs(hashes, _PHASH_MAX_DISTANCE):
        union(ph_records[left][0], ph_records[right][0])

    grouped: dict[int, list[int]] = {}
    for idx, _ in ph_records:
        root = find(idx)
        grouped.setdefault(root, []).append(idx)

    return {str(root): indices for root, indices in grouped.items() if len(indices) >= 2}


def _is_phash(value: str) -> bool:
    if len(value) != _PHASH_BITS // 4:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class SimilarPair:
    """Two items an embedding considers close. Not a claim that they are one file."""

    left_index: int
    right_index: int
    left_arquivo: str
    right_arquivo: str
    score: float


def find_similar_pairs(
    engine: IrisEngine,
    *,
    threshold: float = 0.985,
    max_neighbors: int = 12,
    require_existing_files: bool = True,
    limit: int = 500,
) -> list[SimilarPair]:
    """Visually or semantically close items, as pairs rather than components.

    Deliberately not union-find. Embedding closeness is not transitive in the way
    identity is: measured on the real catalogue, chaining these edges built a
    23-member group whose most distant pair scored 0.574. A pair is a claim
    about two items and stays true; a component silently claims things about
    every pair inside it.

    Pairs already explained by an identity signal are left out, so this shows
    what the duplicate finder cannot see -- crops and angles a frequency hash
    misses -- without dressing it up as the same picture.
    """
    # One state of the catalogue for the whole pass: the engine applies new
    # changes by swapping its catalogue, vectors included, while this runs.
    catalog = engine.records
    if getattr(catalog, "columns", None) is None or not require_existing_files:
        return _similar_pairs_scan(engine, catalog, threshold, max_neighbors, require_existing_files, limit)
    # Comparing every item with every other costs the square of the library:
    # done once per state of the catalogue and kept on the engine. A file can
    # leave the disk without the catalogue changing, so the pairs shown are
    # checked again (two stats each) every time they are served.
    followed = getattr(engine, "_iris_similar_pairs", None)
    if followed is None:
        followed = FollowedValue(
            lambda records, eng, *args: _similar_pairs_scan(eng, records, *args)
        )
        try:
            engine._iris_similar_pairs = followed
        except AttributeError:
            return _similar_pairs_scan(engine, catalog, threshold, max_neighbors, True, limit)
    pairs = followed.get(
        (threshold, max_neighbors, limit), catalog, engine, threshold, max_neighbors, True, limit
    )
    paths = catalog.columns.resolved_path

    def on_disk(position: int) -> bool:
        path = _peek_path(paths, position)
        return bool(path) and os.path.exists(path)

    return [pair for pair in pairs if on_disk(pair.left_index) and on_disk(pair.right_index)]


def _similar_pairs_scan(
    engine, catalog, threshold: float, max_neighbors: int, require_existing_files: bool, limit: int
) -> list[SimilarPair]:
    image_matrix = getattr(catalog, "image_vectors", None)
    if image_matrix is None and not hasattr(catalog, "image_vectors"):
        image_matrix = engine.image_matrix
    if not catalog or image_matrix is None:
        return []
    columns = getattr(catalog, "columns", None)
    if columns is not None:
        names = [str(columns.arquivo[i]) for i in range(len(catalog))]
        paths = columns.resolved_path
        live_eng = [
            i for i in range(len(catalog))
            if not require_existing_files or ((p := _peek_path(paths, i)) and os.path.exists(p))
        ]
    elif require_existing_files:
        live_eng = [
            i for i, r in enumerate(catalog)
            if r.resolved_path and os.path.exists(r.resolved_path)
        ]
    else:
        live_eng = list(range(len(catalog)))
    if len(live_eng) < 2:
        return []
    if columns is None:
        records_live = [catalog[i] for i in live_eng]
        names = {i: r.arquivo for i, r in zip(live_eng, records_live, strict=True)}
    matrix = image_matrix[np.asarray(live_eng, dtype=np.int64)]
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    matrix /= norms

    # Pairs an identity signal already explains, recorded by group membership
    # (O(k) memory, never expanding O(k^2) pairs). Audio chromaprint is skipped
    # because visual similarity never uses it.
    signals = (
        _identity_candidates(engine, catalog, False, include_audio=False)
        if columns is not None
        else None
    )
    if signals is not None:
        local_of = {position: local for local, position in enumerate(live_eng)}
        identity = [s for s in signals if s.position in local_of]
        locals_of = [local_of[s.position] for s in identity]
    else:
        identity = records_live
        locals_of = list(range(len(live_eng)))
    exact_group_of: dict[int, int] = {}
    for gid, indices in enumerate(exact_hash_groups(identity).values()):
        for idx in indices:
            exact_group_of[locals_of[idx]] = gid
    phash_group_of: dict[int, int] = {}
    for gid, indices in enumerate(phash_groups(identity).values()):
        for idx in indices:
            phash_group_of[locals_of[idx]] = gid

    def already_explained(left: int, right: int) -> bool:
        eg = exact_group_of.get(left)
        if eg is not None and eg == exact_group_of.get(right):
            return True
        pg = phash_group_of.get(left)
        return pg is not None and pg == phash_group_of.get(right)

    index = faiss.IndexFlatIP(matrix.shape[1])
    index.add(matrix)
    scores, neighbors = index.search(matrix, min(max_neighbors + 1, len(live_eng)))
    media_types = [_media_type(names[i]) for i in live_eng]

    seen: dict[tuple[int, int], float] = {}
    for row, row_neighbors in enumerate(neighbors):
        for position, neighbor in enumerate(row_neighbors.tolist()):
            if neighbor < 0 or neighbor == row:
                continue
            score = float(scores[row][position])
            if score < threshold or media_types[neighbor] != media_types[row]:
                continue
            left, right = (row, neighbor) if row < neighbor else (neighbor, row)
            if already_explained(left, right):
                continue
            pair = (left, right)
            seen[pair] = max(score, seen.get(pair, -1.0))

    ordered = sorted(seen.items(), key=lambda entry: entry[1], reverse=True)[:limit]
    return [
        SimilarPair(
            left_index=live_eng[left],
            right_index=live_eng[right],
            left_arquivo=names[live_eng[left]],
            right_arquivo=names[live_eng[right]],
            score=round(score, 4),
        )
        for (left, right), score in ordered
    ]


def exact_hash_groups(records: list[IndexRecord]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = defaultdict(list)
    for idx, record in enumerate(records):
        content_hash = getattr(record, "content_hash", "")
        if content_hash:
            groups[content_hash].append(idx)
    return {key: value for key, value in groups.items() if len(value) > 1}


def cosine(left: np.ndarray, right: np.ndarray) -> float:
    denom = float(np.linalg.norm(left) * np.linalg.norm(right))
    if denom == 0:
        return 0.0
    return float(np.dot(left, right) / denom)


class _UnitRows:
    """Rows of a vector matrix, each normalised to unit length when read."""

    def __init__(self, matrix) -> None:
        self._matrix = matrix

    def __getitem__(self, index):
        rows = np.asarray(self._matrix[index], dtype=np.float32)
        if rows.ndim == 1:
            norm = float(np.linalg.norm(rows))
            return rows / norm if norm > 0 else rows
        norms = np.linalg.norm(rows, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return rows / norms


@dataclass(frozen=True)
class _Signals:
    """What identity grouping reads of an item, at its catalogue position."""

    position: int
    arquivo: str
    resolved_path: str | None
    content_hash: str
    perceptual_hash: str
    audio_fingerprint: str


def _identity_candidates(
    engine, catalog, require_existing_files: bool, *, include_audio: bool = True
) -> list[_Signals] | None:
    """Items that can share an identity group, live on disk, in catalogue order.

    Read in one query from SQLite (an exact hash some other item has, a
    perceptual hash, an audio fingerprint) instead of building every item's
    record. Grouping all of them first and checking on disk only the members
    of some group gives the same groups as checking every item first: an item
    with no partner among all items has none among the live ones either.
    None for a catalogue without resident columns (the caller reads it whole).
    """
    columns = getattr(catalog, "columns", None)
    lookup = getattr(catalog, "id_positions", None)
    db = getattr(engine, "db", None)
    if columns is None or lookup is None or db is None:
        return None
    conn = db.get_connection()
    present = {row[1] for row in conn.execute("PRAGMA table_info(media)")}

    def column(name: str) -> str:
        return f"COALESCE({name}, '')" if name in present else "''"

    where = []
    if "perceptual_hash" in present:
        where.append("COALESCE(perceptual_hash, '') != ''")
    if include_audio and "audio_fingerprint" in present:
        where.append("COALESCE(audio_fingerprint, '') != ''")
    if "content_hash" in present:
        where.append(
            "content_hash IN (SELECT content_hash FROM media WHERE COALESCE(content_hash, '') != ''"
            " GROUP BY content_hash HAVING COUNT(*) > 1)"
        )
    if not where:
        return []
    audio_col = column("audio_fingerprint") if include_audio else "''"
    rows = conn.execute(
        f"SELECT id, {column('content_hash')}, {column('perceptual_hash')},"  # noqa: S608
        f" {audio_col} FROM media WHERE {' OR '.join(where)}"
    ).fetchall()
    if not rows:
        return []
    positions = (
        lookup.positions([int(row[0]) for row in rows])
        if hasattr(lookup, "positions")
        else [lookup.get(int(row[0]), -1) for row in rows]
    )
    paths = columns.resolved_path
    signals = sorted(
        (
            _Signals(
                position=int(position),
                arquivo=str(columns.arquivo[int(position)]),
                resolved_path=_peek_path(paths, int(position)),
                content_hash=str(row[1]),
                perceptual_hash=str(row[2]),
                audio_fingerprint=str(row[3]),
            )
            for row, position in zip(rows, list(positions), strict=True)
            if int(position) >= 0
        ),
        key=lambda signal: signal.position,
    )
    group_sets = [exact_hash_groups(signals), phash_groups(signals)]
    if include_audio:
        group_sets.append(chromaprint_groups(signals))
    grouped: set[int] = set()
    for groups in group_sets:
        for indices in groups.values():
            grouped.update(indices)
    candidates = [signals[i] for i in sorted(grouped)]
    if require_existing_files:
        candidates = [s for s in candidates if s.resolved_path and os.path.exists(s.resolved_path)]
    return candidates
