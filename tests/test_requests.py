"""Live requests of a Crucible model without a KV pool, from GET /v1/requests and the journal lines."""
import asyncio
import json

import pytest
from aiohttp import web

from kiln.collect import requests
from kiln.dash.app import Dash
from kiln.engines.external import ExternalRuntime
from kiln.engines.state import READY
from tests.test_dash import NOW, FakeSensors
from tests.test_external import ID_A, ID_B, NEMO, FakePodman
from tests.test_kv_pool import item, snap

P = "muse"
MUSE = {**NEMO, "label": "Muse Glimmer 1.5", "model": "Muse-Glimmer-1.5", "external": {"container_name": "crucible-muse"}}
UNSUPPORTED = {"object": "crucible.kv_pool", "schema_version": 1, "supported": False}


def entry(n, state="decoding", prompt=182, done=182, tokens=0, age_ms=1000, choices=1):
    return {"id": n, "state": state, "endpoint": "/v1/chat/completions", "streamed": True, "choices": choices,
            "prompt_tokens": prompt, "prefill_done": done, "completion_tokens": tokens, "age_ms": age_ms}


def page(*entries):
    return {"object": "list", "data": list(entries)}


def turn(n, tokens, decode_s=1.0, **more):
    return "crucible_turn " + json.dumps({"request_id": n, "prompt_tokens": 182, "cached_tokens": 138,
                                          "prefill_tokens": 44, "completion_tokens": tokens, "queue_s": 0.0001,
                                          "prefill_s": 0.1406, "decode_s": decode_s, "ttft_s": 0.3726,
                                          "finish": "length", **more})


class Rig:
    def __init__(self, make_cfg):
        self.t = NOW
        self.d = Dash(make_cfg(profiles={P: MUSE, "nemochonk": NEMO}), clock=lambda: self.t, sensors=FakeSensors(),
                      sources=False, unit_runner=FakePodman())
        self.poller = self.d.kv_poller
        self.rt = self.d.manager.runtime = ExternalRuntime(P, ID_A, 8181, NOW - 3600)
        self.d.state.set(P, READY, now=NOW - 3600)
        self.lines = 0

    def show(self, at, *entries):
        self.t = NOW + at
        self.poller.apply(requests.snapshot(page(*entries), self.t), self.rt)

    async def line(self, at, text):
        self.lines += 1
        await self.d._on_journal([("crucible-muse", text, NOW + at, f"c{self.lines}")], f"c{self.lines}")

    def streams(self):
        return self.d.tick(self.t)["live"]["streams"]

    def charted(self, until):
        self.t = NOW + until
        return sum(s["decode"] for s in self.d.live.completed_seconds(self.t, 4))

    def close(self):
        self.d.reader.close()
        self.d.conn.close()


@pytest.fixture
def rig(make_cfg):
    r = Rig(make_cfg)
    r.show(0)  # nothing runs
    yield r
    r.close()


def test_the_real_answers_of_a_run_give_tokens_and_speed(make_cfg):
    r = Rig(make_cfg)  # Kiln starts in the middle of the answer
    for at, tokens, age in ((0, 273, 6301), (1.02, 360, 7321), (2.037, 452, 8338), (3.051, 486, 9352)):
        r.show(at, entry(16, tokens=tokens, age_ms=age))
        (s,) = r.streams()
        assert (s["phase"], s["tokens"]) == ("decode", tokens) and s["started"] == pytest.approx(NOW - 6.301)
        if at == 1.02:
            assert s["tps"] == pytest.approx(87 / 1.02, abs=0.1)
    r.show(4)
    assert r.streams() == [] and r.charted(7) == 486 - 273  # nothing from before Kiln looked
    r.close()


async def test_prefill_progress_comes_from_the_journal_only(rig):
    rig.show(1, entry(17, "prefilling", 170, 169, age_ms=297))
    (s,) = rig.streams()
    assert s["phase"] == "prefill" and s["started"] == pytest.approx(NOW + 0.703)
    assert not (s["prefill_progress"] or {}).get("reports")
    await rig.line(1.03, 'crucible_prefill {"request_id": 17, "done": 170, "total": 170, "chunk_rows": 1,'
                         ' "elapsed_s": 0.3245}')
    p = rig.streams()[0]["prefill_progress"]
    assert (p["done"], p["total"], p["reports"]) == (170, 170, 1)
    rig.show(2.016, entry(17, tokens=55, prompt=170, done=170, age_ms=1313))
    (s,) = rig.streams()
    assert s["first_token"] == pytest.approx(NOW + 1.03) and s["tps"] == pytest.approx(55 / 0.986, abs=0.1)


def test_a_queued_request_is_no_stream_until_it_has_a_slot(rig):
    rig.show(1, entry(5, "queued", 0, 0, age_ms=500))
    rig.show(40, entry(5, "queued", age_ms=39500))
    assert rig.streams() == []
    rig.show(41, entry(5, tokens=30, age_ms=40500))
    (s,) = rig.streams()
    assert s["started"] == NOW + 40 and s["tps"] == pytest.approx(30, abs=1)  # not over the time in the queue


def test_a_request_that_lost_its_slot_in_its_answer_stays(rig):
    rig.show(1, entry(5, tokens=30))
    rig.show(2, entry(5, "queued", tokens=30, age_ms=2000))
    (s,) = rig.streams()
    assert s["tokens"] == 30 and s["tps"] == 0
    rig.show(3, entry(5, tokens=80, age_ms=3000))
    assert rig.streams()[0]["tokens"] == 80 and rig.charted(6) == 80


async def test_the_turn_line_gives_the_last_tokens_and_the_list_the_end(rig):
    rig.show(1, entry(16, tokens=40))
    rig.show(2, entry(16, tokens=100))
    await rig.line(2.5, turn(16, 130))
    assert rig.streams()[0]["tokens"] == 130
    rig.show(3)
    assert rig.streams() == []
    await rig.line(2.9, turn(16, 130))
    assert rig.streams() == [] and rig.charted(6) == 130


async def test_a_closed_think_turn_is_one_entry_with_all_its_tokens(rig):
    rig.show(1, entry(16, tokens=40))
    await rig.line(1.5, turn(16, 90, generated_tokens=80, forced_tokens=10))
    rig.show(2)
    assert rig.charted(6) == 90


async def test_other_choices_go_on_after_the_first_ones_turn_line(rig):
    rig.show(1, entry(16, tokens=100, choices=2))
    rig.show(2, entry(16, tokens=200, choices=2))
    await rig.line(2.9, turn(16, 110))
    assert rig.streams()[0]["tokens"] == 200
    rig.show(3, entry(16, tokens=290, choices=2))
    await rig.line(3.1, turn(17, 190))  # the other choice has its own number, and no entry
    (s,) = rig.streams()
    assert s["tokens"] == 290 and s["tps"] == pytest.approx(90, abs=1)
    rig.show(4)
    assert rig.streams() == [] and rig.charted(7) == 290


async def test_a_turn_line_before_the_first_read_does_not_hide_the_entry(rig):
    await rig.line(0.8, turn(16, 20))
    rig.show(1, entry(16, tokens=60, choices=2))
    assert [s["tokens"] for s in rig.streams()] == [60]


def test_a_count_that_goes_down_is_never_charted_twice(rig):
    for at, tokens in ((1, 100), (2, 60), (3, 90), (4, 130), (5, -7)):
        rig.show(at, entry(5, tokens=tokens, age_ms=at * 1000))
        assert len(rig.streams()) == 1
    assert rig.charted(8) == 130


def test_there_is_no_pool_figure(rig):
    before = rig.d.tick(rig.t)["engine"]["kv"]
    rig.show(1, entry(5, tokens=30))
    assert rig.d.tick(rig.t)["engine"]["kv"] == before and before["pool_used"] is before["pool_total"] is None
    latest = rig.poller.latest
    assert (latest.allocated_bytes, latest.active_tokens, latest.total_tokens) == (None, None, None)


@pytest.mark.parametrize("odd", [None, [], "x", {}, {"data": None}, {"data": {}}, {"error": {"code": "x"}}])
def test_an_unknown_answer_is_no_snapshot(rig, odd):
    rig.show(1, entry(5, tokens=30))
    assert requests.snapshot(odd, NOW) is None
    rig.poller.apply(requests.snapshot(odd, NOW + 2), rig.rt)
    assert rig.streams() == []


def test_an_odd_entry_is_left_out(rig):
    odd = [None, 5, {}, *({**entry(6, tokens=3), **bad} for bad in (
        {"id": None}, {"id": True}, {"id": "6"}, {"id": -6}, {"completion_tokens": None}, {"completion_tokens": "3"}))]
    rig.show(1, entry(5, tokens=30), *odd)
    assert [s["id"] for s in rig.streams()] == [f"{ID_A[:12]}-5"]
    rig.show(2, {**entry(5, tokens=40), "age_ms": None}, {**entry(7, tokens=1), "age_ms": "x"})
    assert [s["tokens"] for s in rig.streams()] == [40, 1]


async def test_the_access_line_of_each_read_is_ignored(rig):
    rig.show(1, entry(5, tokens=30))
    before = rig.streams()
    line = '192.168.1.44 - - [29/Dec/2026 11:28:16] "GET /v1/requests HTTP/1.1" 200 -'
    assert rig.d.ingest.engine_line("crucible-muse", line, NOW + 1) == []
    await rig.line(1, line)
    assert rig.streams() == before
    assert [rig.d.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("requests", "engine_events")] == [0, 0]


class Server:
    """Answers both pages; the tests change what they say."""

    def __init__(self, rig, aiohttp_server):
        self.rig, self.make = rig, aiohttp_server
        self.pool, self.list, self.status, self.asked, self.during = UNSUPPORTED, page(entry(5, tokens=30)), 200, [], None

    async def answer(self, request):
        self.rig.t += 0.001  # each read has its own time
        self.asked.append(request.path)
        if request.path == "/v1/crucible/kv-pool":
            return web.json_response(self.pool)
        if self.during:
            self.during()
        return web.json_response(self.list, status=self.status)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/{path:.*}", self.answer)
        server = await self.make(app)
        self.rig.rt = self.rig.d.manager.runtime = ExternalRuntime(P, ID_A, server.port, NOW - 3600)
        self.rig.poller.poll_s = 0.01
        self.task = asyncio.create_task(self.rig.poller.run())
        return self

    async def __aexit__(self, *_):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def reads(self, n=3):
        """Wait until `n` more rounds were asked and applied."""
        end = len(self.asked) + 2 * n
        async with asyncio.timeout(5):
            while len(self.asked) < end:
                await asyncio.sleep(0.005)


async def test_the_list_is_read_only_without_a_pool(rig, aiohttp_server):
    async with Server(rig, aiohttp_server) as s:
        await s.reads()
        assert [x["tokens"] for x in rig.streams()] == [30] and rig.poller.alive(rig.rt)
        assert abs(s.asked.count(requests.PATH) - s.asked.count("/v1/crucible/kv-pool")) <= 1  # one each a round
        for pool in (snap(NOW + 1, item(8, 4)), {}, {"error": {"code": "x"}}):
            s.pool = pool
            await s.reads(1)
            s.asked.clear()
            await s.reads()
            assert set(s.asked) == {"/v1/crucible/kv-pool"}
            assert [x["id"][-1] for x in rig.streams()] == (["8"] if "supported" in pool else [])


async def test_a_failed_read_of_the_list_keeps_the_streams(rig, aiohttp_server):
    async with Server(rig, aiohttp_server) as s:
        await s.reads()
        s.status = 500
        await s.reads()
        assert [x["tokens"] for x in rig.streams()] == [30] and rig.poller.alive(rig.rt)
        s.status = 404  # an older Crucible without the page
        await s.reads()
        assert rig.streams() == [] and rig.poller.latest is None and rig.poller.alive(rig.rt)


async def test_a_container_that_starts_between_the_reads_gets_no_old_entry(rig, aiohttp_server):
    async with Server(rig, aiohttp_server) as s:
        new = ExternalRuntime(P, ID_B, 1, NOW)  # nothing answers on its port

        def swap():
            rig.d.manager.runtime = new
        s.during = swap
        await asyncio.sleep(0.2)
        assert s.asked == ["/v1/crucible/kv-pool", requests.PATH]
        assert rig.streams() == [] and not rig.poller.alive(new)
