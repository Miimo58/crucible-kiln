"""Live requests of an external engine, from Crucible's GET /v1/crucible/kv-pool and its journal lines."""
import asyncio
import time

import pytest
from aiohttp import web

from kiln.collect.kv_pool import KvPoolPoller
from kiln.dash.app import Dash
from kiln.engines.external import ExternalRuntime
from kiln.engines.state import READY, STARTING
from kiln.gateway.attribution import Whois
from kiln.live.rates import LiveState
from tests.test_crucible_ingest import turn_line
from tests.test_dash import NOW, FakeSensors, _no_lookup
from tests.test_external import ID_A, ID_B, PROFILES, FakePodman

P = "nemochonk"
CLIENT = {"key": "127.0.0.1", "name": "evo", "label": "crucible-nemochonk"}


def item(n, generated=0, age=1.0, state=None, paused=0, prompt=5000):
    return {"id": f"req-{n}", "state": state or ("decode" if generated else "prefill"), "prompt_tokens": prompt,
            "generated_tokens": generated, "private_pages": 2, "shared_prefix_pages": 3, "spilled_pages": 0,
            "age_s": age, "queue_wait_s": 0.0, "paused_count": paused}


def snap(ts, *items, allocated=10544742400):
    return {"object": "crucible.kv_pool", "schema_version": 1, "supported": True, "timestamp_s": ts,
            "tokens": {"active_tokens": 5000, "cached_tokens": 1000, "free_tokens": 0, "total_tokens": 1638400},
            "segments": {"allocated_bytes": allocated, "items": [{"id": 0}]},
            "sessions": {"active_streams": len(items), "max_streams": 4, "items": list(items)}}


class Rig:
    """A poller and a real LiveState on a clock the test moves."""

    def __init__(self, cid=ID_A, started=NOW - 3600):
        self.t = NOW
        self.live = LiveState(lambda: self.t)
        self.live.engine_counted(P)
        self.runtime, self.state = ExternalRuntime(P, cid, 8181, started), READY
        self.poller = KvPoolPoller(lambda: self.runtime if self.state == READY else None, lambda: self.runtime,
                                   self.live, lambda profile: {"client": CLIENT, "model": "m"},
                                   clock=lambda: self.t)

    def show(self, at, *items):
        self.t = NOW + at
        self.poller.apply(snap(self.t, *items), self.runtime)

    def streams(self):
        return self.live.view(self.t, slots=4, profile=P)["streams"]

    def charted(self, until):
        """Decode tokens in the live chart up to `until` seconds after NOW."""
        self.t = NOW + until
        return sum(s["decode"] for s in self.live.completed_seconds(self.t, 4))


@pytest.fixture
def rig():
    r = Rig()
    r.show(0)  # the first snapshot after a start: nothing runs
    return r


def test_session_becomes_live_stream(rig):
    rig.show(1, item(7, age=0.5))
    (s,) = rig.streams()
    assert s["id"] == f"{ID_A[:12]}-7" and s["phase"] == "prefill" and s["profile"] == P and s["model"] == "m"
    assert s["started"] == pytest.approx(NOW + 0.5) and s["client"] == CLIENT
    rig.show(2, item(7, 40, age=1.5), item(8, age=0.2))
    a, b = rig.streams()
    assert (a["phase"], a["tokens"], b["phase"]) == ("decode", 40, "prefill")
    for odd in ({}, {"id": "x-1"}, {"id": None}, {"id": "req-9"}, {"id": "req-9", "generated_tokens": "4"}, 5, None):
        rig.show(3, item(7, 80, age=2.5), odd)  # an item that is not as documented is left out, never a crash
        rig.t += 0.001
        assert [x["tokens"] for x in rig.streams()][0] == 80


def test_generated_token_deltas_give_decode_rate(rig):
    rig.show(1, item(7))
    for i in range(1, 6):
        rig.show(1 + i, item(7, 60 * i, age=1.0 + i))
    view = rig.live.view(rig.t + 0.4, slots=4, profile=P)
    assert view["streams"][0]["tokens"] == 300 and view["streams"][0]["tps"] == pytest.approx(60, abs=1)
    assert view["decode_tps"] == pytest.approx(60, abs=1)
    assert view["decode_exact"] and view["decode_note"] is None  # the engine's own count, not stream events
    seconds = {s["t"] - NOW: s["decode"] for s in rig.live.completed_seconds(NOW + 7, 4)}
    assert sum(seconds.values()) == 300
    assert all(seconds[k] == pytest.approx(60, abs=2) for k in (2, 3, 4, 5))  # spread over their own seconds
    rig.show(8, item(7, 300, age=7.0))  # the engine reads another prompt: this request waits
    assert rig.streams()[0]["tps"] == 0


def test_stale_snapshot_adds_no_tokens(rig):
    rig.show(1, item(7))
    rig.show(2, item(7, 60))
    old = snap(NOW + 2, item(7, 60), item(8))
    for later in (3, 4, 5):
        rig.t = NOW + later
        rig.poller.apply(old, rig.runtime)  # the engine is busy and returns its last snapshot
    assert [s["tokens"] for s in rig.streams()] == [60]
    rig.show(6, item(7, 300, age=5.0))
    assert rig.streams()[0]["tps"] == pytest.approx(60, abs=1)  # over the 4 s since the last new snapshot
    assert rig.charted(8) == 300


def test_journal_prefill_attaches_by_request_number(rig):
    # Two prompts at once, and lines that arrive before the snapshot that shows their request.
    rig.poller.on_progress(P, 4096, 20000, 2.0, NOW + 0.9, None, 8)
    rig.show(1, item(7), item(8))
    rig.poller.on_progress(P, 8192, 90000, 2.1, NOW + 1.1, None, 7)
    rig.poller.on_progress(P, 8192, 20000, 4.0, NOW + 1.2, None, 8)
    rig.poller.on_progress(P, 1, 2, 4.0, NOW + 1.2, None, 99)  # a request not shown yet
    got = {s["id"][-1]: s["prefill_progress"] for s in rig.streams()}
    assert (got["7"]["done"], got["7"]["total"]) == (8192, 90000)
    assert (got["8"]["done"], got["8"]["total"], got["8"]["reports"]) == (8192, 20000, 2)
    rig.poller.on_progress(P, 1, 2, 1.0, NOW - 7200, None, 7)  # a line of an earlier container
    assert {s["id"][-1]: s["prefill_progress"]["total"] for s in rig.streams()}["7"] == 90000


def test_first_tokens_start_at_the_end_of_the_prefill(rig):
    rig.show(1, item(7))
    rig.poller.on_progress(P, 5000, 5000, 0.8, NOW + 1.5, None, 7)
    rig.show(2, item(7, 30, age=2.0))
    (s,) = rig.streams()
    assert s["first_token"] == pytest.approx(NOW + 1.5) and s["tps"] == pytest.approx(60, abs=1)


def test_stream_ends_on_turn_line_or_disappearance(rig):
    rig.show(1, item(7), item(8))
    rig.show(2, item(7, 60), item(8, 60))
    rig.t = NOW + 2.6
    rig.poller.on_turn(P, 7, NOW + 2.5, completion=90, decode_s=1.5, split=False)
    assert [s["id"][-1] for s in rig.streams()] == ["8"]
    rig.show(3, item(7, 60), item(8, 120))  # a snapshot taken before the end does not bring it back
    assert [s["id"][-1] for s in rig.streams()] == ["8"]
    rig.show(4)
    assert rig.streams() == []
    rig.poller.on_turn(P, 8, NOW + 3.9, completion=150, decode_s=2.5, split=False)  # its line comes after
    assert rig.streams() == []
    assert rig.charted(8) == 90 + 120  # the turn line's last 30 tokens once, nothing twice


def test_a_turn_line_with_a_forced_part_adds_no_tokens(rig):
    # A think block the server closed: the line counts the second job's tokens too, and that job has its own number.
    rig.show(1, item(7))
    rig.show(2, item(7, 60))
    rig.poller.on_turn(P, 7, NOW + 2.5, completion=500, decode_s=9.0, split=True)
    assert rig.charted(6) == 60


def test_a_request_resumed_after_a_pause_counts_only_new_tokens(rig):
    # Crucible gives the resumed request a new number, and its count includes the tokens from before the pause.
    rig.show(1, item(7))
    rig.show(2, item(7, 60))
    rig.show(3, item(7, 60, state="paused", paused=1))
    rig.show(4, item(9, 80, paused=1))
    rig.show(5, item(9, 140, paused=1))
    assert [s["tokens"] for s in rig.streams()] == [140] and rig.streams()[0]["tps"] == pytest.approx(60, abs=1)
    assert rig.charted(9) == 60 + 60


def test_container_restart_does_not_reuse_request_numbers(rig):
    rig.show(1, item(1))
    rig.show(2, item(1, 600))
    rig.poller.on_turn(P, 2, NOW + 2, completion=5, decode_s=0.1, split=False)
    first = rig.streams()[0]["id"]
    rig.runtime = ExternalRuntime(P, ID_B, 8182, NOW + 100)
    rig.poller.on_progress(P, 4096, 9000, 2.0, NOW + 50, None, 1)  # a late line of the old container
    rig.show(101)
    assert rig.streams() == []
    rig.show(102, item(1), item(2))
    ids = [s["id"] for s in rig.streams()]
    assert len(ids) == 2 and first not in ids and all(i.startswith(ID_B[:12]) for i in ids)
    assert all(s["prefill_progress"] is None or s["prefill_progress"]["reports"] == 0 for s in rig.streams())
    rig.show(103, item(1, 10), item(2, 10))
    assert [s["tokens"] for s in rig.streams()] == [10, 10]


def test_dashboard_restart_does_not_spike_tokens():
    rig = Rig()
    rig.show(0, item(7, 9000, age=150.0))  # the first snapshot this dashboard ever reads
    (s,) = rig.streams()
    assert s["tokens"] == 9000 and s["started"] == pytest.approx(NOW - 150)
    rig.show(1, item(7, 9060, age=151.0))
    assert rig.streams()[0]["tps"] == pytest.approx(60, abs=1)
    assert rig.charted(4) == 60


def test_streams_end_when_the_engine_stops(rig):
    rig.show(1, item(7))
    rig.state = STARTING
    rig.poller.idle()
    assert rig.streams() == [] and rig.poller.latest is None


def test_unsupported_pool_leaves_no_stream(rig):
    rig.show(1, item(7))
    rig.poller.apply({"object": "crucible.kv_pool", "schema_version": 1, "supported": False}, rig.runtime)
    assert rig.streams() == [] and rig.poller.latest is None
    for odd in (None, [], {"supported": True}, {"supported": True, "timestamp_s": "x"},
                {"supported": True, "timestamp_s": NOW + 9, "sessions": {"items": 4}, "segments": None}):
        rig.poller.apply(odd, rig.runtime)
        assert rig.streams() == []


async def test_unsupported_or_slow_kv_pool_does_not_block_ingest(make_cfg, aiohttp_server):
    reads, running, most = [], 0, 0

    async def pool(_request):
        nonlocal running, most
        running, most = running + 1, max(most, running + 1)
        reads.append(time.monotonic())
        try:
            await asyncio.sleep(30)
        finally:
            running -= 1

    app = web.Application()
    app.router.add_get("/v1/crucible/kv-pool", pool)
    server = await aiohttp_server(app)
    d = Dash(make_cfg(profiles=PROFILES), clock=lambda: NOW, sensors=FakeSensors(), whois=Whois(lookup=_no_lookup),
             sources=False, unit_runner=FakePodman())
    d.manager.runtime = ExternalRuntime(P, ID_A, server.port, NOW - 3600)
    d.state.set(P, READY, now=NOW - 3600)
    d.kv_poller.timeout_s, d.kv_poller.poll_s = 0.2, 0.01
    task = asyncio.create_task(d.loops()["kv pool"]())
    try:
        await asyncio.sleep(0.05)
        assert reads  # a read hangs now
        start = time.monotonic()
        await d._on_journal([("crucible-nemochonk", turn_line(request_id=5), NOW - 9, "c1")], "c1")
        d.ingest.watermarks = {"journal": 1e12, "gateway": 1e12}
        await d._apply(d._tx(d.ingest.settle))
        assert d.tick(NOW)["live"]["streams"] == [] and time.monotonic() - start < 0.15
        assert d.conn.execute("SELECT COUNT(*) FROM requests WHERE source = 'direct'").fetchone()[0] == 1
        await asyncio.sleep(0.5)
        assert len(reads) >= 2 and most == 1 and not task.done()  # it goes on, one read at a time
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        d.reader.close()
        d.conn.close()


async def test_the_dashboard_feeds_journal_lines_to_the_live_streams(make_cfg):
    d = Dash(make_cfg(profiles=PROFILES), clock=lambda: NOW, sensors=FakeSensors(), sources=False,
             unit_runner=FakePodman())
    rt = d.manager.runtime = ExternalRuntime(P, ID_A, 8181, NOW - 3600)
    d.state.set(P, READY, now=NOW - 3600)
    d.kv_poller.apply(snap(NOW - 3), rt)
    d.kv_poller.apply(snap(NOW - 2, item(5)), rt)
    line = 'crucible_prefill {"request_id": 5, "done": 4096, "total": 9000, "chunk_rows": 4096, "elapsed_s": 1.8}'
    await d._on_journal([("crucible-nemochonk", line, NOW - 1.5, "c1")], "c1")
    tick = d.tick(NOW)
    (s,) = tick["live"]["streams"]
    assert s["prefill_progress"]["done"] == 4096 and s["client"]["label"] == "crucible-nemochonk"
    assert tick["engine"]["kv"]["pool_used"] == 5000 and tick["engine"]["kv"]["pool_total"] == 1638400
    await d._on_journal([("crucible-nemochonk", turn_line(request_id=5), NOW - 0.5, "c2")], "c2")
    assert d.tick(NOW)["live"]["streams"] == []
    d.reader.close()
    d.conn.close()


def test_an_answer_shows_the_engine_is_alive_for_a_while(rig):
    assert not rig.poller.alive(rig.runtime)
    rig.poller.answered(rig.runtime)
    assert rig.poller.alive(rig.runtime) and not rig.poller.alive(ExternalRuntime(P, ID_B, 8181, NOW))
    rig.t += 11
    assert not rig.poller.alive(rig.runtime)
