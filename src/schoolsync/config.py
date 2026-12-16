from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql://schoolsync:schoolsync@localhost:5432/schoolsync"
    test_database_url: str = "postgresql://schoolsync:schoolsync@localhost:5432/schoolsync_test"
    tenants_file: Path = Path("seed/tenants.json")
    log_level: str = "INFO"
    build_workers: int = 2
    copy_batch_size: int = 25000

    @property
    def api_keys(self) -> dict[str, str]:
        """Return mapping of api_key -> tenant_id."""
        if not self.tenants_file.exists():
            return {}
        raw = json.loads(self.tenants_file.read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in raw.items()}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
