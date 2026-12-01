# Naming Conventions (disc-ripper-service side)

This is this service's half of the naming pipeline — see
my-media-manager's [`docs/architecture/NAMING_CONVENTIONS.md`](https://github.com/colinmarley/my-media-manager/blob/main/docs/architecture/NAMING_CONVENTIONS.md)
(separate repo — this link only resolves once that file has landed on
`main` there) for the full picture spanning both repos, including the
extras-taxonomy category/folder/suffix table (`EXTRA_SUFFIX_TO_FOLDER`
there / `CONTENT_TYPE_SUFFIX` here — keep them in sync if you add a
category). If working locally, both repos are normally checked out as
siblings (`../my-media-manager/docs/architecture/NAMING_CONVENTIONS.md`
relative to this repo's root).

This service is the one place the delivered names are worked out. A
client that wants to show them before a rip asks `POST /naming/preview`
(and `GET /naming/extras-types` for the categories), which call the same
functions as delivery (`job_from_request`, `destination_dir`,
`plan_file_names`); see [API.md](./API.md#naming-naming).

## Delivery folder (`_ingest_folder_name`, `backend/services/job_manager.py`)

```
{title} ({year})                          # no imdb_id
{title} ({year}) [imdbid-{imdb_id}]        # imdb_id supplied
```

Shows additionally get `/Season {season:02d}` appended.

`[imdbid-ttXXXXXXX]` gives my-media-manager's `AutoMatcherService` enough
signal for ≥80% confidence auto-assignment on ingest.

## Delivered filename (`_build_dest_name`)

| Case | Filename |
|---|---|
| Movie, single title | `{title} ({year}).mkv` |
| Movie, multiple titles, no content type | `{title} ({year}) - Version {n}.mkv` |
| Show, episode (from `episode_map` or sequential fallback) | `{title} {episode_code}.mkv` |
| **Title with `content_type` set** | `{title} ({year})-{suffix}.mkv` (or `{title} ({year}) {n}-{suffix}.mkv` for the 2nd+ of the same type) |

`content_type` (from `StartJobRequest.title_content_types`) always wins
over the movie/episode rules above, even on a multi-title disc that would
otherwise get `- Version N` naming.

A movie's extras do not count towards multi-version naming: one feature
plus a trailer delivers as `{title} ({year}).mkv` and
`{title} ({year})-trailer.mkv`.

Delivery never overwrites. If the computed name is already taken (a second
disc of the same film, or a re-rip), ` - Copy {n}` is inserted — before the
extras suffix, which must stay at the end of the stem:
`{title} ({year}) - Copy 2.mkv`, `{title} ({year}) - Copy 2-trailer.mkv`.

Each name is computed from what that file's own disc title was declared to
be (`rip_titles.title_index`), never from the file's position in the rip
directory, so a title that fails to rip cannot shift the names of the rest.

## Rip manifest

Alongside the files, `_rip_manifest.<job8>.json` in the title folder
carries the full record of the rip (disc identity, every title on the
disc, and per delivered file its source title and declared episode or
content type) — see [API.md](./API.md#rip-manifest). Filenames remain the
fallback channel for a consumer that does not read the manifest.

## Why the suffix, not something richer

Delivery is filesystem-only — `_run_deliver()` moves files into the shared
`INGEST_ROOT` bind mount with no other push to
my-media-manager for naming/classification info (there **is** a push for
disc-catalog linking — see below — but not for content type). The filename
suffix is the only channel available, which is why it has to match
my-media-manager's classifier exactly.

## Physical disc linking (separate from naming)

`catalog_disc_id` on a job does **not** affect naming. It travels in the rip
record pushed to my-media-manager (`PUT /api/rips/{job_id}`, see
[API.md](./API.md#sending-the-record-to-my-media-manager)), which links every
delivered file to the disc and its release. If that push fails after
delivery, `POST /api/catalog/link-source` is called as a fallback; the record
itself is kept and retried.
