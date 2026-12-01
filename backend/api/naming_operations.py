"""
The names a rip job will deliver under, worked out before the job starts.

A client (my-media-manager's Rip page) shows these instead of naming files
by a copy of the rules: the answer comes from the same functions the job's
delivery calls, so it cannot drift from what the rip produces.
"""

from typing import Optional

from fastapi import APIRouter, HTTPException

from api.job_operations import StartJobRequest
from services import manifest as manifest_service
from services.job_manager import (
    CONTENT_TYPE_LABELS,
    CONTENT_TYPE_SUFFIX,
    _ingest_folder_name,
    destination_dir,
    extras_type_of,
    job_from_request,
    path_name_problems,
    plan_file_names,
)

router = APIRouter(prefix="/naming", tags=["Naming"])


class NamingPreviewRequest(StartJobRequest):
    """A start-job request (POST /jobs/start); the disc type does not change
    any name, so it may be left out."""
    disc_type: Optional[str] = None


@router.get("/extras-types")
async def extras_types():
    """The extras categories a title can be declared as, in pick-list order:
    the slug to send as `content_type`, its label, and the suffix its file
    name ends with ("Title (Year)-trailer.mkv")."""
    return [
        {"value": slug, "label": CONTENT_TYPE_LABELS.get(slug, slug), "suffix": suffix}
        for slug, suffix in CONTENT_TYPE_SUFFIX.items()
    ]


@router.post("/preview")
async def preview_names(req: NamingPreviewRequest):
    """The folder and file names a job started with this request would deliver.

    One file per selected title, in rip order. A name already in the ingest
    folder comes back as its ' - Copy N' variant, as delivery would name it.
    A title that makes several files on the disc, or a title that fails to
    rip, changes the names; that is only known after the rip.
    """
    if req.media_type not in ("movie", "show"):
        raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'show'")
    if not req.mkv_title_indices:
        raise HTTPException(status_code=400, detail="mkv_title_indices must not be empty")
    data = req.model_dump()
    problems = path_name_problems(data)
    data["imdb_id"] = (data.get("imdb_id") or "").strip() or None
    data["disc_type"] = data.get("disc_type") or "dvd"

    job = job_from_request(data)
    dest_dir = destination_dir(job)
    folder = _ingest_folder_name(job)
    season_folder = dest_dir.name if dest_dir.name != folder else None
    indices = list(job.mkv_title_indices)
    names = plan_file_names(job, indices, dest_dir)
    declarations = manifest_service.declarations_for(job)
    return {
        "folder": folder,
        "season_folder": season_folder,
        "files": [
            {
                "title_index": idx,
                "name": name,
                "content_type": declarations.get(idx, {}).get("content_type"),
                "is_extra": extras_type_of(declarations, idx) is not None,
            }
            for idx, name in zip(indices, names)
        ],
        "problems": problems,
    }
