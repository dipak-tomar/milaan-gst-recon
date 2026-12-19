from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Read from MILAAN_* environment variables. Each process is given only the values it needs."""

    model_config = SettingsConfigDict(env_prefix="MILAAN_", extra="ignore")

    # API and worker: a login role that row-level security applies to.
    database_url: str = ""
    # `milaan migrate`, `create-firm` and `seed-demo` only. Never given to the API or the worker.
    admin_database_url: str = ""
    api_db_password: str = ""
    worker_db_password: str = ""
    partner_password: str = ""  # create-firm only

    jwt_secret: str = ""
    token_minutes: int = 480
    max_upload_mb: int = 20
    pool_size: int = 10

    run_lease_seconds: int = Field(default=120, ge=1)
    run_max_attempts: int = 3
    worker_poll_seconds: float = 1.0
    worker_heartbeat_file: str = "/tmp/milaan-worker-heartbeat"  # noqa: S108
