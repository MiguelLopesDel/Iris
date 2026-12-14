"""Measure the search by meaning in the annotations, on text alone.

    python scripts/phrase_quality.py            # the quantized model Iris uses
    python scripts/phrase_quality.py --full     # the full-size weights, to compare

Invented annotations and searches (tests/quality/phrases.py) go through the
real encoder and the real index (core/phrase_encoder, core/phrase_index): no
picture, no GPU, a few seconds on a CPU. It prints how often the right
annotation comes first and, for both cut-offs, how many right answers stay and
how many searches with no answer rightly show nothing.
"""
from __future__ import annotations

import argparse
import sqlite3

from _path import ensure_project_root

ensure_project_root()

from core.search import phrase_encoder, phrase_index  # noqa: E402
from tests.quality import metrics, phrases  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="use the full-size weights")
    args = parser.parse_args()
    encoder = phrase_encoder.PhraseEncoder(weights=phrase_encoder.FULL if args.full else None)

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, descricao_ia TEXT)")
    names = dict(enumerate(phrases.ANNOTATIONS, 1))
    conn.executemany("INSERT INTO media VALUES (?, ?)", [(i, phrases.ANNOTATIONS[n]) for i, n in names.items()])
    conn.commit()
    phrase_index.ensure(conn, phrase_encoder.NAME)
    while phrase_index.index_batch(conn, encoder.encode, lambda text: text or ""):
        pass

    ranked = {s: [(names[i], score) for i, score in phrase_index.search(conn, encoder.encode([s.text])[0], -1.0)]
              for s in phrases.searches()}
    for kind in (phrases.PHRASE, phrases.ENGLISH, phrases.WORD):
        cases = [(list(s.expected), [name for name, _ in found]) for s, found in ranked.items() if s.kind == kind]
        for name, metric in metrics.ranking(kind, cases).items():
            print(f"  {name:34} {metric.value:6.3f}  (n={metric.n})")
    for label, floor in (("CLOSE", phrase_index.CLOSE), ("ABOUT", phrase_index.ABOUT)):
        answered = [any(n in s.expected and score >= floor for n, score in found)
                    for s, found in ranked.items() if s.expected]
        silent = [found[0][1] < floor for s, found in ranked.items() if not s.expected]
        extra = [sum(score >= floor and n not in s.expected for n, score in found)
                 for s, found in ranked.items() if s.expected]
        print(f"  {label} ({floor}): right answer shown {sum(answered)}/{len(answered)}, "
              f"nothing shown when there is no answer {sum(silent)}/{len(silent)}, "
              f"others shown per search {sum(extra) / len(extra):.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
