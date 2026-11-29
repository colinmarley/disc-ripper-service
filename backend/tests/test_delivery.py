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
