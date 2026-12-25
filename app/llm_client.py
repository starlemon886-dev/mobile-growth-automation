from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Dict, List, Optional

from .config import AppConfig

logger = logging.getLogger(__name__)


class OpenAICompatibleLLM:
    """Minimal zero-dependency client for OpenAI-compatible /v1/chat/completions endpoints."""

    def __init__(self, config: AppConfig):
        self.config = config

    def is_configured(self) -> bool:
        return (
            bool(self.config.llm_api_base)
            and bool(self.config.llm_api_key)
            and "REPLACE_ME" not in self.config.llm_api_key
        )

    def chat(
        self,
        messages: List[Dict[str, str]],
        temperature: float = 0.7,
        timeout: int = 45,
    ) -> Optional[str]:
        if not self.is_configured():
            logger.warning("LLM API is not configured.")
            return None
        endpoint = self.config.llm_api_base.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = f"{endpoint}/chat/completions"
        payload = json.dumps(
            {
                "model": self.config.llm_model,
                "messages": messages,
                "temperature": temperature,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=payload,
            headers={
                "Authorization": f"Bearer {self.config.llm_api_key}",
                "Content-Type": "application/json",
                "User-Agent": "TwinSpace-GrowthAutomation/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.error("LLM API request failed: %s", exc)
            return None

        choices = body.get("choices") or []
        if not choices:
            logger.warning("LLM API returned no choices: %s", body)
            return None
        message = choices[0].get("message") or {}
        content = message.get("content")
        return content.strip() if isinstance(content, str) else None
