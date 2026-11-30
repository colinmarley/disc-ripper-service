"""Resuming a delivery after a restart, and retrying a failed delivery
without ripping the disc again.

A restart is simulated by an exception that escapes _run_deliver part-way
(the job stays "delivering", as it would in the database of a killed
process), followed by recover_stale_jobs and a run through _process_job.
"""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from services import job_manager as jm
from services.job_manager import INTERRUPTED_DELIVERY_ERROR, job_manager

from tests.test_rip_capture import CATALOG_DISC, _job, _null_log, _show_job, _titles, fake_makemkv

EPISODES = {"0": "S01E01 - Serenity", "1": "S01E02 - The Train Job", "2": "S01E03 - Bushwhacked"}
BEHAVIOUR = {i: {"files": [f"t{i}.mkv"]} for i in range(3)}


class Restart(BaseException):
    """The process dies: nothing after this point runs."""


def _expected(title: str) -> list[str]:
    return sorted(f"{title} {ep}.mkv" for ep in EPISODES.values())


def _dest_dir(job_id: str) -> Path:
    return Path(jm.settings.ingest_root) / jm._ingest_folder_name(_job(job_id)) / "Season 01"


def _ingest_names(job_id: str) -> list[str]:
    folder = _dest_dir(job_id)
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def _rip_names(job_id: str) -> list[str]:
    rip_dir = Path(_job(job_id).rip_dir)
    return sorted(p.name for p in rip_dir.iterdir()) if rip_dir.is_dir() else []


class _Library:
    """Stands in for my-media-manager: records every rip record it is sent."""

    def __init__(self, ok: bool = True):
        self.records: list[dict] = []
        self.ok = ok

    async def put(self, job_id, payload):
        self.records.append(payload)
        return (True, None) if self.ok else (False, "HTTP 503: down")

    def patches(self):
        return (
            patch("services.job_manager.catalog_client.get_disc", new=AsyncMock(return_value=CATALOG_DISC)),
            patch("services.job_manager.catalog_client.put_rip_record", new=self.put),
            patch("services.job_manager.catalog_client.link_delivered_files", new=AsyncMock(return_value=True)),
        )


async def _rip(job_id: str):
    with patch("services.job_manager.asyncio.create_subprocess_exec", new=fake_makemkv(BEHAVIOUR)):
        await job_manager._run_rip(job_id, _null_log)


async def _deliver_until_restart(job_id: str, monkeypatch, after_files: int, library=None):
    """Rip, then deliver until the process 'dies' as file ``after_files + 1`` starts."""
    await _rip(job_id)
    real_deliver = jm._deliver_file
    calls = [0]

    def _deliver(*args):
        if calls[0] == after_files:
            raise Restart()
        calls[0] += 1
        real_deliver(*args)

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    p1, p2, p3 = (library or _Library()).patches()
    with p1, p2, p3, pytest.raises(Restart):
        await job_manager._run_deliver(job_id, _null_log)
    monkeypatch.setattr(jm, "_deliver_file", real_deliver)
    assert _job(job_id).status == "delivering"


async def _resume(job_id: str, library: "_Library"):
    p1, p2, p3 = library.patches()
    with p1, p2, p3, patch("services.job_manager.asyncio.create_subprocess_exec",
                           new=AsyncMock(side_effect=AssertionError("the disc was ripped again"))):
        await job_manager._process_job(job_id)


def _restart() -> None:
    assert job_manager.recover_stale_jobs() == 1


def _assert_delivered_like_uninterrupted(job_id: str, title: str, library: "_Library"):
    job = _job(job_id)
    assert job.status == "done", job.error
    assert job.progress == 100.0
    assert _ingest_names(job_id) == _expected(title)  # nothing else: no temp files, no "Copy 2"
    assert sorted(Path(p).name for p in job.output_paths) == _expected(title)
    for path in job.output_paths:
        assert Path(path).read_bytes().startswith(b"mkv-data-title-")
    assert all(t.status == "delivered" for t in _titles(job_id))
    assert not os.path.exists(job.rip_dir)
    # One rip record, the final one, is sent by the resumed delivery.
    assert [r["status"] for r in library.records] == ["delivered"]
    manifest = json.loads((_dest_dir(job_id).parent / f"_rip_manifest.{job_id[:8]}.json").read_text("utf-8"))
    assert manifest["status"] == "delivered"


# ── Restart during delivery ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_restart_before_any_file_moved_resumes_delivery(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume None")
    await _deliver_until_restart(job_id, monkeypatch, after_files=0)
    assert _ingest_names(job_id) == []

    _restart()
    job = _job(job_id)
    assert (job.status, job.resume_delivery, job.error) == ("queued", True, None)
    assert "will resume" in job.log

    library = _Library()
    await _resume(job_id, library)
    _assert_delivered_like_uninterrupted(job_id, "Resume None", library)


@pytest.mark.asyncio
async def test_restart_after_some_files_resumes_without_copy_names(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Some")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    assert len(_rip_names(job_id)) == 2

    _restart()
    moved = []
    real_deliver = jm._deliver_file

    def _spy(src, dest, *args):
        moved.append(Path(src).name)
        real_deliver(src, dest, *args)

    monkeypatch.setattr(jm, "_deliver_file", _spy)
    library = _Library()
    await _resume(job_id, library)
    assert moved == ["rip_0002.mkv", "rip_0003.mkv"]  # the delivered one is not moved again
    _assert_delivered_like_uninterrupted(job_id, "Resume Some", library)


@pytest.mark.asyncio
async def test_partial_temp_file_is_removed_and_copied_again(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Partial")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    # The second file's copy to the share was cut off half way.
    second = next(t for t in _titles(job_id) if t.status == "ripped")
    dest = Path(second.dest_path)
    partial = dest.with_name(f".{dest.stem}.0badc0de.partial")
    partial.write_bytes(Path(second.rip_path).read_bytes()[:5])

    _restart()
    assert _job(job_id).status == "queued"
    library = _Library()
    await _resume(job_id, library)
    assert not partial.exists()
    assert dest.read_bytes() == b"mkv-data-title-1-t1.mkv"
    _assert_delivered_like_uninterrupted(job_id, "Resume Partial", library)


@pytest.mark.asyncio
async def test_complete_temp_file_after_its_rename_is_finished(make_job, monkeypatch):
    """Same filesystem: the rip file was renamed to its temp name, then the restart."""
    job_id = _show_job(make_job, "Resume Renamed")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    second = next(t for t in _titles(job_id) if t.status == "ripped")
    dest = Path(second.dest_path)
    partial = dest.with_name(f".{dest.stem}.1234abcd.partial")
    os.rename(second.rip_path, partial)

    _restart()
    library = _Library()
    await _resume(job_id, library)
    assert not partial.exists()
    assert dest.read_bytes() == b"mkv-data-title-1-t1.mkv"
    _assert_delivered_like_uninterrupted(job_id, "Resume Renamed", library)


@pytest.mark.asyncio
async def test_everything_delivered_but_record_unsent_sends_it_once(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Record")
    await _rip(job_id)

    def _die(*_args):
        raise Restart()

    monkeypatch.setattr(jm, "_remove_rip_dir", _die)  # right after the last file
    p1, p2, p3 = _Library().patches()
    with p1, p2, p3, pytest.raises(Restart):
        await job_manager._run_deliver(job_id, _null_log)
    monkeypatch.undo()
    assert all(t.status == "delivered" for t in _titles(job_id))
    assert _job(job_id).status == "delivering"

    _restart()
    moved = []
    monkeypatch.setattr(jm, "_deliver_file", lambda *a: moved.append(a))
    library = _Library()
    await _resume(job_id, library)
    assert moved == []
    _assert_delivered_like_uninterrupted(job_id, "Resume Record", library)


@pytest.mark.asyncio
async def test_delivered_file_the_library_already_took_is_kept_as_delivered(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Taken")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    first = next(t for t in _titles(job_id) if t.status == "delivered")
    os.unlink(first.dest_path)  # the library's watcher moved it into the library

    _restart()
    library = _Library()
    await _resume(job_id, library)
    job = _job(job_id)
    assert job.status == "done"
    assert sorted(Path(p).name for p in job.output_paths) == _expected("Resume Taken")
    assert not any("Copy" in name for name in _ingest_names(job_id))


@pytest.mark.asyncio
async def test_missing_rip_file_fails_the_job_saying_what_is_missing(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Missing")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    rip_dir = _job(job_id).rip_dir
    os.unlink(os.path.join(rip_dir, "rip_0002.mkv"))

    _restart()
    job = _job(job_id)
    assert job.status == "failed"
    assert job.error.startswith(INTERRUPTED_DELIVERY_ERROR)
    assert "rip_0002.mkv" in job.error and "rip_0003.mkv" not in job.error
    assert "ingest folder" in job.error
    assert not job.resume_delivery
    assert os.path.isfile(os.path.join(rip_dir, "rip_0003.mkv"))  # the rip folder is kept


@pytest.mark.asyncio
async def test_delivered_file_that_does_not_match_the_rip_fails_the_job(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Mismatch")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    first = next(t for t in _titles(job_id) if t.status == "delivered")
    Path(first.dest_path).write_bytes(b"something else")

    _restart()
    job = _job(job_id)
    assert job.status == "failed"
    assert Path(first.dest_path).name in job.error and "does not match" in job.error


@pytest.mark.asyncio
async def test_startup_does_not_hash_and_the_worker_checks_the_hash(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Hash")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    first = next(t for t in _titles(job_id) if t.status == "delivered")
    assert first.sha256
    # Same size, different content: only the hash can tell.
    original = Path(first.dest_path).read_bytes()
    Path(first.dest_path).write_bytes(bytes(len(original)))

    def _no_hash(*_a):
        raise AssertionError("startup hashed a file")

    with patch("services.job_manager.probe_service.sha256_file", new=_no_hash):
        _restart()
    assert _job(job_id).status == "queued"

    hashed_in = []
    real_hash = jm.probe_service.sha256_file

    def _spy(path, *a):
        import threading
        hashed_in.append(threading.current_thread() is threading.main_thread())
        return real_hash(path, *a)

    with patch("services.job_manager.probe_service.sha256_file", new=_spy):
        await _resume(job_id, _Library())
    job = _job(job_id)
    assert job.status == "failed"
    assert "sha256" in job.error
    assert hashed_in and not any(hashed_in)  # off the event loop's thread
    assert len(_rip_names(job_id)) == 2  # nothing was moved; the rip folder is kept


@pytest.mark.asyncio
async def test_cancel_during_a_resumed_delivery_behaves_like_a_normal_cancel(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Cancel")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    _restart()

    real_deliver = jm._deliver_file

    def _deliver(src, dest, *args):
        real_deliver(src, dest, *args)
        job_manager.cancel_job(job_id)  # stop is pressed while the second file moves

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    library = _Library()
    await _resume(job_id, library)

    job = _job(job_id)
    assert job.status == "cancelled"
    names = _expected("Resume Cancel")
    assert sorted(Path(p).name for p in job.output_paths) == names[:2]
    assert _ingest_names(job_id) == names[:2]
    assert _rip_names(job_id) == ["rip_0003.mkv"]  # kept: it holds the file not yet moved
    manifest = json.loads((_dest_dir(job_id).parent / f"_rip_manifest.{job_id[:8]}.json").read_text("utf-8"))
    assert manifest["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_of_a_queued_resume_keeps_the_rip_folder(make_job, monkeypatch):
    job_id = _show_job(make_job, "Resume Cancel Queued")
    await _deliver_until_restart(job_id, monkeypatch, after_files=1)
    _restart()
    # The worker has just picked the job up when stop lands, before delivery begins.
    assert job_manager.cancel_job(job_id)
    await _resume(job_id, _Library())
    assert _job(job_id).status == "cancelled"
    assert _rip_names(job_id) == ["rip_0002.mkv", "rip_0003.mkv"]


# ── Retry of a failed delivery ─────────────────────────────────────────────

async def _fail_delivery_on_second_file(job_id: str, monkeypatch, library):
    real_deliver = jm._deliver_file
    calls = [0]

    def _deliver(*args):
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("share unavailable")
        real_deliver(*args)

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    p1, p2, p3 = library.patches()
    with p1, p2, p3, patch("services.job_manager.asyncio.create_subprocess_exec", new=fake_makemkv(BEHAVIOUR)):
        await job_manager._process_job(job_id)
    monkeypatch.setattr(jm, "_deliver_file", real_deliver)
    assert _job(job_id).status == "failed"


@pytest.mark.asyncio
async def test_retry_of_a_failed_delivery_delivers_only(make_job, monkeypatch, client):
    job_id = _show_job(make_job, "Retry Deliver")
    await _fail_delivery_on_second_file(job_id, monkeypatch, _Library())
    assert len(_rip_names(job_id)) == 2

    resp = client.post(f"/jobs/{job_id}/retry")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == job_id  # the same job, not a clone that rips again
    assert body["status"] == "queued" and body["error"] is None
    assert _job(job_id).resume_delivery

    library = _Library()
    await _resume(job_id, library)
    _assert_delivered_like_uninterrupted(job_id, "Retry Deliver", library)


@pytest.mark.asyncio
async def test_retry_rips_again_when_a_rip_file_is_gone(make_job, monkeypatch, client):
    job_id = _show_job(make_job, "Retry Gone")
    await _fail_delivery_on_second_file(job_id, monkeypatch, _Library())
    os.unlink(os.path.join(_job(job_id).rip_dir, "rip_0003.mkv"))

    resp = client.post(f"/jobs/{job_id}/retry")
    assert resp.status_code == 200
    assert resp.json()["id"] != job_id
    assert _job(job_id).status == "failed"


@pytest.mark.asyncio
async def test_retry_of_a_failed_rip_rips_again(make_job, client):
    job_id = _show_job(make_job, "Retry Rip")
    with patch("services.job_manager.asyncio.create_subprocess_exec",
               new=fake_makemkv({i: {"files": [], "returncode": 1} for i in range(3)})):
        await job_manager._process_job(job_id)
    assert _job(job_id).status == "failed"
    assert _job(job_id).delivery_started_at is None

    resp = client.post(f"/jobs/{job_id}/retry")
    assert resp.json()["id"] != job_id


@pytest.mark.asyncio
async def test_retry_of_a_cancelled_delivery_rips_again(make_job, monkeypatch, client):
    job_id = _show_job(make_job, "Retry Cancelled")
    real_deliver = jm._deliver_file

    def _deliver(src, dest, *args):
        real_deliver(src, dest, *args)
        job_manager.cancel_job(job_id)

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    p1, p2, p3 = _Library().patches()
    with p1, p2, p3, patch("services.job_manager.asyncio.create_subprocess_exec", new=fake_makemkv(BEHAVIOUR)):
        await job_manager._process_job(job_id)
    assert _job(job_id).status == "cancelled"
    assert client.post(f"/jobs/{job_id}/retry").json()["id"] != job_id
