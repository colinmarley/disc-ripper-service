"""Titles, shows and episode names that cannot be used in a path as given."""
from pathlib import Path

import pytest

from config.settings import settings
from db.models import RipJob
from services.job_manager import _build_dest_name, _ingest_folder_name, _safe_title, job_manager

from tests.test_rip_capture import _job, _rip_and_deliver


def test_valid_names_are_unchanged():
    for name in ("The Dark Knight", "Amélie", "Ocean's Eleven", "Mr. Nobody", "S01E03 - Pilot"):
        assert _safe_title(name) == name


def test_separators_and_illegal_characters_are_removed():
    assert _safe_title("AC/DC: Live") == "ACDC Live"
    assert _safe_title('What? "Really" <no> | *star*') == "What Really no  star"
    assert _safe_title("a\\b") == "ab"


def test_dot_dot_cannot_climb_or_hide():
    assert _safe_title("..") == ""
    assert _safe_title("../../etc") == "etc"
    assert _safe_title(".hidden") == "hidden"


def test_folder_name_from_title_with_slash():
    job = RipJob(title="AC/DC: Let There Be Rock", year=1980, imdb_id="tt0081011")
    assert _ingest_folder_name(job) == "ACDC Let There Be Rock (1980) [imdbid-tt0081011]"


def test_folder_name_never_empty():
    assert _ingest_folder_name(RipJob(title="//", year=2001, imdb_id=None)) == "Untitled (2001)"


def test_movie_and_episode_file_names_are_cleaned():
    assert _build_dest_name("movie", "Face/Off", 1997, 0, 1, "0", {}, 1) == "FaceOff (1997).mkv"
    assert _build_dest_name(
        "show", "Show", 2002, 0, 1, "0", {"0": "S01E01 - Part 1/2"}, 1
    ) == "Show S01E01 - Part 12.mkv"
    # An episode name with nothing usable falls back to the episode code.
    assert _build_dest_name("show", "Show", 2002, 0, 1, "0", {"0": "///"}, 1) == "Show S01E01.mkv"
    assert _build_dest_name(
        "movie", "Face/Off", 1997, 1, 2, "1", {}, 1, content_type="trailer"
    ) == "FaceOff (1997)-trailer.mkv"


@pytest.mark.asyncio
async def test_title_with_slash_is_delivered_inside_the_ingest_folder(make_job):
    """Used to fail after the whole rip: the '/' made a folder that did not exist."""
    job_id = make_job(status="queued", title="Face/Off", year=1997, mkv_title_indices=[0])
    await _rip_and_deliver(job_id, {0: {"files": ["a.mkv"]}})
    job = _job(job_id)
    assert job.status == "done"
    delivered = Path(job.output_paths[0])
    assert delivered.name == "FaceOff (1997).mkv"
    assert delivered.parent.name == "FaceOff (1997)"
    assert delivered.parent.parent.resolve() == Path(settings.ingest_root).resolve()
    # The real title is still what the library is told.
    assert job.title == "Face/Off"


@pytest.mark.asyncio
async def test_traversal_title_stays_inside_rips_and_ingest(make_job):
    job_id = make_job(status="queued", title="../../escape", year=2000, mkv_title_indices=[0])
    await _rip_and_deliver(job_id, {0: {"files": ["a.mkv"]}})
    job = _job(job_id)
    rips = Path(settings.rips_root).resolve()
    assert rips in Path(job.rip_dir).resolve().parents
    delivered = Path(job.output_paths[0]).resolve()
    assert delivered.parent.parent == Path(settings.ingest_root).resolve()


def _start(client, **overrides):
    body = {"disc_type": "dvd", "media_type": "movie", "title": "Inception", "year": 2010}
    body.update(overrides)
    return client.post("/jobs/start", json=body)


def test_start_rejects_title_with_no_usable_characters(client):
    resp = _start(client, title="/..")
    assert resp.status_code == 400
    assert "file name" in resp.json()["detail"]


def test_start_rejects_bad_imdb_id(client):
    resp = _start(client, imdb_id="../tt1")
    assert resp.status_code == 400
    assert "imdb_id" in resp.json()["detail"]


def test_start_accepts_title_that_needs_cleaning(client):
    resp = _start(client, title="AC/DC: Live", imdb_id="tt0081011")
    assert resp.status_code == 200
    assert resp.json()["title"] == "AC/DC: Live"
    assert job_manager.get_job(resp.json()["id"]).imdb_id == "tt0081011"
