import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from pilot.app.backend.config import (
    AppConfig,
    Environment,
    LLMConfig,
    LLMProvider,
    PrivacyConfig,
    SecretsStore,
    load_app_config,
)
from pilot.app.backend.llm_client import (
    LLMAuthenticationError,
    LLMClientAdapter,
    LLMConnectionError,
)


class TestRuntimeEnvironmentAndSecrets(unittest.TestCase):
    def test_default_development_environment(self):
        store = SecretsStore(fallback_env={})
        config = load_app_config("development", secrets_store=store)
        self.assertEqual(config.environment, Environment.DEVELOPMENT)
        self.assertFalse(config.is_production_like)
        self.assertEqual(config.llm.provider, LLMProvider.MOCK)
        self.assertTrue(config.privacy.scrub_personally_identifiable_info)
        self.assertFalse(config.privacy.allow_external_storage_cache)

    def test_staging_environment_requires_api_key_when_external_provider(self):
        env = {
            "APP_ENV": "staging",
            "LLM_PROVIDER": "openai",
        }
        store = SecretsStore(fallback_env=env)
        with self.assertRaises(ValueError) as ctx:
            load_app_config("staging", secrets_store=store)
        self.assertIn("LLM_API_KEY", str(ctx.exception))

    def test_staging_environment_with_secret_loads_cleanly(self):
        env = {
            "APP_ENV": "staging",
            "LLM_PROVIDER": "openai",
            "LLM_API_KEY": "sk-staging-secret-key-12345",
            "PILOT_DATA_DIR": "/tmp/data"
        }
        store = SecretsStore(fallback_env=env)
        config = load_app_config("staging", secrets_store=store)
        self.assertEqual(config.environment, Environment.STAGING)
        self.assertTrue(config.is_production_like)
        self.assertEqual(config.llm.provider, LLMProvider.OPENAI)
        self.assertEqual(config.llm.api_key, "sk-staging-secret-key-12345")

    def test_secrets_store_set_and_require(self):
        store = SecretsStore(fallback_env={})
        store.set_secret("CUSTOM_KEY", "secret_token")
        self.assertEqual(store.get_secret("custom_key"), "secret_token")
        self.assertEqual(store.require_secret("CUSTOM_KEY"), "secret_token")

        with self.assertRaises(ValueError):
            store.require_secret("NON_EXISTENT_KEY")

    def test_privacy_controls_and_headers(self):
        config = AppConfig(
            privacy=PrivacyConfig(
                anonymize_student_data=True,
                allow_external_storage_cache=False,
                disallow_model_training_use=True
            )
        )
        client = LLMClientAdapter.from_app_config(config)
        headers = client.prepare_payload_headers()
        self.assertEqual(headers.get("X-Do-Not-Train"), "true")
        self.assertEqual(headers.get("X-No-Cache"), "true")

    def test_llm_mock_provider_verification(self):
        client = LLMClientAdapter(config=LLMConfig(provider=LLMProvider.MOCK))
        result = client.verify_connectivity_and_auth()
        self.assertEqual(result["status"], "VERIFIED")
        self.assertTrue(result["authenticated"])
        self.assertEqual(result["provider"], "mock")

    def test_llm_missing_api_key_raises_auth_error(self):
        client = LLMClientAdapter(config=LLMConfig(provider=LLMProvider.OPENAI, api_key=None))
        with self.assertRaises(LLMAuthenticationError):
            client.verify_connectivity_and_auth()

    @patch("urllib.request.urlopen")
    def test_llm_openai_verification_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        client = LLMClientAdapter(config=LLMConfig(provider=LLMProvider.OPENAI, api_key="sk-test-valid-key"))
        res = client.verify_connectivity_and_auth()
        self.assertEqual(res["status"], "VERIFIED")
        self.assertEqual(res["provider"], "openai")

    @patch("urllib.request.urlopen")
    def test_llm_openai_auth_failure_raises(self, mock_urlopen):
        import urllib.error
        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://api.openai.com/v1/models",
            code=401,
            msg="Unauthorized",
            hdrs={},
            fp=None
        )
        client = LLMClientAdapter(config=LLMConfig(provider=LLMProvider.OPENAI, api_key="sk-invalid-key"))
        with self.assertRaises(LLMAuthenticationError):
            client.verify_connectivity_and_auth()

    @patch("urllib.request.urlopen")
    def test_llm_connection_failure_raises(self, mock_urlopen):
        import urllib.error
        mock_urlopen.side_effect = urllib.error.URLError(reason="Connection refused")
        client = LLMClientAdapter(config=LLMConfig(provider=LLMProvider.OLLAMA, base_url="http://127.0.0.1:11434"))
        with self.assertRaises(LLMConnectionError):
            client.verify_connectivity_and_auth()


if __name__ == "__main__":
    unittest.main()
