from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_JWT_SECRET = "dev-change-me-in-production-min-32-chars"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ai-docs"
    app_version: str = "0.1.0"
    app_env: str = "production"
    debug: bool = False

    database_url: str = "postgresql+asyncpg://ai_docs:ai_docs@localhost:5432/ai_docs"
    redis_url: str = "redis://localhost:6379/0"
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "document_chunks"
    qdrant_api_key: str = ""

    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "documents"
    minio_secure: bool = False
    minio_public_endpoint: str = "localhost:9000"
    minio_public_secure: bool = False
    minio_region: str = "us-east-1"
    # MinIO accepts presigned expiries between 1 second and 7 days.
    download_url_expire_minutes: int = Field(default=15, ge=1, le=10080)

    llm_api_base: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 75.0
    llm_stream_options_enabled: bool = True
    embedding_api_base: str = ""
    embedding_api_key: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    sparse_model: str = "Qdrant/bm25"
    sparse_language: str = "russian"
    requeue_pending_after_seconds: int = 60
    requeue_processing_after_seconds: int = 3600
    chunk_size: int = 1000
    chunk_overlap: int = 200
    rag_top_k: int = 5
    chat_history_limit: int = 10

    cache_enabled: bool = True
    cache_embedding_ttl_seconds: int = 86400
    cache_search_ttl_seconds: int = 300

    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "http://localhost:3001"

    jwt_secret_key: str = DEFAULT_JWT_SECRET
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7

    access_cookie_name: str = "access_token"
    refresh_cookie_name: str = "refresh_token"
    cookie_secure: bool = True
    cookie_samesite: str = "lax"
    cookie_domain: str = ""

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:5173"

    trusted_proxy: bool = False

    rate_limit_login_limit: int = 10
    rate_limit_login_window_seconds: int = 60
    rate_limit_register_limit: int = 5
    rate_limit_register_window_seconds: int = 60
    rate_limit_refresh_limit: int = 30
    rate_limit_refresh_window_seconds: int = 60
    rate_limit_documents_upload_limit: int = 20
    rate_limit_documents_upload_window_seconds: int = 3600
    rate_limit_chat_limit: int = 10
    rate_limit_chat_window_seconds: int = 60

    @property
    def cors_origins_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


def validate_production_settings(config: Settings) -> None:
    if config.app_env == "dev":
        return
    if (
        config.jwt_secret_key == DEFAULT_JWT_SECRET
        or len(config.jwt_secret_key) < 32
        or not config.cookie_secure
    ):
        raise RuntimeError(
            "JWT_SECRET_KEY must be set to a non-default value of at least 32 "
            "characters and COOKIE_SECURE must be enabled "
            f"when APP_ENV={config.app_env!r}"
        )


settings = Settings()
