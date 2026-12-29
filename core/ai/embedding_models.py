"""Embedding encoder selection for CLIP and optional SigLIP 2 checkpoints.

The seam exists because the model families require different loading paths.
Sentence Transformers can load SigLIP 2, but pads text only to the longest item
in each batch. SigLIP 2 requires fixed-length text padding, so that path makes an
embedding depend on the other inputs in its batch. ``SiglipEncoder`` enforces
the checkpoint's fixed text length and keeps indexing deterministic.
"""

from __future__ import annotations

import functools
import os
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

import numpy as np

DEFAULT_MODEL = "sentence-transformers/clip-ViT-L-14"

# Fallback used by the text composer when an encoder exposes no token limit.
_FALLBACK_TEXT_TOKENS = 77


class EmbeddingEncoder(Protocol):
    """Minimal encoder interface used by indexing and search."""

    tokenizer: Any

    def encode(
        self,
        inputs: Any,
        batch_size: int = 32,
        show_progress_bar: bool = False,
        **kwargs: Any,
    ) -> Any: ...

    def half(self) -> Any: ...


class EncoderFamily(Enum):
    SENTENCE_TRANSFORMER = "sentence_transformer"
    SIGLIP = "siglip"


_SIGLIP_MODEL_PREFIXES = ("google/siglip-", "google/siglip2-")


def resolve_embedding_model(default: str = DEFAULT_MODEL) -> str:
    """Return the deployment override or the supplied model fallback."""
    return (os.environ.get("IRIS_MODEL") or "").strip() or default


def encoder_family(model_name: str) -> EncoderFamily:
    """Resolve supported model families from explicit checkpoint namespaces."""
    normalized = model_name.strip().lower()
    if normalized.startswith(_SIGLIP_MODEL_PREFIXES):
        return EncoderFamily.SIGLIP
    return EncoderFamily.SENTENCE_TRANSFORMER


def is_siglip(model_name: str) -> bool:
    return encoder_family(model_name) is EncoderFamily.SIGLIP


def max_text_tokens(model: object) -> int:
    """Return the encoder's declared text limit or a safe CLIP fallback."""
    declared = getattr(model, "max_text_tokens", None)
    if isinstance(declared, int) and declared > 0:
        return declared
    getter = getattr(model, "get_max_seq_length", None)
    if callable(getter):
        try:
            value = getter()
            if isinstance(value, int) and value > 0:
                return value
        except Exception:
            pass
    return _FALLBACK_TEXT_TOKENS


class SiglipEncoder:
    """SigLIP encoder with the fixed text padding required by the model."""

    def __init__(self, model_name: str, device: str = "cpu"):
        from transformers import AutoConfig, AutoModel, AutoProcessor

        self.model_name = model_name
        self.device = device
        self.processor = AutoProcessor.from_pretrained(model_name)
        self.tokenizer = self.processor.tokenizer
        self.model = AutoModel.from_pretrained(model_name).to(device).eval()
        config = AutoConfig.from_pretrained(model_name)
        self.max_text_tokens = int(
            getattr(config.text_config, "max_position_embeddings", 64) or 64
        )

    def half(self) -> SiglipEncoder:
        self.model = self.model.half()
        return self

    def get_sentence_embedding_dimension(self) -> int:
        return int(self.model.config.text_config.hidden_size)

    def encode(
        self,
        inputs: Any,
        batch_size: int = 32,
        show_progress_bar: bool = False,  # noqa: ARG002 - interface compatibility
        **_: Any,
    ) -> np.ndarray:
        single = isinstance(inputs, str) or not isinstance(inputs, (list, tuple))
        items = [inputs] if single else list(inputs)
        if not items:
            return np.empty((0, self.get_sentence_embedding_dimension()), dtype=np.float32)

        chunk_size = max(batch_size, 1)
        chunks = [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]
        outputs = [self._encode_batch(chunk) for chunk in chunks]
        matrix = np.concatenate(outputs, axis=0)
        return matrix[0] if single else matrix

    def _encode_batch(self, items: list[Any]) -> np.ndarray:
        import torch

        if all(isinstance(item, str) for item in items):
            encoded = self.processor(
                text=items,
                # Fixed length is required even for a one-item batch.
                padding="max_length",
                max_length=self.max_text_tokens,
                truncation=True,
                return_tensors="pt",
            )
            feature_method = self.model.get_text_features
        else:
            encoded = self.processor(images=items, return_tensors="pt")
            feature_method = self.model.get_image_features

        encoded = {key: value.to(self.device) for key, value in encoded.items()}
        if next(self.model.parameters()).dtype == torch.float16:
            encoded = {
                key: (value.half() if value.is_floating_point() else value)
                for key, value in encoded.items()
            }
        with torch.no_grad():
            output = feature_method(**encoded)
        # Transformers 5.x returns a model output object instead of a tensor.
        tensor = getattr(output, "pooler_output", output)
        return tensor.float().cpu().numpy().astype(np.float32)


def load_encoder(
    model_name: str, device: str = "cpu", half: bool = False
) -> EmbeddingEncoder:
    """Load the adapter for the requested checkpoint family."""
    if encoder_family(model_name) is EncoderFamily.SIGLIP:
        encoder = SiglipEncoder(model_name, device=device)
    else:
        from sentence_transformers import SentenceTransformer

        encoder = SentenceTransformer(model_name, device=device)
    if half and device == "cuda":
        encoder.half()
    return encoder


# ── One half of a checkpoint ────────────────────────────────────────────────
#
# Search encodes a typed query with the text tower and a query image with the
# image tower; it never needs both at once. Loading one tower takes a third to
# two thirds of the memory of the whole model (CLIP ViT-L/14: 0.7 GB for text,
# 1.5 GB for images, 1.9 GB for both), and gives the very same vectors.

TEXT = "text"
IMAGE = "image"

# Which tower each weight of a checkpoint belongs to, by name prefix.
_TOWER_PREFIXES = {
    TEXT: ("text_model.", "text_projection."),
    IMAGE: ("vision_model.", "visual_projection."),
}


@functools.lru_cache(maxsize=16)
def _clip_folder(model_name: str) -> str | None:
    """The subfolder holding the Hugging Face CLIP model of a Sentence Transformers checkpoint.

    None when the checkpoint is not a single CLIP model (a multilingual text
    encoder paired with a CLIP image one, say): those load whole.
    """
    import json

    from huggingface_hub import hf_hub_download

    modules = None
    for local in (True, False):  # the cached copy first: no request per server start
        try:
            path = hf_hub_download(model_name, "modules.json", local_files_only=local)
            modules = json.loads(Path(path).read_text())
            break
        except Exception:  # noqa: BLE001 - not cached, not a Sentence Transformers checkpoint, offline
            continue
    if not isinstance(modules, list):
        return None
    if len(modules) != 1 or not str(modules[0].get("type", "")).endswith("CLIPModel"):
        return None
    return str(modules[0].get("path") or "")


def splits_into_towers(model_name: str) -> bool:
    """Whether ``load_tower`` can load this checkpoint one tower at a time."""
    if encoder_family(model_name) is EncoderFamily.SIGLIP:
        return True
    return _clip_folder(model_name) is not None


def _checkpoint(model_name: str) -> tuple[str, dict[str, str]]:
    if encoder_family(model_name) is EncoderFamily.SIGLIP:
        return model_name, {}
    folder = _clip_folder(model_name)
    return model_name, ({"subfolder": folder} if folder else {})


def _revision(model_name: str) -> str:
    """Which version of the checkpoint the local copy is; "" if unknown."""
    from huggingface_hub import try_to_load_from_cache

    path = try_to_load_from_cache(_checkpoint(model_name)[0], "config.json")
    return Path(path).parent.name if isinstance(path, str) else ""


def tower_bytes(model_name: str, tower: str) -> int | None:
    """Bytes of one tower's weights, read from the checkpoint's header; None if unknown."""
    import json
    import struct

    from huggingface_hub import try_to_load_from_cache

    name, kwargs = _checkpoint(model_name)
    folder = kwargs.get("subfolder")
    path = try_to_load_from_cache(name, f"{folder}/model.safetensors" if folder else "model.safetensors")
    if not isinstance(path, str):
        return None
    try:
        with open(path, "rb") as handle:
            (size,) = struct.unpack("<Q", handle.read(8))
            header = json.loads(handle.read(size))
    except (OSError, ValueError, struct.error):
        return None
    prefixes = _TOWER_PREFIXES[tower]
    return sum(
        int(entry["data_offsets"][1]) - int(entry["data_offsets"][0])
        for key, entry in header.items()
        if key != "__metadata__" and key.startswith(prefixes)
    )


class TowerEncoder:
    """The text or the image tower of a CLIP or SigLIP checkpoint, alone.

    ``encode`` behaves as the whole model's does for its kind of input (one
    item gives a vector, a list a matrix) and returns the same vectors.
    """

    def __init__(self, model_name: str, tower: str, device: str = "cpu"):
        if tower not in (TEXT, IMAGE):
            raise ValueError(f"unknown tower: {tower}")
        name, kwargs = _checkpoint(model_name)
        try:
            # From the local copy first. Otherwise every load asks the Hub
            # whether each file changed: a second or more on the server,
            # paid by the search that is waiting for the tower.
            self._load(model_name, name, tower, device, {**kwargs, "local_files_only": True})
        except OSError:
            # Not downloaded yet, or only in part.
            self._load(model_name, name, tower, device, kwargs)

    def _load(self, model_name: str, name: str, tower: str, device: str, kwargs: dict[str, Any]) -> None:
        import transformers
        from transformers import AutoConfig, AutoProcessor

        config = AutoConfig.from_pretrained(name, **kwargs)
        family = config.model_type
        self.model_name = model_name
        self.tower = tower
        self.device = device
        self._clip = family == "clip"
        sub = config.text_config if tower == TEXT else config.vision_config
        part = "Text" if tower == TEXT else "Vision"
        if self._clip:
            # The tower alone would get the default projection width otherwise.
            sub.projection_dim = config.projection_dim
            cls = getattr(transformers, f"CLIP{part}ModelWithProjection")
        else:
            prefix = {"siglip": "Siglip", "siglip2": "Siglip2"}[family]
            cls = getattr(transformers, f"{prefix}{part}Model")
        self.processor = AutoProcessor.from_pretrained(name, **kwargs)
        self.tokenizer = getattr(self.processor, "tokenizer", None)
        verbosity = transformers.logging.get_verbosity()
        # The other tower's weights are in the file on purpose: no load report about them.
        transformers.logging.set_verbosity_error()
        try:
            self.model = cls.from_pretrained(name, config=sub, **kwargs).to(device).eval()
        finally:
            transformers.logging.set_verbosity(verbosity)
        self.max_text_tokens = int(getattr(config.text_config, "max_position_embeddings", 0) or 0) or (
            _FALLBACK_TEXT_TOKENS if self._clip else 64
        )
        self._dimension = int(config.projection_dim if self._clip else config.text_config.hidden_size)
        self._encode_ids: Any = None

    def run_fastest_here(self, choose: str) -> bool:
        """Move a SigLIP text tower on the CPU to the runtime measured faster on this machine.

        ``choose``: the "module:function" that picks it, as
        core/ai/text_encoder_runtime's ``faster_text_encoder`` does.

        True when it left torch. The vectors are
        the same up to float32 rounding. The first call on a machine exports
        the encoder and times both ways; the later ones only open the file.
        """
        if self._clip or self.tower != TEXT or self.device != "cpu" or self._encode_ids is not None:
            return self._encode_ids is not None
        import importlib

        module, _, function = choose.partition(":")
        faster_text_encoder = getattr(importlib.import_module(module), function)

        sample = self._text_inputs(["bom dia"])
        if set(sample) == {"input_ids"}:
            self._encode_ids = faster_text_encoder(
                self.model, self.model_name, _revision(self.model_name), sample["input_ids"]
            )
        return self._encode_ids is not None

    def half(self) -> TowerEncoder:
        self.model = self.model.half()
        return self

    def get_sentence_embedding_dimension(self) -> int:
        return self._dimension

    def encode(self, inputs: Any, batch_size: int = 32, show_progress_bar: bool = False, **_: Any) -> np.ndarray:  # noqa: ARG002
        single = isinstance(inputs, str) or not isinstance(inputs, (list, tuple))
        items = [inputs] if single else list(inputs)
        if not items:
            return np.empty((0, self._dimension), dtype=np.float32)
        size = max(batch_size, 1)
        matrix = np.concatenate([self._encode_batch(items[i : i + size]) for i in range(0, len(items), size)])
        return matrix[0] if single else matrix

    def _text_inputs(self, texts: list[str]) -> dict[str, Any]:
        return dict(self.processor(
            text=texts,
            # SigLIP needs fixed-length text, CLIP pads to the longest item.
            padding=True if self._clip else "max_length",
            max_length=self.max_text_tokens,
            truncation=True,
            return_tensors="pt",
        ))

    def _encode_batch(self, items: list[Any]) -> np.ndarray:
        import torch

        texts = all(isinstance(item, str) for item in items)
        if texts != (self.tower == TEXT):
            raise ValueError(f"the {self.tower} tower cannot encode this input")
        if texts:
            encoded = self._text_inputs(items)
            if self._encode_ids is not None:
                return self._encode_ids(encoded["input_ids"]).astype(np.float32)
        else:
            encoded = self.processor(images=items, return_tensors="pt")
        encoded = {key: value.to(self.device) for key, value in encoded.items()}
        if next(self.model.parameters()).dtype == torch.float16:
            encoded = {key: (value.half() if value.is_floating_point() else value) for key, value in encoded.items()}
        with torch.no_grad():
            output = self.model(**encoded)
        if self._clip:
            tensor = output.text_embeds if self.tower == TEXT else output.image_embeds
        else:
            tensor = output.pooler_output
        return tensor.float().cpu().numpy().astype(np.float32)


def load_tower(model_name: str, tower: str, device: str = "cpu", half: bool = False) -> EmbeddingEncoder:
    """One tower of the checkpoint, or the whole model when it does not split."""
    if not splits_into_towers(model_name):
        return load_encoder(model_name, device=device, half=half)
    encoder = TowerEncoder(model_name, tower, device=device)
    if half and device == "cuda":
        encoder.half()
    return encoder
