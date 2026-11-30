from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    host: str = "0.0.0.0"
    port: int = 8083

    # Paths
    rips_root: str = Field(default="/data/media/rips", validation_alias="RIPS_ROOT")
    ingest_root: str = Field(default="/data/ingest", validation_alias="INGEST_ROOT")
    db_path: str = Field(default="/data/ripper/ripper.db", validation_alias="DB_PATH")

    # Tool paths
    makemkvcon_path: str = Field(default="makemkvcon", validation_alias="MAKEMKVCON_PATH")
    ffmpeg_path: str = Field(default="ffmpeg", validation_alias="FFMPEG_PATH")
    ffprobe_path: str = Field(default="ffprobe", validation_alias="FFPROBE_PATH")

    # Disc device
    disc_device: str = Field(default="disc:0", validation_alias="DISC_DEVICE")

    # Seconds to wait for `makemkvcon info` (Blu-ray scans can take minutes)
    scan_timeout_seconds: int = Field(default=300, validation_alias="SCAN_TIMEOUT_SECONDS")

    # Seconds one title's `makemkvcon mkv` run may take before it is stopped
    # and the job fails. Generous: a Blu-ray title takes well under an hour on
    # a healthy disc, a damaged one can crawl for hours. 0 turns it off.
    rip_timeout_seconds: int = Field(default=6 * 3600, validation_alias="RIP_TIMEOUT_SECONDS")

    # Compute a sha256 of every ripped file before delivery (adds roughly a
    # minute per 30 GB title on NVMe).
    hash_ripped_files: bool = Field(default=True, validation_alias="HASH_RIPPED_FILES")

    # Crop bars burned into a 4:3 SD frame (a non-anamorphic widescreen DVD) by
    # re-encoding just those titles; every other title keeps the disc's video.
    crop_letterboxed_dvds: bool = Field(default=True, validation_alias="CROP_LETTERBOXED_DVDS")
    letterbox_crf: int = Field(default=18, validation_alias="LETTERBOX_CRF")
    letterbox_preset: str = Field(default="slow", validation_alias="LETTERBOX_PRESET")
    letterbox_timeout_seconds: int = Field(default=3 * 3600, validation_alias="LETTERBOX_TIMEOUT_SECONDS")

    # Free-space checks. Before a rip, the rips folder needs the selected
    # titles' sizes from the scan plus the margin; when the scan has no size
    # for a title, the minimum for the disc type instead. Before delivery, the
    # ingest folder needs the files' sizes plus the margin (skipped when the
    # rip dir is on the same filesystem, where delivery is a rename).
    free_space_margin_percent: float = Field(default=10.0, validation_alias="FREE_SPACE_MARGIN_PERCENT")
    rip_min_free_gb_dvd: float = Field(default=10.0, validation_alias="RIP_MIN_FREE_GB_DVD")
    rip_min_free_gb_bluray: float = Field(default=50.0, validation_alias="RIP_MIN_FREE_GB_BLURAY")

    # Fail a job whose scan was explicitly chosen if the drive turns out to
    # hold a different disc. Turn off if it ever rejects the right disc.
    verify_disc_matches_scan: bool = Field(default=True, validation_alias="VERIFY_DISC_MATCHES_SCAN")

    # A rip must name the catalogued disc it is ripping (catalog_disc_id).
    require_catalog_disc: bool = Field(default=True, validation_alias="REQUIRE_CATALOG_DISC")

    # How often rip records that have not reached my-media-manager are retried.
    library_sync_interval_seconds: int = Field(default=60, validation_alias="LIBRARY_SYNC_INTERVAL_SECONDS")

    # Recorded in the rip manifest so the library knows which machine ripped.
    host_id: str = Field(default="disc-ripper", validation_alias="HOST_ID")

    # Log file storage
    logs_root: str = Field(default="/data/ripper/logs", validation_alias="LOGS_ROOT")

    # LocalAI AI analysis
    localai_url: str = Field(default="http://localhost:8080", validation_alias="LOCALAI_URL")
    localai_api_key: str = Field(default="", validation_alias="LOCALAI_API_KEY")
    localai_analysis_model: str = Field(default="qwen2.5-14b", validation_alias="LOCALAI_ANALYSIS_MODEL")

    # my-media-manager's Postgres-backed catalog API — canonical source of truth
    # for physical disc records (see backend/services/catalog_client.py).
    media_manager_api_url: str = Field(
        default="http://localhost:8082", validation_alias="MEDIA_MANAGER_API_URL"
    )

    # TMDB — used for movie/show search during rip configuration (services/tmdb_service.py).
    # Kept server-side (unlike the frontend's NEXT_PUBLIC_TMDB_API_KEY, which is
    # client-exposed) so the key never reaches the browser.
    tmdb_api_key: str = Field(default="", validation_alias="TMDB_API_KEY")
    tmdb_base_url: str = Field(default="https://api.themoviedb.org/3", validation_alias="TMDB_BASE_URL")

    # Shared secret between this service and my-media-manager, used both ways:
    # every inbound request except GET /health must carry
    # `Authorization: Bearer <token>`, and every call to MEDIA_MANAGER_API_URL
    # sends it. Empty leaves the service open (a warning is logged at startup).
    ripper_service_token: str = Field(default="", validation_alias="RIPPER_SERVICE_TOKEN")

    # Comma-separated origins allowed to call this API from a browser on
    # another origin. Empty (the default) allows none; my-media-manager calls
    # this API server-side and needs no entry.
    cors_allowed_origins: str = Field(default="", validation_alias="CORS_ALLOWED_ORIGINS")

    @property
    def service_token(self) -> str:
        """The shared token with surrounding whitespace removed ("" when unset)."""
        return (self.ripper_service_token or "").strip()

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    class Config:
        env_file = ".env"
        # A .env that still names a removed setting (HANDBRAKE_PATH) must not
        # stop the service starting.
        extra = "ignore"


settings = Settings()
