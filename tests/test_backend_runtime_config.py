import unittest
from unittest.mock import MagicMock, patch

from google.genai.errors import ClientError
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
    LLMConnectionError,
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

    def test_unknown_llm_provider_is_rejected(self):
        env = {
            "APP_ENV": "development",
            "LLM_PROVIDER": "unsupported_provider_xyz",
        }
        store = SecretsStore(fallback_env=env)
        with self.assertRaises(ValueError) as ctx:
            load_app_config("development", secrets_store=store)
        self.assertIn("unsupported_provider_xyz", str(ctx.exception))
        self.assertIn("Invalid LLM_PROVIDER", str(ctx.exception))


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
        fake_response = MagicMock()
        fake_response.text = "Generated test questions for midterm"
        fake_sdk_client = MagicMock()
        fake_sdk_client.models.generate_content.return_value = fake_response

        config = LLMConfig(
            provider=LLMProvider.GEMINI,
            api_key="ai-secret-key-xyz",
            model_name="gemini-2.5-flash",
            timeout_seconds=45.0
        )
        adapter = LLMClientAdapter(config=config)

        with patch("google.genai.Client", return_value=fake_sdk_client) as mock_client_cls:
            output = adapter.generate_text("Synthesize exam question about binary trees")
            self.assertEqual(output, "Generated test questions for midterm")

            # Verify google.genai.Client was called with the exact api_key
            mock_client_cls.assert_called_once()
            _, kwargs = mock_client_cls.call_args
            self.assertEqual(kwargs.get("api_key"), "ai-secret-key-xyz")
            self.assertIsNotNone(kwargs.get("http_options"))
            self.assertEqual(kwargs.get("http_options").timeout, 45000)

            fake_sdk_client.models.generate_content.assert_called_once_with(
                model="gemini-2.5-flash",
                contents="Synthesize exam question about binary trees"
            )

    def test_gemini_timeout_is_passed_to_sdk_http_options(self):
        fake_response = MagicMock()
        fake_response.text = "Valid response text"
        fake_sdk_client = MagicMock()
        fake_sdk_client.models.generate_content.return_value = fake_response

        config = LLMConfig(
            provider=LLMProvider.GEMINI,
            api_key="test-key",
            timeout_seconds=12.5
        )
        adapter = LLMClientAdapter(config=config)

        with patch("google.genai.Client", return_value=fake_sdk_client) as mock_client_cls:
            adapter.generate_text("Test prompt")
            _, kwargs = mock_client_cls.call_args
            http_options = kwargs.get("http_options")
            self.assertIsNotNone(http_options)
            self.assertEqual(http_options.timeout, 12500)

    def test_empty_or_missing_response_text_raises_llm_connection_error(self):
        fake_response = MagicMock()
        fake_response.text = ""
        fake_sdk_client = MagicMock()
        fake_sdk_client.models.generate_content.return_value = fake_response

        config = LLMConfig(provider=LLMProvider.GEMINI, api_key="valid-key")
        adapter = LLMClientAdapter(config=config)

        with patch("google.genai.Client", return_value=fake_sdk_client):
            with self.assertRaises(LLMConnectionError) as ctx:
                adapter.generate_text("Generate prompt")
            self.assertIn("empty or missing", str(ctx.exception))

    def test_sdk_client_auth_errors_mapped_to_llm_authentication_error(self):
        for error_code in (400, 401, 403):
            secret_key = f"super-secret-key-{error_code}"
            fake_sdk_client = MagicMock()
            client_err = ClientError(
                error_code,
                {"error": {"code": error_code, "message": "API key not valid", "status": "INVALID_ARGUMENT"}}
            )
            fake_sdk_client.models.generate_content.side_effect = client_err

            config = LLMConfig(provider=LLMProvider.GEMINI, api_key=secret_key)
            adapter = LLMClientAdapter(config=config)

            with patch("google.genai.Client", return_value=fake_sdk_client):
                with self.assertRaises(LLMAuthenticationError) as ctx:
                    adapter.generate_text("Some prompt")
                # Ensure the actual secret key is never leaked in the error message
                self.assertNotIn(secret_key, str(ctx.exception))
                self.assertIn(str(error_code), str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
