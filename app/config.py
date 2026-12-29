from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    redis_url: str
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    admin_email: str | None = None
    admin_password: str | None = None
    reconcile_interval_seconds: float = 10.0
    groq_api_key: str | None = None  # no key: the symptom extractor is switched off
    groq_model: str = "openai/gpt-oss-120b"


settings = Settings()
