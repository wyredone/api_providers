"""Model filter upgrades: more types, multi-type models, capability tags, search and sort, price caps.
Covers the shared rules (categories.py), AIClient, the settings panel, the playground and the CLI."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from api_providers import AIClient, AIError, ModelInfo, SettingsStore
from api_providers import categories as c
from test_aip import Base, run as aip_run
from test_package import Secrets, response


def orm(model_id, inputs=("text",), outputs=("text",), params=None, ctx=None, prompt=None, completion=None,
        image_output=None, created=None, name=None):
    """An OpenRouter-style model record."""
    meta = {"id": model_id, "architecture": {"input_modalities": list(inputs), "output_modalities": list(outputs)}}
    if params is not None:
        meta["supported_parameters"] = list(params)
    if ctx is not None:
        meta["context_length"] = ctx
    pricing = {k: v for k, v in (("prompt", prompt), ("completion", completion), ("image_output", image_output)) if v is not None}
    if pricing:
        meta["pricing"] = pricing
    if created is not None:
        meta["created"] = created
    if name is not None:
        meta["name"] = name
    return ModelInfo(model_id, name or model_id, meta)


class MoreTypesTests(unittest.TestCase):
    def test_vision_from_inputs_and_from_names(self):
        self.assertEqual(c.model_types("a/b", orm("a/b", inputs=("text", "image")).metadata), ("chat", "vision"))
        self.assertEqual(c.model_types("a/b", orm("a/b").metadata), ("chat",))  # metadata says text only
        for model_id in ("gpt-4o", "llava:13b", "qwen2.5-vl-72b", "claude-sonnet-4-5", "models/gemini-2.5-flash", "gpt-5"):
            with self.subTest(model_id=model_id):
                self.assertEqual(c.model_types(model_id), ("chat", "vision"))
        for model_id in ("mistral-large-latest", "qwen3:8b", "deepseek-chat"):
            with self.subTest(model_id=model_id):
                self.assertEqual(c.model_types(model_id), ("chat",))
        self.assertEqual(c.model_types("m", {"capabilities": ["completion", "vision"]}), ("chat", "vision"))
        self.assertEqual(c.model_types("pixtral-x", {"capabilities": {"completion_chat": True, "vision": False}}), ("chat",))

    def test_speech_split_music_rerank_moderation(self):
        self.assertEqual(c.model_types("x", orm("x", outputs=("speech",)).metadata), ("tts",))
        self.assertEqual(c.model_types("x", orm("x", inputs=("audio",), outputs=("transcription",)).metadata), ("stt",))
        self.assertEqual(c.model_types("x", orm("x", inputs=("text", "audio"), outputs=("text",)).metadata), ("chat", "stt"))
        self.assertEqual(c.model_types("x", orm("x", outputs=("music",)).metadata), ("music",))
        for model_id, kind in (("lyria-002", "music"), ("musicgen-large", "music"), ("whisper-large-v3", "stt"),
                               ("kokoro-82m", "tts"), ("bge-reranker-v2", "rerank"), ("llama-guard-3-8b", "moderation"),
                               ("mistral-moderation-latest", "moderation")):
            with self.subTest(model_id=model_id):
                self.assertEqual(c.model_category(model_id), kind)
        self.assertEqual(c.model_types("mistral-moderation", {"capabilities": {"classification": True}}), ("moderation",))

    def test_audio_group_and_aliases(self):
        for kind in ("tts", "stt", "music"):
            self.assertTrue(c.matches(kind, "audio"))
        self.assertFalse(c.matches("chat", "audio"))
        self.assertEqual(c.parse_category("Text to speech"), "tts")
        self.assertEqual(c.parse_category("speech-to-text"), "stt")
        self.assertEqual(c.parse_category("reranker"), "rerank")
        self.assertEqual(c.parse_category("VLM"), "vision")
        with self.assertRaises(ValueError):
            c.parse_category("hologram")


class MultiTypeTests(unittest.TestCase):
    def test_image_model_that_also_chats_matches_both(self):
        model = orm("google/gemini-image", inputs=("text", "image"), outputs=("image", "text"))
        self.assertEqual(model.category, "image")
        self.assertEqual(model.types, ("image", "chat", "vision"))
        for wanted in ("image", "chat", "vision", "all"):
            self.assertTrue(c.matches(model.types, wanted), wanted)
        self.assertFalse(c.matches(model.types, "video"))

    def test_select_uses_every_type(self):
        models = [ModelInfo("gpt-4o"), ModelInfo("mistral-large"), orm("x/pic", outputs=("image", "text")), ModelInfo("sora-2")]
        self.assertEqual([m.id for m in c.select(models, "chat")], ["gpt-4o", "mistral-large", "x/pic"])
        self.assertEqual([m.id for m in c.select(models, "vision")], ["gpt-4o"])
        self.assertEqual([m.id for m in c.select(models, "image")], ["x/pic"])


class CapabilityTests(unittest.TestCase):
    def test_openrouter_supported_parameters(self):
        caps = orm("a/b", params=["tools", "response_format", "reasoning"], ctx=200000).capabilities
        self.assertEqual(caps, {"tools": True, "json": True, "reasoning": True, "vision": False, "long_context": True})
        caps = orm("a/b", params=["temperature"], ctx=8000).capabilities
        self.assertEqual(caps, {"tools": False, "json": False, "reasoning": False, "vision": False, "long_context": False})

    def test_ollama_list_and_mistral_dict(self):
        caps = c.capabilities("qwen3:8b", {"capabilities": ["completion", "tools", "thinking"]})
        self.assertEqual((caps["tools"], caps["reasoning"], caps["json"]), (True, True, None))
        caps = c.capabilities("mistral-small", {"capabilities": {"completion_chat": True, "function_calling": True, "vision": True},
                                                "max_context_length": 131072})
        self.assertEqual((caps["tools"], caps["vision"], caps["long_context"]), (True, True, True))

    def test_no_data_is_none_and_names_fill_reasoning(self):
        caps = c.capabilities("mistral-large-latest", {})
        self.assertEqual(caps, dict.fromkeys(c.CAPABILITIES))
        for model_id in ("o3-mini", "deepseek-r1:8b", "qwq-32b", "openai/o1"):
            self.assertTrue(c.capabilities(model_id)["reasoning"], model_id)
        self.assertIsNone(c.capabilities("gpt-4o")["reasoning"])

    def test_non_chat_models_lack_chat_capabilities(self):
        caps = c.capabilities("dall-e-3")
        self.assertEqual((caps["tools"], caps["json"], caps["reasoning"], caps["vision"]), (False, False, False, False))

    def test_filter_hides_unknown_and_reports_it(self):
        models = [orm("a/tools", params=["tools"]), orm("a/plain", params=["temperature"]), ModelInfo("gpt-4o")]
        report = {}
        self.assertEqual([m.id for m in c.select(models, capabilities="tools", report=report)], ["a/tools"])
        self.assertEqual(report, {"total": 3, "shown": 1, "no_data": 1})
        self.assertEqual([m.id for m in c.select(models, capabilities=["vision"])], ["gpt-4o"])
        self.assertEqual(c.parse_capabilities("Tools, JSON mode,long-context, tools"), ["tools", "json", "long_context"])
        with self.assertRaises(ValueError):
            c.parse_capabilities(["telepathy"])

    def test_long_context_threshold(self):
        self.assertTrue(c.capabilities("m", {"context_window": 100000})["long_context"])
        self.assertFalse(c.capabilities("m", {"top_provider": {"context_length": 99999}})["long_context"])
        self.assertTrue(c.capabilities("m", {"context_length": 64000}, long_context=32000)["long_context"])


class SearchSortTests(unittest.TestCase):
    MODELS = [orm("b/mid", ctx=32000, prompt="0.000001", completion="0.000004", created=1700000000, name="Mid Model"),
              orm("a/cheap", ctx=8000, prompt="0.0000001", completion="0.0000002", created=1600000000),
              orm("c/unknown"),
              orm("d/big", ctx=1000000, prompt="0.000002", completion="0.000008", created=1750000000)]

    def ids(self, **kw):
        return [m.id for m in c.select(self.MODELS, **kw)]

    def test_search_needs_every_word(self):
        self.assertEqual(self.ids(search="mid"), ["b/mid"])
        self.assertEqual(self.ids(search="MID model"), ["b/mid"])  # name counts
        self.assertEqual(self.ids(search="mid big"), [])
        self.assertEqual(self.ids(search="  "), [m.id for m in self.MODELS])

    def test_sorts_put_unknown_last(self):
        self.assertEqual(self.ids(sort="name"), ["a/cheap", "b/mid", "c/unknown", "d/big"])
        self.assertEqual(self.ids(sort="price"), ["a/cheap", "b/mid", "d/big", "c/unknown"])
        self.assertEqual(self.ids(sort="Context (largest first)"), ["d/big", "b/mid", "a/cheap", "c/unknown"])
        self.assertEqual(self.ids(sort="newest"), ["d/big", "b/mid", "a/cheap", "c/unknown"])
        self.assertEqual(self.ids(sort=None), [m.id for m in self.MODELS])
        with self.assertRaises(ValueError):
            c.parse_sort("loudest")

    def test_dates_from_each_provider_shape(self):
        self.assertEqual(c.created({"created": 1700000000}), 1700000000)
        self.assertEqual(c.created({"created": 1700000000000}), 1700000000)  # milliseconds
        self.assertEqual(c.created({"created_at": "2025-02-19T00:00:00Z"}), 1739923200)  # Anthropic
        self.assertAlmostEqual(c.created({"modified_at": "2024-05-12T15:04:05.123456789-07:00"}), 1715551445.123456, 3)  # Ollama
        self.assertIsNone(c.created({"created": "soon"}))
        self.assertIsNone(c.created({"created": True}))
        self.assertIsNone(c.created(None))


class PriceTests(unittest.TestCase):
    def test_price_shapes(self):
        self.assertEqual(c.prices({"pricing": {"prompt": "0.000001", "completion": "0.000002"}}),
                         {"input": 1.0, "output": 2.0, "image": None})
        self.assertEqual(c.prices({"pricing": {"prompt": "-1", "completion": "-1"}})["output"], None)  # variable router
        self.assertEqual(c.prices({"pricing": {"prompt": "0", "completion": "0", "image_output": "0.04"}}),
                         {"input": 0.0, "output": 0.0, "image": 0.04})
        self.assertEqual(c.prices({"pricing": {"input": 0.18, "output": 0.6}}), {"input": 0.18, "output": 0.6, "image": None})
        self.assertEqual(c.prices({"pricing": "cheap"}), {"input": None, "output": None, "image": None})

    def test_caps_hide_dear_and_unknown(self):
        models = SearchSortTests.MODELS
        report = {}
        kept = c.select(models, max_output_price=4, report=report)
        self.assertEqual([m.id for m in kept], ["b/mid", "a/cheap"])
        self.assertEqual(report["no_data"], 1)
        self.assertEqual([m.id for m in c.select(models, max_input_price="$0.5")], ["a/cheap"])
        pics = [orm("x/pic", outputs=("image",), image_output="0.04"), orm("y/pic", outputs=("image",), image_output="0.2"),
                orm("z/pic", outputs=("image",))]
        self.assertEqual([m.id for m in c.select(pics, "image", max_image_price=0.05)], ["x/pic"])
        for bad in ("cheap", -1, float("nan"), True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.parse_price(bad)

    def test_fallback_fills_missing_token_prices(self):
        models = [ModelInfo("gpt-6-luna"), ModelInfo("mystery")]
        kept = c.select(models, max_output_price=1, fallback_price=lambda mid: (0.05, 0.25) if mid == "gpt-6-luna" else None)
        self.assertEqual([m.id for m in kept], ["gpt-6-luna"])


class ClientTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SettingsStore(Path(temp.name) / "settings.json", Secrets())
        self.session = Mock()

    def client(self, provider="OpenRouter", url="https://openrouter.ai/api/v1"):
        self.store.save_profile("shared", provider, url, "secret-123", "x")
        self.store.set_app_preferences("test", profile="shared")
        return AIClient("test", self.store, session=self.session)

    def test_list_models_with_every_filter(self):
        client = self.client()
        self.session.request.return_value = response({"data": [
            dict(orm("a/tools", params=["tools"], ctx=200000, prompt="0.000001", completion="0.000002").metadata),
            dict(orm("b/tools-dear", params=["tools"], ctx=200000, prompt="0.00001", completion="0.00002").metadata),
            dict(orm("c/plain", params=[], ctx=8000, prompt="0", completion="0").metadata)]})
        kept = client.list_models(category="chat", capabilities=["tools", "long_context"], search="tools",
                                  sort="price", max_output_price=5)
        self.assertEqual([m.id for m in kept], ["a/tools"])
        self.assertEqual(kept[0].prices["output"], 2.0)
        self.assertEqual(kept[0].context_length, 200000)

    def test_bad_filters_send_nothing(self):
        client = self.client()
        for kwargs in ({"capabilities": "telepathy"}, {"sort": "loudest"}, {"max_output_price": "lots"},
                       {"max_image_price": -2}, {"search": 5}):
            with self.subTest(kwargs=kwargs), self.assertRaises(AIError) as caught:
                client.list_models(**kwargs)
            self.assertEqual(caught.exception.category, "configuration")
        self.session.request.assert_not_called()

    def test_price_table_and_free_ollama_fallbacks(self):
        client = self.client("OpenAI", "https://api.openai.com/v1")
        models = [ModelInfo("gpt-6-luna"), ModelInfo("gpt-unlisted")]
        report = {}
        self.assertEqual([m.id for m in client.filter_models(models, max_output_price=1, report=report)], ["gpt-6-luna"])
        self.assertEqual(report["no_data"], 1)
        self.store.save_profile("local", "Ollama", "http://localhost:11434", None, "")
        local = [ModelInfo("llama3:8b"), ModelInfo("qwen3:8b")]
        self.assertEqual(len(client.filter_models(local, "local", max_output_price=0)), 2)
        # Unknown profile: no fallback, nothing raised.
        self.assertEqual(client.filter_models(models, "missing", max_output_price=1), [])

    def test_no_filters_returns_list_unchanged(self):
        client = self.client()
        models = [ModelInfo("b"), ModelInfo("a")]
        self.assertEqual(client.filter_models(models), models)


class UiHelperTests(unittest.TestCase):
    def test_filter_options_from_widgets(self):
        from api_providers.ui import filter_options, describe_filters, no_data_note, active_filters
        options = filter_options({"tools": True, "json": False, "vision": True}, " gpt ", "Newest first", "2.5", "oops")
        self.assertEqual(options, {"capabilities": ["tools", "vision"], "search": "gpt", "sort": "newest",
                                   "max_output_price": 2.5, "max_image_price": None})
        self.assertTrue(active_filters(options))
        self.assertFalse(active_filters(filter_options({}, "", "Price (cheapest first)")))
        self.assertEqual(describe_filters("Chat / text", options),
                         "Chat / text, needs Tools + Image input, matching 'gpt', output <= $2.5/M")
        self.assertEqual(no_data_note({"no_data": 0}), "")
        self.assertIn("2 more hidden", no_data_note({"no_data": 2}))

    def test_settings_panel_applies_filters(self):
        from api_providers.ui import ProviderSettingsPanel
        client = AIClient("test", SettingsStore(Path(tempfile.mkdtemp()) / "s.json", Secrets()))
        options = {"capabilities": ["tools"]}
        panel = SimpleNamespace(models=[orm("a/tools", params=["tools"]), orm("b/none", params=[]), ModelInfo("gpt-4o")],
                                model_box=Mock(), status=Mock(), category=Mock(), profile=Mock(), client=client,
                                filters=SimpleNamespace(options=lambda: options))
        panel.category.get.return_value = "All types"
        panel.profile.get.return_value = ""
        panel.filter_models = lambda event=None: ProviderSettingsPanel.filter_models(panel, event)
        panel.filter_text = lambda: ProviderSettingsPanel.filter_text(panel)
        ProviderSettingsPanel.filters_changed(panel)
        panel.model_box.configure.assert_called_with(values=["a/tools"])
        text = panel.status.set.call_args.args[0]
        self.assertIn("Showing 1 of 3 models (All types, needs Tools).", text)
        self.assertIn("1 more hidden", text)

    def test_playground_filter_change_refreshes_every_picker(self):
        from api_providers.ui.demo import DemoApp
        client = AIClient("test", SettingsStore(Path(tempfile.mkdtemp()) / "s.json", Secrets()))
        models = [ModelInfo("gpt-4o"), ModelInfo("mistral-large"), ModelInfo("dall-e-3")]
        options = {"search": "gpt"}
        app = SimpleNamespace(model_cache={"p": models}, model_box=Mock(), status=Mock(), profile=Mock(), model_category=Mock(),
                              compare_profile_vars=[Mock(), Mock()], compare_category_vars=[Mock(), Mock()],
                              compare_models=[Mock(), Mock()], client=client, filters=SimpleNamespace(options=lambda: options))
        app.profile.get.return_value = "p"
        app.model_category.get.return_value = "Chat / text"
        for var in app.compare_profile_vars:
            var.get.return_value = "p"
        for var in app.compare_category_vars:
            var.get.return_value = "All types"
        app.model_ids = lambda profile, label: DemoApp.model_ids(app, profile, label)
        app.filter_text = lambda label: DemoApp.filter_text(app, label)
        app.category_changed = lambda event=None: DemoApp.category_changed(app, event)
        app.compare_category_changed = lambda index: DemoApp.compare_category_changed(app, index)
        DemoApp.filters_changed(app)
        app.model_box.configure.assert_called_with(values=["gpt-4o"])
        for box in app.compare_models:
            box.configure.assert_called_with(values=["gpt-4o"])
        self.assertEqual(app.status.set.call_args.args[0], "Showing 1 of 3 models (Chat / text, matching 'gpt').")


class RealWidgetFilterTests(unittest.TestCase):
    """Builds the real settings panel where a display exists (Windows CI, desktops); skipped elsewhere."""
    def test_ticking_a_tag_and_typing_search_refilter(self):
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
        panel.models_ready([orm("a/tools", params=["tools"], name="Alpha"), orm("b/tools", params=["tools"], name="Beta"),
                            orm("c/none", params=[])])
        panel.filters.caps["tools"].set(True)
        self.assertEqual(list(panel.model_box.cget("values")), ["a/tools", "b/tools"])
        panel.filters.search.set("beta")
        self.assertEqual(list(panel.model_box.cget("values")), ["b/tools"])
        panel.filters.sort.set("Name (A-Z)")
        panel.filters.max_price.set("not a number")  # ignored, not an error
        self.assertEqual(list(panel.model_box.cget("values")), ["b/tools"])
        self.assertIn("Showing 1 of 3", panel.status.get())

    def test_playground_builds_filter_bar(self):
        import tkinter as tk
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        root.withdraw()
        from api_providers.ui.demo import DemoApp
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app = DemoApp(root, AIClient("demo", SettingsStore(Path(temp.name) / "s.json", Secrets())))
        app.model_cache[""] = [ModelInfo("gpt-4o"), ModelInfo("o3-mini")]
        app.filters.caps["reasoning"].set(True)
        self.assertEqual(list(app.model_box.cget("values")), ["o3-mini"])


class CliFilterTests(Base):
    LISTING = {"data": [
        {"id": "a/tools", "name": "Alpha Tools", "context_length": 200000, "created": 1750000000,
         "supported_parameters": ["tools", "response_format"], "pricing": {"prompt": "0.000001", "completion": "0.000002"},
         "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]}},
        {"id": "b/plain", "context_length": 8000, "created": 1600000000, "supported_parameters": ["temperature"],
         "pricing": {"prompt": "0.00001", "completion": "0.00003"},
         "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
        {"id": "c/pic", "architecture": {"input_modalities": ["text"], "output_modalities": ["image", "text"]},
         "pricing": {"prompt": "0", "completion": "0", "image_output": "0.03"}},
        {"id": "d/router", "pricing": {"prompt": "-1", "completion": "-1"}}]}

    def models(self, *args):
        server = self.serve({("GET", "/models"): lambda h, b: (200, {}, self.LISTING)})
        self.point("OPENROUTER_BASE_URL", server)
        return aip_run("models", "openrouter", *args)

    def test_capability_and_type_columns(self):
        rc, out, err = self.models("--cap", "tools")
        self.assertEqual(rc, 0, err)
        self.assertIn("1 models (needs tools)", out)
        self.assertRegex(out, r"a/tools\s+chat\+vision\s")
        self.assertIn("tools,json,vision,long_context", out)
        self.assertIn("2 more hidden", err)  # c/pic and d/router give no supported_parameters

    def test_multi_type_model_in_chat_list(self):
        rc, out, _ = self.models("--type", "chat")
        self.assertIn("c/pic", out)
        self.assertRegex(out, r"c/pic\s+image\+chat")

    def test_sort_search_and_price_caps(self):
        rc, out, _ = self.models("--sort", "newest")
        self.assertEqual([l.split()[0] for l in out.splitlines()[1:]], ["a/tools", "b/plain", "c/pic", "d/router"])
        rc, out, _ = self.models("--search", "alpha TOOLS")
        self.assertIn("1 models", out)
        rc, out, _ = self.models("--max-price", "5", "--sort", "price")
        self.assertEqual([l.split()[0] for l in out.splitlines()[1:]], ["c/pic", "a/tools"])
        rc, out, _ = self.models("--max-image-price", "0.05", "--json")
        rows = json.loads(out)
        self.assertEqual([r["id"] for r in rows], ["c/pic"])
        self.assertEqual(rows[0]["aip_price"]["image"], 0.03)
        self.assertEqual(rows[0]["aip_types"], ["image", "chat"])

    def test_bad_values_are_one_line_errors(self):
        for args, words in ((("--cap", "telepathy"), "Unknown capability"), (("--sort", "loudest"), "Unknown sort"),
                            (("--max-price", "lots"), "must be a number")):
            with self.subTest(args=args):
                rc, out, err = self.models(*args)
                self.assertEqual(rc, 1)
                self.assertIn(words, err)
                self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
