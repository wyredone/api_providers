"""Model categories: how a model's kind is decided, and the filter in the client, settings panel,
playground and standalone CLI."""
import io
import contextlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from api_providers import AIClient, AIError, ModelInfo, SettingsStore
from api_providers import categories
from api_providers.categories import model_category, parse_category
from api_providers.providers import Adapter, is_openrouter
from test_aip import Base, aip, run as aip_run
from test_package import Secrets, response

ROOT = Path(__file__).resolve().parent.parent


def openrouter(outputs=None, modality=None, model_id="vendor/model"):
    arch = {}
    if outputs is not None:
        arch["output_modalities"] = outputs
    if modality is not None:
        arch["modality"] = modality
    return model_id, {"id": model_id, "architecture": arch}


class DecideCategoryTests(unittest.TestCase):
    def test_openrouter_output_modalities(self):
        cases = [(["text"], "chat"), (["image"], "image"), (["image", "text"], "image"), (["video"], "video"),
                 (["embeddings"], "embedding"), (["speech"], "tts"), (["transcription"], "stt"),
                 (["text", "audio"], "tts"), (["rerank"], "rerank"), (["decisions"], "moderation"),
                 (["something-new"], "other")]
        for outputs, expected in cases:
            with self.subTest(outputs=outputs):
                self.assertEqual(model_category(*openrouter(outputs)), expected)

    def test_openrouter_modality_string_when_list_missing(self):
        self.assertEqual(model_category(*openrouter(modality="text+image->image")), "image")
        self.assertEqual(model_category(*openrouter(modality="text->text")), "chat")
        self.assertEqual(model_category(*openrouter(outputs=[], modality="text->video")), "video")

    def test_metadata_wins_over_words_in_the_id(self):
        # A text-only model whose ID mentions an image stays a chat model.
        self.assertEqual(model_category(*openrouter(["text"], model_id="acme/image-describer")), "chat")
        self.assertEqual(model_category(*openrouter(["image"], model_id="acme/chatty")), "image")

    def test_type_field_capabilities_and_ollama_family(self):
        self.assertEqual(model_category("m", {"type": "image"}), "image")
        self.assertEqual(model_category("m", {"type": "Embeddings"}), "embedding")
        self.assertEqual(model_category("m", {"type": "transcribe"}), "stt")
        self.assertEqual(model_category("claude-x", {"type": "model"}), "chat")  # Anthropic's type says nothing
        self.assertEqual(model_category("m", {"capabilities": ["embedding"]}), "embedding")
        self.assertEqual(model_category("m", {"capabilities": ["completion", "vision"]}), "chat")
        self.assertEqual(model_category("custom:latest", {"details": {"family": "nomic-bert"}}), "embedding")
        self.assertEqual(model_category("custom:latest", {"details": {"family": "llama", "families": ["bert"]}}), "embedding")

    def test_model_ids_from_providers_without_metadata(self):
        cases = {
            "chat": ["gpt-4o", "gpt-5", "o3-mini", "chatgpt-4o-latest", "claude-opus-4-1-20250805",
                     "models/gemini-2.5-flash", "llava:13b", "qwen3:8b", "meta-llama/llama-3.2-11b-vision-instruct",
                     "mistral-large-latest", "", None],
            "image": ["gpt-image-1", "dall-e-3", "models/imagen-4.0-generate-001", "models/gemini-2.5-flash-image",
                      "x/flux2-klein", "x/z-image-turbo", "stable-diffusion-xl", "models/gemini-2.0-flash-preview-image-generation"],
            "video": ["sora-2", "models/veo-3.0-generate-001", "wan2.1-t2v", "kling-v2"],
            "stt": ["whisper-1", "gpt-4o-transcribe"],
            "tts": ["tts-1-hd", "gpt-4o-mini-tts", "models/gemini-2.5-flash-preview-tts", "gpt-realtime",
                    "gpt-4o-audio-preview"],
            "embedding": ["text-embedding-3-small", "models/gemini-embedding-001", "nomic-embed-text:latest",
                          "embeddinggemma", "bge-m3", "multilingual-e5-large"],
            "moderation": ["omni-moderation-latest"], "rerank": ["rerank-v3.5"], "other": ["davinci-002"],
        }
        for expected, ids in cases.items():
            for model_id in ids:
                with self.subTest(model_id=model_id):
                    self.assertEqual(model_category(model_id), expected)

    def test_bad_metadata_is_ignored(self):
        for metadata in (None, [], "x", {"architecture": "x"}, {"architecture": {"output_modalities": "image"}},
                         {"type": 5}, {"capabilities": "embedding"}, {"details": []}):
            with self.subTest(metadata=metadata):
                self.assertEqual(model_category("gpt-4o", metadata), "chat")

    def test_parse_names_labels_and_aliases(self):
        self.assertEqual(parse_category(None), "all")
        self.assertEqual(parse_category(""), "all")
        self.assertEqual(parse_category("Image generation"), "image")
        self.assertEqual(parse_category(" VIDEO "), "video")
        self.assertEqual(parse_category("embeddings"), "embedding")
        self.assertEqual(parse_category("tts"), "tts")
        self.assertEqual(parse_category("speech"), "audio")
        self.assertEqual(parse_category("Speech to text"), "stt")
        self.assertEqual(parse_category("text"), "chat")
        for bad in ("pictures", 3):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_category(bad)

    def test_labels_counts_and_matches(self):
        self.assertEqual([categories.label(c) for c in categories.CATEGORIES],
                         ["Chat / text", "Vision (image input)", "Image generation", "Video generation", "Text to speech",
                          "Speech to text", "Music", "Embeddings", "Rerank", "Moderation", "Other"])
        tally = categories.counts(["chat", "image", "chat", "weird"])
        self.assertEqual((tally["chat"], tally["image"], tally["other"], sum(tally.values())), (2, 1, 1, 4))
        self.assertTrue(categories.matches("image", "all"))
        self.assertTrue(categories.matches("image", "Image generation"))
        self.assertFalse(categories.matches("chat", "image"))

    def test_model_info_category(self):
        self.assertEqual(ModelInfo("sora-2").category, "video")
        self.assertEqual(ModelInfo("x", "X", {"architecture": {"output_modalities": ["image"]}}).category, "image")
        self.assertEqual(ModelInfo("a"), ModelInfo("a"))  # the property adds no field


class ClientFilterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SettingsStore(Path(temp.name) / "settings.json", Secrets())
        self.session = Mock()

    def client(self, provider="OpenAI", url="https://api.openai.com/v1"):
        self.store.save_profile("shared", provider, url, "secret-123", "gpt-4o")
        self.store.set_app_preferences("test", profile="shared")
        return AIClient("test", self.store, session=self.session)

    def test_list_models_by_category(self):
        client = self.client()
        listing = {"data": [{"id": "gpt-4o"}, {"id": "gpt-image-1"}, {"id": "sora-2"}, {"id": "whisper-1"}]}
        for wanted, ids in [(None, ["gpt-4o", "gpt-image-1", "sora-2", "whisper-1"]), ("all", ["gpt-4o", "gpt-image-1", "sora-2", "whisper-1"]),
                            ("image", ["gpt-image-1"]), ("Video generation", ["sora-2"]), ("chat", ["gpt-4o"]), ("embedding", [])]:
            with self.subTest(wanted=wanted):
                self.session.request.return_value = response(listing)
                self.assertEqual([m.id for m in client.list_models(category=wanted)], ids)

    def test_unknown_category_sends_nothing(self):
        client = self.client()
        with self.assertRaises(AIError) as caught:
            client.list_models(category="pictures")
        self.assertEqual(caught.exception.category, "configuration")
        self.session.request.assert_not_called()

    def test_openrouter_asks_for_every_output_type(self):
        client = self.client("OpenRouter", "https://openrouter.ai/api/v1")
        self.session.request.return_value = response({"data": [
            {"id": "a/chat", "architecture": {"output_modalities": ["text"]}},
            {"id": "b/pic", "architecture": {"output_modalities": ["image", "text"]}}]})
        self.assertEqual([m.id for m in client.list_models(category="image")], ["b/pic"])
        self.assertEqual(self.session.request.call_args.kwargs["params"], {"output_modalities": "all"})

    def test_other_hosts_get_no_extra_query(self):
        session = Mock()
        session.request.return_value = response({"data": []})
        Adapter("Custom", "https://example.invalid/v1", session=session).list_models()
        self.assertIsNone(session.request.call_args.kwargs["params"])
        self.assertTrue(is_openrouter("https://openrouter.ai/api/v1"))
        self.assertTrue(is_openrouter("https://eu.openrouter.ai/api/v1"))
        self.assertFalse(is_openrouter("https://openrouter.ai.example.com/v1"))
        self.assertFalse(is_openrouter("http://localhost:8080/v1"))


def plain_client():
    """A real client over an empty store: filter_models needs no profile or network."""
    temp = tempfile.TemporaryDirectory()
    client = AIClient("test", SettingsStore(Path(temp.name) / "s.json", Secrets()))
    client._temp = temp
    return client


MODELS = [ModelInfo("gpt-4o"), ModelInfo("gpt-image-1"), ModelInfo("dall-e-3"), ModelInfo("sora-2"),
          ModelInfo("text-embedding-3-small")]


class SettingsPanelFilterTests(unittest.TestCase):
    def panel(self, label):
        from api_providers.ui import ProviderSettingsPanel
        panel = SimpleNamespace(models=[], model_box=Mock(), status=Mock(), category=Mock(), profile=Mock(),
                                client=plain_client(), filters=SimpleNamespace(options=lambda: {}))
        panel.category.get.return_value = label
        panel.profile.get.return_value = ""
        panel.filter_models = lambda event=None: ProviderSettingsPanel.filter_models(panel, event)
        panel.filter_text = lambda: ProviderSettingsPanel.filter_text(panel)
        return ProviderSettingsPanel, panel

    def test_fetched_models_are_filtered_by_type(self):
        cls, panel = self.panel("Image generation")
        cls.models_ready(panel, MODELS)
        panel.model_box.configure.assert_called_with(values=["gpt-image-1", "dall-e-3"])
        self.assertIn("showing 2 (Image generation)", panel.status.set.call_args.args[0])

    def test_all_types_shows_everything_and_changing_type_refilters(self):
        cls, panel = self.panel("All types")
        cls.models_ready(panel, MODELS)
        panel.model_box.configure.assert_called_with(values=[m.id for m in MODELS])
        self.assertEqual(panel.status.set.call_args.args[0], "Found 5 models. Select one and save.")
        panel.category.get.return_value = "Video generation"
        self.assertEqual(cls.filter_models(panel), ["sora-2"])

    def test_choices(self):
        from api_providers.ui import category_from_label, category_labels
        self.assertEqual(category_labels()[0], "All types")
        self.assertEqual(len(category_labels()), 13)
        self.assertIn("Audio (any)", category_labels())
        self.assertEqual(category_from_label("Embeddings"), "embedding")
        self.assertEqual(category_from_label("nonsense"), "all")


class PlaygroundFilterTests(unittest.TestCase):
    def app(self):
        from api_providers.ui.demo import DemoApp
        app = SimpleNamespace(model_cache={"shared": MODELS}, model_box=Mock(), status=Mock(), profile=Mock(),
                              model_category=Mock(), compare_profile_vars=[Mock()], compare_category_vars=[Mock()],
                              compare_models=[Mock()], client=plain_client(),
                              filters=SimpleNamespace(options=lambda: {}))
        app.profile.get.return_value = "shared"
        app.compare_profile_vars[0].get.return_value = "shared"
        app.model_ids = lambda profile, label: DemoApp.model_ids(app, profile, label)
        app.filter_text = lambda label: DemoApp.filter_text(app, label)
        return DemoApp, app

    def test_model_ids_by_type(self):
        cls, app = self.app()
        self.assertEqual(cls.model_ids(app, "shared", "Chat / text"), ["gpt-4o"])
        self.assertEqual(cls.model_ids(app, "shared", "All types"), [m.id for m in MODELS])
        self.assertEqual(cls.model_ids(app, "missing", "Chat / text"), [])

    def test_changing_type_updates_both_pickers(self):
        cls, app = self.app()
        app.model_category.get.return_value = "Embeddings"
        cls.category_changed(app)
        app.model_box.configure.assert_called_with(values=["text-embedding-3-small"])
        self.assertEqual(app.status.set.call_args.args[0], "Showing 1 of 5 models (Embeddings).")
        app.compare_category_vars[0].get.return_value = "Image generation"
        cls.compare_category_changed(app, 0)
        app.compare_models[0].configure.assert_called_with(values=["gpt-image-1", "dall-e-3"])

    def test_refresh_keeps_full_list_and_picks_first_match(self):
        cls, app = self.app()
        app.model_cache = {}
        app.model = Mock()
        app.model.get.return_value = ""
        app.model_category.get.return_value = "Image generation"
        app.model_changed, app.log = Mock(), Mock()
        app.client.list_models = Mock(return_value=MODELS)
        app.job = lambda work, ready: ready(work())
        cls.fetch_models(app)
        self.assertEqual(len(app.model_cache["shared"]), 5)
        app.model.set.assert_called_once_with("gpt-image-1")
        self.assertEqual(app.status.set.call_args.args[0], "Found 5 models; showing 2 (Image generation).")


class RealWidgetTests(unittest.TestCase):
    """Builds the real settings panel where a display exists (Windows CI, desktops); skipped elsewhere."""
    def test_settings_panel_has_type_picker(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        root.withdraw()
        from api_providers.ui import ProviderSettingsPanel
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        client = AIClient("test", SettingsStore(Path(temp.name) / "s.json", Secrets()))
        panel = ProviderSettingsPanel(root, client)
        self.assertEqual(panel.category.get(), "All types")
        panel.models_ready(MODELS)
        panel.category.set("Video generation")
        panel.filter_models()
        self.assertEqual(list(panel.model_box.cget("values")), ["sora-2"])


class CliCategoryTests(Base):
    def models(self, *args):
        server = self.serve({("GET", "/models"): lambda h, b: (200, {}, {"data": [
            {"id": "gpt-4o"}, {"id": "gpt-image-1"}, {"id": "sora-2"}, {"id": "text-embedding-3-small"}]})})
        self.point("OPENAI_BASE_URL", server)
        return aip_run("models", "openai", *args)

    def test_category_option_filters_and_labels(self):
        rc, out, err = self.models("--category", "image")
        self.assertEqual(rc, 0, err)
        self.assertIn("1 models (image generation)", out)
        self.assertIn("gpt-image-1", out)
        self.assertNotIn("gpt-4o", out)
        rc, out, _ = self.models()
        self.assertIn("4 models", out)
        self.assertRegex(out, r"sora-2\s+video")

    def test_type_alias_and_json(self):
        rc, out, err = self.models("--type", "video", "--json")
        self.assertEqual(rc, 0, err)
        row, = json.loads(out)
        self.assertEqual((row["id"], row["aip_category"], row["aip_types"]), ("sora-2", "video", ["video"]))
        self.assertEqual(row["aip_price"], {"input": None, "output": None, "image": None})

    def test_unknown_category_is_one_line_error(self):
        rc, out, err = self.models("--category", "pictures")
        self.assertEqual(rc, 1)
        self.assertIn("Unknown model category", err)
        self.assertNotIn("Traceback", err)

    def test_openrouter_host_check_matches_package(self):
        self.assertTrue(aip.is_openrouter("https://openrouter.ai/api/v1"))
        self.assertFalse(aip.is_openrouter("http://127.0.0.1:9/v1"))

    def test_copy_is_identical(self):
        self.assertEqual((ROOT / "cli/categories.py").read_bytes(),
                         (ROOT / "src/api_providers/categories.py").read_bytes())


if __name__ == "__main__":
    unittest.main()
