import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from pilot.app.backend.config import AppConfig, LLMConfig, LLMProvider, PrivacyConfig


class LLMAuthenticationError(Exception):
    """Raised when authentication to the LLM provider fails."""
    pass


class LLMConnectionError(Exception):
    """Raised when network connection to the LLM endpoint fails."""
    pass


class LLMClientAdapter:
    """
    Encapsulates connectivity, authentication checks, and privacy safeguards for LLM providers.
    """
    def __init__(self, config: Optional[LLMConfig] = None, privacy: Optional[PrivacyConfig] = None):
        self.config = config or LLMConfig()
        self.privacy = privacy or PrivacyConfig()

    @classmethod
    def from_app_config(cls, app_config: AppConfig) -> "LLMClientAdapter":
        return cls(config=app_config.llm, privacy=app_config.privacy)

    def verify_connectivity_and_auth(self) -> Dict[str, Any]:
        """
        Verifies connectivity and authentication credentials against the configured LLM provider.
        Returns verification status dictionary or raises LLMAuthenticationError / LLMConnectionError.
        """
        provider = self.config.provider

        if provider == LLMProvider.MOCK:
            return {
                "provider": "mock",
                "status": "VERIFIED",
                "model": self.config.model_name,
                "authenticated": True
            }

        if not self.config.api_key and provider in (LLMProvider.OPENAI, LLMProvider.ANTHROPIC):
            raise LLMAuthenticationError(f"API key is missing for provider '{provider.value}'.")

        if provider == LLMProvider.OPENAI:
            return self._verify_openai()
        elif provider == LLMProvider.ANTHROPIC:
            return self._verify_anthropic()
        elif provider == LLMProvider.OLLAMA:
            return self._verify_ollama()
        else:
            raise NotImplementedError(f"Verification not implemented for provider '{provider.value}'")

    def _verify_openai(self) -> Dict[str, Any]:
        endpoint = (self.config.base_url or "https://api.openai.com/v1").rstrip("/") + "/models"
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "User-Agent": "AdaptiveExamPilot/1.0"
        }
        req = urllib.request.Request(endpoint, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                if resp.status == 200:
                    return {
                        "provider": "openai",
                        "status": "VERIFIED",
                        "model": self.config.model_name,
                        "authenticated": True
                    }
                raise LLMAuthenticationError(f"Unexpected response status: {resp.status}")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LLMAuthenticationError(f"OpenAI authentication failed: HTTP {e.code} - {e.reason}") from e
            raise LLMConnectionError(f"OpenAI API returned error: HTTP {e.code} - {e.reason}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMConnectionError(f"Failed to connect to OpenAI endpoint: {e}") from e

    def _verify_anthropic(self) -> Dict[str, Any]:
        endpoint = (self.config.base_url or "https://api.anthropic.com/v1").rstrip("/") + "/models"
        headers = {
            "x-api-key": self.config.api_key or "",
            "anthropic-version": "2023-06-01",
            "User-Agent": "AdaptiveExamPilot/1.0"
        }
        req = urllib.request.Request(endpoint, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                if resp.status == 200:
                    return {
                        "provider": "anthropic",
                        "status": "VERIFIED",
                        "model": self.config.model_name,
                        "authenticated": True
                    }
                raise LLMAuthenticationError(f"Unexpected response status: {resp.status}")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LLMAuthenticationError(f"Anthropic authentication failed: HTTP {e.code} - {e.reason}") from e
            raise LLMConnectionError(f"Anthropic API returned error: HTTP {e.code} - {e.reason}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMConnectionError(f"Failed to connect to Anthropic endpoint: {e}") from e

    def _verify_ollama(self) -> Dict[str, Any]:
        endpoint = (self.config.base_url or "http://localhost:11434").rstrip("/") + "/api/tags"
        req = urllib.request.Request(endpoint, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_seconds) as resp:
                if resp.status == 200:
                    return {
                        "provider": "ollama",
                        "status": "VERIFIED",
                        "model": self.config.model_name,
                        "authenticated": True
                    }
                raise LLMConnectionError(f"Unexpected response status: {resp.status}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise LLMConnectionError(f"Failed to connect to Ollama endpoint: {e}") from e

    def prepare_payload_headers(self) -> Dict[str, str]:
        """
        Construct request headers enforcing privacy guarantees, preventing external retention
        and telemetry storage of student course documents where supported.
        """
        headers = {
            "Content-Type": "application/json"
        }
        if self.privacy.disallow_model_training_use:
            # OpenAI and generic header hint to avoid logging/training
            headers["X-Do-Not-Train"] = "true"
        if not self.privacy.allow_external_storage_cache:
            headers["X-No-Cache"] = "true"
        return headers
