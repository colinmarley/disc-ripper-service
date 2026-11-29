"""Removing a job's rip folder when the job ends before delivery."""
import os
from pathlib import Path

import pytest

from config.settings import settings
from services import job_manager as jm
from services.job_manager import job_manager

from tests.test_delivery import _process
from tests.test_rip_capture import _FakeProc, _job


@pytest.mark.asyncio
async def test_cancel_during_rip_removes_the_rip_folder(make_job, monkeypatch):
    job_id = make_job(status="queued", title="Cancelled Rip", mkv_title_indices=[0])

    async def _exec(*args, **_kwargs):
        (Path(args[-1]) / "partial.mkv").write_bytes(b"half a title")
        job_manager.cancel_job(job_id)
        return _FakeProc([], returncode=-15)

    monkeypatch.setattr("services.job_manager.asyncio.create_subprocess_exec", _exec)
    await job_manager._process_job(job_id)
    job = _job(job_id)
    assert job.status == "cancelled"
    assert job.rip_dir and not Path(job.rip_dir).exists()


@pytest.mark.asyncio
async def test_failed_rip_removes_the_rip_folder(make_job):
    job_id = make_job(status="queued", title="Nothing Ripped", mkv_title_indices=[0])
    await _process(job_id, {0: {"files": ["partial.mkv"], "returncode": 1}})
    job = _job(job_id)
    assert job.status == "failed"
    assert not Path(job.rip_dir).exists()
    # The record of the failure is kept.
    assert job.manifest_path and Path(job.manifest_path).is_file()


@pytest.mark.asyncio
async def test_failed_delivery_keeps_the_rip_folder_and_delivered_files(make_job, monkeypatch):
    job_id = make_job(status="queued", title="Half Delivered", year=2020,
                      mkv_title_indices=[0, 1], title_content_types={"1": "trailer"})
    real_deliver = jm._deliver_file
    calls = []

    def _deliver(src, dest, *args):
        calls.append(dest)
        if len(calls) == 2:
            raise OSError("share went away")
        real_deliver(src, dest, *args)

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    await _process(job_id, {0: {"files": ["a.mkv"]}, 1: {"files": ["b.mkv"]}})

    job = _job(job_id)
    assert job.status == "failed"
    assert Path(calls[0]).is_file(), "a delivered file is never deleted"
    assert [p.name for p in Path(job.rip_dir).glob("*.mkv")] == ["rip_0002.mkv"]


@pytest.mark.asyncio
async def test_successful_delivery_still_removes_the_rip_folder(make_job):
    job_id = make_job(status="queued", title="All Good", mkv_title_indices=[0])
    await _process(job_id, {0: {"files": ["a.mkv"]}})
    job = _job(job_id)
    assert job.status == "done"
    assert not Path(job.rip_dir).exists()
    assert Path(job.output_paths[0]).is_file()


# ── What may be deleted ──────────────────────────────────────────────────

JOB_ID = "abcd1234-0000-0000-0000-000000000000"


def test_refuses_a_folder_outside_the_rips_root(tmp_path):
    outside = tmp_path / "abcd1234"
    outside.mkdir()
    (outside / "keep.mkv").write_bytes(b"x")
    assert jm._remove_rip_dir(str(outside), JOB_ID) is False
    assert (outside / "keep.mkv").exists()


def test_refuses_the_rips_root_and_a_folder_of_another_job():
    root = Path(settings.rips_root)
    root.mkdir(parents=True, exist_ok=True)
    assert jm._remove_rip_dir(str(root), JOB_ID) is False
    other = root / "movies" / "Other" / "ffff0000"
    other.mkdir(parents=True, exist_ok=True)
    assert jm._remove_rip_dir(str(other), JOB_ID) is False
    assert other.is_dir()
    # '..' that climbs out of the job folder is resolved before the check.
    escape = root / "movies" / "abcd1234" / ".."
    assert jm._remove_rip_dir(str(escape), JOB_ID) is False
    assert (root / "movies").is_dir()


def test_removes_the_jobs_own_folder():
    own = Path(settings.rips_root) / "movies" / "Mine" / "abcd1234"
    own.mkdir(parents=True, exist_ok=True)
    (own / "rip_0001.mkv").write_bytes(b"x")
    assert jm._remove_rip_dir(str(own), JOB_ID) is True
    assert not own.exists()


def test_refuses_a_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.mkv").write_bytes(b"x")
    link = Path(settings.rips_root) / "movies" / "Linked" / "abcd1234"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this machine cannot create directory symlinks (Windows without the privilege)")
    try:
        assert jm._remove_rip_dir(str(link), JOB_ID) is False
        assert (target / "keep.mkv").exists()
    finally:
        if link.is_symlink():
            try:
                os.unlink(link)
            except OSError:
                os.rmdir(link)  # a directory symlink on Windows
