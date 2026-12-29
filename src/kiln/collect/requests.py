"""Crucible's `GET /v1/requests`, as the snapshot that collect/kv_pool.py reads.

It stands in for the kv-pool page of a model without a unified KV pool. It lists each request that the server
accepted and did not finish, with counts only. Crucible writes one access line to the journal for each read.

What differs from the kv-pool page:
- It has no time of its own, so a snapshot carries the time it was read.
- It has no pool sizes, so a snapshot has none either.
- A queued request is listed too. It is left out until it has a slot, but one that waits for a slot again in the
  middle of its answer stays.
- One entry stands for the whole request: all its choices, both jobs of a closed think turn and a retry. The
  `crucible_turn` line with its number can come before its end (`listed`, KvPoolPoller.on_turn).

`prefill_done` is not read: the journal's crucible_prefill lines give the same count with its time.
"""
from __future__ import annotations

PATH = "/v1/requests"


def _int(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _item(entry) -> dict | None:
    if not isinstance(entry, dict):
        return None
    n, tokens, age_ms = (_int(entry.get(k)) for k in ("id", "completion_tokens", "age_ms"))
    if n is None or tokens is None or (entry.get("state") == "queued" and tokens <= 0):
        return None
    return {"id": f"req-{n}", "state": entry.get("state"), "prompt_tokens": entry.get("prompt_tokens"),
            "generated_tokens": max(0, tokens),  # Crucible can take tokens off before it adds them
            "age_s": max(0, age_ms or 0) / 1000}


def snapshot(answer, read_at: float) -> dict | None:
    """The page in the shape of a kv-pool snapshot, or None when it is not a list of requests."""
    entries = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(entries, list):
        return None
    return {"supported": True, "listed": True, "timestamp_s": read_at,
            "sessions": {"items": [it for it in map(_item, entries) if it]}}
