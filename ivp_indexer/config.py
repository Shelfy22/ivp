from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    api_key: SecretStr
    database_url: SecretStr | None = None
    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "ivp"
    postgres_user: str = "ivp"
    postgres_password: SecretStr = SecretStr("")
    enable_scheduler: bool = True
    sync_cron: str = "0 3 * * *"
    sync_timezone: str = "Europe/Moscow"
    sync_on_startup: bool = False
    sync_startup_id: str = ""
    scheduler_poll_seconds: float = Field(5, gt=0)
    # None: coalesce all missed fires into one job, regardless of downtime.
    scheduler_misfire_grace_seconds: int | None = Field(None, ge=1)
    worker_poll_seconds: float = Field(2, gt=0)
    heartbeat_seconds: float = Field(10, gt=0)
    job_max_attempts: int = Field(3, ge=1)
    document_max_attempts: int = Field(3, ge=1)
    sftp_host: str = ""
    sftp_port: int = 22
    sftp_username: str = ""
    sftp_password: SecretStr = SecretStr("")
    sftp_private_key_path: str = ""
    sftp_known_hosts_path: str = ""
    sftp_root_path: str = "/OneTeam_docs"
    sftp_timeout: float = Field(30, gt=0)
    enable_ivp_articles: bool = True
    ivp_api_url: str = "https://idev.etm.ru/api/ipro/info/news"
    ivp_article_base_url: str = ""
    ivp_api_code: int = 28
    ivp_class120: str = "4010,4020,402010,402020,402030,402031,402040,402050,402060,402070,402080,402090"
    ivp_page_size: int = Field(30, ge=1, le=1000)
    ivp_max_pages: int = Field(10000, ge=1)
    http_timeout: float = Field(120, gt=0)
    http_retries: int = Field(3, ge=1)
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: SecretStr = SecretStr("")
    qdrant_collection: str = "ivp_documentation"
    ollama_url: str = "http://ollama:11434"
    embedding_model: str = "qwen3-embedder-ft:latest"
    embedding_dimension: int = Field(1024, gt=0)
    embedding_batch_size: int = Field(32, gt=0)
    qdrant_batch_size: int = Field(64, gt=0)
    chunk_size: int = Field(900, ge=64)
    chunk_overlap: int = Field(120, ge=0)
    allowlist_mode: str = "strict"
    allowed_extensions: str = "pdf,doc,docx,xls,xlsx,csv,txt,md"
    temp_dir: Path = Path("tmp")
    max_file_bytes: int = Field(512 * 1024 * 1024, gt=0)
    max_unpacked_bytes: int = Field(2 * 1024**3, gt=0)
    document_timeout_seconds: float = Field(3600, gt=0)
    enable_ocr: bool = False
    enable_yandex_mirror: bool = False
    delete_missing_documents: bool = False

    @field_validator("database_url", "scheduler_misfire_grace_seconds", mode="before")
    @classmethod
    def empty_optional(cls, value):
        return None if value == "" else value

    @model_validator(mode="after")
    def validate_settings(self):
        from .scheduler import Schedule

        if not self.api_key.get_secret_value().strip():
            raise ValueError("API_KEY must not be empty")
        ZoneInfo(self.sync_timezone)
        Schedule(self.sync_cron, self.sync_timezone)
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("CHUNK_OVERLAP must be less than CHUNK_SIZE")
        if self.allowlist_mode not in {"strict", "all"}:
            raise ValueError("ALLOWLIST_MODE must be strict or all")
        # Explicitly reject unsupported optional integrations rather than silently ignore them.
        if self.enable_ocr or self.enable_yandex_mirror or self.delete_missing_documents:
            raise ValueError("OCR, Yandex mirror and automatic deletion are not supported; keep them false")
        return self

    @property
    def extensions(self):
        return {"." + x.strip().lower().lstrip(".") for x in self.allowed_extensions.split(",") if x.strip()}
