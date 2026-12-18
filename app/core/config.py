from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import PositiveInt, PostgresDsn
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "Согласование договоров"
    debug: bool = False

    database_url: PostgresDsn
    timezone: ZoneInfo = ZoneInfo("Europe/Moscow")
    session_hours: PositiveInt = 8
    storage_root: Path = PROJECT_ROOT / ".storage"
    demo_mode: Literal["off", "snapshot", "full"] = "off"
    demo_model: Path = PROJECT_ROOT / "demo/model.toml"
    demo_credentials: Path = PROJECT_ROOT / ".stands/accounts.txt"
    upload_limit: PositiveInt = 20 * 1024 * 1024
    multipart_overhead: PositiveInt = 64 * 1024
    docx_max_entries: PositiveInt = 1024
    docx_unpacked_limit: PositiveInt = 80 * 1024 * 1024
    docx_xml_limit: PositiveInt = 16 * 1024 * 1024


settings = Settings()
