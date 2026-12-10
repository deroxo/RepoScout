from __future__ import annotations

from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    github_token: str = ""
    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"

    host: str = "0.0.0.0"
    port: int = 8000
    database_path: str = "./data/reposcout.db"

    @property
    def db_file(self) -> Path:
        path = Path(self.database_path)
        if not path.is_absolute():
            project_root = Path(__file__).resolve().parent.parent
            path = project_root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


settings = Settings()
