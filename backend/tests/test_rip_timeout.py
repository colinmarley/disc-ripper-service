"""A rip that does not finish, or is cancelled, must not leave makemkvcon
holding the drive.

makemkvcon on a damaged disc can hang, and can ignore SIGTERM. A rip now has
a time-out (RIP_TIMEOUT_SECONDS), and both the time-out and a cancel stop the
process with SIGTERM, then SIGKILL after a grace period.
"""

import asyncio
import sys

import pytest

from config.settings import settings
from services import makemkv_service
from services.job_manager import _duration, job_manager

from tests.test_rip_capture import _job

REAL_EXEC = asyncio.create_subprocess_exec


class _StubbornStdout:
    def __init__(self, exited: asyncio.Event):
        self._exited = exited

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self._exited.wait()  # no output until the process is gone
        raise StopAsyncIteration


class _StubbornProc:
    """A makemkvcon that hangs and ignores SIGTERM; only SIGKILL ends it."""

    def __init__(self):
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._exited = asyncio.Event()
        self.stdout = _StubbornStdout(self._exited)

    def terminate(self):
        self.terminated = True  # ignored

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._exited.set()

    async def wait(self):
        await self._exited.wait()
        return self.returncode


@pytest.fixture
def short_grace(monkeypatch):
    monkeypatch.setattr(makemkv_service, "STOP_GRACE_SECONDS", 0.2)


@pytest.fixture
def stubborn(monkeypatch):
    procs: list[_StubbornProc] = []

    async def _exec(*_args, **_kwargs):
        proc = _StubbornProc()
        procs.append(proc)
        return proc

    monkeypatch.setattr("services.job_manager.asyncio.create_subprocess_exec", _exec)
    return procs


@pytest.fixture
def hanging_real(monkeypatch):
    """A real child process that never writes and never exits on its own."""
    started: list = []

    async def _exec(*_args, **kwargs):
        proc = await REAL_EXEC(sys.executable, "-c", "import time; time.sleep(120)", **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr("services.job_manager.asyncio.create_subprocess_exec", _exec)
    yield started
    for proc in started:  # never leave a sleeper behind, whatever the test did
        if proc.returncode is None:
            proc.kill()


async def _wait_for(predicate, timeout: float = 5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out waiting"
        await asyncio.sleep(0.02)


# ── time-out ────────────────────────────────────────────────────────────────

async def test_a_timed_out_rip_fails_the_job_and_stops_makemkvcon(make_job, hanging_real, monkeypatch):
    monkeypatch.setattr(settings, "rip_timeout_seconds", 1)
    job_id = make_job(status="queued", title="Hung Disc", mkv_title_indices=[3])

    await asyncio.wait_for(job_manager._process_job(job_id), timeout=15)

    job = _job(job_id)
    assert job.status == "failed"
    assert "timed out after 1s" in job.error
    assert "disc index 3" in job.error
    assert "RIP_TIMEOUT_SECONDS" in job.error
    assert "drive is free" in job.error
    assert len(hanging_real) == 1 and hanging_real[0].returncode is not None
    assert job_manager._active_proc is None


async def test_a_timed_out_rip_that_ignores_sigterm_is_killed(make_job, stubborn, short_grace, monkeypatch):
    monkeypatch.setattr(settings, "rip_timeout_seconds", 0.3)
    job_id = make_job(status="queued", title="Stubborn Disc", mkv_title_indices=[0])

    await asyncio.wait_for(job_manager._process_job(job_id), timeout=5)

    assert _job(job_id).status == "failed"
    assert "timed out" in _job(job_id).error
    assert stubborn[0].terminated and stubborn[0].killed


async def test_zero_turns_the_time_out_off(make_job, stubborn, monkeypatch):
    monkeypatch.setattr(settings, "rip_timeout_seconds", 0)
    job_id = make_job(status="queued", title="Slow Disc", mkv_title_indices=[0])

    task = asyncio.create_task(job_manager._run_rip(job_id, lambda _l: asyncio.sleep(0)))
    await _wait_for(lambda: stubborn)
    await asyncio.sleep(0.5)
    assert not task.done(), "with no limit, a slow rip keeps going"
    stubborn[0].kill()  # the disc finally finishes (no file: the title fails)
    with pytest.raises(RuntimeError, match="No titles were ripped"):
        await asyncio.wait_for(task, timeout=5)


def test_rip_time_out_default_is_generous():
    from config.settings import Settings

    assert Settings().rip_timeout_seconds >= 4 * 3600


@pytest.mark.parametrize("seconds,text", [(20, "20s"), (2700, "45m"), (21600, "6h"), (5400, "1h 30m")])
def test_duration_text(seconds, text):
    assert _duration(seconds) == text


# ── cancel ──────────────────────────────────────────────────────────────────

async def test_cancel_kills_a_makemkvcon_that_ignores_sigterm(make_job, stubborn, short_grace):
    job_id = make_job(status="queued", title="Cancel Me", mkv_title_indices=[0])

    task = asyncio.create_task(job_manager._process_job(job_id))
    await _wait_for(lambda: stubborn and job_manager._active_proc is stubborn[0])

    assert job_manager.cancel_job(job_id) is True
    await asyncio.wait_for(task, timeout=5)

    proc = stubborn[0]
    assert proc.terminated, "SIGTERM first"
    assert proc.killed, "then SIGKILL once the grace period ran out"
    assert _job(job_id).status == "cancelled"
    assert not job_manager._stop_tasks


async def test_cancel_stops_a_real_makemkvcon(make_job, hanging_real):
    job_id = make_job(status="queued", title="Cancel Real", mkv_title_indices=[0])

    task = asyncio.create_task(job_manager._process_job(job_id))
    await _wait_for(lambda: hanging_real and job_manager._active_proc is hanging_real[0])

    assert job_manager.cancel_job(job_id) is True
    await asyncio.wait_for(task, timeout=15)

    assert hanging_real[0].returncode is not None
    assert _job(job_id).status == "cancelled"


def test_cancel_outside_an_event_loop_still_sends_sigterm():
    proc = _StubbornProc.__new__(_StubbornProc)
    proc.terminated = False
    job_manager._stop_active_proc(proc)
    assert proc.terminated
