"""Chat completion with a provider failover chain.

Research work uses three interchangeable, OpenAI-compatible providers. The
first one that answers wins, so a single provider outage never breaks the
scout or the strategist.

Order (verified working keys):

1. Gemini - ``RESEARCHER_GEMINI_API_KEY`` - ``gemini-3.8-flash``
2. Groq   - ``RESEARCHER_GROQ_API_KEY``   - ``qwen/qwen3.8-27b``
3. Nvidia - ``RESEARCHER_NVIDIA_API_KEY`` - ``nvidia/nemotron-3.5-super-vl-120b-a12b``
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

from app.config import settings

log = structlog.get_logger(__name__)

DEFAULT_TIMEOUT = 90.0


class LLMError(RuntimeError):
    """Raised when no configured provider could answer."""


def provider_chain() -> list[dict[str, str]]:
    """Return the configured providers in failover order."""
    return [
        {
            "name": "gemini",
            "api_key": settings.researcher_gemini_api_key,
            "base_url": settings.researcher_gemini_base_url,
            "model": settings.researcher_gemini_model,
        },
        {
            "name": "groq",
            "api_key": settings.researcher_groq_api_key,
            "base_url": settings.researcher_groq_base_url,
            "model": settings.researcher_groq_model,
        },
        {
            "name": "nvidia",
            "api_key": settings.researcher_nvidia_api_key,
            "base_url": settings.researcher_nvidia_base_url,
            "model": settings.researcher_nvidia_model,
        },
    ]


def chat_completion(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.4,
    max_tokens: int = 3000,
    timeout: float = DEFAULT_TIMEOUT,
    purpose: str = "llm",
) -> str:
    """Call the first provider that answers and return its text.

    Raises :class:`LLMError` when every provider fails, so callers can decide
    whether to fall back or surface the failure.
    """
    providers = [p for p in provider_chain() if p["api_key"].strip()]
    if not providers:
        raise LLMError(
            "No research LLM provider is configured. Set RESEARCHER_GEMINI_API_KEY, "
            "RESEARCHER_GROQ_API_KEY or RESEARCHER_NVIDIA_API_KEY."
        )

    failures: list[str] = []
    for provider in providers:
        try:
            payload: dict[str, Any] = {
                "model": provider["model"],
                "temperature": temperature,
                "max_tokens": max_tokens,
                "messages": messages,
            }
            if provider["name"] == "nvidia":
                # Nemotron reasons by default; disable it so the reply is plain
                # text we can parse.
                payload["chat_template_kwargs"] = {"enable_thinking": False}

            response = httpx.post(
                f"{provider['base_url'].rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {provider['api_key']}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
            response.raise_for_status()
            body = response.json()
            content = body["choices"][0]["message"]["content"]
            log.info(
                "llm_call_succeeded",
                provider=provider["name"],
                model=provider["model"],
                purpose=purpose,
            )
            return str(content or "")
        except Exception as exc:  # noqa: BLE001 - try the next provider
            failures.append(f"{provider['name']}: {exc}")
            log.warning(
                "llm_call_failed",
                provider=provider["name"],
                model=provider["model"],
                purpose=purpose,
                error=str(exc),
            )

    raise LLMError("All research LLM providers failed: " + " | ".join(failures))
