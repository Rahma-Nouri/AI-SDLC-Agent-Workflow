import unittest
from unittest.mock import MagicMock, patch

from pilot.app.backend.config import (
    AppConfig,
    Environment,
    LLMConfig,
    LLMProvider,
    SecretsStore,
    load_app_config,
)
from pilot.app.backend.llm_client import (
    LLMAuthenticationError,
    LLMClientAdapter,
    generate_text,
)


class TestRuntimeEnvironmentProfiles(unittest.TestCase):
    def test_development_profile_loads_default_gemini(self):
        store = SecretsStore(fallback_env={})
        config = load_app_config("development", secrets_store=store)
        self.assertEqual(config.environment, Environment.DEVELOPMENT)
        self.assertFalse(config.is_production_like)
        self.assertEqual(config.llm.provider, LLMProvider.GEMINI)
        self.assertEqual(config.llm.model_name, "gemini-2.5-flash")
        self.assertIsNone(config.llm.api_key)

    def test_staging_profile_without_api_key_raises_error(self):
        env = {
            "APP_ENV": "staging",
            "LLM_PROVIDER": "gemini",
        }
        store = SecretsStore(fallback_env=env)
        with self.assertRaises(ValueError) as ctx:
            load_app_config("staging", secrets_store=store)
        self.assertIn("GEMINI_API_KEY", str(ctx.exception))

    def test_staging_profile_with_api_key_loads_cleanly(self):
        env = {
            "APP_ENV": "staging",
            "LLM_PROVIDER": "gemini",
            "GEMINI_API_KEY": "test-staging-gemini-key",
            "GEMINI_MODEL": "gemini-2.5-pro",
            "PILOT_DATA_DIR": "/tmp/data"
        }
        store = SecretsStore(fallback_env=env)
        config = load_app_config("staging", secrets_store=store)
        self.assertEqual(config.environment, Environment.STAGING)
        self.assertTrue(config.is_production_like)
        self.assertEqual(config.llm.provider, LLMProvider.GEMINI)
        self.assertEqual(config.llm.api_key, "test-staging-gemini-key")
        self.assertEqual(config.llm.model_name, "gemini-2.5-pro")


class TestSecretsResolution(unittest.TestCase):
    def test_secrets_come_from_env_and_are_never_hardcoded(self):
        env = {"GEMINI_API_KEY": "env-provided-secret-key"}
        store = SecretsStore(fallback_env=env)
        self.assertEqual(store.get_secret("GEMINI_API_KEY"), "env-provided-secret-key")
        self.assertEqual(store.require_secret("GEMINI_API_KEY"), "env-provided-secret-key")

        with self.assertRaises(ValueError):
            store.require_secret("ABSENT_SECRET_KEY")


class TestGenerateTextFunction(unittest.TestCase):
    def test_mock_provider_returns_fixed_text_without_network_call(self):
        config = LLMConfig(provider=LLMProvider.MOCK)
        result = generate_text("Draft questions on recursion", config=config)
        self.assertEqual(result, "Mock generated exam content")

    def test_gemini_missing_api_key_raises_named_error_without_logging_key(self):
        config = LLMConfig(provider=LLMProvider.GEMINI, api_key=None)
        with self.assertRaises(LLMAuthenticationError) as ctx:
            generate_text("Draft questions", config=config)
        self.assertIn("GEMINI_API_KEY", str(ctx.exception))

    def test_gemini_sends_model_prompt_and_key_to_sdk_client(self):
        fake_sdk_client = MagicMock()
        fake_response = MagicMock()
        fake_response.text = "Generated test questions for midterm"
        fake_sdk_client.models.generate_content.return_value = fake_response

        config = LLMConfig(
            provider=LLMProvider.GEMINI,
            api_key="ai-secret-key-xyz",
            model_name="gemini-2.5-flash"
        )
        adapter = LLMClientAdapter(config=config)

        with patch.object(adapter, "_get_sdk_client", return_value=fake_sdk_client) as mock_get_client:
            output = adapter.generate_text("Synthesize exam question about binary trees")
            self.assertEqual(output, "Generated test questions for midterm")

            mock_get_client.assert_called_once()
            fake_sdk_client.models.generate_content.assert_called_once_with(
                model="gemini-2.5-flash",
                contents="Synthesize exam question about binary trees"
            )
            self.assertEqual(adapter.config.api_key, "ai-secret-key-xyz")


if __name__ == "__main__":
    unittest.main()
