"""An engine that something else starts (LlamaStash with Podman): Kiln finds it and reads it, and never acts on it."""
import json

import pytest

from kiln import cli, config
from kiln.collect.ingest import Ingestor
from kiln.config import ConfigError
from kiln.dash.app import Dash
from kiln.engines.external import ExternalManager, port_from_args
from kiln.engines.manager import SwitchRefused
from kiln.engines.state import READY, STARTING, STOPPED, StateFile
from kiln.gateway.attribution import Whois
from kiln.pricing.cards import PriceBook
from kiln.store.db import connect
from tests.test_crucible_ingest import turn_line
from tests.test_dash import NOW, FakeSensors, _no_lookup

NEMO = {"label": "NemoChonk Nano (Crucible)", "engine": "crucible", "model": "NemoChonk-Nano-Crucible",
        "context": 409600, "slots": 4, "memory_gib": 68, "external": {"container_name": "crucible-nemochonk"}}
FLASH = {"label": "Flash-Next (Crucible)", "engine": "crucible", "model": "Qwen3.8-Flash-Next-Crucible",
         "context": 262144, "slots": 2, "memory_gib": 90, "external": {"container_name": "crucible-flash-next"}}
PROFILES = {"nemochonk": NEMO, "flash-next": FLASH}
ID_A, ID_B = "a" * 64, "b" * 64
STARTED = "2026-09-21T09:50:26.847811588+02:00"  # podman prints nanoseconds
STARTED_AT = 1789977026.847811


def container(cid=ID_A, running=True, started=STARTED, args=("serve", "/models/pack", "--port", "8181")):
    return [{"Id": cid, "State": {"Running": running, "StartedAt": started}, "Args": list(args)}]


class FakePodman:
    """Answers `podman inspect` for the containers it holds, and records every command."""

    def __init__(self, **containers):
        self.calls, self.error = [], None
        self.containers = {k.replace("_", "-"): v for k, v in containers.items()}

    async def __call__(self, *cmd, timeout=60):
        self.calls.append(cmd)
        assert cmd[:2] == ("podman", "inspect"), cmd
        if self.error:
            return 125, self.error
        found = self.containers.get(cmd[-1])
        return (0, json.dumps(found, indent=1)) if found else (125, f'[]\nError: no such container "{cmd[-1]}"')


@pytest.fixture
def external(make_cfg):
    def build(podman, healthy=lambda port: True, **over):
        cfg = make_cfg(profiles=over.pop("profiles", PROFILES), **over)
        events, t = [], [NOW]

        async def on_event(kind, profile, detail):
            events.append((kind, profile, detail))

        async def health(port):
            return healthy(port)

        m = ExternalManager(cfg, StateFile(cfg.state_file), on_event=on_event, runner=podman, health=health,
                            clock=lambda: t[0])
        m.now = t
        return m, StateFile(cfg.state_file), events
    return build


# -- configuration -------------------------------------------------------------------------------

def test_external_profile_needs_no_port_or_unit(make_cfg, tmp_path, capsys):
    cfg = make_cfg(profiles=PROFILES)
    p = cfg.profiles["nemochonk"]
    assert p.port is None and p.external.container_name == p.container_name == "crucible-nemochonk"
    assert cfg.external
    assert cli._units(cfg, type("A", (), {"write": True, "active": None})()) == 0
    assert "no units" in capsys.readouterr().out and not cfg.quadlet_dir.joinpath("crucible-nemochonk.container").exists()
    assert cli._units(cfg, type("A", (), {"write": False, "active": None})()) == 0
    assert "[Container]" not in capsys.readouterr().out
    assert cli._check(cfg, None) == 0
    out = capsys.readouterr().out
    assert "container crucible-nemochonk" in out and "None" not in out


def test_mixed_managed_and_external_profiles_are_refused(make_cfg):
    with pytest.raises(ConfigError, match="external"):
        make_cfg(**{"profiles.nemochonk": NEMO})  # beside the managed profiles of BASE
    for extra in ({"container": {"Image": "x"}}, {"native": {"ExecStart": "/bin/true"}}):
        with pytest.raises(ConfigError, match="exactly one"):
            make_cfg(profiles={"nemochonk": {**NEMO, **extra}})
    with pytest.raises(ConfigError, match="crucible-nemochonk"):
        make_cfg(profiles={"a": NEMO, "b": NEMO})  # two profiles of one container
    for bad in ({}, {"container_name": ""}, {"container_name": "-x"}, {"container_name": "a b"}, "crucible-nemochonk"):
        with pytest.raises(ConfigError):
            make_cfg(profiles={"nemochonk": {**NEMO, "external": bad}})
    with pytest.raises(ConfigError, match="missing port"):  # still required for a managed profile
        make_cfg(profiles={"m": {k: v for k, v in NEMO.items() if k != "external"} | {"container": {"Image": "x"}}})


def test_the_gateway_refuses_an_external_configuration(make_cfg, capsys):
    assert cli._gateway(make_cfg(profiles=PROFILES), None) == 2
    assert "external" in capsys.readouterr().err


# -- ingest --------------------------------------------------------------------------------------

@pytest.fixture
def ingest(make_cfg):
    conn = connect(":memory:")
    ing = Ingestor(conn, make_cfg(profiles=PROFILES), PriceBook(conn), clock=lambda: 1000.0)
    ing.watermarks = {"journal": 1e12, "gateway": 1e12}
    return ing, conn


def test_external_container_name_joins_journal_lines(ingest):
    ing, conn = ingest
    ing.engine_line("crucible-nemochonk", turn_line(request_id=856), 103.5)
    ing.settle(1000.0)
    (r,) = conn.execute("SELECT * FROM requests").fetchall()
    assert (r["profile"], r["model"], r["engine"], r["source"]) == ("nemochonk", "NemoChonk-Nano-Crucible",
                                                                    "crucible", "direct")


def test_external_direct_requests_log_no_join_miss(ingest):
    ing, conn = ingest
    ing.engine_line("crucible-nemochonk", turn_line(request_id=1), 103.5)
    ing.settle(1000.0)
    assert conn.execute("SELECT COUNT(*) FROM requests WHERE source = 'direct'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM engine_events WHERE kind = 'join_miss'").fetchone()[0] == 0


# -- discovery -----------------------------------------------------------------------------------

@pytest.mark.parametrize("args,port", [
    (["serve", "--port", "8181"], 8181), (["serve", "--port=8190"], 8190), (["serve"], None),
    (["serve", "--port"], None), (["--port", "x"], None), (["--port", "70000"], None), (None, None)])
def test_external_port_is_read_from_container_args(args, port):
    assert port_from_args(args) == port


async def test_external_state_follows_container_and_health(external):
    podman, up = FakePodman(), [False]
    m, state, events = external(podman, healthy=lambda port: up[0] and port == 8181)
    await m.reconcile()
    assert state.read().state == STOPPED and state.read().profile is None and m.runtime is None
    podman.containers["crucible-nemochonk"] = container()
    await m.watch()
    assert (state.read().profile, state.read().state) == ("nemochonk", STARTING)
    assert (m.runtime.profile, m.runtime.container_id, m.runtime.port) == ("nemochonk", ID_A, 8181)
    assert m.runtime.started_at == pytest.approx(STARTED_AT)
    up[0] = True
    m.now[0] += 60
    await m.watch()
    st = state.read()
    assert (st.profile, st.state, st.since) == ("nemochonk", READY, NOW + 60)
    n = len(events)
    await m.watch()
    assert len(events) == n and state.read() == st  # nothing changed: nothing written
    podman.containers.clear()
    await m.watch()
    assert state.read().state == STOPPED and m.runtime is None
    assert [e[0] for e in events] == [STOPPED, STARTING, READY, STOPPED]


async def test_an_engine_found_ready_serves_since_its_container_started(external):
    m, state, _ = external(FakePodman(crucible_nemochonk=container()))
    await m.reconcile()
    assert state.read().state == READY and state.read().since == pytest.approx(STARTED_AT)


async def test_one_silent_health_check_does_not_end_a_ready_engine(external):
    up = [True]
    m, state, _ = external(FakePodman(crucible_nemochonk=container()), healthy=lambda port: up[0])
    await m.reconcile()
    up[0] = False
    await m.watch()
    assert state.read().state == READY  # a busy engine can miss one answer
    await m.watch()
    await m.watch()
    assert state.read().state == STARTING


async def test_a_new_container_of_the_same_seat_is_a_new_start(external):
    podman, up = FakePodman(crucible_nemochonk=container()), [True]
    m, state, _ = external(podman, healthy=lambda port: up[0])
    await m.reconcile()
    podman.containers["crucible-nemochonk"] = container(ID_B, started="2026-09-21T15:00:00+02:00",
                                                         args=["serve", "--port", "8182"])
    up[0] = False
    await m.watch()  # another container: no grace for its silence
    assert state.read().state == STARTING and (m.runtime.container_id, m.runtime.port) == (ID_B, 8182)


async def test_external_swap_to_other_engine_reports_stopped(external):
    # LlamaStash removes the Crucible container and starts gufo, which Kiln does not know.
    podman = FakePodman(crucible_nemochonk=container())
    m, state, _ = external(podman)
    await m.reconcile()
    podman.containers = {"gufo-flash-next": container(ID_B)}
    await m.watch()
    assert (state.read().profile, state.read().state) == (None, STOPPED) and m.runtime is None


async def test_external_swap_between_two_declared_seats(external):
    podman = FakePodman(crucible_nemochonk=container())
    m, state, _ = external(podman)
    await m.reconcile()
    podman.containers = {"crucible-flash-next": container(ID_B)}
    await m.watch()
    assert (state.read().profile, m.runtime.container_id) == ("flash-next", ID_B)
    podman.containers["crucible-flash-next"] = container(ID_B, running=False)  # it exited, not removed yet
    await m.watch()
    assert state.read().state == STOPPED


@pytest.mark.parametrize("error", ["Error: cannot set up namespace using newuidmap", "timed out after 10 s: podman",
                                   "[ {broken"])
async def test_podman_failure_keeps_previous_state(external, capsys, error):
    podman = FakePodman(crucible_nemochonk=container())
    m, state, events = external(podman)
    await m.reconcile()
    before, runtime, n = state.read(), m.runtime, len(events)
    podman.error = error
    await m.watch()
    await m.watch()
    assert state.read() == before and m.runtime == runtime and len(events) == n
    assert capsys.readouterr().out.count("podman inspect") == 1  # logged once, not every round


# -- actions -------------------------------------------------------------------------------------

async def test_external_actions_are_refused_and_run_no_systemctl(make_cfg, aiohttp_client):
    podman = FakePodman(crucible_nemochonk=container())
    cfg = make_cfg(profiles=PROFILES)
    d = Dash(cfg, clock=lambda: NOW, sensors=FakeSensors(), whois=Whois(lookup=_no_lookup), sources=False,
             unit_runner=podman)

    async def health(port):
        return True
    d.manager.health = health
    client = await aiohttp_client(d.app())
    assert isinstance(d.manager, ExternalManager) and d.manager.fleet is None
    for path, body in (("switch", {"profile": "flash-next", "confirm": True}), ("stop", {"force": True})):
        r = await client.post(f"/api/v1/engines/{path}", json=body, headers={"X-Kiln-Action": "1"})
        assert r.status == 409 and "outside Kiln" in (await r.json())["error"]
    with pytest.raises(SwitchRefused):
        await d.manager.request_switch("nemochonk")
    with pytest.raises(SwitchRefused):
        await d.manager.stop("x", force=True)
    assert "outside Kiln" in await d.manager.blocked()
    await d._blocked_round()
    snap = await (await client.get("/api/v1/state")).json()
    assert snap["engine"]["profile"] == "nemochonk" and snap["engine"]["state"] == "ready"
    assert snap["engine"]["external"] is True and all(p["external"] for p in snap["profiles"])
    assert podman.calls and all(c[:2] == ("podman", "inspect") for c in podman.calls)
    assert not list(cfg.quadlet_dir.glob("*crucible-nemochonk*")) if cfg.quadlet_dir.exists() else True


async def test_external_dashboard_runs_no_gateway_loops(make_cfg):
    d = Dash(make_cfg(profiles=PROFILES), clock=lambda: NOW, sensors=FakeSensors(), sources=False,
             unit_runner=FakePodman(), tailscale=None)
    assert not {"gateway files", "gateway feed"} & set(d.loops())
    assert "journal" in d.loops() and "blocked check" in d.loops()
    d.conn.close()
    d.reader.close()


async def test_a_machine_without_podman_still_starts(external, capsys):
    async def missing(*cmd, timeout=60):
        raise FileNotFoundError(2, "No such file or directory", "podman")
    m, state, _ = external(missing)
    await m.reconcile()
    assert state.read().state == STOPPED and "podman" in capsys.readouterr().out


async def test_external_switcher_is_hidden(make_cfg, aiohttp_client):
    # What the page hides it by (tools/web_tests/external.test.mjs has the page's side).
    d = Dash(make_cfg(profiles=PROFILES), clock=lambda: NOW, sensors=FakeSensors(), whois=Whois(lookup=_no_lookup),
             sources=False, unit_runner=FakePodman())
    client = await aiohttp_client(d.app())
    for path, key in (("state", "engine"), ("engines", "engine")):
        assert (await (await client.get(f"/api/v1/{path}")).json())[key]["external"] is True


async def test_unused_gateway_is_not_shown_as_down(make_cfg, aiohttp_client):
    d = Dash(make_cfg(profiles=PROFILES), clock=lambda: NOW, sensors=FakeSensors(), whois=Whois(lookup=_no_lookup),
             sources=False, unit_runner=FakePodman())
    client = await aiohttp_client(d.app())
    assert (await (await client.get("/api/v1/state")).json())["health"]["gateway"] == "unused"


async def test_a_ready_engine_that_answers_kv_pool_is_not_asked_for_health(external):
    # Crucible writes a journal line for each /health answer, and none for a kv-pool answer.
    asked = []
    m, state, _ = external(FakePodman(crucible_nemochonk=container()), healthy=lambda port: asked.append(port) or True)
    await m.reconcile()
    m.alive = lambda rt: rt.container_id == ID_A
    await m.watch()
    assert asked == [8181] and state.read().state == READY
    m.alive = lambda rt: False
    await m.watch()
    assert asked == [8181, 8181]


def test_an_external_request_is_in_the_history_as_soon_as_the_journal_is_read(ingest):
    ing, conn = ingest
    ing.engine_line("crucible-nemochonk", turn_line(request_id=1), 103.5)
    ing.watermarks = {"journal": 103.4, "gateway": 1e12}
    assert ing.settle(110.0) == []
    ing.watermarks["journal"] = 104.0  # no gateway record can still come
    assert [n[0] for n in ing.settle(104.5)] == ["request"]
