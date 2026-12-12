"""Florence-2's text written by a loop of our own, with transformers' ``generate`` behind it.

Most of a caption's time goes to writing it one token at a time, and much of each step is
bookkeeping, not the model: ``generate`` grows two tensors per layer at every token and
reorders them one by one. :class:`FlorenceDecoder` runs the same weights and the same beam
search (the rules come from the model's generation config) with one preallocated cache for
every layer, and an image whose text is done leaves the batch instead of waiting for the
longest. In full precision it writes the tokens ``generate`` writes.

What is left of a step is mostly reading memory, so nothing is read twice: the beams of an
image share one copy of what the encoder made of it (``generate`` keeps one per beam), and
several tasks on the same image can share what the vision tower made of it (``look``).
Nothing is copied that did not change either: when beams swap, only the rows that now
continue another beam have their cache copied, and what the next step needs goes to the GPU
in one transfer that does not wait for it.

It reads the insides of transformers' Florence-2 and BART classes, which an update of the
library may change. :class:`FlorenceGenerator` is the way to use it: the first text of some
length it writes is scored again by the library's own forward pass, and if the two do not
agree, or the loop cannot run at all, every call goes to ``generate``, which is slower and
always right. An out-of-memory error is not such a failure: the caller splits the batch
(core/gpu_batch).

``tests/test_florence_decoder.py`` compares both, token by token, on a tiny random model.

Self-contained (core.* imports none of the project).
"""
from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F

# Most that a step may differ from the library's forward pass (see step_difference) and still
# be rounding. Measured on Florence-2-large: rounding reaches 0.00005 in float32, 0.03 in
# float16 and 0.22 in bfloat16; a step one position off, or with a stale cache, is at 0.12 to
# 17 on a caption. In bfloat16 only a gross error stands out.
STEP_TOLERANCE = {
    torch.float64: 0.01, torch.float32: 0.01, torch.float16: 0.06, torch.bfloat16: 0.4,
}
# A shorter text can agree by chance (a sign with two words): it is checked, and so is the next.
_TELLING_LENGTH = 32
_FIRST_CACHE = 64  # tokens; doubles when full, because a reorder copies the filled part


class UnsupportedModel(Exception):
    """The model's layout or its generation rules are not the ones this loop implements."""


@dataclass(frozen=True)
class SearchRules:
    """What ``generate`` reads from the generation config for a Florence-2 checkpoint."""

    start: int
    eos: int
    pad: int
    forced_bos: int | None
    forced_eos: int
    no_repeat_ngram: int
    length_penalty: float

    @classmethod
    def of(cls, model) -> SearchRules:
        config = model.generation_config
        eos = config.eos_token_id
        if isinstance(eos, (list, tuple)):
            if len(eos) != 1:
                raise UnsupportedModel("more than one end token")
            eos = eos[0]
        if eos is None or config.decoder_start_token_id is None or config.pad_token_id is None:
            raise UnsupportedModel("no start, end or padding token")
        if config.forced_eos_token_id is None:
            raise UnsupportedModel("no forced end: a text could stop half written")
        if getattr(config, "early_stopping", None) is not True:
            raise UnsupportedModel("early_stopping is not True")
        ngram = getattr(config, "no_repeat_ngram_size", None) or 0
        if ngram == 1:
            raise UnsupportedModel("no_repeat_ngram_size of 1")
        for name, neutral in _NEUTRAL.items():
            if getattr(config, name, None) not in (None, neutral):
                raise UnsupportedModel(f"{name} is set")
        penalty = getattr(config, "length_penalty", None)
        return cls(
            start=config.decoder_start_token_id, eos=eos, pad=config.pad_token_id,
            forced_bos=config.forced_bos_token_id, forced_eos=config.forced_eos_token_id,
            no_repeat_ngram=ngram, length_penalty=1.0 if penalty is None else penalty,
        )


# Rules of ``generate`` that Florence-2 does not use and this loop does not implement.
_NEUTRAL = {
    "do_sample": False, "repetition_penalty": 1.0, "encoder_repetition_penalty": 1.0,
    "encoder_no_repeat_ngram_size": 0, "min_length": 0, "min_new_tokens": 0,
    "num_beam_groups": 1, "diversity_penalty": 0.0, "bad_words_ids": None,
    "suppress_tokens": None, "begin_suppress_tokens": None,
    "exponential_decay_length_penalty": None, "guidance_scale": 1.0,
    "sequence_bias": None, "remove_invalid_values": False, "renormalize_logits": False,
}


class FlorenceDecoder:
    """Beam search over Florence-2's own weights. ``vision_batch`` images are encoded at a
    time: the vision tower needs the most memory per image, and is no faster with more."""

    def __init__(self, model, vision_batch: int = 2) -> None:
        self.model = model
        self.vision_batch = vision_batch
        self.rules = SearchRules.of(model)
        text = model.config.text_config
        decoder = model.model.language_model.decoder
        self.embed = decoder.embed_tokens
        self.positions = decoder.embed_positions
        self.norm = decoder.layernorm_embedding
        self.layers = decoder.layers
        self.heads = text.decoder_attention_heads
        self.head_size = text.d_model // self.heads
        # Queries, keys and values of a layer's self-attention in one product.
        self._joined = []
        for layer in self.layers:
            parts = (layer.self_attn.q_proj, layer.self_attn.k_proj, layer.self_attn.v_proj)
            self._joined.append((
                torch.cat([p.weight for p in parts]).detach(),
                torch.cat([p.bias for p in parts]).detach(),
            ))

    @torch.inference_mode()
    def look(self, pixel_values: torch.Tensor) -> torch.Tensor:
        """What the vision tower makes of each image. It does not depend on the task."""
        return torch.cat([
            self.model.model.get_image_features(part).pooler_output
            for part in pixel_values.split(self.vision_batch)
        ])

    def _encode(
        self, input_ids: torch.Tensor, pixel_values: torch.Tensor,
        features: torch.Tensor | None = None,
    ) -> torch.Tensor:
        inner = self.model.model
        if features is None:
            features = self.look(pixel_values)
        embeds = self.model.get_input_embeddings()(input_ids)
        places = (input_ids == self.model.config.image_token_id)[..., None]
        embeds = embeds.masked_scatter(places, features.to(embeds.dtype))
        return inner.language_model.encoder(inputs_embeds=embeds).last_hidden_state

    def _encoder_keys(self, hidden: torch.Tensor) -> torch.Tensor:
        """Keys and values of the encoder's output: (2 * layers, images, heads, length, size)."""
        rows, length, _ = hidden.shape
        return torch.stack([
            project(hidden).view(rows, length, self.heads, self.head_size).transpose(1, 2)
            for layer in self.layers
            for project in (layer.encoder_attn.k_proj, layer.encoder_attn.v_proj)
        ])

    def _step(
        self, tokens: torch.Tensor, position: int, cache: torch.Tensor, encoder: torch.Tensor
    ) -> torch.Tensor:
        """Logits after one more token per row; its keys and values go into ``cache``.

        Every image of ``encoder`` has the same number of rows, its beams, one after another.
        """
        rows, images = tokens.shape[0], encoder.shape[1]
        # The position's row of the table, read in place: the same values as looking it up,
        # without sending the position to the GPU and waiting for it at every token.
        place = position + self.positions.offset
        x = self.norm(self.embed(tokens) + self.positions.weight[place : place + 1])
        for i, layer in enumerate(self.layers):
            joined = F.linear(x, *self._joined[i]).view(rows, 1, 3, self.heads, self.head_size)
            q, k, v = joined.permute(2, 0, 3, 1, 4).unbind(0)
            cache[2 * i, :, :, position] = k[:, :, 0]
            cache[2 * i + 1, :, :, position] = v[:, :, 0]
            filled = cache[2 * i : 2 * i + 2, :, :, : position + 1]
            seen = F.scaled_dot_product_attention(q, filled[0], filled[1])
            seen = layer.self_attn.out_proj(seen.transpose(1, 2).reshape(rows, 1, -1))
            x = layer.self_attn_layer_norm(x + seen)
            # An image's beams are the queries of one attention: its keys are read once.
            q = layer.encoder_attn.q_proj(x).view(images, -1, self.heads, self.head_size)
            seen = F.scaled_dot_product_attention(
                q.transpose(1, 2), encoder[2 * i], encoder[2 * i + 1]
            )
            seen = layer.encoder_attn.out_proj(seen.transpose(1, 2).reshape(rows, 1, -1))
            x = layer.encoder_attn_layer_norm(x + seen)
            x = layer.final_layer_norm(x + layer.fc2(layer.activation_fn(layer.fc1(x))))
        return self.model.lm_head(x[:, 0])

    def _new_cache(self, rows: int, like: torch.Tensor, length: int) -> torch.Tensor:
        return torch.zeros(
            (2 * len(self.layers), rows, self.heads, length, self.head_size),
            dtype=like.dtype, device=like.device,
        )

    def _scores(self, logits: torch.Tensor, written: torch.Tensor, limit: int) -> torch.Tensor:
        """Log-probabilities of the next token under the rules of the generation config."""
        scores = torch.log_softmax(logits.float(), -1)
        rules, length = self.rules, written.shape[1]
        forced = rules.forced_bos if length == 1 else None
        if length == limit:
            forced = rules.forced_eos
        if forced is not None:
            scores = torch.full_like(scores, float("-inf"))
            scores[:, forced] = 0
        elif rules.no_repeat_ngram and length >= rules.no_repeat_ngram:
            # Wherever the last n - 1 tokens were already written, what followed is banned.
            size = rules.no_repeat_ngram
            runs = written.unfold(1, size, 1)
            same = (runs[:, :, :-1] == written[:, None, -(size - 1):]).all(-1)
            nothing = scores.shape[1]  # a spare column takes the writes of the other places
            spare = torch.cat([scores, scores[:, :1]], 1)
            banned = torch.where(same, runs[:, :, -1], nothing)
            scores = spare.scatter_(1, banned, float("-inf"))[:, :-1]
        return scores

    @torch.inference_mode()
    def generate(
        self, input_ids: torch.Tensor, pixel_values: torch.Tensor,
        max_new_tokens: int = 512, num_beams: int = 3, features: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """The best text of each image, one row per image, padded: what ``generate`` returns.

        Every prompt in the call must have the same length (the same task). ``features`` is
        what :meth:`look` gave for these images, when it was already asked.
        """
        rules, beams, images = self.rules, num_beams, len(pixel_values)
        encoder = self._encoder_keys(self._encode(input_ids, pixel_values, features))
        device = encoder.device
        # Page-locked host memory is a CUDA feature: only there are the per-step copies pinned
        # and non-blocking; on the CPU they are plain tensors and plain copies.
        pinned = device.type == "cuda"
        room = _FIRST_CACHE
        cache = self._new_cache(images * beams, encoder, room)
        written = torch.full((images * beams, max_new_tokens + 1), rules.start, device=device)
        # The beams of an image start equal: only the first one counts.
        totals = torch.tensor([0.0] + [-1e9] * (beams - 1), device=device).repeat(images)
        finished: list[list[tuple[float, torch.Tensor]]] = [[] for _ in range(images)]
        live = list(range(images))  # the images that rows b * beams ... belong to, in order
        tokens = written[:, :1]
        for length in range(1, max_new_tokens + 1):  # tokens written so far, start included
            if length > room:
                larger = self._new_cache(cache.shape[1], encoder, 2 * room)
                larger[:, :, :, :room] = cache
                cache, room = larger, 2 * room
            logits = self._step(tokens, length - 1, cache, encoder)
            scores = self._scores(logits, written[:, :length], max_new_tokens)
            vocabulary = scores.shape[1]
            best, where = (scores + totals[:, None]).view(len(live), -1).topk(2 * beams, dim=1)
            # One transfer: each one waits for the GPU.
            ranked = torch.cat([best.double(), where.double()], 1).tolist()
            rows, chosen, sums, still = [], [], [], []
            for first, image in enumerate(live):
                kept = []
                for rank in range(2 * beams):
                    total = ranked[first][rank]
                    beam, token = divmod(int(ranked[first][2 * beams + rank]), vocabulary)
                    row = first * beams + beam
                    if token == rules.eos:
                        if rank < beams:
                            # A view of ``written``, not a copy: it is right only because the
                            # columns it covers are never written again (each step writes the
                            # next column, and a reorder makes a new tensor). A change that
                            # writes those columns in place again must copy here instead, or
                            # finished texts change silently. The end token is added at the end.
                            finished[image].append(
                                (total / length**rules.length_penalty, written[row, :length])
                            )
                    elif len(kept) < beams:
                        kept.append((row, token, total))
                if len(finished[image]) < beams:
                    still.append(image)
                    rows += [k[0] for k in kept]
                    chosen += [k[1] for k in kept]
                    sums += [k[2] for k in kept]
            if not still:
                break
            # Everything the GPU needs for the next step goes in one copy that does not wait:
            # rows, the tokens chosen, the rows to move, the images kept; and the sums.
            moved = [i for i, row in enumerate(rows) if row != i]
            places = [live.index(image) for image in still] if len(still) < len(live) else []
            sent = torch.tensor(rows + chosen + moved + places, pin_memory=pinned).to(
                device, non_blocking=pinned
            )
            totals = torch.tensor(sums, dtype=torch.float64, pin_memory=pinned).to(
                device, non_blocking=pinned
            ).float()
            count = len(rows)
            order, tokens = sent[:count], sent[count : 2 * count, None]
            target = sent[2 * count : 2 * count + len(moved)]
            if moved:
                written = written[order]
                if places:
                    encoder = encoder.index_select(1, sent[2 * count + len(moved) :])
                    kept = torch.empty(
                        (cache.shape[0], len(rows), *cache.shape[2:]),
                        dtype=cache.dtype, device=device,
                    )
                    kept[:, :, :, :length] = cache[:, order, :, :length]
                    cache = kept
                else:
                    # Only the rows that now continue another beam are copied; a beam that
                    # kept its row keeps its cache where it is.
                    cache[:, target, :, :length] = cache[:, order[target], :, :length]
            elif places:  # the images that left were the last ones
                encoder = encoder.index_select(1, sent[2 * count :])
                written, cache = written[:count], cache[:, :count]
            live = still
            written[:, length : length + 1] = tokens
        end = written.new_tensor([rules.eos])
        texts = [torch.cat([max(found, key=lambda one: one[0])[1], end]) for found in finished]
        return torch.nn.utils.rnn.pad_sequence(texts, batch_first=True, padding_value=rules.pad)

    @torch.inference_mode()
    def step_difference(
        self, input_ids: torch.Tensor, pixel_values: torch.Tensor, text: torch.Tensor
    ) -> float:
        """How far this loop's steps are from the library's forward pass on one ``text``.

        Both read the same tokens, so rounding cannot send them down different texts. The
        difference of a step is the mean over the whole vocabulary of its log-probabilities'
        (the token written is often near certain, and a wrong step can still agree on it);
        the result is the worst step's.
        """
        given = text[: int((text != self.rules.pad).nonzero().max())]
        library = self.model(
            input_ids=input_ids, pixel_values=pixel_values, decoder_input_ids=given[None],
            use_cache=False,
        ).logits[0]
        encoder = self._encoder_keys(self._encode(input_ids, pixel_values))
        cache = self._new_cache(1, encoder, len(given))
        worst = torch.zeros((), dtype=torch.double, device=encoder.device)
        for i in range(len(given)):
            ours = self._step(given[i : i + 1][None], i, cache, encoder)[0]
            difference = (
                torch.log_softmax(ours.double(), -1) - torch.log_softmax(library[i].double(), -1)
            ).abs().mean()
            worst = torch.maximum(worst, difference)
        return float(worst)


class FlorenceGenerator:
    """``generate`` for Florence-2: the fast loop while it agrees with transformers, or else
    transformers itself."""

    def __init__(self, model) -> None:
        self.model = model
        self.why_library: str | None = None  # why the fast loop is not in use
        self._decoder: FlorenceDecoder | None = None
        self._checked = False
        try:
            self._decoder = FlorenceDecoder(model)
        except Exception as exc:  # a library that moved what the loop reads
            self._give_up(exc)

    def look(self, pixel_values: torch.Tensor) -> torch.Tensor | None:
        """What the vision tower makes of each image, to hand to :meth:`generate` for every
        task on it; None when ``generate`` is the library's, which looks by itself."""
        if self._decoder is None:
            return None
        try:
            return self._decoder.look(pixel_values)
        except Exception as exc:
            if isinstance(exc, torch.OutOfMemoryError):
                raise
            self._give_up(exc)
            return None

    def generate(
        self, input_ids: torch.Tensor, pixel_values: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        max_new_tokens: int = 512, num_beams: int = 3, features: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """Token ids, one row per image. Out-of-memory errors are the caller's."""
        padded = attention_mask is not None and not bool(attention_mask.all())
        if self._decoder is not None and not padded:
            try:
                texts = self._decoder.generate(
                    input_ids, pixel_values, max_new_tokens=max_new_tokens,
                    num_beams=num_beams, features=features,
                )
                if not self._checked:
                    self._check(input_ids[:1], pixel_values[:1], texts[0])
                return texts
            except Exception as exc:
                if isinstance(exc, torch.OutOfMemoryError):
                    raise
                self._give_up(exc)
        return self.model.generate(
            input_ids=input_ids, pixel_values=pixel_values, attention_mask=attention_mask,
            max_new_tokens=max_new_tokens, num_beams=num_beams, do_sample=False,
        )

    def _check(self, input_ids, pixel_values, text) -> None:
        difference = self._decoder.step_difference(input_ids, pixel_values, text)
        if not difference <= STEP_TOLERANCE.get(self.model.dtype, 0.01):  # NaN fails too
            raise UnsupportedModel(f"its steps differ from the library's by {difference:.3g}")
        self._checked = int((text != self._decoder.rules.pad).sum()) >= _TELLING_LENGTH

    def _give_up(self, exc: BaseException) -> None:
        self._decoder = None
        self.why_library = f"{type(exc).__name__}: {exc}"
        print(f"  ! Florence: laço rápido desligado, usando o generate ({self.why_library})")
