from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    bot_token: SecretStr
    telegram_api_base: str = "https://api.telegram.org"
    owner_telegram_id: int = Field(gt=0)
    internal_api_key: SecretStr = Field(min_length=32)
    encryption_key: SecretStr
    postgres_user: str = "autoreply"
    postgres_password: SecretStr
    postgres_db: str = "autoreply"
    postgres_host: str = "postgres"
    postgres_port: int = 5432
    database_url: str = ""
    redis_url: str = "redis://redis:6379/0"
    api_url: str = "http://api:8000"
    llm_provider: Literal["lmstudio", "ollama", "compatible", "llamacpp", "vllm"] = "lmstudio"
    llm_base_url: str = "http://host.docker.internal:1234/v1"
    llm_model: str = ""
    llm_api_key: SecretStr = SecretStr("")
    # Comma-separated EXACT origins. Changing this requires a deployment restart.
    llm_allowed_origins: str = "http://host.docker.internal:1234,http://host.docker.internal:11434"
    llm_parallelism: int = Field(default=2, ge=1, le=16)
    worker_concurrency: int = Field(default=4, ge=1, le=32)
    import_max_bytes: int = Field(default=536870912, ge=1024, le=2147483648)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("encryption_key")
    @classmethod
    def check_key(cls, value: SecretStr) -> SecretStr:
        from cryptography.fernet import Fernet

        Fernet(value.get_secret_value().encode())
        return value

    @property
    def db_url(self) -> str:
        return self.database_url or URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)


@lru_cache
def get_config() -> Config:
    return Config()
