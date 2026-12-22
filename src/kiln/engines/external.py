"""Engines that something else starts and stops (LlamaStash with Podman): Kiln only watches them.

A profile with [profiles.<name>.external] names a container. Kiln finds it with `podman inspect`, reads the
backend port from the container's own arguments, and asks the engine's /health. It writes no unit file and
runs no systemctl: ExternalManager offers the dashboard the surface of engines.manager.Manager, and refuses
every action.

States: no running container is `stopped`, a container whose /health is silent is `starting` (Crucible opens
its port only once the model is loaded), and one that answers 200 is `ready`. A podman call that fails says
nothing about the container, so the state stays as it was.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Awaitable, Callable

import aiohttp

from kiln.config import Config, Profile
from kiln.engines.manager import SwitchRefused, run
from kiln.engines.state import READY, STARTING, STOPPED, ActiveState, StateFile

INSPECT_TIMEOUT_S = 10
HEALTH_TIMEOUT = aiohttp.ClientTimeout(total=3)
# A ready engine that misses this many checks in a row (one every 5 s) is no longer ready. One miss is not
# enough: a busy engine can answer late, and the change ends every live stream.
SILENT_CHECKS = 3
ABSENT = ("no such container", "no such object")
REFUSED = "this engine is started and stopped outside Kiln (by its container's owner); Kiln only watches it"


@dataclass(frozen=True)
class ExternalRuntime:
    """The container found for a profile. Never written to the configuration: all of it changes at a restart."""
    profile: str
    container_id: str
    port: int
    started_at: float

    @property
    def scope(self) -> str:
        """The systemd scope that holds the container's processes."""
        return f"libpod-{self.container_id}.scope"


class InspectError(Exception):
    """podman gave no clear answer."""


def port_from_args(args) -> int | None:
    """The value of --port in a container's arguments."""
    args = [a for a in args or () if isinstance(a, str)]
    for i, a in enumerate(args):
        value = args[i + 1] if a == "--port" and i + 1 < len(args) else a[7:] if a.startswith("--port=") else ""
        if value.isascii() and value.isdecimal() and 0 < int(value) < 65536:
            return int(value)
    return None


def parse_inspect(p: Profile, code: int, out: str) -> ExternalRuntime | None:
    """The running container in a `podman inspect` answer, or None when there is none."""
    if code:
        if any(text in out.lower() for text in ABSENT):
            return None
        raise InspectError(out.strip()[-200:] or f"exit {code}")
    try:
        # stderr shares the pipe, so a warning can come before the JSON.
        (d,), _ = json.JSONDecoder().raw_decode(out[max(0, out.find("[\n")):])
        if not d["State"]["Running"]:
            return None
        cid, started = str(d["Id"]), datetime.fromisoformat(d["State"]["StartedAt"]).timestamp()
    except (ValueError, KeyError, TypeError) as e:
        raise InspectError(f"unexpected answer ({type(e).__name__})") from None
    port = port_from_args(d.get("Args")) or p.port
    if port is None:
        raise InspectError(f"{p.container_name} has no --port in its arguments; set port in the profile")
    return ExternalRuntime(p.name, cid, port, started)


async def health_answers(port: int) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=HEALTH_TIMEOUT) as s:
            async with s.get(f"http://127.0.0.1:{port}/health") as r:
                return r.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return False


class ExternalManager:
    fleet = None  # nothing to hold or drain: Kiln never takes the GPU

    def __init__(self, cfg: Config, state: StateFile, *, on_event: Callable[[str, str | None, str], Awaitable[None]],
                 runner=run, health: Callable[[int], Awaitable[bool]] = health_answers, clock=time.time):
        self.cfg, self.state, self.on_event = cfg, state, on_event
        self.run, self.health, self.clock = runner, health, clock
        self.runtime: ExternalRuntime | None = None
        # Whether the container answered another read of Kiln's just now (collect/kv_pool.py). It spares the
        # /health request, for which Crucible writes an access line to the journal.
        self.alive: Callable[[ExternalRuntime], bool] = lambda rt: False
        self._silent = 0  # checks in a row that a ready engine missed
        self._said: str | None = None  # the podman failure already logged

    # -- discovery -------------------------------------------------------------
    async def _find(self) -> list[ExternalRuntime] | None:
        """The declared containers that run, newest first; None when podman gave no clear answer."""
        found, error = [], None
        for p in self.cfg.profiles.values():
            try:
                rt = parse_inspect(p, *await self.run("podman", "inspect", "--type", "container", p.container_name,
                                                      timeout=INSPECT_TIMEOUT_S))
            except (InspectError, OSError) as e:  # OSError: podman is not installed
                error = str(e)
                continue
            if rt:
                found.append(rt)
        if error and error != self._said:
            print(f"kiln-dash: podman inspect failed, engine state kept: {error}", flush=True)
        self._said = error
        if not found and error:
            return None
        return sorted(found, key=lambda rt: rt.started_at, reverse=True)

    async def watch(self) -> ActiveState | None:
        """Called every few seconds by kiln-dash. The new state, or None when nothing changed."""
        found = await self._find()
        if found is None:
            return None
        if not found:
            self.runtime, self._silent = None, 0
            return await self._set(None, STOPPED, "no declared engine container runs", self.clock())
        cur, known = self.state.read(), self.runtime
        # Usually one container; with two, the one that answers.
        rt, ok = found[0], False
        for candidate in found:
            if self.alive(candidate) or await self.health(candidate.port):
                rt, ok = candidate, True
                break
        self.runtime = rt
        name = self.cfg.profiles[rt.profile].container_name
        # The container the record is about. After a restart of Kiln only the times can tell.
        same = cur.profile == rt.profile and (known == rt if known else rt.started_at <= cur.since)
        if ok:
            self._silent = 0
            if same and cur.state == READY:
                return None
            # Seen while it loaded: ready from now. Found ready: it served before Kiln looked.
            since = self.clock() if same and cur.state == STARTING else rt.started_at
            return await self._set(rt.profile, READY, f"{name} answers /health", since)
        if same and cur.state == READY:
            self._silent += 1
            if self._silent < SILENT_CHECKS:
                return None
        if same and cur.state == STARTING:
            return None
        since = self.clock() if same else rt.started_at
        return await self._set(rt.profile, STARTING, f"{name} runs and does not answer /health yet", since)

    async def reconcile(self) -> ActiveState:
        await self.watch()
        return self.state.read()

    async def _set(self, profile: str | None, state: str, detail: str, since: float) -> ActiveState | None:
        cur = self.state.read()
        if state == STOPPED and cur.state == STOPPED and cur.since:
            return None
        st = self.state.set(profile, state, None, detail, now=since, phase="load" if state == STARTING else None)
        await self.on_event(state, profile, detail)
        return st

    # -- what a manager can do, refused --------------------------------------------
    async def blocked(self, token: str | None = None) -> str | None:
        return REFUSED

    async def request_switch(self, target: str, token: str | None = None, *, confirm: bool = False,
                             remember: bool = False) -> None:
        raise SwitchRefused(REFUSED)

    async def stop(self, reason: str, token: str | None = None, force: bool = False) -> None:
        raise SwitchRefused(REFUSED)

    def is_probe(self, container: str, ts: float) -> bool:
        return False  # Kiln sends an external engine no test generation
