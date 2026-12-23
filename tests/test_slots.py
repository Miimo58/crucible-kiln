"""Live requests of an external Gufo engine, from its GET /slots and its completion lines."""
import asyncio

import pytest
from aiohttp import web

from kiln import doctor
from kiln.collect import slots
from kiln.dash.app import Dash
from kiln.engines.external import ExternalRuntime
from kiln.engines.state import READY
from tests.test_dash import NOW, FakeSensors
from tests.test_external import ID_A, NEMO, FakePodman

P = "gufo-flash-next"
GUFO = {"label": "Flash-Next (Gufo)", "engine": "gufo", "model": "Qwen3.8-Flash-Next", "context": 262144, "slots": 2,
        "memory_gib": 90, "external": {"container_name": "gufo"}}
CTX = 262144


def slot(i=0, task=-1, prompt=0, cached=0, done=0, decoded=0, prompt_ms=0.0, decode_ms=0.0, proposed=0, accepted=0):
    """One session as Gufo 0.44.0 prints it (src/serving/api/api_routes.cpp, LlamaSlots)."""
    busy = task >= 0
    return {"id": i, "n_ctx": CTX, "speculative": True, "is_processing": busy, "id_task": task, "task_id": task,
            "state": int(busy), "n_prompt_tokens": prompt, "n_prompt_tokens_cache": cached,
            "n_prompt_tokens_processed": done, "prompt_ms": prompt_ms, "predicted_ms": decode_ms, "draft_rounds": 0,
            "draft_proposed": proposed, "draft_accepted": accepted, "prompt": "", "model": "m",
            "next_token": [{"has_next_token": busy, "has_new_line": False, "n_remain": -1, "n_decoded": decoded}]}


def completed(prompt, generated, req="r12", tps=60.0, status="200 duration_ms=1.0 outcome=completed"):
    return (f"2026-12-23 14:55:10 [INFO] [http] request={req} event=completed method=POST path=/v1/chat/completions"
            f" status={status} prompt_tokens={prompt} prefill_tokens={prompt} generated_tokens={generated} finish=stop"
            f" cached_tokens=0 queue_ms=3.3 ttft_ms=253.2 prefill_tps=1000.0 decode_tps={tps} draft_accepted=7"
            f" draft_proposed=9")


class Rig:
    def __init__(self, make_cfg):
        self.t = NOW
        self.d = Dash(make_cfg(profiles={P: GUFO, "nemochonk": NEMO}), clock=lambda: self.t, sensors=FakeSensors(),
                      sources=False, unit_runner=FakePodman())
        self.rt = self.d.manager.runtime = ExternalRuntime(P, ID_A, 8181, NOW - 3600)
        self.d.state.set(P, READY, now=NOW - 3600)
        self.lines = 0

    def show(self, at, *sessions):
        self.t = NOW + at
        self.d.kv_poller.apply(slots.snapshot([*sessions] or [slot()], self.t), self.rt)

    async def line(self, at, text):
        self.lines += 1
        await self.d._on_journal([("gufo", text, NOW + at, f"c{self.lines}")], f"c{self.lines}")

    def streams(self):
        return self.d.tick(self.t)["live"]["streams"]

    def charted(self, until):
        self.t = NOW + until
        return sum(s["decode"] for s in self.d.live.completed_seconds(self.t, 2))


@pytest.fixture
def rig(make_cfg):
    r = Rig(make_cfg)
    r.show(0)
    yield r
    r.d.reader.close()
    r.d.conn.close()


def test_a_prompt_shows_its_exact_progress_and_cached_part(rig):
    rig.show(1, slot(task=4, prompt=50000, cached=20000, done=0), slot(1))
    rig.show(2, slot(task=4, prompt=50000, cached=20000, done=12288, prompt_ms=9000.0), slot(1))
    (s,) = rig.streams()
    assert s["phase"] == "prefill" and s["client"]["label"] == "gufo"
    p = s["prefill_progress"]
    assert (p["done"], p["total"], p["start"], p["start_estimated"]) == (32288, 50000, 20000, False)
    kv = rig.d.tick(rig.t)["engine"]["kv"]
    assert (kv["pool_used"], kv["pool_total"]) == (50000, 2 * CTX)


def test_generated_tokens_give_speed_and_drafts(rig):
    rig.show(1, slot(task=4, prompt=100, done=100, decoded=30, prompt_ms=100.0, decode_ms=500.0,
                     proposed=20, accepted=15))
    rig.show(2, slot(task=4, prompt=100, done=100, decoded=90, prompt_ms=100.0, decode_ms=1500.0,
                     proposed=60, accepted=45))
    (s,) = rig.streams()
    assert (s["phase"], s["tokens"]) == ("decode", 90) and s["tps"] == pytest.approx(60, abs=1)
    assert s["first_token"] == pytest.approx(NOW + 0.5) and s["started"] == pytest.approx(NOW + 0.4)
    assert s["draft_turn"] == {"accepted": 45, "proposed": 60} and s["prompt"] == {"total": 100, "cached": 0}
    rig.show(3)
    assert rig.streams() == [] and rig.charted(6) == 90


async def test_a_completion_line_ends_its_stream_with_the_exact_count(rig):
    rig.show(1, slot(task=4, prompt=100, decoded=30, prompt_ms=100.0, decode_ms=500.0),
             slot(1, task=5, prompt=200, decoded=10, prompt_ms=100.0, decode_ms=500.0))
    rig.t = NOW + 1.6
    await rig.line(1.5, completed(100, 60))
    assert [s["id"][-1] for s in rig.streams()] == ["5"]
    rig.show(2, slot(1, task=5, prompt=200, decoded=40, prompt_ms=100.0, decode_ms=1500.0))
    assert rig.charted(6) == 100
    rig.d.ingest.watermarks = {"journal": 1e12, "gateway": 1e12}
    await rig.d._apply(rig.d._tx(rig.d.ingest.settle))
    row = rig.d.conn.execute("SELECT * FROM requests").fetchone()
    assert (row["source"], row["profile"], row["model"], row["completion"]) == ("direct", P, "Qwen3.8-Flash-Next", 60)


async def test_an_unsure_completion_line_ends_nothing(rig):
    rig.show(1, slot(task=4, prompt=100, decoded=30, decode_ms=500.0),
             slot(1, task=5, prompt=100, decoded=30, decode_ms=500.0))
    await rig.line(1.5, completed(100, 60))  # two streams fit
    await rig.line(1.5, completed(300, 60))  # none does
    await rig.line(1.5, completed(100, 60, status="499 outcome=cancelled"))
    assert len(rig.streams()) == 2
    rig.show(2, slot(task=6, prompt=700, decoded=5, decode_ms=100.0))
    await rig.line(1.0, completed(700, 60))  # a late line of an earlier request with the same prompt
    assert [s["id"][-1] for s in rig.streams()] == ["6"]


def test_a_dashboard_restart_does_not_chart_earlier_tokens(make_cfg):
    r = Rig(make_cfg)
    r.show(1, slot(task=4, prompt=100, decoded=5000, decode_ms=80000.0))
    r.show(2, slot(task=4, prompt=100, decoded=5060, decode_ms=81000.0))
    assert r.streams()[0]["tokens"] == 5060 and r.charted(5) == 60
    r.d.reader.close()
    r.d.conn.close()


@pytest.mark.parametrize("odd", [None, {}, [], "x", [1], {"error": {"code": "loading"}}])
def test_an_unknown_answer_is_no_snapshot(rig, odd):
    rig.show(1, slot(task=4, prompt=100))
    assert slots.snapshot(odd, NOW) is None
    rig.d.kv_poller.apply(slots.snapshot(odd, NOW + 2), rig.rt)
    assert rig.streams() == []


def test_a_session_with_odd_fields_is_left_out():
    good = slot(task=4, prompt=100, decoded=3)
    for bad in ({"id_task": None}, {"id_task": True}, {"next_token": []}, {"next_token": [{"n_decoded": "3"}]},
                {"is_processing": False}):
        assert slots.snapshot([{**good, **bad}], NOW)["sessions"]["items"] == []


async def test_the_poller_reads_the_page_of_the_engine(rig, aiohttp_server):
    asked = []

    async def page(request):
        asked.append(request.path)
        return web.json_response([slot(task=4, prompt=100, decoded=3)] if request.path == "/slots" else {})
    app = web.Application()
    app.router.add_get("/{path:.*}", page)
    server = await aiohttp_server(app)
    rig.d.kv_poller.poll_s = 0.01
    for profile, path in ((P, "/slots"), ("nemochonk", "/v1/crucible/kv-pool")):
        rig.d.manager.runtime = ExternalRuntime(profile, ID_A, server.port, NOW - 3600)
        rig.d.state.set(profile, READY, now=NOW - 3600)
        asked.clear()
        rig.t += 1  # a snapshot with the time of the last one is a repeated one
        task = asyncio.create_task(rig.d.kv_poller.run())
        await asyncio.sleep(0.2)
        assert set(asked) == {path} and rig.d.kv_poller.alive(rig.d.manager.runtime)
        assert len(rig.streams()) == (profile == P)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_doctor_looks_for_the_lines_of_the_engine():
    import json
    import re
    pattern, what = doctor.EXTERNAL_LINES["gufo"]
    lines = [json.dumps({"MESSAGE": m}) for m in (completed(1, 2), "crucible_turn {}",
             "2026-12-23 14:55:10 [INFO] [http] request=r1 event=completed method=GET path=/v1/models status=200")]
    assert doctor.count_engine_lines(lines, re.compile(pattern)) == 1
    assert what in doctor.check_external_lines("p", "gufo", 0, what).detail


async def test_requests_that_failed_are_in_the_history(rig):
    await rig.line(1, completed(100, 60, status="200 duration_ms=1.0 outcome=disconnected"))
    await rig.line(2, "2026-12-23 14:55:10 [INFO] [http] request=r3 event=completed method=POST"
                      " path=/v1/chat/completions status=413 duration_ms=1.0 outcome=completed error_code=x")
    rows = rig.d.conn.execute("SELECT status, error, source, profile FROM requests ORDER BY ts_end").fetchall()
    assert [tuple(r) for r in rows] == [(499, "client_disconnected", "direct", P), (413, "status 413", "direct", P)]
