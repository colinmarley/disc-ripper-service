"""Delivery: moving the ripped files to the ingest folder.

makemkvcon is the scripted fake from test_rip_capture; files are tiny, and a
slow or large move is simulated by patching the move helpers.
"""

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from services import job_manager as jm
from services.job_manager import job_manager

from tests.test_rip_capture import CATALOG_DISC, _job, _null_log, fake_makemkv


def _catalog_patches():
    return (
        patch("services.job_manager.catalog_client.get_disc", new=AsyncMock(return_value=CATALOG_DISC)),
        patch("services.job_manager.catalog_client.put_rip_record", new=AsyncMock(return_value=(True, None))),
        patch("services.job_manager.catalog_client.link_delivered_files", new=AsyncMock(return_value=True)),
    )


async def _rip(job_id: str, behaviour: dict):
    with patch("services.job_manager.asyncio.create_subprocess_exec", new=fake_makemkv(behaviour)):
        await job_manager._run_rip(job_id, _null_log)


def _src_and_dest(tmp_path: Path, data: bytes = b"0123456789" * 100):
    src = tmp_path / "rips" / "rip_0001.mkv"
    src.parent.mkdir()
    src.write_bytes(data)
    dest = tmp_path / "ingest" / "Movie (2020).mkv"
    dest.parent.mkdir()
    return src, dest


def test_copy_across_filesystems_lands_under_the_final_name_only(tmp_path, monkeypatch):
    """Rip dir and share are different filesystems: a chunked copy, then the rename."""
    monkeypatch.setattr(jm, "_try_rename", lambda s, d: False)
    monkeypatch.setattr(jm, "_COPY_CHUNK", 64)
    src, dest = _src_and_dest(tmp_path)
    moved = []
    jm._deliver_file(src, dest, on_bytes=moved.append)
    assert dest.read_bytes() == b"0123456789" * 100
    assert not src.exists()
    assert [p.name for p in dest.parent.iterdir()] == [dest.name]
    assert sum(moved) == 1000 and len(moved) > 1


def test_failed_final_rename_after_a_copy_keeps_the_source(tmp_path, monkeypatch):
    monkeypatch.setattr(jm, "_try_rename", lambda s, d: False)
    src, dest = _src_and_dest(tmp_path)

    def _replace(a, b):
        raise OSError("rename refused")

    monkeypatch.setattr("services.job_manager.os.replace", _replace)
    with pytest.raises(OSError):
        jm._deliver_file(src, dest)
    assert src.exists()
    assert list(dest.parent.iterdir()) == []


# ── P2: cancelling during delivery ─────────────────────────────────────────

def _ingest_mkvs(job_id: str) -> list[str]:
    """Every file in the job's ingest folder except its manifest."""
    folder = Path(jm.settings.ingest_root) / jm._ingest_folder_name(_job(job_id))
    return sorted(p.name for p in folder.iterdir() if not p.name.startswith("_rip_manifest"))


async def _process(job_id: str, behaviour: dict):
    p1, p2, p3 = _catalog_patches()
    with p1, p2, p3, patch("services.job_manager.asyncio.create_subprocess_exec", new=fake_makemkv(behaviour)):
        await job_manager._process_job(job_id)


@pytest.mark.asyncio
async def test_cancel_within_a_copy_stops_it_and_leaves_no_file(make_job, monkeypatch):
    job_id = make_job(status="queued", title="Cancel Mid Copy", year=2012, mkv_title_indices=[0, 1])
    monkeypatch.setattr(jm, "_try_rename", lambda s, d: False)  # the share is another filesystem
    monkeypatch.setattr(jm, "_COPY_CHUNK", 4)
    real_move = jm._move_into

    def _move(src, tmp, on_bytes, cancel):
        def _bytes(n):
            on_bytes(n)
            job_manager.cancel_job(job_id)  # the user presses stop mid-copy
        return real_move(src, tmp, _bytes, cancel)

    monkeypatch.setattr(jm, "_move_into", _move)
    await _process(job_id, {0: {"files": ["a.mkv"]}, 1: {"files": ["b.mkv"]}})

    job = _job(job_id)
    assert job.status == "cancelled"
    assert job.output_paths == []
    assert _ingest_mkvs(job_id) == []  # no .partial, nothing at a final name
    assert sorted(p.name for p in Path(job.rip_dir).glob("*.mkv")) == ["rip_0001.mkv", "rip_0002.mkv"]


@pytest.mark.asyncio
async def test_cancel_between_files_keeps_what_was_delivered(make_job, monkeypatch):
    import json
    job_id = make_job(status="queued", title="Cancel Between", year=2013,
                      mkv_title_indices=[0, 1], title_content_types={"1": "trailer"})
    real_deliver = jm._deliver_file
    calls = []

    def _deliver(src, dest, *args):
        calls.append(dest)
        real_deliver(src, dest, *args)
        job_manager.cancel_job(job_id)

    monkeypatch.setattr(jm, "_deliver_file", _deliver)
    await _process(job_id, {0: {"files": ["a.mkv"]}, 1: {"files": ["b.mkv"]}})

    job = _job(job_id)
    assert job.status == "cancelled"
    assert len(calls) == 1
    assert _ingest_mkvs(job_id) == ["Cancel Between (2013).mkv"]
    assert [Path(p).name for p in job.output_paths] == ["Cancel Between (2013).mkv"]
    manifest = json.loads(
        (Path(calls[0]).parent / f"_rip_manifest.{job_id[:8]}.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_after_the_last_title_is_not_overwritten_by_delivery(make_job):
    """The last title is being hashed/cropped when stop is pressed."""
    job_id = make_job(status="queued", title="Late Cancel", year=2014, mkv_title_indices=[0])
    await _rip(job_id, {0: {"files": ["a.mkv"]}})
    job_manager.cancel_job(job_id)
    with pytest.raises(jm.JobCancelled):
        await job_manager._run_deliver(job_id, _null_log)
    assert _job(job_id).status == "cancelled"
    assert _job(job_id).output_paths == []


# ── P3: the event loop stays responsive during a slow move ─────────────────

@pytest.mark.asyncio
async def test_event_loop_keeps_running_during_a_slow_move(make_job):
    job_id = make_job(status="queued", title="Slow Share", year=2011, mkv_title_indices=[0])
    await _rip(job_id, {0: {"files": ["a.mkv"]}})

    real_deliver = jm._deliver_file

    def _slow_deliver(*args, **kwargs):
        time.sleep(0.6)  # a multi-GB copy to the network share
        return real_deliver(*args, **kwargs)

    ticks = 0
    delivering = True

    async def _ticker():
        nonlocal ticks
        while delivering:
            ticks += 1
            await asyncio.sleep(0.01)

    p1, p2, p3 = _catalog_patches()
    with p1, p2, p3, patch("services.job_manager._deliver_file", new=_slow_deliver):
        ticker = asyncio.create_task(_ticker())
        started = time.monotonic()
        await job_manager._run_deliver(job_id, _null_log)
        elapsed = time.monotonic() - started
        delivering = False
        await ticker

    assert elapsed >= 0.6
    # Blocking the loop for 0.6 s would leave the ticker at a handful of ticks.
    assert ticks >= 20, f"event loop stalled during the move ({ticks} ticks)"
    assert _job(job_id).status == "done"
