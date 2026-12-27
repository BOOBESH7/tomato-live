from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/tomato"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "change-this-in-production"
    jwt_algorithm: str = "HS256"
    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300
    rider_stale_seconds: int = 60
    enable_eval_endpoints: bool = False
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    ollama_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:1.5b"
    ollama_timeout_seconds: float = 20

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
