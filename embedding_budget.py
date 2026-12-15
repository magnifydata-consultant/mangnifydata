"""
embedding_budget.py -- token-aware batching + truncation for every embedding call.

OpenAI embedding limits (all embedding models): 8,192 tokens PER INPUT,
300,000 tokens summed per REQUEST, 2,048 inputs per request. The first is
not fixable by smaller batches -- an oversized input fails alone too -- so
it is handled by truncation (logged, never silent); the second by packing
batches against a token budget.

Token counting uses tiktoken (cl100k_base, the text-embedding-3 encoding)
when it can load. tiktoken downloads its encoding file on first use, which
fails in a network-restricted container; in that case we fall back to a
deliberately CONSERVATIVE estimate (chars / 2) so limits are still respected,
at the cost of truncating somewhat earlier than necessary. Pre-cache the
encoding at image build time (TIKTOKEN_CACHE_DIR) to avoid the fallback.

Pure module: no DB, no network calls of its own. Used by run_embeddings.py
for every object kind, not just facts.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Hashable, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

MAX_INPUT_TOKENS = 8000          # hard limit 8,192; margin for estimate error
MAX_REQUEST_TOKENS = 250_000     # hard limit 300,000; margin
MAX_INPUTS_PER_REQUEST = 100     # existing BATCH_SIZE; API allows 2,048
FALLBACK_CHARS_PER_TOKEN = 2.0   # conservative (English ~4, XML/digits ~2.5-3)
TRUNCATION_MARKER = " [truncated]"

_encoder = None
_encoder_state = "unloaded"      # unloaded | tiktoken | fallback


def _get_encoder():
    global _encoder, _encoder_state
    if _encoder_state == "unloaded":
        try:
            import tiktoken
            _encoder = tiktoken.get_encoding("cl100k_base")
            _encoder_state = "tiktoken"
        except Exception as ex:  # ImportError, or network failure fetching the file
            log.warning("tiktoken unavailable (%s: %s); using conservative "
                        "chars/%.1f token estimate", type(ex).__name__,
                        str(ex)[:120], FALLBACK_CHARS_PER_TOKEN)
            _encoder, _encoder_state = None, "fallback"
    return _encoder


def counting_method() -> str:
    _get_encoder()
    return _encoder_state


def count_tokens(text: str) -> int:
    enc = _get_encoder()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    return int(len(text) / FALLBACK_CHARS_PER_TOKEN) + 1


def truncate_to_tokens(text: str, max_tokens: int = MAX_INPUT_TOKENS) -> Tuple[str, bool]:
    """Return (text, was_truncated). Never returns an empty string for non-empty input."""
    if count_tokens(text) <= max_tokens:
        return text, False
    enc = _get_encoder()
    room = max_tokens - count_tokens(TRUNCATION_MARKER)
    if enc is not None:
        cut = enc.decode(enc.encode(text, disallowed_special=())[:room])
    else:
        cut = text[: int(room * FALLBACK_CHARS_PER_TOKEN)]
    return cut + TRUNCATION_MARKER, True


@dataclass
class BatchPlan:
    batches: List[List[Tuple[Hashable, str]]] = field(default_factory=list)
    truncated: List[Tuple[Hashable, int]] = field(default_factory=list)  # (id, original tokens)
    skipped_empty: List[Hashable] = field(default_factory=list)
    total_tokens: int = 0
    method: str = ""

    def summary(self) -> str:
        n = sum(len(b) for b in self.batches)
        return (f"{n} input(s) in {len(self.batches)} request(s), ~{self.total_tokens} tokens "
                f"[{self.method}]; truncated={len(self.truncated)}, "
                f"skipped_empty={len(self.skipped_empty)}")


def plan_batches(items: Sequence[Tuple[Hashable, str]],
                 max_inputs: int = MAX_INPUTS_PER_REQUEST,
                 max_request_tokens: int = MAX_REQUEST_TOKENS,
                 max_input_tokens: int = MAX_INPUT_TOKENS,
                 label: Optional[Callable[[Hashable], str]] = None) -> BatchPlan:
    """Pack (id, text) pairs into requests within all three API limits.

    Order is preserved. Empty/whitespace text is skipped (the API rejects it)
    and reported. Oversized inputs are truncated with a WARNING naming the id.
    """
    plan = BatchPlan(method=counting_method())
    cur: List[Tuple[Hashable, str]] = []
    cur_tokens = 0
    for obj_id, text in items:
        if text is None or not str(text).strip():
            plan.skipped_empty.append(obj_id)
            log.warning("embedding skipped: %s has empty text", label(obj_id) if label else obj_id)
            continue
        text = str(text)
        n = count_tokens(text)
        if n > max_input_tokens:
            text, _ = truncate_to_tokens(text, max_input_tokens)
            plan.truncated.append((obj_id, n))
            log.warning("embedding input truncated: %s was ~%d tokens (limit %d)",
                        label(obj_id) if label else obj_id, n, max_input_tokens)
            n = count_tokens(text)
        if cur and (len(cur) >= max_inputs or cur_tokens + n > max_request_tokens):
            plan.batches.append(cur)
            cur, cur_tokens = [], 0
        cur.append((obj_id, text))
        cur_tokens += n
        plan.total_tokens += n
    if cur:
        plan.batches.append(cur)
    return plan
