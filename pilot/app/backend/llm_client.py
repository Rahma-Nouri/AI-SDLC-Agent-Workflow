from typing import Any, Dict, Optional

from pilot.app.backend.config import AppConfig, LLMConfig, LLMProvider, load_app_config


class LLMAuthenticationError(Exception):
    """Raised when authentication to the LLM provider fails or API key is missing."""
    pass


class LLMConnectionError(Exception):
    """Raised when network connection to the LLM endpoint fails."""
    pass


class LLMClientAdapter:
    """
    Encapsulates LLM invocation using the official Google GenAI SDK or a mock provider.
    """
    def __init__(self, config: Optional[LLMConfig] = None):
        self.config = config or LLMConfig()

    @classmethod
    def from_app_config(cls, app_config: AppConfig) -> "LLMClientAdapter":
        return cls(config=app_config.llm)

    def _get_sdk_client(self):
        try:
            from google import genai
            return genai.Client(api_key=self.config.api_key)
        except ImportError as exc:
            raise ImportError("google-genai package is required to invoke the Gemini API.") from exc

    def generate_text(self, prompt: str) -> str:
        """
        Generates text given a prompt.
        If provider is 'mock', returns fixed mock text without performing any network call.
        If provider is 'gemini', uses Google GenAI SDK and raises LLMAuthenticationError if GEMINI_API_KEY is missing.
        """
        if self.config.provider == LLMProvider.MOCK:
            return "Mock generated exam content"

        if not self.config.api_key or not self.config.api_key.strip():
            raise LLMAuthenticationError("Missing required environment variable 'GEMINI_API_KEY'.")

        client = self._get_sdk_client()
        try:
            response = client.models.generate_content(
                model=self.config.model_name,
                contents=prompt
            )
            if hasattr(response, "text") and response.text is not None:
                return response.text
            return str(response)
        except Exception as e:
            raise LLMConnectionError(f"Failed to generate content via Gemini API: {e}") from e


def generate_text(prompt: str, config: Optional[LLMConfig] = None) -> str:
    """
    Top-level function for downstream tasks (e.g., T5, T6) to call.
    """
    if config is None:
        app_cfg = load_app_config()
        config = app_cfg.llm
    adapter = LLMClientAdapter(config=config)
    return adapter.generate_text(prompt)
