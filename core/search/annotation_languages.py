"""Which translator writes which language, for Iris's annotations (core/annotation_translation).

A utility: it imports nothing of Iris, so the settings routes can offer the
languages without the translator itself.
"""
from __future__ import annotations

MARIAN = "marian"
NLLB = "nllb"
MODELS = {
    # About 300 MB, fast on a CPU; English into the Romance languages.
    MARIAN: "Helsinki-NLP/opus-mt-en-ROMANCE",
    # About 2.4 GB and several times slower; English into some 200 languages.
    NLLB: "facebook/nllb-200-distilled-600M",
}
# Annotations are written in English: nothing to translate into it.
SOURCE_LANGUAGE = "en"
# "Do not translate": the annotations stay in English only.
OFF = "off"
DEFAULT_LANGUAGE = "pt"
# Language code -> the token Marian expects before the text.
MARIAN_TARGETS = {"pt": ">>pt_br<< ", "es": ">>es<< ", "fr": ">>fr<< ", "it": ">>it<< ", "ro": ">>ro<< "}
# Language code -> NLLB's code.
NLLB_TARGETS = {
    "pt": "por_Latn", "es": "spa_Latn", "fr": "fra_Latn", "it": "ita_Latn", "ro": "ron_Latn",
    "de": "deu_Latn", "nl": "nld_Latn", "pl": "pol_Latn", "ru": "rus_Cyrl", "uk": "ukr_Cyrl",
    "tr": "tur_Latn", "ja": "jpn_Jpan", "ko": "kor_Hang", "zh": "zho_Hans", "ar": "arb_Arab",
    "hi": "hin_Deva", "id": "ind_Latn",
}
TARGETS = {MARIAN: MARIAN_TARGETS, NLLB: NLLB_TARGETS}


def languages(translator: str) -> list[str]:
    """The languages ``translator`` writes, besides English."""
    return sorted(TARGETS.get(translator, {}))


def translates_into(translator: str, language: str) -> bool:
    return language in TARGETS.get(translator, {})
