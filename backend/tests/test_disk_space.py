"""Free-space checks before a rip and before delivery (sizes are faked)."""
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest

from config.settings import settings
from db.database import SessionLocal
from db.models import DiscScan
from services import job_manager as jm

from tests.test_delivery import _catalog_patches
from tests.test_rip_capture import _job, fake_makemkv

GB = 1024 ** 3


def _scan_with_sizes(sizes: dict[int, int]) -> str:
    scan_id = str(uuid4())
    with SessionLocal() as db:
        db.add(DiscScan(
            id=scan_id,
            parsed={"titles": [{"index": i, "file_size_bytes": s} for i, s in sizes.items()]},
        ))
        db.commit()
    return scan_id


async def _run(job_id, behaviour, monkeypatch) -> list:
    """Process the job with the fake makemkvcon; returns its calls."""
    calls = []
    inner = fake_makemkv(behaviour)

    async def exec_(*args, **kwargs):
        calls.append(args)
        return await inner(*args, **kwargs)

    p1, p2, p3 = _catalog_patches()
    with p1, p2, p3, patch("services.job_manager.asyncio.create_subprocess_exec", new=exec_):
        await jm.job_manager._process_job(job_id)
    return calls


@pytest.mark.asyncio
async def test_rip_refused_when_selected_titles_do_not_fit(make_job, monkeypatch):
    scan_id = _scan_with_sizes({0: 4 * GB, 1: 1 * GB, 2: 30 * GB})
    job_id = make_job(status="queued", title="Too Big", mkv_title_indices=[0, 1],
                      scan_id=scan_id, scan_link="declared")
    monkeypatch.setattr(jm, "_free_bytes", lambda p: int(5.2 * GB))  # 5 GB + 10% = 5.5 GB needed

    calls = await _run(job_id, {0: {"files": ["a.mkv"]}}, monkeypatch)
    job = _job(job_id)
    assert job.status == "failed"
    assert calls == [], "makemkvcon must not start"
    assert job.error == (
        "Not enough free space to rip: about 5.5 GB needed in the rips folder "
        "(the selected titles' sizes plus margin), 5.2 GB free."
    )


@pytest.mark.asyncio
async def test_rip_runs_when_selected_titles_fit(make_job, monkeypatch):
    scan_id = _scan_with_sizes({0: 4 * GB, 1: 1 * GB, 2: 30 * GB})
    job_id = make_job(status="queued", title="Fits", mkv_title_indices=[0, 1],
                      scan_id=scan_id, scan_link="declared")
    monkeypatch.setattr(jm, "_free_bytes", lambda p: 6 * GB)
    await _run(job_id, {0: {"files": ["a.mkv"]}, 1: {"files": ["b.mkv"]}}, monkeypatch)
    assert _job(job_id).status == "done"


@pytest.mark.asyncio
async def test_unknown_sizes_use_the_minimum_and_do_not_block_above_it(make_job, monkeypatch):
    monkeypatch.setattr(settings, "rip_min_free_gb_dvd", 10.0)
    monkeypatch.setattr(jm, "_free_bytes", lambda p: 11 * GB)
    ok = make_job(status="queued", title="No Scan Sizes", mkv_title_indices=[0])
    await _run(ok, {0: {"files": ["a.mkv"]}}, monkeypatch)
    assert _job(ok).status == "done"

    monkeypatch.setattr(jm, "_free_bytes", lambda p: 9 * GB)
    low = make_job(status="queued", title="Low Disk", mkv_title_indices=[0])
    calls = await _run(low, {0: {"files": ["a.mkv"]}}, monkeypatch)
    assert calls == []
    assert _job(low).status == "failed"
    assert _job(low).error == (
        "Not enough free space to rip: about 10.0 GB needed in the rips folder "
        "(the minimum for a DVD), 9.0 GB free."
    )


def test_margin_and_bluray_minimum_are_settings(monkeypatch):
    from db.models import RipJob
    monkeypatch.setattr(settings, "free_space_margin_percent", 0.0)
    monkeypatch.setattr(settings, "rip_min_free_gb_bluray", 50.0)
    scan = DiscScan(parsed={"titles": [{"index": 0, "file_size_bytes": 4 * GB}]})
    assert jm._rip_space_needed(RipJob(disc_type="dvd", mkv_title_indices=[0]), scan)[0] == 4 * GB
    assert jm._rip_space_needed(RipJob(disc_type="bluray", mkv_title_indices=[1]), scan)[0] == 50 * GB


@pytest.mark.asyncio
async def test_delivery_refused_when_the_share_is_full(make_job, monkeypatch):
    job_id = make_job(status="queued", title="Full Share", year=2018, mkv_title_indices=[0])
    monkeypatch.setattr(jm, "_same_filesystem", lambda a, b: False)
    monkeypatch.setattr(jm, "_free_bytes", _ingest_full)
    await _run(job_id, {0: {"files": ["a.mkv"]}}, monkeypatch)

    job = _job(job_id)
    assert job.status == "failed"
    assert job.error.startswith("Not enough free space in the ingest folder: about ")
    assert job.error.endswith("needed for 1 file(s), 0.0 GB free.")
    assert not (Path(settings.ingest_root) / "Full Share (2018)").exists(), "nothing written to the share"


@pytest.mark.asyncio
async def test_delivery_on_the_same_filesystem_needs_no_space(make_job, monkeypatch):
    """A rename needs no room, so a full-looking share does not block it."""
    job_id = make_job(status="queued", title="Same Disk", year=2019, mkv_title_indices=[0])
    monkeypatch.setattr(jm, "_same_filesystem", lambda a, b: True)
    monkeypatch.setattr(jm, "_free_bytes", _ingest_full)
    await _run(job_id, {0: {"files": ["a.mkv"]}}, monkeypatch)
    assert _job(job_id).status == "done"


def _ingest_full(p) -> int:
    """No free space under the ingest root, plenty elsewhere."""
    ingest, p = Path(settings.ingest_root).resolve(), Path(p).resolve()
    return 0 if p == ingest or ingest in p.parents else 100 * GB
