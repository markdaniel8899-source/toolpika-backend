"""Typed application settings for the lightweight research-scout backend.

Provider configuration is split into two independent groups:

* **Researcher providers** — used by Node 2 (Tavily search + LLM for query
  generation / fact extraction). These keys never touch the writer.
* **Writer providers** — used by Node 3 (multi-LLM SEO/AEO/GEO/SXO article
  generation). These keys never touch the researcher.

This keeps API keys, quotas, and endpoints fully isolated between the two
pipeline stages.
"""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

CORS_ORIGINS = [
    "https://toolpika.vercel.app",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://toolpika.site",
    "https://www.toolpika.site",
]

REQUIRED_KEYS = (
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    # Researcher stage
    "RESEARCHER_TAVILY_API_KEY",
    "RESEARCHER_GROQ_API_KEY",
    "RESEARCHER_GEMINI_API_KEY",
    "RESEARCHER_NVIDIA_API_KEY",
    # Writer stage
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "NVIDIA_API_KEY",
    "OPENROUTER_API_KEY",
    # Infra
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET_NAME",
    "FRONTEND_URL",
    "BLOG_WEBHOOK_SECRET",
)


class Settings(BaseSettings):
    """All service settings, resolved from environment / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ------------------------------------------------------------------ #
    # Supabase
    # ------------------------------------------------------------------ #
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_anon_key: str = ""

    # ------------------------------------------------------------------ #
    # Researcher stage providers (Node 2) — fully isolated from Writer
    # ------------------------------------------------------------------ #
    researcher_tavily_api_key: str = ""
    researcher_groq_api_key: str = ""
    researcher_gemini_api_key: str = ""
    researcher_nvidia_api_key: str = ""

    researcher_tavily_base_url: str = "https://api.tavily.com/search"
    researcher_groq_base_url: str = "https://api.groq.com/openai/v1"
    researcher_gemini_base_url: str = (
        "https://generativelanguage.googleapis.com/v1beta/openai/"
    )
    researcher_nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"

    researcher_groq_model: str = "qwen/qwen3.8-27b"
    researcher_gemini_model: str = "gemini-3.8-flash"
    researcher_nvidia_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"

    # ------------------------------------------------------------------ #
    # Writer stage providers (Node 3) — fully isolated from Researcher
    # ------------------------------------------------------------------ #
    groq_api_key: str = ""
    groq_blog_api_key: str = ""
    gemini_api_key: str = ""
    nvidia_api_key: str = ""
    openrouter_api_key: str = ""

    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    groq_model: str = "qwen/qwen3.8-27b"
    gemini_model: str = "gemini-3.8-flash"
    nvidia_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    openrouter_model: str = "meta-llama/llama-3.3-70b-instruct"

    # ------------------------------------------------------------------ #
    # Legacy / research scout (unchanged)
    # ------------------------------------------------------------------ #
    tavily_api_key: str = ""
    nvidia_nim_api_key: str = ""
    nemotron_model: str = "nvidia/nemotron-3.5-super-vl-120b-a12b"

    # Legacy research scout schedule (03:00 UTC by default).
    cron_research_enabled: bool = True
    cron_research_schedule: str = "0 3 * * *"

    # Cover photography (text-free stock images; Pexels is an optional fallback).
    # Declared explicitly so a plain process environment is honoured even when
    # pydantic-settings is not reading a .env file (e.g. a container).
    pixabay_api_key: str = Field(
        default_factory=lambda: os.getenv("PIXABAY_API_KEY", "")
    )
    pexels_api_key: str = ""

    # Cloudflare R2 (S3-compatible)
    r2_account_id: str = ""
    r2_endpoint_url: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""
    r2_public_url: str = ""


    # Samba / other
    samba_api_key: str = ""

    # QStash
    qstash_url: str = ""
    qstash_token: str = ""

    # Frontend revalidation
    frontend_url: str = "https://toolpika.site"
    blog_webhook_secret: str = ""

    # Autoblog schedule (04:00 UTC by default, after research scout at 03:00)
    cron_autoblog_enabled: bool = True
    cron_autoblog_schedule: str = "0 4 * * *"

    app_env: str = "production"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    log_level: str = "INFO"

    nemotron_endpoint: str = "https://integrate.api.nvidia.com/v1/chat/completions"

    # Translation / i18n extras
    qa_max_retries: int = 3
    translation_delay_minutes: int = 5
    translation_call_delay_seconds: int = 1
    default_locales: str = "de,fr,es,it,pt-BR,ru,tr,ar,hi"

    @property
    def is_test(self) -> bool:
        """Whether settings are running under the test suite."""
        return self.app_env.lower() in {"test", "testing", "ci"}

    def validate_required(self) -> None:
        """Fail fast in production when a required provider key is missing."""
        if self.is_test:
            return
        missing = [
            key for key in REQUIRED_KEYS if not str(getattr(self, key.lower(), ""))
        ]
        if missing:
            raise RuntimeError(
                "Missing required environment variables: " + ", ".join(missing)
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached settings singleton."""
    return Settings()


settings = get_settings()
