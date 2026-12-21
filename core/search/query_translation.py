"""Translate a search query to English on this machine, without a web service.

A multilingual model such as SigLIP 2 understands Portuguese, but measured on
a real library it still ranked better with an English rendering of the query
beside the Portuguese one: searching with both, averaged, came within a few
points of a hand translation, while a machine translation alone was worse than
the Portuguese (it turns "abraham lincoln" into "open lincoln"). So the
translation here is only ever a second opinion, never a replacement.

The model is small (MarianMT, about 300 MB) and loads on first use; if it
cannot load (offline, missing weights) the query is searched as typed.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

MODEL = "Helsinki-NLP/opus-mt-ROMANCE-en"
_logger = logging.getLogger("iris")
_lock = threading.Lock()
_loaded: tuple | None = None
_failed = False
_model_provider: Callable[[], AbstractContextManager[Any]] | None = None
_LOCAL_CACHE_SIZE = 512
_local_cache_lock = threading.Lock()
_local_cache: OrderedDict[str, str] = OrderedDict()

_ONLINE_TIMEOUT_SECONDS = 5.0
_ONLINE_CACHE_SIZE = 1024
_ONLINE_COOLDOWN_SECONDS = 60.0
_ONLINE_MAX_FAILURES = 3
_online_lock = threading.Lock()
_online_cache: OrderedDict[tuple[int, str, str, str], str] = OrderedDict()
_online_failures = 0
_online_blocked_until = 0.0
_online_requests_patched = False


class _PooledRequests:
    """Drop-in for ``requests`` inside deep_translator: pooled Keep-Alive + timeout."""

    def __init__(self, timeout: float = _ONLINE_TIMEOUT_SECONDS) -> None:
        self._timeout = timeout
        self._local = threading.local()

    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            import requests

            session = requests.Session()
            self._local.session = session
        return session

    def get(self, url, *args, **kwargs):
        kwargs.setdefault("timeout", self._timeout)
        return self._session().get(url, *args, **kwargs)


def _ensure_pooled_google_translator() -> None:
    global _online_requests_patched
    if _online_requests_patched:
        return
    with _online_lock:
        if _online_requests_patched:
            return
        try:
            import deep_translator.google as dt_google

            if not isinstance(getattr(dt_google, "requests", None), _PooledRequests):
                dt_google.requests = _PooledRequests()
        except Exception:
            pass
        _online_requests_patched = True


def reset_online_translation_state() -> None:
    """Clear cache and circuit-breaker state (for tests)."""
    global _online_failures, _online_blocked_until
    with _online_lock:
        _online_cache.clear()
        _online_failures = 0
        _online_blocked_until = 0.0


def translate_online(
    text: str,
    *,
    source: str = "auto",
    target: str = "en",
    translator_cls=None,
    clock=time.monotonic,
) -> str:
    """Translate via GoogleTranslator with connection pooling, timeout, LRU cache, and circuit breaker.

    On any failure the text comes back as given; :func:`online_or_none` tells
    the two apart.
    """
    translated = online_or_none(
        text, source=source, target=target, translator_cls=translator_cls, clock=clock
    )
    return text if translated is None else translated


def online_or_none(
    text: str,
    *,
    source: str = "auto",
    target: str = "en",
    translator_cls=None,
    clock=time.monotonic,
) -> str | None:
    """The online translation of ``text``, or None when the service did not answer."""
    global _online_failures, _online_blocked_until
    cleaned = (text or "").strip()
    if not cleaned:
        return text
    if translator_cls is None:
        from deep_translator import GoogleTranslator as translator_cls
    key = (id(translator_cls), source, target, cleaned)
    now = clock()
    with _online_lock:
        cached = _online_cache.get(key)
        if cached is not None:
            _online_cache.move_to_end(key)
            return cached
        if now < _online_blocked_until:
            return None
    _ensure_pooled_google_translator()
    try:
        translated = translator_cls(source=source, target=target).translate(cleaned)
    except Exception as exc:
        with _online_lock:
            _online_failures += 1
            is_rate_limit = type(exc).__name__ == "TooManyRequests" or "429" in str(exc)
            if is_rate_limit or _online_failures >= _ONLINE_MAX_FAILURES:
                _online_blocked_until = clock() + _ONLINE_COOLDOWN_SECONDS
                _online_failures = 0
        _logger.info("online_translation_failed error_type=%s", type(exc).__name__)
        return None
    result = translated if translated else text
    with _online_lock:
        _online_failures = 0
        _online_blocked_until = 0.0
        _online_cache[key] = result
        _online_cache.move_to_end(key)
        while len(_online_cache) > _ONLINE_CACHE_SIZE:
            _online_cache.popitem(last=False)
    return result


def enabled() -> bool:
    return os.environ.get("IRIS_LOCAL_QUERY_TRANSLATION", "1").strip().lower() not in {"0", "false", "no"}


def set_model_provider(
    provider: Callable[[], AbstractContextManager[Any]] | None,
) -> None:
    """Let an external host (core/model_host) own the local translator's lifecycle."""
    global _model_provider
    _model_provider = provider


def load_local_model() -> tuple:
    """Load the local MarianMT tokenizer and model (local cache first, then Hub)."""
    from transformers import MarianMTModel, MarianTokenizer

    try:
        tokenizer = MarianTokenizer.from_pretrained(MODEL, local_files_only=True)
        model = MarianMTModel.from_pretrained(MODEL, local_files_only=True).eval()
    except OSError:
        tokenizer = MarianTokenizer.from_pretrained(MODEL)
        model = MarianMTModel.from_pretrained(MODEL).eval()
    return tokenizer, model


def _generate(tokenizer, model, text: str) -> str:
    import torch

    with torch.inference_mode():
        batch = tokenizer([text], return_tensors="pt", truncation=True, max_length=64)
        output = model.generate(**batch, max_new_tokens=48, num_beams=4)
    return tokenizer.batch_decode(output, skip_special_tokens=True)[0].strip()


class LocalTranslator:
    """The local model loaded where it runs (core/ai/model_process): text in, English out."""

    def __init__(self, choose_precision: str | None = None) -> None:
        """``choose_precision``: the "module:function" that picks a model's precision, as
        core/ai/precision_choice's ``faster_of`` does; None keeps float32."""
        self._tokenizer, self._model = load_local_model()
        self._choose_precision = choose_precision
        self._precision_chosen = choose_precision is None

    def translate(self, text: str) -> str:
        if not self._precision_chosen:
            # Chosen on the first translation, once the process has its thread
            # count: int8 or float32, whichever this machine runs faster
            # (core/ai/precision_choice). int8 kept the translations of 24 of
            # 30 test queries word for word, the rest differing in case or by
            # a synonym; the search's ranking barely moved.
            import importlib

            module, _, function = self._choose_precision.partition(":")
            faster_of = getattr(importlib.import_module(module), function)
            self._model = faster_of(
                self._model, MODEL, lambda model: _generate(self._tokenizer, model, _PRECISION_SAMPLE)
            )
            self._precision_chosen = True
        return _generate(self._tokenizer, self._model, text)


# What the translator is timed on when its precision is chosen: a typical query.
_PRECISION_SAMPLE = "cachorro correndo na praia ao pôr do sol"


def unload() -> bool:
    """Drop a standalone local model loaded without an external host."""
    global _loaded
    with _lock:
        if _loaded is None:
            return False
        _loaded = None
        return True


def _model():
    global _loaded, _failed
    with _lock:
        if _loaded is None and not _failed:
            try:
                _loaded = load_local_model()
            except Exception as exc:  # offline, missing sentencepiece, no weights
                _failed = True
                _logger.warning("local query translation unavailable: %s", type(exc).__name__)
        return _loaded


def _clear_local_cache() -> None:
    with _local_cache_lock:
        _local_cache.clear()


def cached(text: str) -> bool:
    """Whether ``to_english`` would answer ``text`` without asking the model."""
    text = text.strip()
    if not text:
        return True
    with _local_cache_lock:
        return text in _local_cache


def to_english(text: str) -> str:
    """English rendering of ``text``, or "" if none is available."""
    text = text.strip()
    if not text or not enabled():
        return ""
    with _local_cache_lock:
        cached = _local_cache.get(text)
        if cached is not None:
            _local_cache.move_to_end(text)
            return cached
    provider = _model_provider
    session = provider() if provider is not None else nullcontext(_model())
    with session as loaded:
        if loaded is None:
            return ""
        if provider is not None:
            # A host's translator: anything with ``translate`` (core/model_host
            # runs a LocalTranslator in a process of its own).
            result = loaded.translate(text)
        else:
            tokenizer, model = loaded
            with _lock:
                result = _generate(tokenizer, model, text)
    # Only cache real translations: a temporary memory refusal or "off" policy
    # must not poison the cache once the model can load again.
    if result:
        with _local_cache_lock:
            _local_cache[text] = result
            _local_cache.move_to_end(text)
            while len(_local_cache) > _LOCAL_CACHE_SIZE:
                _local_cache.popitem(last=False)
    return result


to_english.cache_clear = _clear_local_cache  # type: ignore[attr-defined]


def _unit(vector):
    import numpy as np

    vector = np.asarray(vector, dtype=np.float32).reshape(1, -1)
    return vector / max(float(np.linalg.norm(vector)), 1e-12)


def encode_multilingual(model, query: str, translate: bool = True):
    """Unit vector for ``query`` with a multilingual model, and the text shown.

    The query as typed, plus its local English rendering when there is one,
    averaged (see the module docstring for why both).
    """
    english = ""
    failure: BaseException | None = None
    translation = None
    if translate and query:
        # The translator runs in a process of its own: it translates while the
        # tower encodes the query as typed, instead of after it.
        def run() -> None:
            nonlocal english, failure
            try:
                english = to_english(query)
            except BaseException as exc:  # noqa: BLE001 - raised in the caller's thread below
                failure = exc

        translation = threading.Thread(target=run, name="iris-query-translation", daemon=True)
        translation.start()
    try:
        vectors = [_unit(model.encode(query))]
    finally:
        if translation is not None:
            translation.join()
    if failure is not None:
        raise failure
    if english and english.casefold() != query.casefold():
        vectors.append(_unit(model.encode(english)))
    return _unit(sum(vectors)), english or query


def english_for(query: str, *, allow_online: bool, translator_cls=None, source: str = "pt") -> str:
    """English for a query, or "" when no translator answered.

    The local model first: nothing leaves the machine, it has no rate limit,
    and it renders a query as well as the web service. The web service only
    stands in when the local model cannot load, and only if ``allow_online``.
    """
    english = to_english(query)
    if english or not allow_online:
        return english
    return online_or_none(query, source=source, target="en", translator_cls=translator_cls) or ""


# Text read from an image can be long; the local model reads about 64 tokens at a
# time, so it goes a sentence or a line at a time, bounded per item.
_SEGMENT = re.compile(r"(?<=[.!?])\s+|\n+")
_MAX_SEGMENTS = 24


def text_to_english(text: str, *, allow_online: bool, translator_cls=None) -> str:
    """English for text read from an item (OCR), or the text itself when untranslated.

    English text comes back essentially unchanged from the local model, so the
    text is not checked for its language first.
    """
    if not (text or "").strip():
        return text
    segments = [part.strip() for part in _SEGMENT.split(text) if part and part.strip()]
    rendered = [to_english(part) for part in segments[:_MAX_SEGMENTS]]
    if all(rendered):
        return "\n".join(rendered + segments[_MAX_SEGMENTS:])
    if allow_online:
        return translate_online(text, source="auto", target="en", translator_cls=translator_cls)
    return text
