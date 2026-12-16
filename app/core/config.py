from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "LLM API Gateway"
    app_env: str = "production"
    debug: bool = False

    @field_validator("debug", mode="before")
    @classmethod
    def parse_debug(cls, v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.lower() in ("true", "1", "yes", "on", "dev", "development")
        return bool(v)

    # Database
    database_url: str
    test_database_url: str = ""
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800

    # Security
    secret_key: str

    # Ollama Provider
    ollama_base_url: str = "http://localhost:11434"

    # Audio Upload Limits
    max_audio_upload_mb: int = 25

    # Google Provider
    google_api_key: str | None = None
    google_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    
    # Numes Provider
    numes_api_key: str | None = None
    numes_base_url: str = "https://api.numes.ai/api/v1"

    # OpenAI Provider
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"

    # TokenHarbor Provider
    tokenharbor_api_key: str | None = None
    tokenharbor_base_url: str = "https://tokenharbor.ai/v1"

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    @model_validator(mode="after")
    def resolve_test_database_url(self) -> "Settings":
        if not self.test_database_url.strip():
            parsed = urlsplit(self.database_url)
            db_path = parsed.path
            if not db_path.endswith("_test"):
                db_path = f"{db_path}_test"
            self.test_database_url = urlunsplit(parsed._replace(path=db_path))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings: Settings = get_settings()
