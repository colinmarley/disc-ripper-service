"""What happens to jobs when the service restarts."""
import asyncio
import os
from datetime import datetime
from pathlib import Path

import pytest

from config.settings import settings
from services.job_manager import (
    INTERRUPTED_DELIVERY_ERROR,
    INTERRUPTED_RIP_ERROR,
    JobManager,
    job_manager,
)

from tests.test_rip_capture import _job


async def _run_worker_until(manager: JobManager, done, timeout: float = 3.0):
    worker = asyncio.create_task(JobManager.run_worker(manager))
    try:
        deadline = asyncio.get_running_loop().time() + timeout
        while not done():
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail("the worker did not pick up the queued jobs")
            await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_worker_picks_up_queued_jobs_in_order_at_startup(make_job):
    """No new job is submitted: the ones left queued must still run."""
    # Inserted out of order: the queue order is created_at, not insertion.
    ids = [None] * 3
    for n in (2, 0, 1):
        ids[n] = make_job(status="queued", title=f"Queued {n}", created_at=datetime(2026, 1, 1, 0, 0, n))
    manager = JobManager()
    processed = []

    async def _process(job_id):
        processed.append(job_id)
        manager._set_status(job_id, "done")

    manager._process_job = _process
    await _run_worker_until(manager, lambda: len(processed) == 3)
    assert processed == ids


@pytest.mark.asyncio
async def test_a_job_that_crashes_the_worker_is_failed_and_the_next_runs(make_job):
    first = make_job(status="queued", title="Crashes", created_at=datetime(2026, 1, 1, 0, 0, 0))
    second = make_job(status="queued", title="Runs", created_at=datetime(2026, 1, 1, 0, 0, 1))
    manager = JobManager()
    processed = []

    async def _process(job_id):
        if job_id == first:
            raise OSError("logs folder not writable")
        processed.append(job_id)
        manager._set_status(job_id, "done")

    manager._process_job = _process
    await _run_worker_until(manager, lambda: processed == [second])
    assert _job(first).status == "failed"
    assert "could not start" in _job(first).error


def _job_rip_dir(job_id: str, with_file: bool = True) -> str:
    rip_dir = Path(settings.rips_root) / "movies" / "Restarted" / job_id[:8]
    rip_dir.mkdir(parents=True, exist_ok=True)
    if with_file:
        (rip_dir / "rip_0001.mkv").write_bytes(b"part of a title")
    return str(rip_dir)


def test_interrupted_rip_fails_and_its_partial_rip_is_removed(make_job):
    job_id = make_job(status="ripping", title="Restarted")
    rip_dir = _job_rip_dir(job_id)
    job_manager._update_field(job_id, rip_dir=rip_dir)

    assert job_manager.recover_stale_jobs() == 1
    job = _job(job_id)
    assert job.status == "failed"
    assert job.error == INTERRUPTED_RIP_ERROR
    assert not os.path.exists(rip_dir)
    assert INTERRUPTED_RIP_ERROR in job.log


def test_interrupted_delivery_without_file_records_fails_and_keeps_the_rip_folder(make_job):
    """No per-title records: nothing says what was delivered, so no resume
    (resuming is covered in test_resume_delivery)."""
    job_id = make_job(status="delivering", title="Restarted")
    rip_dir = _job_rip_dir(job_id)
    job_manager._update_field(job_id, rip_dir=rip_dir)

    assert job_manager.recover_stale_jobs() == 1
    job = _job(job_id)
    assert job.status == "failed"
    assert job.error.startswith(INTERRUPTED_DELIVERY_ERROR)
    assert "no ripped files are recorded" in job.error
    assert "ingest folder" in job.error
    assert os.path.isfile(os.path.join(rip_dir, "rip_0001.mkv"))


def test_job_left_in_the_old_encoding_status_is_failed_at_startup(make_job):
    # No current code sets "encoding"; a database from an old version may hold it.
    job_id = make_job(status="encoding", title="Old Version")
    assert job_manager.recover_stale_jobs() == 1
    job = _job(job_id)
    assert job.status == "failed"
    assert job.error == INTERRUPTED_RIP_ERROR


def test_old_encoding_status_is_still_readable_through_the_api(make_job, client):
    job_id = make_job(status="encoding", title="Old Version")
    resp = client.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "encoding"
    assert any(j["id"] == job_id for j in client.get("/jobs").json())


def test_queued_and_finished_jobs_are_left_alone(make_job):
    queued = make_job(status="queued")
    done = make_job(status="done")
    assert job_manager.recover_stale_jobs() == 0
    assert _job(queued).status == "queued"
    assert _job(done).status == "done"
