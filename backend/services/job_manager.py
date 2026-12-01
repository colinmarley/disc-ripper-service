"""
Job lifecycle manager.

Each job goes through: queued → ripping → delivering → done | failed | cancelled

Jobs run sequentially in a background asyncio task. A single asyncio.Event
is used to signal when a new job is enqueued so the worker loop wakes up
without polling; on startup the worker first drains the jobs still queued.
"""

import asyncio
import os
import re
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional
from uuid import uuid4

from sqlalchemy.orm import Session

from config.settings import settings
from db.database import SessionLocal
from db.models import DiscScan, RipJob, RipTitle
from services import catalog_client, letterbox_service, makemkv_service, probe_service
from services import manifest as manifest_service
from homelab_logging import setup_logging, get_logger
from homelab_logging.config import LoggingConfig

# Idempotent: this module may be imported directly (e.g. by tests) before
# main.py has had a chance to call setup_logging() itself.
setup_logging(LoggingConfig(project="disc-ripper-service", service="backend"))
logger = get_logger(__name__)


def _safe_name(s: str) -> str:
    """Rip-dir folder name: word characters only, no leading dots (so '..' is empty)."""
    return re.sub(r'[^\w\s\-\.]', '', s).strip().replace(' ', '_').lstrip('.')


# Characters that cannot appear in a file or folder name on the ingest share
# (SMB/Windows rules, a superset of the Linux ones) plus control characters.
_ILLEGAL_IN_NAME = re.compile(r'[/\\:*?"<>|\x00-\x1f\x7f]')

IMDB_ID_RE = re.compile(r"^tt\d+$")


def _safe_title(s: Optional[str]) -> str:
    """Make text safe to use inside one file or folder name, keeping spaces.

    The one helper for every title, show, episode or custom name that ends up
    in a path. It removes path separators and other characters illegal in a
    name, then leading dots (so '..' cannot climb a level and a name never
    turns into a hidden file the library would skip). A name that is already
    valid comes back unchanged.
    """
    return _ILLEGAL_IN_NAME.sub("", str(s or "")).strip().lstrip(".").strip()


def _title_part(title: Optional[str]) -> str:
    return _safe_title(title) or "Untitled"


def path_name_problems(data: dict) -> list[str]:
    """What in a job request cannot be turned into a file name. Checked when
    the job is submitted, so a bad name is rejected before the rip starts."""
    problems = []
    if not _safe_title(data.get("title")):
        problems.append("The title has no characters that can be used in a file name.")
    imdb_id = (data.get("imdb_id") or "").strip()
    if imdb_id and not IMDB_ID_RE.match(imdb_id):
        problems.append(f"imdb_id '{imdb_id}' is not an IMDb id like tt0123456.")
    return problems


def _ingest_folder_name(job: RipJob) -> str:
    base = f"{_title_part(job.title)} ({job.year})"
    imdb_id = _safe_title(job.imdb_id)
    if imdb_id:
        base += f" [imdbid-{imdb_id}]"
    return base


def _episode_filename(ep_value: str, show_title: str) -> str:
    """e.g. 'S01E03 - Pilot' + 'Burn Notice' → 'Burn Notice S01E03 - Pilot.mkv'
    ep_value may be just a code ('S01E03') or code + name ('S01E03 - Pilot').
    """
    return f"{_title_part(show_title)} {_safe_title(ep_value)}.mkv"


# Extras category slug -> filename suffix token. Must match a token
# recognized by my-media-manager's services.extras_taxonomy.EXTRA_SUFFIX_TO_FOLDER
# regex (which matches these tokens at the END of a filename stem) — this
# suffix is the only channel available to communicate a title's content type
# across the filesystem handoff, since delivery has no HTTP push to
# my-media-manager, just a shared bind-mounted ingest folder.
CONTENT_TYPE_SUFFIX: dict[str, str] = {
    "behind_the_scenes": "behindthescenes",
    "deleted_scene": "deletedscene",
    "interview": "interview",
    "featurette": "featurette",
    "trailer": "trailer",
    "scene": "scene",
    "sample": "sample",
    "short": "short",
    "clip": "clip",
    "blooper": "blooper",
    "other": "other",
}

# What each extras category is called in a pick list (GET /naming/extras-types),
# in the order CONTENT_TYPE_SUFFIX lists them.
CONTENT_TYPE_LABELS: dict[str, str] = {
    "behind_the_scenes": "Behind the Scenes",
    "deleted_scene": "Deleted Scene",
    "interview": "Interview",
    "featurette": "Featurette",
    "trailer": "Trailer",
    "scene": "Scene",
    "sample": "Sample",
    "short": "Short",
    "clip": "Clip",
    "blooper": "Blooper",
    "other": "Other",
}


def _build_dest_name(
    media_type: str,
    title: str,
    year: int,
    i: int,
    total: int,
    title_idx: str,
    episode_map: dict,
    season: int,
    content_type: Optional[str] = None,
    content_type_counts: Optional[dict[str, int]] = None,
) -> str:
    """Return the destination filename for the i-th output file (0-indexed).

    `content_type`, when set to a known extras category (main-feature titles
    should pass None), routes the file into a taxonomy-suffixed filename
    instead of the default movie/episode naming — e.g. a trailer becomes
    "Title (Year)-trailer.mkv" rather than "Title (Year) - Version 2.mkv".
    `content_type_counts` (mutated in place) disambiguates multiple files of
    the same content type on one disc.
    """
    title = _title_part(title)
    suffix = CONTENT_TYPE_SUFFIX.get(content_type) if content_type else None
    if suffix:
        counts = content_type_counts if content_type_counts is not None else {}
        counts[content_type] = counts.get(content_type, 0) + 1
        n = counts[content_type]
        number_part = f" {n}" if n > 1 else ""
        return f"{title} ({year}){number_part}-{suffix}.mkv"

    if media_type == "movie":
        dest_name = f"{title} ({year}).mkv"
        if total > 1:
            dest_name = f"{title} ({year}) - Version {i + 1}.mkv"
    else:
        fallback = f"S{season or 1:02d}E{i + 1:02d}"
        ep_code = _safe_title(episode_map.get(title_idx, fallback)) or fallback
        dest_name = _episode_filename(ep_code, title)
    return dest_name


def _extract_msg_text(line: str) -> str:
    """Return the human-readable string from a MSG:/PRGC: line (first quoted field)."""
    m = re.search(r'"([^"]*)"', line)
    return m.group(1) if m else ""


# A job started without a scan_id (older UI) is attached to the most recent
# scan if that scan is newer than this.
INFERRED_SCAN_MAX_AGE = timedelta(hours=6)

# How far the ripped file's duration may differ from the scanned title's
# before it is called out in the manifest.
DURATION_TOLERANCE = 0.02

_MAX_TITLE_MESSAGES = 50

# A job status written only by old versions (there is no encode step now).
LEGACY_ENCODING_STATUS = "encoding"

INTERRUPTED_RIP_ERROR = (
    "The service restarted during the rip, so the rip could not finish. Retry the job to rip again."
)
INTERRUPTED_DELIVERY_ERROR = "The service restarted during delivery and the delivery could not be resumed"
_INTERRUPTED_DELIVERY_ADVICE = (
    "Files already delivered stay in the ingest folder and any others are still in the "
    "rip folder; check both before retrying."
)


def _interrupted_delivery_error(problems: list[str]) -> str:
    return f"{INTERRUPTED_DELIVERY_ERROR}: {'; '.join(problems)}. {_INTERRUPTED_DELIVERY_ADVICE}"


def _names_in(folder: Path) -> set[str]:
    """Lower-cased names of what is in ``folder`` now, from its listing.

    The listing, not ``Path.exists``: on the CIFS share the ingest folder lives
    on, a file another machine moved away keeps answering "exists" from the
    client's cache for hours, while the listing no longer has it. Every extra
    of a later disc was then delivered as "... - Copy 2-clip.mkv".
    """
    try:
        return {entry.lower() for entry in os.listdir(folder)}
    except OSError:
        return set()


class JobCancelled(Exception):
    """The user cancelled the job; raised at the next safe point."""


_COPY_CHUNK = 8 * 1024 * 1024

# Job progress is one 0-100 figure: the rip ends at 60, delivery moves it by
# bytes towards 100, and 100 itself is written only when the job is done.
RIP_PROGRESS_END = 60.0
_DELIVERY_PROGRESS_END = 99.0
# How often a running move's byte count is turned into progress.
_PROGRESS_POLL_SECONDS = 1.0


def _delivery_progress(moved: int, total: int) -> float:
    fraction = min(moved / total, 1.0) if total > 0 else 1.0
    return RIP_PROGRESS_END + (_DELIVERY_PROGRESS_END - RIP_PROGRESS_END) * fraction


_GB = 1024 ** 3


def _gb(n: float) -> str:
    return f"{n / _GB:.1f} GB"


def _free_bytes(path: Path) -> Optional[int]:
    """Free space at ``path`` (or its nearest existing parent); None if unknown."""
    path = Path(path)
    while not path.exists() and path.parent != path:
        path = path.parent
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


def _same_filesystem(a: Path, b: Path) -> bool:
    b = Path(b)
    while not b.exists() and b.parent != b:
        b = b.parent
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _duration(seconds: float) -> str:
    """'6h', '1h 30m', '45m' or '20s' for a time-out in an error message."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    hours, minutes = divmod(seconds // 60, 60)
    if not hours:
        return f"{minutes}m"
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def _with_margin(n: int) -> int:
    return int(n * (1 + max(settings.free_space_margin_percent, 0) / 100))


def _rip_space_needed(job: RipJob, scan: Optional[DiscScan]) -> tuple[int, str]:
    """Bytes the rip needs free, and how that was worked out."""
    sizes = {
        t.get("index"): t.get("file_size_bytes") or 0
        for t in ((scan.parsed or {}).get("titles") or [])
    } if scan is not None else {}
    selected = [sizes.get(i, 0) for i in job.mkv_title_indices]
    if selected and all(selected):
        return _with_margin(sum(selected)), "the selected titles' sizes plus margin"
    min_gb = settings.rip_min_free_gb_bluray if job.disc_type == "bluray" else settings.rip_min_free_gb_dvd
    disc = "Blu-ray" if job.disc_type == "bluray" else "DVD"
    return max(int(min_gb * _GB), _with_margin(sum(selected))), f"the minimum for a {disc}"


def _remove_rip_dir(rip_dir: Optional[str], job_id: str) -> bool:
    """Delete one job's own rip directory; True if it was removed.

    Refuses (and logs) anything that is not a folder named after the job
    strictly inside the configured rips root, a symlink, or a folder that
    holds the ingest root. Never called for delivered files: those live in
    the ingest folder.
    """
    if not rip_dir:
        return False
    path = Path(rip_dir)
    try:
        root = Path(settings.rips_root).resolve()
        target = path.resolve()
        ingest = Path(settings.ingest_root).resolve()
    except OSError:
        return False
    if (
        path.is_symlink()
        or target.name != job_id[:8]
        or root not in target.parents
        or ingest == target
        or target in ingest.parents
    ):
        logger.warning("rip_dir_delete_refused", job_id=job_id, rip_dir=rip_dir)
        return False
    if not target.is_dir():
        return False
    shutil.rmtree(target)
    return True


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _try_rename(src: Path, dest: Path) -> bool:
    """Rename when both paths are on one filesystem; False when they are not."""
    try:
        os.rename(src, dest)
        return True
    except OSError:
        return False


def _move_into(src: Path, tmp: Path, on_bytes: Callable[[int], None], cancel: Optional[threading.Event]) -> bool:
    """Put ``src``'s content at ``tmp``. A rename when it can be (True: ``src``
    is gone); otherwise a chunked copy (False: ``src`` is still there) that
    stops between chunks when ``cancel`` is set, removing what it wrote."""
    if cancel is not None and cancel.is_set():
        raise JobCancelled()
    size = src.stat().st_size
    if _try_rename(src, tmp):
        on_bytes(size)
        return True
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while chunk := fin.read(_COPY_CHUNK):
                if cancel is not None and cancel.is_set():
                    raise JobCancelled()
                fout.write(chunk)
                on_bytes(len(chunk))
        try:
            shutil.copystat(src, tmp)
        except OSError:
            pass  # times/permissions are not worth failing a delivery over
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return False


def _deliver_file(
    src: Path,
    dest: Path,
    on_bytes: Optional[Callable[[int], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> None:
    """Move ``src`` to ``dest`` under a fresh temporary name, then rename it.

    On the CIFS share, a name another machine moved away can stay in the
    client's cache: it answers "exists" and opening it for writing fails with
    EINVAL, while a rename onto it works and clears the stale entry. Writing
    to a name no one has used, then renaming, also means the watcher never
    sees a half-copied ``.mkv``.

    Blocking: run it in a worker thread. ``on_bytes`` is told how many bytes
    have moved; a set ``cancel`` stops a copy between chunks (``JobCancelled``)
    and leaves ``src`` where it was and nothing at ``dest``.
    """
    tmp = dest.with_name(f".{dest.stem}.{uuid4().hex[:8]}.partial")
    renamed = _move_into(src, tmp, on_bytes or (lambda _n: None), cancel)
    try:
        os.replace(tmp, dest)
    except OSError:
        # Put the file back so a retry still has it.
        if renamed:
            os.rename(tmp, src)
        else:
            tmp.unlink(missing_ok=True)
        raise
    if not renamed:
        try:
            src.unlink()
        except OSError:
            pass  # the copy is in place; the rip dir is removed after delivery


def _unique_dest_name(dest_dir: Path, name: str, taken: set[str]) -> str:
    """Return `name`, or a ' - Copy N' variant if it is already used.

    Delivery must never overwrite: a second disc of the same film, or a
    re-rip, lands in the same folder under the same computed name. The
    extras suffix has to stay at the very end of the stem, so the marker
    goes in front of it.
    """
    on_disk = _names_in(dest_dir)

    def used(candidate: str) -> bool:
        return candidate.lower() in taken or candidate.lower() in on_disk

    if not used(name):
        return name
    stem = name[:-4] if name.lower().endswith(".mkv") else name
    tail = ""
    for suffix in CONTENT_TYPE_SUFFIX.values():
        if stem.endswith(f"-{suffix}"):
            stem, tail = stem[: -(len(suffix) + 1)], f"-{suffix}"
            break
    n = 2
    while True:
        candidate = f"{stem} - Copy {n}{tail}.mkv"
        if not used(candidate):
            return candidate
        n += 1


# ── Planning names (the rip job and the naming preview both use these) ──────

def job_from_request(data: dict) -> RipJob:
    """A RipJob for a start-job request, not yet stored: the declared
    ``titles`` filled into ``episode_map`` / ``title_content_types`` the way
    every job gets them."""
    declarations = data.get("titles") or data.get("title_declarations") or None
    episode_map = data.get("episode_map")
    title_content_types = data.get("title_content_types")
    if declarations:
        derived_eps, derived_types = manifest_service.derive_legacy_maps(declarations)
        if not episode_map:
            episode_map = derived_eps or None
        if not title_content_types:
            title_content_types = derived_types or None
    return RipJob(
        id=str(uuid4()),
        disc_type=data["disc_type"],
        media_type=data["media_type"],
        title=data["title"],
        year=data["year"],
        imdb_id=data.get("imdb_id"),
        tmdb_id=data.get("tmdb_id"),
        season=data.get("season"),
        mkv_title_indices=data.get("mkv_title_indices", [0]),
        episode_map=episode_map,
        catalog_disc_id=data.get("catalog_disc_id"),
        title_content_types=title_content_types,
        title_declarations=declarations,
    )


def destination_dir(job: RipJob) -> Path:
    """The ingest folder a job delivers into: the title's folder, and its
    season folder for a show."""
    dest_dir = Path(settings.ingest_root) / _ingest_folder_name(job)
    if job.media_type == "show" and job.season is not None:
        dest_dir = dest_dir / f"Season {job.season:02d}"
    return dest_dir


def extras_type_of(declarations: dict[int, dict], title_index: int) -> Optional[str]:
    """The extras category a title was declared as, or None for a main title."""
    content_type = declarations.get(title_index, {}).get("content_type")
    return content_type if content_type in CONTENT_TYPE_SUFFIX else None


def plan_file_names(job: RipJob, title_indices: list[int], dest_dir: Path) -> list[str]:
    """The delivered file name of each file, in order; ``title_indices`` holds
    the disc title each file came from (a title that made two files is listed
    twice). A name already in ``dest_dir`` gets a ' - Copy N' variant."""
    declarations = manifest_service.declarations_for(job)
    episode_map = job.episode_map or {}
    kinds = [extras_type_of(declarations, idx) for idx in title_indices]
    main_count = sum(1 for kind in kinds if kind is None)
    content_type_counts: dict[str, int] = {}
    taken: set[str] = set()
    names: list[str] = []
    position = 0
    for idx, content_type in zip(title_indices, kinds):
        name = _build_dest_name(
            job.media_type, job.title, job.year,
            position if content_type is None else 0, main_count, str(idx), episode_map, job.season or 1,
            content_type=content_type,
            content_type_counts=content_type_counts,
        )
        if content_type is None:
            position += 1
        name = _unique_dest_name(dest_dir, name, taken)
        taken.add(name.lower())
        names.append(name)
    return names


# ── Resuming a delivery ─────────────────────────────────────────────────────
#
# Each ripped file's RipTitle row records where it came from (rip_path), where
# it goes (dest_path, written for every file before the first one moves) and
# whether it got there (status "delivered"). After a restart, that and what is
# on disk say what is left to do for each file:
#
#   keep     it is complete at its destination (or the row says delivered and
#            the library has already taken it from the ingest folder)
#   promote  the rename into the temp name finished but the final rename did
#            not: the complete temp file is renamed to the destination
#   deliver  it is still in the rip folder: any partial temp copy is removed
#            and the file is delivered as usual
#
# Anything else (a file in neither place, a destination that does not match
# the rip) means the state cannot be trusted, and the job fails.

_PARTIAL_TAIL = re.compile(r"[0-9a-f]{8}\.partial")

# The RipTitle statuses a delivery works through (a resumed one meets both).
_DELIVERABLE = ("ripped", "delivered")


def _partials_for(dest: Path) -> list[Path]:
    """Temporary files ``_deliver_file`` left for ``dest`` (by the folder listing)."""
    prefix = f".{dest.stem}."
    try:
        names = os.listdir(dest.parent)
    except OSError:
        return []
    return sorted(
        dest.parent / n for n in names
        if n.startswith(prefix) and _PARTIAL_TAIL.fullmatch(n[len(prefix):])
    )


def _resume_action(row: RipTitle, check_hash: bool) -> tuple[str, Optional[Path], Optional[str]]:
    """What resuming should do with one file: (action, path, problem).

    ``action`` is keep | promote | deliver, or "fail" with ``problem`` saying
    why. ``path`` is the temp file to promote. With ``check_hash`` a file
    found complete is also hashed against the recorded sha256 (blocking, can
    take minutes: run it in a thread); without it only names and sizes are
    read, which is cheap enough for startup.
    """
    src = Path(row.rip_path)
    src_here = src.is_file()
    dest = Path(row.dest_path) if row.dest_path else None
    expected = row.size_bytes if row.size_bytes is not None else (_file_size(src) if src_here else None)

    def mismatch(path: Path) -> Optional[str]:
        """Why ``path`` is not the ripped file, or None when it is."""
        if expected is None:
            return "no size was recorded to check it against"
        size = _file_size(path)
        if size != expected:
            return f"it is {size} bytes, the rip was {expected}"
        if check_hash and row.sha256:
            try:
                if probe_service.sha256_file(str(path)) != row.sha256:
                    return "its sha256 differs from the rip's"
            except OSError as exc:
                return f"it could not be read ({exc})"
        return None

    if dest is None:
        # Destinations are all recorded before the first file moves, so none moved yet.
        if src_here:
            return "deliver", None, None
        return "fail", None, f"{src.name} is not in the rip folder"

    if dest.name.lower() in _names_in(dest.parent):
        why = mismatch(dest)
        if why is None:
            return "keep", None, None
        return "fail", None, f"{dest.name} in the ingest folder does not match the rip ({why})"

    if row.status == "delivered":
        # Recorded as delivered and gone from the ingest folder: the library took it.
        return "keep", None, None

    if src_here:
        return "deliver", None, None

    # The file was renamed out of the rip folder: it is the temp file, if anywhere.
    for partial in _partials_for(dest):
        if mismatch(partial) is None:
            return "promote", partial, None
    return "fail", None, (
        f"{src.name} is in neither the rip folder nor the ingest folder as {dest.name} "
        "(the library may already have taken it, or it was lost)"
    )


def _resume_plan(rows: list[RipTitle], check_hash: bool) -> tuple[dict[int, tuple[str, Optional[Path]]], list[str]]:
    """``_resume_action`` for every row: ({row id: (action, path)}, problems)."""
    actions: dict[int, tuple[str, Optional[Path]]] = {}
    problems: list[str] = []
    if not rows:
        problems.append("no ripped files are recorded for the job")
    for row in rows:
        action, path, problem = _resume_action(row, check_hash)
        if problem:
            problems.append(problem)
        else:
            actions[row.id] = (action, path)
    return actions, problems


def _failed_titles_note(rows: list[RipTitle], total: int) -> Optional[str]:
    """The rip's own "N of M title(s) failed" note, rebuilt from its rows."""
    failed = [f"{r.title_index} ({r.error})" for r in rows if r.status == "failed"]
    return f"{len(failed)} of {total} title(s) failed: {', '.join(failed)}" if failed else None


class RipLineParser:
    """Turns makemkvcon robot-mode output for one title into log lines,
    progress and per-title facts (read errors, drive label, messages)."""

    _NOISE = (
        "MSG:1005,",  # "MakeMKV vX.Y.Z started"
        "MSG:3007,",  # "Using direct disc access mode"
        "MSG:3025,",  # "Title too short, skipped"
        "PRGT:",      # total-progress label (redundant)
    )
    _SUMMARY = ("MSG:5011,", "MSG:5014,", "MSG:5005,", "MSG:5036,")

    def __init__(self):
        self.fraction: Optional[float] = None
        # Failures to read the disc (damage, dirt). These matter.
        self.read_errors = 0
        # Structure notes MakeMKV works around. Routine on protected DVDs.
        self.source_warnings = 0
        self.drive_label: Optional[str] = None
        self.messages: list[str] = []
        # "Title #N was added (...)" lines: the disc structure as MakeMKV
        # sees it on this run, used to check it is the scanned disc.
        self.added_titles: list[str] = []
        self._last_prgc = ""
        self._warn_files: dict[str, int] = {}

    def warning_summary(self) -> list[str]:
        """One line per source file MakeMKV had to work around."""
        return [
            f"{count} structure warning(s) in {fname}, worked around by MakeMKV"
            for fname, count in self._warn_files.items()
        ]

    def _remember(self, text: str) -> None:
        if text and len(self.messages) < _MAX_TITLE_MESSAGES:
            self.messages.append(text)

    def feed(self, line: str) -> list[str]:
        """Consume one output line; return the lines to write to the job log."""
        if not line:
            return []

        if line.startswith("DRV:"):
            drv = makemkv_service.parse_drv_line(line)
            if drv and drv["label"]:
                self.drive_label = drv["label"]
            return []

        if line.startswith("MSG:3028,"):
            text = _extract_msg_text(line)
            if text:
                self.added_titles.append(text)
            return []

        if line.startswith(self._NOISE):
            return []

        if line.startswith("PRGV:"):
            parts = line[5:].split(",")
            if len(parts) == 3:
                try:
                    current, max_val = int(parts[0]), int(parts[2])
                    if max_val > 0:
                        self.fraction = current / max_val
                except ValueError:
                    pass
            return []

        if line.startswith("PRGC:"):
            msg = _extract_msg_text(line)
            if msg and msg != self._last_prgc:
                self._last_prgc = msg
                return [f"[rip] {msg}"]
            return []

        # MSG:4004 "The source file X is corrupt or invalid at offset N,
        # attempting to work around" is a note about the disc's structure.
        # Discs with structural copy protection produce the same dozens of
        # them on every pass of a title that rips perfectly, so they are
        # counted apart from read errors and summarised once per file.
        if line.startswith("MSG:4004,"):
            self.source_warnings += 1
            m = re.search(r"'([^']+)'", line)
            fname = m.group(1) if m else "unknown"
            self._warn_files[fname] = self._warn_files.get(fname, 0) + 1
            if self._warn_files[fname] == 1:
                return [f"[warn] {fname} has invalid structure — MakeMKV is working around it"]
            return []

        # A real failure to read the disc: MSG:2003 "Error '<scsi error>'
        # occurred while reading '<file>' at offset '<n>'".
        if line.startswith("MSG:2003,") or (line.startswith("MSG:") and "occurred while reading" in line):
            self.read_errors += 1
            text = _extract_msg_text(line)
            if self.read_errors <= 3:
                self._remember(text)
                return [f"[warn] Read error: {text}"]
            if self.read_errors == 4:
                return ["[warn] More read errors (suppressing further warnings; the count is kept)"]
            return []

        if line.startswith(self._SUMMARY):
            text = _extract_msg_text(line)
            if text:
                self._remember(text)
                return [f"[rip] {text}"]
            return []

        if line.startswith("MSG:"):
            self._remember(_extract_msg_text(line))
        return [line]


class JobManager:
    def __init__(self):
        self._new_job_event = asyncio.Event()
        self._active_proc: Optional[asyncio.subprocess.Process] = None
        self._active_job_id: Optional[str] = None
        # Set by cancel_job for the active job; read by the delivery thread.
        self._cancel_requested = threading.Event()
        self._delivery_begun: set[str] = set()
        # Background stops started by cancel_job (kept so they are not collected).
        self._stop_tasks: set[asyncio.Task] = set()
        self._log_subscribers: dict[str, list[asyncio.Queue]] = {}
        self._last_written_progress: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_job(self, data: dict) -> RipJob:
        job = job_from_request(data)
        with SessionLocal() as db:
            # Tie the job to the scan it was configured from. An older UI
            # sends no scan_id, so fall back to the most recent scan; the rip
            # loop drops an inferred link if the drive reports another disc.
            scan = db.get(DiscScan, data["scan_id"]) if data.get("scan_id") else None
            link = "declared" if scan is not None else None
            if scan is None:
                scan = (
                    db.query(DiscScan)
                    .filter(DiscScan.created_at >= datetime.utcnow() - INFERRED_SCAN_MAX_AGE)
                    .order_by(DiscScan.created_at.desc())
                    .first()
                )
                link = "inferred" if scan is not None else None
            if scan is not None:
                job.scan_id, job.scan_link, job.fingerprint = scan.id, link, scan.fingerprint
            db.add(job)
            db.commit()
            db.refresh(job)
        self._new_job_event.set()
        return job

    def get_job(self, job_id: str) -> Optional[RipJob]:
        with SessionLocal() as db:
            return db.get(RipJob, job_id)

    def list_jobs(self, status: Optional[str] = None) -> list[RipJob]:
        with SessionLocal() as db:
            q = db.query(RipJob).order_by(RipJob.created_at.desc())
            if status:
                q = q.filter(RipJob.status == status)
            return q.all()

    def recover_stale_jobs(self) -> int:
        """Deal with the jobs a previous run left in active states.

        Called at startup, before the worker starts (which then picks up the
        jobs still queued). A rip cannot be resumed: the job fails and its
        partial rip folder is removed, so a retry starts clean.

        A delivery is resumed when every ripped file can still be found (in
        the rip folder, at its destination, or as the temp file of its final
        rename): the job is queued again to run delivery only, through the
        worker. Only names and sizes are checked here, so startup stays fast;
        the worker hashes what it keeps before it moves anything. Otherwise
        the job fails with what is missing, and the rip folder is kept.
        """
        with SessionLocal() as db:
            stale = (
                db.query(RipJob)
                # "encoding" is no longer set; a job an old version left in
                # it is failed like an interrupted rip.
                .filter(RipJob.status.in_(("ripping", LEGACY_ENCODING_STATUS, "delivering")))
                .all()
            )
            recovered = []  # (job id, previous status, rip dir, outcome, log note)
            for job in stale:
                previous = job.status
                if previous == "delivering":
                    rows = (
                        db.query(RipTitle)
                        .filter(RipTitle.job_id == job.id, RipTitle.status.in_(_DELIVERABLE),
                                RipTitle.rip_path.isnot(None))
                        .order_by(RipTitle.id).all()
                    )
                    try:
                        _, problems = _resume_plan(rows, check_hash=False)
                    except Exception as exc:  # recovery must not stop the service starting
                        problems = [f"the files could not be checked ({exc})"]
                    if not problems:
                        all_rows = db.query(RipTitle).filter(RipTitle.job_id == job.id).all()
                        job.status = "queued"
                        job.resume_delivery = True
                        job.error = _failed_titles_note(all_rows, len(job.mkv_title_indices or []))
                        job.updated_at = datetime.utcnow()
                        recovered.append((
                            job.id, previous, job.rip_dir, "resumed",
                            "[deliver] The service restarted during delivery; the delivery will "
                            "resume (the disc is not ripped again)",
                        ))
                        continue
                    job.error = _interrupted_delivery_error(problems)
                else:
                    job.error = INTERRUPTED_RIP_ERROR
                job.status = "failed"
                job.updated_at = datetime.utcnow()
                recovered.append((job.id, previous, job.rip_dir, "failed", f"[ERROR] {job.error}"))
            db.commit()

        for job_id, previous, rip_dir, outcome, note in recovered:
            try:
                self._append_log(job_id, note)
                if previous != "delivering" and _remove_rip_dir(rip_dir, job_id):
                    self._append_log(job_id, f"[rip] Removed the unfinished rip folder: {rip_dir}")
            except Exception as exc:  # recovery must not stop the service starting
                logger.warning("stale_job_cleanup_failed", job_id=job_id, error=str(exc))
            if outcome == "resumed":
                logger.warning("interrupted_delivery_resumed", job_id=job_id)
            else:
                self._write_terminal_manifest(job_id, "failed")
        return len(recovered)

    def redeliverable(self, job_id: str) -> bool:
        """A job that failed during delivery and whose files not yet delivered
        are all still in the rip folder: a retry needs to deliver, not rip."""
        job = self.get_job(job_id)
        if job is None or job.status != "failed" or job.delivery_started_at is None:
            return False
        rows = [r for r in self._rip_titles(job_id) if r.status in _DELIVERABLE and r.rip_path]
        if not rows:
            return False
        return all(r.status == "delivered" or Path(r.rip_path).is_file() for r in rows)

    def requeue_delivery(self, job_id: str) -> RipJob:
        """Queue a failed job again to run delivery only (see ``redeliverable``)."""
        rows = self._rip_titles(job_id)
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            job.status = "queued"
            job.resume_delivery = True
            job.error = _failed_titles_note(rows, len(job.mkv_title_indices or []))
            job.updated_at = datetime.utcnow()
            db.commit()
            db.refresh(job)
        self._append_log(job_id, "[deliver] Retry: the rip is still in the rip folder, so only delivery runs again")
        self._new_job_event.set()
        return job

    def cancel_job(self, job_id: str) -> bool:
        if self._active_job_id == job_id:
            # Stops a delivery between files, or within a copy between chunks.
            self._cancel_requested.set()
        if self._active_job_id == job_id and self._active_proc:
            self._stop_active_proc(self._active_proc)
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            if job and job.status in ("queued", "ripping", "delivering"):
                job.status = "cancelled"
                db.commit()
                return True
        return False

    def _stop_active_proc(self, proc) -> None:
        """Stop a running makemkvcon: SIGTERM now, SIGKILL if it has not exited
        after the grace period (``makemkv_service.STOP_GRACE_SECONDS``).

        The stop runs as a background task, so the cancel request returns at
        once. Called from outside an event loop, only the SIGTERM is sent.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                proc.terminate()
            except Exception:
                pass
            return
        task = loop.create_task(makemkv_service.stop_process(proc))
        self._stop_tasks.add(task)
        task.add_done_callback(self._stop_tasks.discard)

    def subscribe_log(self, job_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._log_subscribers.setdefault(job_id, []).append(q)
        return q

    def unsubscribe_log(self, job_id: str, q: asyncio.Queue) -> None:
        subs = self._log_subscribers.get(job_id, [])
        if q in subs:
            subs.remove(q)

    # ------------------------------------------------------------------
    # Worker loop (runs as a background asyncio task)
    # ------------------------------------------------------------------

    async def run_worker(self):
        # Drain the queue first: jobs still queued from before a restart are
        # picked up in order without waiting for someone to submit another.
        while True:
            while True:
                job = self._next_queued()
                if not job:
                    break
                try:
                    await self._process_job(job.id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Never let one job stop the worker, or pick it up forever.
                    logger.error("job_processing_crashed", job_id=job.id, error=str(exc))
                    if self._job_status(job.id) == "queued":
                        self._set_status(job.id, "failed", error=f"The job could not start: {exc}")
            await self._new_job_event.wait()
            self._new_job_event.clear()

    def _next_queued(self) -> Optional[RipJob]:
        with SessionLocal() as db:
            return (
                db.query(RipJob)
                .filter(RipJob.status == "queued")
                .order_by(RipJob.created_at)
                .first()
            )

    # ------------------------------------------------------------------
    # Job processing
    # ------------------------------------------------------------------

    async def _process_job(self, job_id: str):
        self._active_job_id = job_id
        self._cancel_requested = threading.Event()

        # Open full log file for this job
        log_dir = Path(settings.logs_root)
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file_path = str(log_dir / f"{job_id}.log")
        log_fh = open(log_file_path, "a", encoding="utf-8")
        self._update_field(job_id, log_path=log_file_path)

        async def log(line: str):
            self._append_log(job_id, line)
            try:
                log_fh.write(line + "\n")
                log_fh.flush()
            except Exception:
                pass
            for q in list(self._log_subscribers.get(job_id, [])):
                await q.put(line)

        job = self.get_job(job_id)
        resume = bool(job is not None and job.resume_delivery)
        if resume:
            # The rip folder holds the finished rip: nothing below may remove
            # it, even a cancel that lands before delivery starts.
            self._delivery_begun.add(job_id)

        try:
            if not resume:
                await self._run_rip(job_id, log)
            await self._run_deliver(job_id, log, resume=resume)
        except (asyncio.CancelledError, JobCancelled):
            self._set_status(job_id, "cancelled")
            await self._discard_unfinished_rip(job_id, log)
            self._write_terminal_manifest(job_id, "cancelled")
        except Exception as exc:
            self._set_status(job_id, "failed", error=str(exc))
            await log(f"[ERROR] {exc}")
            await self._discard_unfinished_rip(job_id, log)
            self._write_terminal_manifest(job_id, "failed")
        finally:
            self._active_job_id = None
            self._delivery_begun.discard(job_id)
            try:
                log_fh.close()
            except Exception:
                pass
            # Signal EOF to all log subscribers
            for q in list(self._log_subscribers.get(job_id, [])):
                await q.put(None)

    async def _discard_unfinished_rip(self, job_id: str, log) -> None:
        """A job that failed or was cancelled before delivery began: its rip
        dir holds nothing anyone will use (a retry rips into a new folder)."""
        if job_id in self._delivery_begun:
            await log("[rip] Rip folder kept: delivery had started, it holds the files not yet moved")
            return
        job = self.get_job(job_id)
        try:
            if job is not None and _remove_rip_dir(job.rip_dir, job_id):
                await log(f"[rip] Removed the unfinished rip folder: {job.rip_dir}")
        except OSError as exc:
            await log(f"[warn] Could not remove the rip folder: {exc}")

    async def _run_rip(self, job_id: str, log):
        job = self._set_status(job_id, "ripping")
        rip_dir = os.path.join(
            settings.rips_root,
            job.media_type + "s",
            _safe_name(job.title) or "untitled",
            job_id[:8],
        )
        Path(rip_dir).mkdir(parents=True, exist_ok=True)
        self._update_field(job_id, rip_dir=rip_dir, rip_started_at=datetime.utcnow())

        await log(f"[rip] Output dir: {rip_dir}")

        scan = self._get_scan(job.scan_id) if settings.verify_disc_matches_scan else None
        expected_label = (scan.drive_label or "").strip() if scan is not None else ""
        # MakeMKV re-reads the disc structure for every rip and reports each
        # title it finds ("Title #2 was added (23 cell(s), 0:42:22)"). The
        # scan recorded the same lines, so one that the scan never saw means
        # a different disc is in the drive.
        expected_added = {
            m.get("text") for m in ((scan.parsed or {}).get("messages") or [])
            if m.get("code") == 3028
        } if scan is not None else set()
        scan_link = job.scan_link
        duration_scan = self._get_scan(job.scan_id)
        scan_durations = {
            t.get("index"): t.get("duration_seconds", 0)
            for t in ((duration_scan.parsed or {}).get("titles") or [])
        } if duration_scan is not None else {}
        # The job's title indices are the scan's: rip with the minimum title
        # length the scan was made with, or MakeMKV numbers the titles differently.
        minlength = makemkv_service.minlength_args(
            makemkv_service.scan_min_length(duration_scan.parsed) if duration_scan is not None else None
        )
        if minlength:
            await log(f"[rip] Scan included short titles: ripping with {minlength[0]}")

        need, basis = _rip_space_needed(job, duration_scan)
        free = _free_bytes(Path(rip_dir))
        if free is None:
            await log("[warn] Could not read the free space of the rips folder; ripping anyway")
        elif free < need:
            raise RuntimeError(
                f"Not enough free space to rip: about {_gb(need)} needed in the rips folder "
                f"({basis}), {_gb(free)} free."
            )
        else:
            await log(f"[rip] Free space: {_gb(free)} (about {_gb(need)} needed)")

        total = len(job.mkv_title_indices)
        ripped_count = 0
        failed: list[str] = []

        # Rip phase (including each title's hash and probe) occupies 0-60% of
        # overall job progress; delivery takes it from 60 to 100.
        for title_num, idx in enumerate(job.mkv_title_indices, 1):
            await log(f"[rip] ── Title {title_num}/{total} (disc index {idx}) ──")
            # Snapshot before ripping so the files this title produced can be
            # identified afterwards and recorded against this title index.
            before_rip = set(Path(rip_dir).glob("*.mkv"))
            started_at = datetime.utcnow()
            proc = await asyncio.create_subprocess_exec(
                settings.makemkvcon_path,
                "--noscan", "-r", *minlength,
                "mkv", settings.disc_device,
                str(idx),
                rip_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            self._active_proc = proc

            parser = RipLineParser()
            wrong_disc: Optional[str] = None
            rip_timeout = settings.rip_timeout_seconds
            timed_out = False

            try:
                # One makemkvcon run per title; a hung drive must not hold the
                # job (and the drive) forever. 0 or less turns the limit off.
                async with asyncio.timeout(rip_timeout if rip_timeout and rip_timeout > 0 else None):
                    async for raw in proc.stdout:
                        line = raw.decode(errors="replace").rstrip()
                        for out in parser.feed(line):
                            await log(out)
                        if parser.fraction is not None:
                            self._set_progress(job_id, ((title_num - 1) + parser.fraction) / total * RIP_PROGRESS_END)

                        # The disc in the drive must be the one this job was set up from.
                        mismatch: Optional[str] = None
                        if (
                            expected_label and parser.drive_label
                            and parser.drive_label.strip().lower() != expected_label.lower()
                        ):
                            mismatch = f"drive reports '{parser.drive_label}', the scan was of '{expected_label}'"
                        elif expected_added:
                            unknown = next((t for t in parser.added_titles if t not in expected_added), None)
                            if unknown:
                                mismatch = f"the scan has no title matching \"{unknown}\""
                        if mismatch:
                            if scan_link == "declared":
                                # Stop reading: the process is stopped (and
                                # killed if it ignores that) below.
                                wrong_disc = mismatch
                                break
                            # The scan was only assumed to belong to this job.
                            await log(
                                f"[warn] The disc in the drive is not the last scanned disc ({mismatch}) "
                                "— rip continues without scan data"
                            )
                            self._update_field(job_id, scan_id=None, scan_link=None, fingerprint=None)
                            expected_label, expected_added, scan_durations = "", set(), {}

                    if wrong_disc is None:
                        await proc.wait()
            except TimeoutError:
                timed_out = True
            finally:
                # Whatever ended the read (wrong disc, time-out, cancel, an
                # error), makemkvcon must not keep running and hold the drive.
                if wrong_disc is not None or proc.returncode is None:
                    await makemkv_service.stop_process(proc)
                self._active_proc = None
            finished_at = datetime.utcnow()

            if self._job_status(job_id) == "cancelled":
                raise asyncio.CancelledError()
            if timed_out:
                raise RuntimeError(
                    f"The rip of title {title_num}/{total} (disc index {idx}) timed out after "
                    f"{_duration(rip_timeout)} (RIP_TIMEOUT_SECONDS). MakeMKV was stopped, so the drive "
                    "is free again. A scratched or dirty disc is the usual cause: clean it and retry."
                )
            if wrong_disc is not None:
                raise RuntimeError(
                    "The disc in the drive is not the disc this job was configured from "
                    f"({wrong_disc}). Scan the disc again and start a new job."
                )

            new_files = sorted(set(Path(rip_dir).glob("*.mkv")) - before_rip)
            error: Optional[str] = None
            if proc.returncode != 0:
                error = f"makemkvcon exited {proc.returncode}"
            elif not new_files:
                error = "makemkvcon produced no file"

            if error:
                # A non-zero exit leaves partial files behind; never deliver them.
                for partial in new_files:
                    try:
                        partial.unlink()
                    except OSError:
                        pass
                self._add_rip_title(
                    job_id=job_id, title_index=idx, file_seq=0, status="failed", error=error,
                    rip_started_at=started_at, rip_finished_at=finished_at,
                    read_errors=parser.read_errors, messages=parser.messages,
                )
                failed.append(f"{idx} ({error})")
                await log(f"[rip] Title {title_num}/{total} (disc index {idx}) FAILED: {error}")
                continue

            if len(new_files) > 1:
                await log(f"[rip] Title {idx} produced {len(new_files)} files — all are recorded against it")

            for seq, produced in enumerate(new_files):
                # rip_NNNN[_SS].mkv keeps a stable, collision-free name in the
                # rip dir; the title index lives on the RipTitle row.
                suffix = f"_{seq:02d}" if seq else ""
                canonical = Path(rip_dir) / f"rip_{title_num:04d}{suffix}.mkv"
                produced.rename(canonical)
                await log(f"[rip] {produced.name} → {canonical.name}")

                info = await asyncio.to_thread(probe_service.inspect_file, str(canonical))
                messages = list(parser.messages) + parser.warning_summary()
                crop_note = await self._crop_letterbox(canonical, info.get("probe"), log)
                if crop_note:
                    messages.append(crop_note)
                    # Size, hash and streams are those of the file that is delivered.
                    info = await asyncio.to_thread(probe_service.inspect_file, str(canonical))
                probe = info.get("probe") or {}
                scanned = scan_durations.get(idx) or 0
                measured = probe.get("duration_seconds") or 0
                if scanned and measured and len(new_files) == 1:
                    if abs(measured - scanned) / scanned > DURATION_TOLERANCE:
                        note = (
                            f"Duration mismatch: scan said {scanned}s, ripped file is {measured:.0f}s"
                        )
                        messages.append(note)
                        await log(f"[warn] {note}")

                self._add_rip_title(
                    job_id=job_id, title_index=idx, file_seq=seq, status="ripped",
                    makemkv_filename=produced.name, rip_path=str(canonical),
                    size_bytes=info.get("size_bytes"), sha256=info.get("sha256"),
                    probe=info.get("probe"),
                    rip_started_at=started_at, rip_finished_at=finished_at,
                    read_errors=parser.read_errors, messages=messages,
                )
                ripped_count += 1

            # The title's slice is complete only once its files are hashed and probed.
            self._set_progress(job_id, title_num / total * RIP_PROGRESS_END)
            await log(f"[rip] Title {title_num}/{total} done")

        self._update_field(job_id, rip_finished_at=datetime.utcnow())
        if ripped_count == 0:
            raise RuntimeError(f"No titles were ripped. Failed: {', '.join(failed) or 'none attempted'}")
        if failed:
            self._update_field(
                job_id, error=f"{len(failed)} of {total} title(s) failed: {', '.join(failed)}"
            )

    def _plan_destinations(self, job: RipJob, rows: list[RipTitle], dest_dir: Path) -> dict[int, Path]:
        """Destination path for every ripped file, keyed by RipTitle id.

        Names come from what each row's own title index was declared to be —
        never from the file's position in a directory listing.
        """
        names = plan_file_names(job, [row.title_index for row in rows], dest_dir)
        return {row.id: dest_dir / name for row, name in zip(rows, names)}

    async def _crop_letterbox(self, path: Path, probe: Optional[dict], log) -> Optional[str]:
        """Crop bars burned into a letterboxed 4:3 DVD title, in place. Returns the
        note for the title's messages when it was cropped, else None."""
        if not settings.crop_letterboxed_dvds:
            return None
        crop = await asyncio.to_thread(letterbox_service.detect, str(path), probe)
        if crop is None:
            return None
        video = next((s for s in (probe or {}).get("streams") or [] if s.get("codec_type") == "video"), {})
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        interlaced = letterbox_service.is_interlaced(probe)
        await log(f"[crop] {path.name}: bars burned into the picture; re-encoding to "
                  f"{crop.width}x{crop.height}{' (deinterlaced)' if interlaced else ''}")
        refused = await asyncio.to_thread(
            letterbox_service.crop_in_place, str(path), crop, interlaced,
            (probe or {}).get("duration_seconds") or 0,
        )
        if refused:
            await log(f"[warn] {path.name}: kept as ripped, the crop failed ({refused})")
            return f"Letterbox crop failed, kept as ripped: {refused}"
        await log(f"[crop] {path.name} done")
        return letterbox_service.describe(crop, width, height, interlaced)

    def _cancel_event(self, job_id: str) -> threading.Event:
        return self._cancel_requested if self._active_job_id == job_id else threading.Event()

    def _cancel_wanted(self, job_id: str, cancel: threading.Event) -> bool:
        return cancel.is_set() or self._job_status(job_id) == "cancelled"

    async def _run_deliver(self, job_id: str, log, resume: bool = False):
        """Deliver the ripped files. With ``resume``, a delivery that was
        interrupted (or failed) before: files already at their destination are
        kept, and only the rest are moved, under the names planned the first
        time (see ``_resume_action``)."""
        cancel = self._cancel_event(job_id)
        # A cancel that arrived after the last title (while it was hashed or
        # cropped) must not be overwritten by "delivering".
        if self._cancel_wanted(job_id, cancel):
            raise JobCancelled()
        job = self._set_status(job_id, "delivering")
        # From here on a failed or cancelled job keeps its rip dir: it holds
        # the only copy of every file not yet moved.
        self._delivery_begun.add(job_id)
        # Cleared only now: a restart from here on finds the job "delivering".
        self._update_field(job_id, delivery_started_at=datetime.utcnow(), resume_delivery=False)
        dest_dir = destination_dir(job)
        title_dir = Path(settings.ingest_root) / _ingest_folder_name(job)

        await log(f"[deliver] Destination: {dest_dir}")

        rows = self._rip_titles(job_id)
        if not rows and not resume:
            # No per-title records (job ripped by an older version): fall back
            # to pairing the rip dir's files with the selected titles in order.
            for i, src in enumerate(sorted(Path(job.rip_dir).glob("*.mkv"))):
                idx = job.mkv_title_indices[i] if i < len(job.mkv_title_indices) else i
                self._add_rip_title(
                    job_id=job_id, title_index=idx, file_seq=0, status="ripped",
                    rip_path=str(src), size_bytes=src.stat().st_size,
                )
            rows = self._rip_titles(job_id)

        ripped = [r for r in rows if r.status in _DELIVERABLE and r.rip_path]
        actions: dict[int, tuple[str, Optional[Path]]] = {}
        if resume:
            await log("[deliver] Resuming delivery: checking which files are already delivered")
            # Hashing what is kept can take minutes: off the event loop.
            actions, problems = await asyncio.to_thread(_resume_plan, ripped, True)
            if problems:
                raise RuntimeError(f"The delivery cannot be resumed: {'; '.join(problems)}")
            for row in ripped:
                action, path = actions[row.id]
                if action == "keep":
                    await log(f"[deliver] Already delivered: {Path(row.dest_path).name}")
                elif action == "promote":
                    await log(f"[deliver] Complete in its temp file: {path.name}")
                elif row.dest_path:
                    await log(f"[deliver] Still to deliver: {Path(row.rip_path).name}")

        def _expected_size(row: RipTitle) -> int:
            if row.size_bytes is not None and actions.get(row.id, ("deliver",))[0] != "deliver":
                return row.size_bytes
            return _file_size(Path(row.rip_path))

        sizes = {row.id: _expected_size(row) for row in ripped}
        total_bytes = sum(sizes.values())
        to_move = [r for r in ripped if actions.get(r.id, ("deliver",))[0] == "deliver"]

        # Fail before anything is written to the share if the files cannot fit.
        if to_move and not _same_filesystem(Path(to_move[0].rip_path).parent, dest_dir):
            need = _with_margin(sum(sizes[r.id] for r in to_move))
            free = _free_bytes(dest_dir)
            if free is not None and free < need:
                raise RuntimeError(
                    f"Not enough free space in the ingest folder: about {_gb(need)} needed for "
                    f"{len(to_move)} file(s), {_gb(free)} free."
                )
        dest_dir.mkdir(parents=True, exist_ok=True)

        if resume and all(r.dest_path for r in ripped):
            # The names chosen the first time: planning again would see this
            # job's own delivered files and call for "Copy 2" names.
            planned = {r.id: Path(r.dest_path) for r in ripped}
        else:
            planned = self._plan_destinations(job, ripped, dest_dir)
            for row in ripped:
                self._update_rip_title(row.id, dest_path=str(planned[row.id]))

        # The manifest goes into the folder before any file does, so whatever
        # watches the folder can always find the record for a file it sees.
        catalog_disc = await catalog_client.get_disc(job.catalog_disc_id) if job.catalog_disc_id else None
        manifest_folder = self._write_manifest(job_id, "delivering", catalog_disc, str(title_dir))
        if manifest_folder:
            await log(f"[deliver] Manifest: {manifest_folder}")
        else:
            await log("[deliver] Warning: could not write the manifest into the delivery folder")

        # Tell the library which files are coming before the first one lands
        # (a resumed delivery did that before the restart, if it got through).
        if resume and (not to_move or job.library_sync_state == "synced"):
            pass
        elif await self.sync_library(job_id):
            await log("[deliver] Rip record registered with my-media-manager")
        else:
            await log("[deliver] my-media-manager did not take the rip record yet — will retry after delivery")

        moved_before = 0
        self._set_progress(job_id, RIP_PROGRESS_END, force=True)

        delivered = []
        for row in ripped:
            src_path, dest_file = Path(row.rip_path), planned[row.id]
            action, partial = actions.get(row.id, ("deliver", None))
            if action == "keep":
                moved_before += sizes[row.id]
                if row.status != "delivered":
                    self._update_rip_title(row.id, status="delivered")
                delivered.append(str(dest_file))
                continue
            try:
                # Safe point: between files.
                if self._cancel_wanted(job_id, cancel):
                    raise JobCancelled()
                if action == "promote":
                    await log(f"[deliver] Finishing {partial.name} → {dest_file.name}")
                    await asyncio.to_thread(os.replace, partial, dest_file)
                    moved_before += sizes[row.id]
                    self._set_progress(job_id, _delivery_progress(moved_before, total_bytes))
                    self._update_rip_title(row.id, status="delivered")
                    delivered.append(str(dest_file))
                    continue
                if resume:
                    # A copy cut off by the restart: start it again from the rip folder.
                    for stale_tmp in await asyncio.to_thread(_partials_for, dest_file):
                        await asyncio.to_thread(stale_tmp.unlink, True)
                        await log(f"[deliver] Removed an unfinished copy: {stale_tmp.name}")
                await log(f"[deliver] Moving {src_path.name} → {dest_file.name}")
                # A multi-GB copy to the share must not stall the event loop
                # (health checks, progress polling, cancel requests). A cancel
                # stops a copy between chunks and leaves nothing at dest_file.
                moved = [0]

                def _count(n: int, moved=moved) -> None:
                    moved[0] += n

                move = asyncio.ensure_future(
                    asyncio.to_thread(_deliver_file, src_path, dest_file, _count, cancel)
                )
                while not move.done():
                    await asyncio.wait({move}, timeout=_PROGRESS_POLL_SECONDS)
                    self._set_progress(job_id, _delivery_progress(moved_before + moved[0], total_bytes))
                await move
                moved_before += sizes[row.id]
                self._set_progress(job_id, _delivery_progress(moved_before, total_bytes))
            except JobCancelled:
                await self._record_cancelled_delivery(
                    job_id, delivered, len(ripped), catalog_disc, title_dir, log
                )
                raise
            self._update_rip_title(row.id, status="delivered")
            delivered.append(str(dest_file))

        if self._cancel_wanted(job_id, cancel):
            await log("[deliver] Cancel arrived after every file was delivered; finishing the job")

        # Clean up rip dir
        try:
            if _remove_rip_dir(job.rip_dir, job_id):
                await log(f"[deliver] Cleaned rip dir: {job.rip_dir}")
            else:
                await log(f"[deliver] Warning: left the rip dir in place: {job.rip_dir}")
        except Exception as e:
            await log(f"[deliver] Warning: could not clean rip dir: {e}")

        self._update_field(job_id, output_paths=delivered, delivered_at=datetime.utcnow())
        any_failed = any(r.status == "failed" for r in rows)
        self._write_manifest(job_id, "partial" if any_failed else "delivered", catalog_disc, str(title_dir))

        if await self.sync_library(job_id):
            await log(f"[deliver] Rip record stored in my-media-manager ({len(delivered)} file(s))")
        else:
            await log(
                "[deliver] Warning: my-media-manager did not take the rip record "
                f"({self._sync_error(job_id)}) — it is kept here and retried"
            )
            # A library without the rip-record endpoint still gets the disc link.
            if job.catalog_disc_id and delivered:
                linked = await catalog_client.link_delivered_files(delivered, job.catalog_disc_id)
                await log(
                    f"[deliver] Linked {len(delivered)} file(s) to catalog disc {job.catalog_disc_id}"
                    if linked else "[deliver] Warning: could not link files to catalog disc either"
                )

        self._set_progress(job_id, 100.0, force=True)
        self._set_status(job_id, "done")
        await log(f"[deliver] Job complete. {len(delivered)} file(s) delivered.")

    async def _record_cancelled_delivery(
        self, job_id: str, delivered: list[str], total: int,
        catalog_disc: Optional[dict], title_dir: Path, log,
    ) -> None:
        """Record what a cancelled delivery left where: delivered files stay in
        the ingest folder, the others stay in the rip dir."""
        self._update_field(job_id, output_paths=delivered)
        await log(
            f"[deliver] Cancelled: {len(delivered)} of {total} file(s) were delivered; "
            "the rest are still in the rip folder"
        )
        try:
            self._write_manifest(job_id, "cancelled", catalog_disc, str(title_dir))
            if delivered:
                await self.sync_library(job_id)
        except Exception as exc:  # never mask the cancel itself
            logger.warning("cancelled_delivery_record_failed", job_id=job_id, error=str(exc))

    # ------------------------------------------------------------------
    # Manifest
    # ------------------------------------------------------------------

    def _write_manifest(
        self, job_id: str, status: str, catalog_disc: Optional[dict], folder: Optional[str]
    ) -> Optional[str]:
        """Build the manifest from the DB and write it. Returns the path of
        the copy in the delivery folder (None if that write failed)."""
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            scan = db.get(DiscScan, job.scan_id) if job.scan_id else None
            rows = (
                db.query(RipTitle).filter(RipTitle.job_id == job_id).order_by(RipTitle.id).all()
            )
            if catalog_disc is None:
                # Keep the catalog snapshot from an earlier write of this manifest.
                previous = manifest_service.read_stored_manifest(job_id) or {}
                snapshot = previous.get("catalog") or {}
                catalog_disc = {
                    "title": snapshot.get("title"), "barcode": snapshot.get("barcode"),
                    "discNumber": snapshot.get("disc_number"), "edition": snapshot.get("edition"),
                    "format": snapshot.get("format"), "setId": snapshot.get("release_id"),
                }
            payload = manifest_service.build_manifest(job, scan, rows, catalog_disc, status)
            paths = manifest_service.write_manifest(payload, folder)
            job.manifest_path = paths["stored"]
            db.commit()
            return paths["folder"]

    # ------------------------------------------------------------------
    # Library sync (outbox)
    # ------------------------------------------------------------------

    async def sync_library(self, job_id: str) -> bool:
        """Send the job's stored manifest to my-media-manager.

        The outcome is recorded on the job (`library_sync_state` = synced |
        failed, with the error), so a rip made while the library was down is
        picked up by `run_sync_worker` or `POST /jobs/sync-all`.
        """
        payload = manifest_service.read_stored_manifest(job_id)
        if payload is None:
            return False
        ok, error = await catalog_client.put_rip_record(job_id, payload)
        self._update_sync(job_id, "synced" if ok else "failed", None if ok else error)
        if not ok:
            logger.warning("library_sync_failed", job_id=job_id, error=error)
        return ok

    def mark_sync_pending(self, job_id: str) -> None:
        """The stored manifest changed (e.g. a file was renamed): send it again."""
        self._update_sync(job_id, "pending", None)

    def unsynced_job_ids(self) -> list[str]:
        """Delivered jobs whose record has not reached the library."""
        with SessionLocal() as db:
            rows = (
                db.query(RipJob.id)
                .filter(
                    RipJob.status == "done",
                    RipJob.manifest_path.isnot(None),
                    RipJob.library_sync_state.in_(("pending", "failed")),
                )
                .order_by(RipJob.created_at)
                .all()
            )
            return [row[0] for row in rows]

    async def sync_all(self, include_synced: bool = False) -> dict:
        """Push every delivered job's record. With `include_synced`, also the
        ones already sent and the ones never tried (a backfill)."""
        if include_synced:
            with SessionLocal() as db:
                ids = [
                    row[0] for row in db.query(RipJob.id)
                    .filter(RipJob.status == "done", RipJob.manifest_path.isnot(None))
                    .order_by(RipJob.created_at).all()
                ]
        else:
            ids = self.unsynced_job_ids()
        synced, failed = [], []
        for job_id in ids:
            (synced if await self.sync_library(job_id) else failed).append(job_id)
        return {"synced": synced, "failed": failed}

    async def run_sync_worker(self):
        """Retry rip records the library has not taken yet."""
        while True:
            await asyncio.sleep(max(5, settings.library_sync_interval_seconds))
            try:
                for job_id in self.unsynced_job_ids():
                    if job_id != self._active_job_id:
                        await self.sync_library(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the loop must survive anything
                logger.warning("library_sync_worker_error", error=str(exc))

    def _update_sync(self, job_id: str, state: str, error: Optional[str]) -> None:
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            if job is not None:
                job.library_sync_state = state
                job.library_sync_error = error
                db.commit()

    def _sync_error(self, job_id: str) -> str:
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            return (job.library_sync_error if job else None) or "no response"

    def _write_terminal_manifest(self, job_id: str, status: str) -> None:
        """Keep a record of failed/cancelled jobs too (ripper volume only)."""
        try:
            self._write_manifest(job_id, status, None, None)
        except Exception as exc:  # never mask the job's own failure
            logger.warning("manifest_write_failed", job_id=job_id, error=str(exc))

    def rename_delivered_file(self, job_id: str, old_path: str, new_path: str) -> None:
        """Keep the per-title record and both manifest copies in step with a
        rename of a delivered file."""
        with SessionLocal() as db:
            for row in db.query(RipTitle).filter(
                RipTitle.job_id == job_id, RipTitle.dest_path == old_path
            ):
                row.dest_path = new_path
            db.commit()
        previous = manifest_service.read_stored_manifest(job_id)
        if previous is None:
            return
        job = self.get_job(job_id)
        title_dir = Path(settings.ingest_root) / _ingest_folder_name(job)
        self._write_manifest(
            job_id, previous.get("status", "delivered"), None,
            str(title_dir) if title_dir.is_dir() else None,
        )
        # The library keys the record by path: it has to hear about the rename.
        self.mark_sync_pending(job_id)

    # ------------------------------------------------------------------
    # Per-title records
    # ------------------------------------------------------------------

    def _add_rip_title(self, **fields) -> None:
        with SessionLocal() as db:
            db.add(RipTitle(**fields))
            db.commit()

    def _update_rip_title(self, row_id: int, **fields) -> None:
        with SessionLocal() as db:
            row = db.get(RipTitle, row_id)
            for k, v in fields.items():
                setattr(row, k, v)
            db.commit()

    def _rip_titles(self, job_id: str) -> list[RipTitle]:
        with SessionLocal() as db:
            return db.query(RipTitle).filter(RipTitle.job_id == job_id).order_by(RipTitle.id).all()

    def rip_titles(self, job_id: str) -> list[RipTitle]:
        return self._rip_titles(job_id)

    def _get_scan(self, scan_id: Optional[str]) -> Optional[DiscScan]:
        if not scan_id:
            return None
        with SessionLocal() as db:
            return db.get(DiscScan, scan_id)

    def _job_status(self, job_id: str) -> Optional[str]:
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            return job.status if job else None

    # ------------------------------------------------------------------
    # DB helpers
    # ------------------------------------------------------------------

    def _set_status(self, job_id: str, status: str, error: Optional[str] = None) -> RipJob:
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            job.status = status
            job.updated_at = datetime.utcnow()
            if error is not None:
                job.error = error
            db.commit()
            db.refresh(job)
            terminal = status in ("done", "failed", "cancelled")
            duration_seconds = (
                (job.updated_at - job.created_at).total_seconds() if terminal and job.created_at else None
            )
            if status in ("failed", "cancelled"):
                logger.warning(
                    "job_status_changed",
                    job_id=job_id, status=status, title=job.title, error=error,
                    duration_seconds=duration_seconds,
                )
            else:
                logger.info(
                    "job_status_changed",
                    job_id=job_id, status=status, title=job.title,
                    duration_seconds=duration_seconds,
                )
            return job

    def _set_progress(self, job_id: str, value: float, force: bool = False) -> None:
        """Write progress to DB only when it moves by ≥2 points (avoids per-PRGV-line writes)."""
        last = self._last_written_progress.get(job_id, -99)
        if not force and abs(value - last) < 2.0:
            return
        self._last_written_progress[job_id] = value
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            if job:
                job.progress = round(value, 1)
                job.updated_at = datetime.utcnow()
                db.commit()

    def _update_field(self, job_id: str, **kwargs):
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            for k, v in kwargs.items():
                setattr(job, k, v)
            job.updated_at = datetime.utcnow()
            db.commit()

    def _append_log(self, job_id: str, line: str):
        with SessionLocal() as db:
            job = db.get(RipJob, job_id)
            existing = job.log or ""
            # Keep last 200 lines to avoid unbounded DB growth
            lines = existing.splitlines()
            lines.append(line)
            if len(lines) > 500:
                lines = lines[-500:]
            job.log = "\n".join(lines)
            job.updated_at = datetime.utcnow()
            db.commit()


# Singleton
job_manager = JobManager()
