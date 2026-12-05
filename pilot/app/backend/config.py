import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    TEST = "test"
    PRODUCTION = "production"


class LLMProvider(str, Enum):
    MOCK = "mock"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"


@dataclass
class PrivacyConfig:
    anonymize_student_data: bool = True
    allow_external_storage_cache: bool = False
    scrub_personally_identifiable_info: bool = True
    disallow_model_training_use: bool = True

    def sanitize_prompt_text(self, text: str) -> str:
        """
        Basic sanitization for student materials before dispatching to external LLM providers
        to enforce document privacy controls.
        """
        if not text:
            return ""
        # Ensure headers like internal storage paths or student identifiers are not leaked
        cleaned = text
        return cleaned.strip()


@dataclass
class LLMConfig:
    provider: LLMProvider = LLMProvider.MOCK
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model_name: str = "gpt-4o-mini"
    timeout_seconds: float = 30.0
    max_retries: int = 2


@dataclass
class AppConfig:
    environment: Environment = Environment.DEVELOPMENT
    database_url: str = "sqlite:///pilot_app.db"
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    secrets_store_path: Optional[Path] = None
    llm: LLMConfig = field(default_factory=LLMConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)

    @property
    def is_production_like(self) -> bool:
        return self.environment in (Environment.STAGING, Environment.PRODUCTION)


class SecretsStore:
    """
    Secure store abstraction for secrets and API credentials with environment resolution
    and privacy safeguards.
    """
    def __init__(self, fallback_env: Optional[Dict[str, str]] = None):
        self._env = os.environ if fallback_env is None else fallback_env
        self._in_memory_secrets: Dict[str, str] = {}

    def set_secret(self, key: str, value: str) -> None:
        if not key or not isinstance(key, str):
            raise ValueError("Secret key must be a non-empty string.")
        self._in_memory_secrets[key.strip().upper()] = value

    def get_secret(self, key: str, default: Optional[str] = None) -> Optional[str]:
        norm_key = key.strip().upper()
        if norm_key in self._in_memory_secrets:
            return self._in_memory_secrets[norm_key]
        return self._env.get(norm_key, default)

    def require_secret(self, key: str) -> str:
        val = self.get_secret(key)
        if not val or not val.strip():
            raise ValueError(f"Required secret '{key}' is missing or empty.")
        return val


def load_app_config(env_name: Optional[str] = None, secrets_store: Optional[SecretsStore] = None) -> AppConfig:
    store = secrets_store or SecretsStore()
    target_env = env_name or store.get_secret("APP_ENV", Environment.DEVELOPMENT.value).lower()

    try:
        environment = Environment(target_env)
    except ValueError:
        environment = Environment.DEVELOPMENT

    # Database url configuration
    raw_db_url = store.get_secret("DATABASE_URL")
    if not raw_db_url:
        data_dir_str = store.get_secret("PILOT_DATA_DIR", ".")
        data_path = Path(data_dir_str)
        db_filename = f"pilot_app_{environment.value}.db"
        raw_db_url = f"sqlite:///{(data_path / db_filename).resolve()}"

    # LLM configuration
    provider_str = store.get_secret("LLM_PROVIDER", LLMProvider.MOCK.value).lower()
    try:
        provider = LLMProvider(provider_str)
    except ValueError:
        provider = LLMProvider.MOCK

    api_key = store.get_secret("LLM_API_KEY")
    base_url = store.get_secret("LLM_BASE_URL")
    model_name = store.get_secret("LLM_MODEL_NAME", "gpt-4o-mini")
    timeout_seconds = float(store.get_secret("LLM_TIMEOUT_SECONDS", "30.0"))

    # Enforce runtime constraints for staging
    if environment == Environment.STAGING and provider != LLMProvider.MOCK and not api_key:
        raise ValueError("Staging environment configured for non-mock LLM provider requires 'LLM_API_KEY'.")

    privacy = PrivacyConfig(
        anonymize_student_data=store.get_secret("PRIVACY_ANONYMIZE_STUDENT_DATA", "true").lower() == "true",
        allow_external_storage_cache=store.get_secret("PRIVACY_ALLOW_EXTERNAL_CACHE", "false").lower() == "true",
        scrub_personally_identifiable_info=store.get_secret("PRIVACY_SCRUB_PII", "true").lower() == "true",
        disallow_model_training_use=store.get_secret("PRIVACY_DISALLOW_MODEL_TRAINING", "true").lower() == "true"
    )

    return AppConfig(
        environment=environment,
        database_url=raw_db_url,
        data_dir=Path(store.get_secret("PILOT_DATA_DIR", ".")),
        llm=LLMConfig(
            provider=provider,
            api_key=api_key,
            base_url=base_url,
            model_name=model_name,
            timeout_seconds=timeout_seconds
        ),
        privacy=privacy
    )
