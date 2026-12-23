"""Gufo's `GET /slots`, as the snapshot that collect/kv_pool.py reads.

The page lists each session of the engine: the running request's number (`id_task`), its prompt, cached and
processed tokens, its generated tokens, timings and draft counts. It holds no prompt text (`prompt` is always
empty), and Gufo writes no log line for it.

Three things differ from Crucible's kv-pool page:
- It has no time of its own, so a snapshot carries the time it was read.
- It gives the cached part of a prompt and the prefill progress, which Crucible writes to the journal.
- Its number is not the one in the journal (`request=r12` counts every HTTP request), so a completion line finds
  its stream by its token counts (KvPoolPoller.on_finished). A request that waits for a session is not listed.
"""
from __future__ import annotations

PATH = "/slots"


def _count(v) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _seconds(v) -> float:
    return v / 1000 if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0.0


def _item(slot: dict) -> dict | None:
    n, tokens = slot.get("id_task"), slot.get("next_token")
    token = tokens[0] if isinstance(tokens, list) and tokens else None
    decoded = token.get("n_decoded") if isinstance(token, dict) else None
    if slot.get("is_processing") is not True or not isinstance(n, int) or isinstance(n, bool) or n < 0 \
            or not isinstance(decoded, int) or isinstance(decoded, bool) or decoded < 0:
        return None
    prompt, cached = _count(slot.get("n_prompt_tokens")), _count(slot.get("n_prompt_tokens_cache"))
    prefill_s, decode_s = _seconds(slot.get("prompt_ms")), _seconds(slot.get("predicted_ms"))
    return {"id": f"req-{n}", "state": "decode" if decoded else "prefill", "generated_tokens": decoded,
            "prompt_tokens": prompt, "age_s": prefill_s + decode_s, "decode_s": decode_s,
            "prefill": {"done": min(prompt, cached + _count(slot.get("n_prompt_tokens_processed"))), "total": prompt,
                        "cached": min(prompt, cached), "elapsed_s": prefill_s},
            "drafts": (_count(slot.get("draft_proposed")), _count(slot.get("draft_accepted")))}


def snapshot(answer, read_at: float) -> dict | None:
    """The page in the shape of a kv-pool snapshot, or None when it is not a list of sessions."""
    if not isinstance(answer, list) or not answer or not all(isinstance(s, dict) for s in answer):
        return None
    items = [it for it in map(_item, answer) if it]
    return {"supported": True, "timestamp_s": read_at, "sessions": {"items": items},
            "tokens": {"active_tokens": sum(it["prompt_tokens"] + it["generated_tokens"] for it in items),
                       "total_tokens": sum(_count(s.get("n_ctx")) for s in answer) or None}}
