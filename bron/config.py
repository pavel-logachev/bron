"""Настройки приложения из переменных окружения и `.env`."""

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="BRON_", extra="ignore")

    env: str = "dev"
    database_path: str = "data/bron.db"
    public_url: str = "http://localhost:8000"
    reminder_hours: float = Field(default=24, ge=0, allow_inf_nan=False)

    # Ключ шифрования токенов ЮKassa в базе (Fernet).
    secret_key: SecretStr = SecretStr("")

    # MCP ЮKassa: адрес версии для хакатона и токен первого бизнеса.
    yookassa_mcp_url: str = "https://mcp.yookassa.ru/hackathon"
    yookassa_mcp_token: SecretStr = SecretStr("")
    # Магазин из настроек тестовый (стенд хакатона): бизнесы без своего токена платят понарошку.
    yookassa_test_shop: bool = True

    # Yandex AI Studio, OpenAI-совместимый API. Ключ сервисного аккаунта или IAM-токен.
    yandex_api_key: SecretStr = SecretStr("")
    yandex_iam_token: SecretStr = SecretStr("")
    yandex_folder_id: str = ""
    llm_model: str = "deepseek-v4.1-flash/latest"
    llm_fallback_model: str = "glm-5.4/latest"

    telegram_bot_token: SecretStr = SecretStr("")

    # Код доступа к мастеру подключения на публичном стенде. Пусто – подключение открыто.
    onboard_code: SecretStr = SecretStr("")

    def yandex_auth(self) -> str:
        if self.yandex_api_key.get_secret_value():
            return f"Api-Key {self.yandex_api_key.get_secret_value()}"
        if self.yandex_iam_token.get_secret_value():
            return f"Bearer {self.yandex_iam_token.get_secret_value()}"
        return ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
