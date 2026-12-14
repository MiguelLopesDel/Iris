"""A tower is loaded from the local copy of the checkpoint, and from the Hub only when that is missing."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.ai import embedding_models
from core.ai.embedding_models import TEXT, TowerEncoder


@pytest.fixture
def hub(monkeypatch):
    """transformers' loaders, recording each call's local_files_only; missing files raise OSError."""
    from transformers import AutoConfig, AutoProcessor, Siglip2TextModel

    state = {"cached": True, "calls": []}

    def loader(kind, result):
        def from_pretrained(_name, **kwargs):
            local = kwargs.get("local_files_only", False)
            state["calls"].append((kind, local))
            if local and not state["cached"]:
                raise OSError(f"{kind} is not in the local cache")
            return result

        return from_pretrained

    config = SimpleNamespace(
        model_type="siglip2",
        text_config=SimpleNamespace(hidden_size=8, max_position_embeddings=64),
        vision_config=SimpleNamespace(),
    )
    model = SimpleNamespace(to=lambda _device: SimpleNamespace(eval=lambda: "model"))
    # On the classes, not the module: transformers imports lazily and puts its
    # own names back on the module.
    monkeypatch.setattr(AutoConfig, "from_pretrained", loader("config", config))
    monkeypatch.setattr(AutoProcessor, "from_pretrained", loader("processor", SimpleNamespace(tokenizer=None)))
    monkeypatch.setattr(Siglip2TextModel, "from_pretrained", loader("weights", model))
    monkeypatch.setattr(embedding_models, "_checkpoint", lambda name: (name, {}))
    return state


def test_a_downloaded_checkpoint_is_loaded_without_asking_the_hub(hub):
    TowerEncoder("google/siglip2-base-patch16-224", TEXT)
    assert hub["calls"] == [("config", True), ("processor", True), ("weights", True)]


def test_a_checkpoint_not_downloaded_yet_is_fetched_from_the_hub(hub):
    hub["cached"] = False
    encoder = TowerEncoder("google/siglip2-base-patch16-224", TEXT)
    assert hub["calls"] == [("config", True), ("config", False), ("processor", False), ("weights", False)]
    assert encoder.get_sentence_embedding_dimension() == 8
