import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    TEST = "test"
    PRODUCTION = "production"


class LLMProvider(str, Enum):
    GEMINI = "gemini"
    MOCK = "mock"


@dataclass
class LLMConfig:
    provider: LLMProvider = LLMProvider.GEMINI
    api_key: Optional[str] = None
    model_name: str = "gemini-2.5-flash"
    timeout_seconds: float = 30.0


@dataclass
class AppConfig:
    environment: Environment = Environment.DEVELOPMENT
    database_url: str = "sqlite:///pilot_app.db"
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    llm: LLMConfig = field(default_factory=LLMConfig)

    @property
    def is_production_like(self) -> bool:
        return self.environment in (Environment.STAGING, Environment.PRODUCTION)


class SecretsStore:
    """
    Environment-based secrets resolution ensuring credentials originate from environment variables / .env
    and are never committed in source code.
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

    # LLM configuration (default provider: gemini)
    provider_raw = store.get_secret("LLM_PROVIDER", LLMProvider.GEMINI.value)
    provider_str = provider_raw.lower().strip() if provider_raw else LLMProvider.GEMINI.value
    try:
        provider = LLMProvider(provider_str)
    except ValueError:
        allowed = [p.value for p in LLMProvider]
        raise ValueError(f"Invalid LLM_PROVIDER '{provider_raw}'. Must be one of: {allowed}")

    api_key = store.get_secret("GEMINI_API_KEY")
    model_name = store.get_secret("GEMINI_MODEL", "gemini-2.5-flash")
    timeout_seconds = float(store.get_secret("LLM_TIMEOUT_SECONDS", "30.0"))

    # Staging profile validation when provider is gemini
    if environment == Environment.STAGING and provider == LLMProvider.GEMINI and not api_key:
        raise ValueError("Staging environment configured for Gemini provider requires 'GEMINI_API_KEY'.")

    return AppConfig(
        environment=environment,
        database_url=raw_db_url,
        data_dir=Path(store.get_secret("PILOT_DATA_DIR", ".")),
        llm=LLMConfig(
            provider=provider,
            api_key=api_key,
            model_name=model_name,
            timeout_seconds=timeout_seconds
        )
    )
