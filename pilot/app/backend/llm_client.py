from typing import Any, Dict, Optional

from pilot.app.backend.config import AppConfig, LLMConfig, LLMProvider, load_app_config


class LLMAuthenticationError(Exception):
    """Raised when authentication to the LLM provider fails or API key is missing/invalid."""
    pass


class LLMConnectionError(Exception):
    """Raised when network connection to the LLM endpoint fails or response content is empty."""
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
            from google.genai import types
            timeout_ms = int(self.config.timeout_seconds * 1000)
            http_options = types.HttpOptions(timeout=timeout_ms)
            return genai.Client(api_key=self.config.api_key, http_options=http_options)
        except ImportError as exc:
            raise ImportError("google-genai package is required to invoke the Gemini API.") from exc

    def generate_text(self, prompt: str) -> str:
        """
        Generates text given a prompt.
        If provider is 'mock', returns fixed mock text without performing any network call.
        If provider is 'gemini', uses Google GenAI SDK and raises LLMAuthenticationError if GEMINI_API_KEY is missing
        or if authentication fails (HTTP 400, 401, 403), and raises LLMConnectionError on network error or empty text.
        """
        if self.config.provider == LLMProvider.MOCK:
            return "Mock generated exam content"

        if not self.config.api_key or not self.config.api_key.strip():
            raise LLMAuthenticationError("Missing required environment variable 'GEMINI_API_KEY'.")

        client = self._get_sdk_client()
        try:
            from google.genai.errors import ClientError
        except ImportError:
            ClientError = None

        try:
            response = client.models.generate_content(
                model=self.config.model_name,
                contents=prompt
            )
            text = getattr(response, "text", None)
            if not text or not str(text).strip():
                raise LLMConnectionError("LLM response text is empty or missing (content may have been blocked or empty).")
            return text
        except Exception as e:
            # Check if this is an authentication/authorization error
            status_code = getattr(e, "code", None)
            if status_code in (400, 401, 403) or (ClientError is not None and isinstance(e, ClientError) and status_code in (400, 401, 403)):
                raise LLMAuthenticationError(f"LLM provider authentication failed with status code {status_code}.") from None
            if isinstance(e, (LLMAuthenticationError, LLMConnectionError)):
                raise
            raise LLMConnectionError(f"Failed to generate content via Gemini API: {type(e).__name__}") from e


def generate_text(prompt: str, config: Optional[LLMConfig] = None) -> str:
    """
    Top-level function for downstream tasks (e.g., T5, T6) to call.
    """
    if config is None:
        app_cfg = load_app_config()
        config = app_cfg.llm
    adapter = LLMClientAdapter(config=config)
    return adapter.generate_text(prompt)
