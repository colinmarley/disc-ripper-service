"""POST /naming/preview and GET /naming/extras-types: the names a job will
deliver under, from the functions delivery itself uses."""
from pathlib import Path

import pytest

from config.settings import settings
from services.job_manager import CONTENT_TYPE_SUFFIX, job_from_request, plan_file_names, destination_dir

from tests.test_rip_capture import _job, _rip_and_deliver


def _preview(client, **body):
    resp = client.post("/naming/preview", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _names(data):
    return [f["name"] for f in data["files"]]


# ── movies ──────────────────────────────────────────────────────────────────

def test_movie_one_title(client):
    data = _preview(client, media_type="movie", title="Inception", year=2010,
                    imdb_id="tt1375666", mkv_title_indices=[3])
    assert data["folder"] == "Inception (2010) [imdbid-tt1375666]"
    assert data["season_folder"] is None
    assert data["files"] == [
        {"title_index": 3, "name": "Inception (2010).mkv", "content_type": "main_feature", "is_extra": False},
    ]
    assert data["problems"] == []


def test_movie_versions_and_disc_type_optional(client):
    data = _preview(client, media_type="movie", title="Dune", year=2021, mkv_title_indices=[0, 1])
    assert _names(data) == ["Dune (2021) - Version 1.mkv", "Dune (2021) - Version 2.mkv"]


def test_movie_with_extras_numbers_only_main_titles(client):
    data = _preview(
        client, media_type="movie", title="Alien", year=1979, mkv_title_indices=[0, 1, 2, 3],
        title_content_types={"1": "trailer", "3": "trailer"},
    )
    # Two main titles (0 and 2) make versions; the trailers are counted on their own.
    assert _names(data) == [
        "Alien (1979) - Version 1.mkv", "Alien (1979)-trailer.mkv",
        "Alien (1979) - Version 2.mkv", "Alien (1979) 2-trailer.mkv",
    ]


@pytest.mark.parametrize("slug,suffix", sorted(CONTENT_TYPE_SUFFIX.items()))
def test_each_extra_type(client, slug, suffix):
    data = _preview(
        client, media_type="movie", title="Heat", year=1995, mkv_title_indices=[0, 4],
        titles=[{"title_index": 0, "content_type": "main_feature"}, {"title_index": 4, "content_type": slug}],
    )
    assert _names(data) == ["Heat (1995).mkv", f"Heat (1995)-{suffix}.mkv"]
    assert data["files"][1]["content_type"] == slug
    assert data["files"][1]["is_extra"] is True


# ── shows ───────────────────────────────────────────────────────────────────

def test_episode_from_declaration(client):
    data = _preview(
        client, media_type="show", title="Firefly", year=2002, season=1, mkv_title_indices=[0, 1],
        titles=[
            {"title_index": 0, "content_type": "episode", "season": 1, "episode": 2, "episode_name": "The Train Job"},
            {"title_index": 1, "content_type": "episode", "season": 1, "episode": 3},
        ],
    )
    assert data["folder"] == "Firefly (2002)"
    assert data["season_folder"] == "Season 01"
    assert _names(data) == ["Firefly S01E02 - The Train Job.mkv", "Firefly S01E03.mkv"]


def test_episode_from_episode_map_and_fallback_numbering(client):
    data = _preview(
        client, media_type="show", title="Burn Notice", year=2007, season=2, mkv_title_indices=[5, 6],
        episode_map={"5": "S02E04 - Comeback"},
    )
    # Title 6 has no entry: it is numbered by its place among the main titles.
    assert _names(data) == ["Burn Notice S02E04 - Comeback.mkv", "Burn Notice S02E02.mkv"]


def test_multi_episode_title(client):
    data = _preview(
        client, media_type="show", title="Firefly", year=2002, season=1, mkv_title_indices=[0],
        titles=[{"title_index": 0, "content_type": "episode", "season": 1, "episode": 1,
                 "episode_end": 2, "episode_name": "Serenity"}],
    )
    assert _names(data) == ["Firefly S01E01-E02 - Serenity.mkv"]


def test_custom_name_and_special_feature(client):
    data = _preview(
        client, media_type="show", title="The Wire", year=2002, season=1, mkv_title_indices=[0, 7, 8],
        titles=[
            {"title_index": 0, "content_type": "episode", "season": 1, "episode": 1},
            {"title_index": 7, "custom_name": "Making Of"},
            {"title_index": 8, "content_type": "special_feature", "custom_name": "SpecialFeature001"},
        ],
    )
    assert _names(data) == [
        "The Wire S01E01.mkv", "The Wire Making Of.mkv", "The Wire SpecialFeature001.mkv",
    ]


def test_show_extra_and_episode_counting(client):
    data = _preview(
        client, media_type="show", title="Firefly", year=2002, season=1, mkv_title_indices=[0, 1, 2],
        title_content_types={"1": "deleted_scene"},
    )
    assert _names(data) == ["Firefly S01E01.mkv", "Firefly (2002)-deletedscene.mkv", "Firefly S01E02.mkv"]


# ── cleaning ────────────────────────────────────────────────────────────────

def test_characters_that_need_cleaning(client):
    data = _preview(
        client, media_type="show", title="AC/DC: Live?", year=1992, season=1, imdb_id="  tt0123456 ",
        mkv_title_indices=[0, 1, 2],
        episode_map={"0": "S01E01 - Part 1/2", "1": "///"},
        title_content_types={"2": "clip"},
    )
    assert data["folder"] == "ACDC Live (1992) [imdbid-tt0123456]"
    assert _names(data) == [
        "ACDC Live S01E01 - Part 12.mkv",
        "ACDC Live S01E02.mkv",          # nothing usable left: the episode code
        "ACDC Live (1992)-clip.mkv",
    ]
    assert data["problems"] == []


def test_leading_dots_and_unusable_title(client):
    data = _preview(client, media_type="movie", title=".hack", year=2002, mkv_title_indices=[0])
    assert _names(data) == ["hack (2002).mkv"]
    data = _preview(client, media_type="movie", title="/..", year=2002, mkv_title_indices=[0])
    assert data["folder"] == "Untitled (2002)"
    assert _names(data) == ["Untitled (2002).mkv"]
    assert any("file name" in p for p in data["problems"])


def test_bad_imdb_id_is_a_problem_not_an_error(client):
    data = _preview(client, media_type="movie", title="Heat", year=1995, imdb_id="../tt1", mkv_title_indices=[0])
    assert any("imdb_id" in p for p in data["problems"])


def test_repeated_name_in_one_job_and_on_disk(client):
    folder = Path(settings.ingest_root) / "Heat (1995)"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Heat (1995)-trailer.mkv").write_bytes(b"")
    try:
        data = _preview(
            client, media_type="movie", title="Heat", year=1995, mkv_title_indices=[0, 1],
            title_content_types={"0": "trailer"},
        )
        assert _names(data) == ["Heat (1995) - Copy 2-trailer.mkv", "Heat (1995).mkv"]
    finally:
        (folder / "Heat (1995)-trailer.mkv").unlink()


# ── validation ──────────────────────────────────────────────────────────────

def test_bad_media_type_and_empty_selection(client):
    resp = client.post("/naming/preview", json={"media_type": "tv", "title": "X", "year": 2000})
    assert resp.status_code == 400
    resp = client.post("/naming/preview", json={"media_type": "movie", "title": "X", "year": 2000,
                                                "mkv_title_indices": []})
    assert resp.status_code == 400


def test_preview_creates_no_job(client):
    _preview(client, media_type="movie", title="Heat", year=1995, mkv_title_indices=[0])
    assert client.get("/jobs").json() == []


# ── extras types ────────────────────────────────────────────────────────────

def test_extras_types_lists_every_suffix_with_a_label(client):
    resp = client.get("/naming/extras-types")
    assert resp.status_code == 200
    types = resp.json()
    assert [t["value"] for t in types] == list(CONTENT_TYPE_SUFFIX)
    assert {t["value"]: t["suffix"] for t in types} == CONTENT_TYPE_SUFFIX
    assert all(t["label"] and t["label"] != t["value"] for t in types)
    assert next(t for t in types if t["value"] == "behind_the_scenes")["label"] == "Behind the Scenes"


def test_naming_routes_need_the_token(monkeypatch, client):
    monkeypatch.setattr(settings, "ripper_service_token", "test-token-0123456789abcdef")
    assert client.get("/naming/extras-types").status_code == 401
    assert client.post("/naming/preview", json={}).status_code == 401
    ok = client.post(
        "/naming/preview",
        json={"media_type": "movie", "title": "Heat", "year": 1995},
        headers={"Authorization": "Bearer test-token-0123456789abcdef"},
    )
    assert ok.status_code == 200


# ── the preview is what delivery does ───────────────────────────────────────

@pytest.mark.asyncio
async def test_preview_matches_a_real_delivery(make_job):
    request = {
        "disc_type": "dvd", "media_type": "show", "title": "Firefly", "year": 2002, "season": 1,
        "mkv_title_indices": [0, 1, 2],
        "titles": [
            {"title_index": 0, "content_type": "episode", "season": 1, "episode": 1, "episode_end": 2,
             "episode_name": "Serenity"},
            {"title_index": 1, "content_type": "trailer"},
            {"title_index": 2, "custom_name": "Gag/Reel"},
        ],
    }
    job = job_from_request(request)
    planned = plan_file_names(job, job.mkv_title_indices, destination_dir(job))

    job_id = make_job(
        status="queued", media_type="show", title="Firefly", year=2002, season=1,
        mkv_title_indices=[0, 1, 2], episode_map=job.episode_map,
        title_content_types=job.title_content_types, title_declarations=request["titles"],
    )
    await _rip_and_deliver(job_id, {0: {"files": ["a.mkv"]}, 1: {"files": ["b.mkv"]}, 2: {"files": ["c.mkv"]}})
    delivered = [Path(p).name for p in _job(job_id).output_paths]
    assert delivered == planned == [
        "Firefly S01E01-E02 - Serenity.mkv", "Firefly (2002)-trailer.mkv", "Firefly GagReel.mkv",
    ]
