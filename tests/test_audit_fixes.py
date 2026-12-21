"""Tests for profile deletion, the HTTP key guard, the CLI copy check and the live check script."""
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from api_providers import AIClient, AIError, SettingsStore
from api_providers.providers import Adapter, AnthropicAdapter, OllamaAdapter, is_loopback_host

ROOT = Path(__file__).resolve().parent.parent


class Secrets:
    def __init__(self):
        self.values = {}
    def get(self, name):
        return self.values.get(name, "")
    def set(self, name, value):
        self.values[name] = value
    def delete(self, name):
        self.values.pop(name, None)


class NoDeleteSecrets(Secrets):
    delete = None


class FailingDeleteSecrets(Secrets):
    def delete(self, name):
        raise AIError("Cannot remove credential from the OS credential store.", "credentials")


class DeleteProfileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "settings.json"

    def store(self, secrets=None):
        return SettingsStore(self.path, secrets if secrets is not None else Secrets())

    def test_delete_removes_profile_key_and_app_selection(self):
        secrets = Secrets()
        store = self.store(secrets)
        store.save_profile("work", "OpenRouter", "https://openrouter.ai/api/v1", "secret-1", "m1")
        store.save_profile("home", "OpenAI", "https://api.openai.com/v1", "secret-2", "m2")
        store.set_app_preferences("voice-engine", profile="work", model="m1", temperature=0.5)
        store.set_app_preferences("other", profile="home", model="m2")
        store.set_context_limit("voice-engine", "work", "m1", 8192)
        store.delete_profile("work")
        self.assertNotIn("work", store.list_profiles())
        self.assertNotIn("work", secrets.values)
        self.assertEqual(secrets.values["home"], "secret-2")
        prefs = store.app_preferences("voice-engine")
        self.assertNotIn("profile", prefs)
        self.assertNotIn("model", prefs)
        self.assertNotIn("context_limits", prefs)
        self.assertEqual(prefs["temperature"], 0.5)
        self.assertEqual(store.app_preferences("other")["profile"], "home")
        self.assertNotIn("secret", self.path.read_text())
        with self.assertRaises(AIError):
            AIClient("voice-engine", store)._resolve()

    def test_delete_unknown_profile(self):
        with self.assertRaises(AIError):
            self.store().delete_profile("missing")

    def test_backend_without_delete_keeps_profile(self):
        store = self.store(NoDeleteSecrets())
        store.save_profile("work", "OpenRouter", "https://openrouter.ai/api/v1", "secret-1")
        with self.assertRaises(AIError):
            store.delete_profile("work")
        self.assertIn("work", store.list_profiles())

    def test_failed_key_removal_changes_nothing(self):
        store = self.store(FailingDeleteSecrets())
        store.save_profile("work", "OpenRouter", "https://openrouter.ai/api/v1", "secret-1")
        before = self.path.read_text()
        with self.assertRaises(AIError):
            store.delete_profile("work")
        self.assertEqual(self.path.read_text(), before)

    def test_shared_credential_reference_is_kept(self):
        secrets = Secrets()
        store = self.store(secrets)
        store.save_profile("a", "OpenRouter", "https://openrouter.ai/api/v1", "secret-1")
        data = json.loads(self.path.read_text())
        data["profiles"]["b"] = dict(data["profiles"]["a"])
        self.path.write_text(json.dumps(data))
        store.delete_profile("b")
        self.assertEqual(secrets.values["a"], "secret-1")
        self.assertIn("a", store.list_profiles())

    def test_name_can_be_reused_after_delete(self):
        secrets = Secrets()
        store = self.store(secrets)
        store.save_profile("work", "OpenRouter", "https://openrouter.ai/api/v1", "old")
        store.delete_profile("work")
        store.save_profile("work", "OpenAI", "https://api.openai.com/v1", "new")
        self.assertEqual(store.load_profile("work")["api_key"], "new")

    def test_keyring_backend_delete(self):
        from api_providers.storage import KeyringSecrets

        class PasswordDeleteError(Exception):
            pass

        keyring = Mock()
        errors = Mock(PasswordDeleteError=PasswordDeleteError)
        keyring.errors = errors
        with patch.dict(sys.modules, {"keyring": keyring, "keyring.errors": errors}):
            KeyringSecrets("svc").delete("work")
            keyring.delete_password.assert_called_once_with("svc", "work")
            keyring.delete_password.side_effect = PasswordDeleteError()
            KeyringSecrets("svc").delete("work")  # already gone: not an error
            keyring.delete_password.side_effect = RuntimeError("no backend")
            with self.assertRaises(AIError):
                KeyringSecrets("svc").delete("work")


class HttpKeyGuardTests(unittest.TestCase):
    def test_loopback_hosts(self):
        for host in ("localhost", "LOCALHOST", "127.0.0.1", "127.5.6.7", "::1", "[::1]"):
            self.assertTrue(is_loopback_host(host), host)
        for host in ("", None, "192.168.1.20", "example.com", "localhost.example.com", "10.0.0.1", "0.0.0.0"):
            self.assertFalse(is_loopback_host(host), host)

    def test_key_refused_over_http_to_remote_host(self):
        for cls in (Adapter, AnthropicAdapter, OllamaAdapter):
            with self.assertRaises(AIError) as ctx:
                cls("X", "http://192.168.1.20:8080/v1", api_key="secret", session=Mock())
            self.assertEqual(ctx.exception.category, "configuration")
            self.assertNotIn("secret", str(ctx.exception))

    def test_allowed_combinations(self):
        Adapter("X", "https://example.com/v1", api_key="secret", session=Mock())
        Adapter("X", "http://localhost:8080/v1", api_key="secret", session=Mock())
        Adapter("X", "http://127.0.0.1:8080/v1", api_key="secret", session=Mock())
        Adapter("X", "http://[::1]:8080/v1", api_key="secret", session=Mock())
        OllamaAdapter("Ollama", "http://192.168.1.20:11434", api_key="", session=Mock())

    def test_store_refuses_saving_key_for_remote_http(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SettingsStore(Path(temp) / "s.json", Secrets())
            with self.assertRaises(AIError):
                store.save_profile("lan", "Custom", "http://192.168.1.20:8080/v1", "secret")
            self.assertNotIn("lan", store.list_profiles())
            store.save_profile("lan", "Custom", "http://192.168.1.20:8080/v1", None)
            store.save_profile("local", "Custom", "http://localhost:8080/v1", "secret")

    def test_existing_remote_http_profile_with_key_fails_on_use(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "s.json"
            secrets = Secrets()
            store = SettingsStore(path, secrets)
            store.save_profile("lan", "Custom", "https://192.168.1.20:8080/v1", "secret", "m")
            data = json.loads(path.read_text())
            data["profiles"]["lan"]["base_url"] = "http://192.168.1.20:8080/v1"  # saved by an older version
            path.write_text(json.dumps(data))
            session = Mock()
            with self.assertRaises(AIError):
                AIClient("app", store, session=session).generate("hi", profile="lan")
            session.request.assert_not_called()


class CliHttpKeyGuardTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "cli"))
        self.addCleanup(sys.path.remove, str(ROOT / "cli"))
        spec = importlib.util.spec_from_file_location("aip_guard", ROOT / "cli" / "aip.py")
        self.aip = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.aip)
        self.provider = {"name": "OpenAI", "base_url": "https://api.openai.com/v1", "protocol": "openai"}

    def test_cli_refuses_key_over_http_to_remote_host(self):
        env = {"OPENAI_API_KEY": "sk-dummy-not-real", "OPENAI_BASE_URL": "http://192.168.1.20:8080/v1"}
        with patch.dict("os.environ", env):
            with self.assertRaises(self.aip.AipError) as ctx:
                self.aip.Prov(self.provider)
        self.assertNotIn("sk-dummy-not-real", str(ctx.exception))

    def test_cli_allows_https_and_loopback(self):
        for url in ("https://api.openai.com/v1", "http://127.0.0.1:8080/v1", "http://localhost:8080/v1"):
            with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-dummy-not-real", "OPENAI_BASE_URL": url}):
                self.aip.Prov(self.provider)


def load_tool(name):
    spec = importlib.util.spec_from_file_location("tool_" + name, ROOT / "tools" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CliCopyTests(unittest.TestCase):
    def test_cli_copies_match_package(self):
        self.assertEqual(load_tool("sync_cli").problems(), [])


class LiveCheckTests(unittest.TestCase):
    def test_generate_row_never_contains_key(self):
        live = load_tool("live_check")
        client = Mock()
        client.list_models.return_value = [Mock(), Mock()]
        client.generate.return_value = Mock(text=" OK ", usage={"total_tokens": 5})
        config = {"provider": "OpenRouter", "base_url": "https://openrouter.ai/api/v1", "model": "m", "has_key": True,
                  "api_key": "secret-should-not-appear"}
        row = live.check_profile(client, "work", config, True, None)
        self.assertEqual((row["models"], row["model_count"], row["generate"], row["reply"]), ("PASS", 2, "PASS", "OK"))
        self.assertNotIn("secret-should-not-appear", json.dumps(row))
        client.generate.assert_called_once()
        self.assertEqual(client.generate.call_args.kwargs["max_tokens"], 32)

    def test_missing_model_is_skipped_not_sent(self):
        live = load_tool("live_check")
        client = Mock()
        client.list_models.return_value = []
        row = live.check_profile(client, "work", {"provider": "OpenAI", "base_url": "https://api.openai.com/v1"}, True, None)
        self.assertEqual(row["generate"], "SKIPPED")
        client.generate.assert_not_called()

    def test_failure_reported(self):
        live = load_tool("live_check")
        client = Mock()
        client.list_models.side_effect = AIError("Provider authentication failed (HTTP 401); check the profile's API key.", "authentication", 401)
        row = live.check_profile(client, "work", {"provider": "OpenAI", "base_url": "https://api.openai.com/v1"}, False, None)
        self.assertEqual(row["models"], "FAIL")
        self.assertIn("401", row["error"])


if __name__ == "__main__":
    unittest.main()
