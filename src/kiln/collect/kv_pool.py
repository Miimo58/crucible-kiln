"""Live requests of an external engine, from Crucible's `GET /v1/crucible/kv-pool` or Gufo's `GET /slots`.

No gateway stands before an external engine (engines/external.py), so nothing sends the live events that
live/rates.py counts. Crucible's kv-pool snapshot lists its running requests with their generated tokens.
KvPoolPoller reads it once a second and sends LiveState the same events the gateway would: req.start,
req.first_token, req.tokens and req.end. New tokens are spread over the time between two snapshots.

A snapshot names a request `req-<n>`, and the journal lines carry the same number, so a progress line goes to
its stream by number. Numbers restart from 1 with the container: a stream's id holds the container's id, and a
line older than the container is left out.

Never counted twice:
- A request already running at the first snapshot starts from its present count (Kiln restarted).
- So does one resumed after a pause: Crucible gives it a new number and counts its earlier tokens again.
- A request whose turn line arrived does not come back from a snapshot taken before its end.

Gufo's page becomes a snapshot of the same shape in collect/slots.py, which lists what differs. A Crucible model
without a pool answers `supported: false`: only then the poller also reads `GET /v1/requests` (collect/requests.py).
"""
from __future__ import annotations

import asyncio
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

import aiohttp

from kiln.collect import requests, slots
from kiln.engines.external import ExternalRuntime
from kiln.live.rates import LiveState

PATH = "/v1/crucible/kv-pool"
PATHS = {"gufo": slots.PATH}  # by engine; any other is asked for PATH
POLL_S = 1.0
TIMEOUT_S = 2.0
KEEP = 4096  # finished request numbers kept: a late snapshot or line names a recent one
KEEP_REPORTS = 64  # requests whose progress lines wait for a snapshot that shows them
ALIVE_S = 10.0  # an answer this recent shows that the engine runs
MIN_SPAN_S = 0.05  # a shorter interval gives no rate
REQ_ID = re.compile(r"req-([0-9]{1,18})")


def _count(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


@dataclass(frozen=True)
class PoolFigures:
    """The pool's sizes in the latest snapshot. None: the engine did not say."""
    container_id: str
    ts: float
    allocated_bytes: int | None  # GPU memory of the pool's segments
    active_tokens: int | None  # positions of running requests; cached ones can be evicted at any time
    total_tokens: int | None


@dataclass
class _Request:
    rid: str
    total: int  # tokens counted so far
    at: float  # up to this time
    first: float | None = None  # its first token
    prefill_end: float | None = None  # when its last prefill report was written
    started: float = 0.0
    prompt: int | None = None  # its prompt tokens


def _items(snapshot: dict) -> dict[int, dict]:
    """The running requests by number. An item without a number or a token count is left out."""
    items = _dict(snapshot.get("sessions")).get("items")
    out = {}
    for it in items if isinstance(items, list) else ():
        m = REQ_ID.fullmatch(it["id"]) if isinstance(it, dict) and isinstance(it.get("id"), str) else None
        if m and _count(it.get("generated_tokens")) is not None:
            out[int(m[1])] = it
    return out


class KvPoolPoller:
    def __init__(self, ready: Callable[[], ExternalRuntime | None], runtime: Callable[[], ExternalRuntime | None],
                 live: LiveState, describe: Callable[[str], dict], clock=time.time,
                 engine: Callable[[str], str] = lambda profile: "crucible"):
        # ready(): the container to read, None while no engine is ready. runtime(): the container, ready or not.
        # describe(profile): the client and model that its streams show. engine(profile): which page to read.
        self.ready, self.runtime, self.live, self.describe, self.clock = ready, runtime, live, describe, clock
        self.engine = engine
        self.poll_s, self.timeout_s = POLL_S, TIMEOUT_S
        self.latest: PoolFigures | None = None
        self._answer: tuple[ExternalRuntime, float] | None = None  # the last container that answered, and when
        self._container: str | None = None
        self._at: float | None = None  # the last snapshot's own time; None: none read since the engine was ready
        self._listed = False  # the last snapshot came from /v1/requests, whose entry can outlive its turn line
        self._running: dict[int, _Request] = {}
        self._ended: OrderedDict[int, None] = OrderedDict()  # numbers whose turn line arrived
        self._seen: OrderedDict[int, None] = OrderedDict()  # numbers that had a stream
        self._reports: OrderedDict[int, list[tuple]] = OrderedDict()

    # -- reading ---------------------------------------------------------------
    async def run(self) -> None:
        async with aiohttp.ClientSession() as session:
            while True:
                start = time.monotonic()
                rt = self.ready()
                if rt is None:
                    self.idle()
                else:
                    engine = self.engine(rt.profile)
                    ok, snapshot = await self._read(session, rt.port, PATHS.get(engine, PATH))
                    if engine == "gufo":
                        snapshot = slots.snapshot(snapshot, self.clock())
                    # The engine can stop, or another container start, while a read waits.
                    if ok and self.ready() == rt:
                        self.answered(rt)
                        if engine != "gufo" and _dict(snapshot).get("supported") is False:  # a model without a pool
                            ok, answer = await self._read(session, rt.port, requests.PATH)
                            snapshot = requests.snapshot(answer, self.clock())
                        if ok and self.ready() == rt:
                            self.apply(snapshot, rt)
                await asyncio.sleep(max(0.0, self.poll_s - (time.monotonic() - start)))

    async def _read(self, session: aiohttp.ClientSession, port: int, path: str) -> tuple[bool, object]:
        """(whether the engine answered, its JSON). A failed read changes nothing: the next one tells."""
        try:
            async with session.get(f"http://127.0.0.1:{port}{path}",
                                   timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as r:
                if r.status == 404:  # an engine without the page
                    return True, None
                return r.status == 200, await r.json() if r.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
            return False, None

    def answered(self, rt: ExternalRuntime) -> None:
        self._answer = (rt, self.clock())

    def alive(self, rt: ExternalRuntime) -> bool:
        return self._answer is not None and self._answer[0] == rt and 0 <= self.clock() - self._answer[1] < ALIVE_S

    # -- snapshots -------------------------------------------------------------
    def idle(self) -> None:
        """No engine is ready: nothing is live, and the next first snapshot is a new start."""
        for n in list(self._running):
            self._end(n)
        self.latest = self._at = None

    def _adopt(self, rt: ExternalRuntime) -> None:
        if rt.container_id != self._container:
            self.idle()
            self._container = rt.container_id
            self._ended.clear()
            self._seen.clear()
            self._reports.clear()

    def apply(self, snapshot, rt: ExternalRuntime) -> None:
        self._adopt(rt)
        snapshot = _dict(snapshot)
        ts = _num(snapshot.get("timestamp_s"))
        if snapshot.get("supported") is not True or ts is None:
            self.idle()
            return
        if ts == self._at:  # a busy engine returns its last snapshot again
            return
        before, self._at = self._at, ts
        self._listed = snapshot.get("listed") is True
        tokens = _dict(snapshot.get("tokens"))
        self.latest = PoolFigures(rt.container_id, ts, _count(_dict(snapshot.get("segments")).get("allocated_bytes")),
                                  _count(tokens.get("active_tokens")), _count(tokens.get("total_tokens")))
        items = _items(snapshot)
        for n in [n for n in self._running if n not in items]:
            self._end(n)
        for n, it in items.items():
            if self._listed or n not in self._ended:
                r = self._running.get(n) or self._start(n, it, ts, rt, before)
                self._detail(r, it, ts, rt.profile, n)
                self._progress(r, it["generated_tokens"], ts)
                if "drafts" in it and it["drafts"][0]:
                    self.on_drafts(rt.profile, n, *it["drafts"], ts)

    def _detail(self, r: _Request, it: dict, ts: float, profile: str, n: int) -> None:
        """What Gufo's page says and Crucible's leaves to the journal: prefill progress and decode time."""
        if (p := it.get("prefill")) and p["total"]:
            self.live.set_prefill_progress(profile, p["done"], p["total"], elapsed_s=p["elapsed_s"], at=ts, req=n,
                                           cached=p["cached"])
        if r.first is None and it["generated_tokens"] and it.get("decode_s"):
            r.prefill_end = ts - it["decode_s"]

    def _start(self, n: int, it: dict, ts: float, rt: ExternalRuntime, before: float | None) -> _Request:
        # A paused request's age counts from its pause, so its start is not known.
        age = (_num(it.get("age_s")) or 0.0) if it.get("state") != "paused" else 0.0
        started = max(rt.started_at, ts - age)
        if self._listed and before is not None:  # its age counts the queue too: it had no slot at the last read
            started = max(started, before)
        r = _Request(f"{rt.container_id[:12]}-{n}", 0, started, started=started,
                     prompt=_count(it.get("prompt_tokens")))
        event = {"type": "req.start", "id": r.rid, "ts": started, "profile": rt.profile, **self.describe(rt.profile)}
        generated = it["generated_tokens"]
        if generated and (before is None or _count(it.get("paused_count")) or n in self._seen):
            # Its tokens so far were made before Kiln looked, or under another number: only new ones count.
            r.total, r.at, r.first = generated, ts, started
            event |= {"total": generated, "first_token": started}
        self._running[n] = r
        self._note(self._seen, n)
        self.live.on_event(event)
        self.live.progress_pairs.know(rt.profile, n, r.rid)
        for report in self._reports.pop(n, ()):
            self._report(r, rt.profile, n, report)
        return r

    def _progress(self, r: _Request, generated: int, ts: float) -> None:
        """Count a request's tokens up to `ts`, at even steps since its last count."""
        new = max(0, generated - r.total)
        if new and r.first is None:
            r.first = max(r.at, r.prefill_end) if r.prefill_end is not None and r.prefill_end < ts else r.at
            self.live.on_event({"type": "req.first_token", "id": r.rid, "ts": r.first})
        if r.first is not None:
            begin = min(max(r.at, r.first), ts)
            span = ts - begin
            self.live.on_event({"type": "req.tokens", "id": r.rid, "t": [begin + span * (i + 0.5) / new for i in range(new)],
                                "total": r.total + new, "at": ts, "tps": new / span if span >= MIN_SPAN_S else None})
        r.total, r.at = r.total + new, max(r.at, ts)

    def _end(self, n: int) -> None:
        r = self._running.pop(n)
        self._reports.pop(n, None)
        self.live.on_event({"type": "req.end", "id": r.rid})

    @staticmethod
    def _note(numbers: OrderedDict, n: int) -> None:
        numbers[n] = None
        while len(numbers) > KEEP:
            numbers.popitem(last=False)

    # -- journal lines ---------------------------------------------------------
    def _current(self, profile: str, ts: float) -> bool:
        """Whether a line written at `ts` belongs to the container that runs now."""
        rt = self.runtime()
        if rt is None or rt.profile != profile or ts < rt.started_at:
            return False
        self._adopt(rt)
        return True

    def on_progress(self, profile: str, done: int, total: int, elapsed_s: float, ts: float, step: int | None,
                    n: int | None) -> None:
        if n is None or not self._current(profile, ts) or n in self._ended:
            return
        report = (done, total, elapsed_s, ts, step)
        if (r := self._running.get(n)) is not None:
            self._report(r, profile, n, report)
        elif n not in self._seen:  # its first snapshot is still to come
            self._reports.setdefault(n, []).append(report)
            while len(self._reports) > KEEP_REPORTS:
                self._reports.popitem(last=False)

    def _report(self, r: _Request, profile: str, n: int, report: tuple) -> None:
        done, total, elapsed_s, ts, step = report
        if done >= total:
            r.prefill_end = ts
        self.live.set_prefill_progress(profile, done, total, elapsed_s=elapsed_s, at=ts, step=step, req=n)

    def on_drafts(self, profile: str, n: int, proposed: int, accepted: int, ts: float) -> None:
        r = self._running.get(n) if self._current(profile, ts) else None
        if r is not None and r.first is not None:
            self.live.set_decode_drafts(profile, n, proposed, accepted, at=ts)

    def on_turn(self, profile: str, n: int, ts: float, *, completion: int | None, decode_s: float | None,
                split: bool) -> None:
        """A request's turn line: its last tokens, then its end. split: the line also counts the tokens of the job
        that continued a closed think block, which has its own number and stream. An entry of /v1/requests counts
        both, and it can go on after this line (other choices, a retry): there the list ends the stream."""
        if not self._current(profile, ts):
            return
        self._note(self._ended, n)
        self._reports.pop(n, None)
        r = self._running.get(n)
        if r is None:
            return
        if completion is not None and (self._listed or not split):
            if r.first is None and decode_s is not None:
                r.prefill_end = ts - decode_s
            if not self._listed or completion > r.total:  # else other choices go on: no count, no new time
                self._progress(r, completion, ts)
        if not self._listed:
            self._end(n)

    def on_finished(self, profile: str, ts: float, *, prompt: int | None, completion: int | None,
                    decode_s: float | None) -> None:
        """A completion line whose number is not the snapshot's (Gufo): the one stream with its prompt size that
        started before its first token and has no more tokens. With none or several, the next snapshot ends it."""
        if prompt is None or completion is None or not self._current(profile, ts):
            return
        before = ts - (decode_s or 0.0)
        match = [n for n, r in self._running.items()
                 if r.prompt == prompt and r.total <= completion and r.started <= before]
        if len(match) == 1:
            self.on_turn(profile, match[0], ts, completion=completion, decode_s=decode_s, split=False)
