from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    host: str = "127.0.0.1"
    port: int = 8787
    database_path: str = "./data/ensemble_copilot.sqlite3"
    workspace_roots: str = "./workspace"
    max_file_bytes: int = 2_000_000
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3.8:27b"
    ollama_embed_model: str = "nomic-embed-text"
    ollama_timeout_seconds: int = 180
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    def roots(self) -> list[Path]:
        return [Path(p.strip()).expanduser().resolve()
                for p in self.workspace_roots.split(";") if p.strip()]

settings = Settings()
