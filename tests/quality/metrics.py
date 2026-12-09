"""What the models found in the synthetic catalogue, measured against its answer.

Pure functions over plain data (no model, no database), so CI checks them on
their own; scripts/quality_regression.py feeds them what the real models found.

Every metric carries the number of cases behind it. A run is a regression
when a metric falls by more than one case's worth below the baseline: with a
few dozen cases one borderline item flipping (fp16 on another GPU, say) is
noise, two are a change.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

RANKS = (1, 5, 10)


@dataclass(frozen=True)
class Metric:
    value: float
    n: int

    def to_json(self) -> dict:
        return {"value": round(self.value, 4), "n": self.n}


def fold(text: str) -> str:
    """Lower case without accents: how a person types a search."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def ocr(expected: dict[str, list[str]], found: dict[str, str]) -> dict[str, Metric]:
    """Share of the written words read back, and share of pictures read whole.

    ``expected`` maps a picture to the words written on it; ``found`` to the
    text the OCR stored. Accents and case do not count.
    """
    recalls, whole = [], []
    for name, words in expected.items():
        text = fold(found.get(name, ""))
        hits = [fold(word) in text for word in words]
        recalls.append(_mean([float(hit) for hit in hits]))
        whole.append(float(all(hits)))
    n = len(expected)
    return {"ocr.word_recall": Metric(_mean(recalls), n), "ocr.pictures_read_whole": Metric(_mean(whole), n)}


def captions(expected: dict[str, list[str]], found: dict[str, str]) -> dict[str, Metric]:
    """Share of pictures whose annotation uses one of the words that name what is drawn."""
    hits = [float(any(fold(k) in fold(found.get(name, "")) for k in keywords))
            for name, keywords in expected.items()]
    return {"caption.names_the_subject": Metric(_mean(hits), len(hits))}


def ranking(mode: str, results: Iterable[tuple[list[str], list[str]]]) -> dict[str, Metric]:
    """Recall at 1, 5, 10 and the mean reciprocal rank of searches in ``mode``.

    Each result is (expected names, names returned in order). A search is
    right at k when any expected picture is among the first k.
    """
    firsts: list[int | None] = []
    for expected, returned in results:
        wanted = set(expected)
        firsts.append(next((rank for rank, name in enumerate(returned, 1) if name in wanted), None))
    n = len(firsts)
    out = {f"search.{mode}.recall@{k}": Metric(_mean([float(r is not None and r <= k) for r in firsts]), n)
           for k in RANKS}
    out[f"search.{mode}.mrr"] = Metric(_mean([1.0 / r if r else 0.0 for r in firsts]), n)
    return out


def _pairs(groups: Iterable[Iterable[str]]) -> set[frozenset[str]]:
    pairs = set()
    for group in groups:
        members = sorted(set(group))
        pairs.update(frozenset((a, b)) for i, a in enumerate(members) for b in members[i + 1:])
    return pairs


def duplicates(truth: Iterable[Iterable[str]], found: Iterable[Iterable[str]]) -> dict[str, Metric]:
    """Pairs of copies grouped together (recall) and grouped pairs that are copies (precision)."""
    true_pairs, found_pairs = _pairs(truth), _pairs(found)
    right = len(true_pairs & found_pairs)
    return {
        "duplicates.pair_recall": Metric(right / len(true_pairs) if true_pairs else 1.0, len(true_pairs)),
        "duplicates.pair_precision": Metric(right / len(found_pairs) if found_pairs else 1.0,
                                            max(len(found_pairs), 1)),
    }


@dataclass(frozen=True)
class Change:
    metric: str
    baseline: float
    now: float
    n: int

    @property
    def worse(self) -> bool:
        return self.now < self.baseline - 1.0 / max(self.n, 1) - 1e-9

    @property
    def better(self) -> bool:
        return self.now > self.baseline + 1.0 / max(self.n, 1) + 1e-9


def compare(now: dict[str, Metric], baseline: dict[str, dict]) -> list[Change]:
    """Each metric of the run beside its baseline. A metric missing from either side is left out."""
    return [Change(name, float(baseline[name]["value"]), metric.value, metric.n)
            for name, metric in sorted(now.items()) if name in baseline]
