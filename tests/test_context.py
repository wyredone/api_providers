"""Offline context-budget and request integration regression tests."""
import copy
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from api_providers import AIClient, AIError, SettingsStore
from api_providers.context import ContextTrimWarning, plan_context
from api_providers.conversation import Conversation
from api_providers.execution import RequestOptions, run_request
from api_providers.tasks import Attachment, RequestDraft
from api_providers.ui.demo import DemoApp
from test_package import Secrets, response


HISTORY = [
    {"role": "user", "content": "first question"},
    {"role": "assistant", "content": "first answer"},
    {"role": "user", "content": "second question"},
    {"role": "assistant", "content": "second answer"},
    {"role": "user", "content": "latest question"},
]
SYSTEM = {"role": "system", "content": "Keep instructions"}
OUTPUT = 20


class ContextPlannerTests(unittest.TestCase):
    def test_exact_boundary_preserves_entire_history(self):
        messages = [SYSTEM] + HISTORY
        full = plan_context(messages, OUTPUT)
        limit = full.report.estimated_input_tokens + OUTPUT
        exact = plan_context(messages, OUTPUT, limit)
        self.assertEqual(exact.messages, messages)
        self.assertEqual(exact.report.utilization, 1)
        self.assertEqual(exact.report.removed_turns, 0)

    def test_oldest_complete_pairs_only_and_no_mutation(self):
        messages = [SYSTEM] + HISTORY
        original = copy.deepcopy(messages)
        for turns in (1, 2):
            expected = [SYSTEM] + HISTORY[2 * turns:]
            limit = plan_context(expected, OUTPUT).report.estimated_input_tokens + OUTPUT
            plan = plan_context(messages, OUTPUT, limit)
            self.assertEqual(plan.messages, expected)
            self.assertEqual(plan.report.removed_turns, turns)
            self.assertLess(plan.report.estimated_input_tokens, plan.report.original_input_tokens)
            self.assertEqual(plan.report.reserved_output_tokens, OUTPUT)
            plan.messages[-1]["content"] = "changed copy"
            self.assertEqual(messages, original)

    def test_mandatory_input_overflow(self):
        required = plan_context([SYSTEM, HISTORY[-1]], OUTPUT).report.estimated_input_tokens + OUTPUT
        for limit in (OUTPUT, required - 1):
            with self.subTest(limit=limit), self.assertRaises(AIError) as caught:
                plan_context([SYSTEM] + HISTORY, OUTPUT, limit)
            self.assertEqual(caught.exception.category, "context_overflow")

    def test_disabled_and_unicode_estimates(self):
        ascii_plan = plan_context([{"role": "user", "content": "abc"}], OUTPUT)
        unicode_plan = plan_context([{"role": "user", "content": "界界界"}], OUTPUT)
        self.assertIsNone(ascii_plan.report.utilization)
        self.assertGreater(unicode_plan.report.estimated_input_tokens, ascii_plan.report.estimated_input_tokens)
        self.assertEqual(ascii_plan.report.removed_turns, 0)

    def test_invalid_limits_output_and_message_shape(self):
        for limit in (0, -1, True, 3.5, "100"):
            with self.subTest(limit=limit), self.assertRaises(AIError):
                plan_context(HISTORY, OUTPUT, limit)
        for output in (None, 0, -1, False, 1.5):
            with self.subTest(output=output), self.assertRaises(AIError):
                plan_context(HISTORY, output, 100)
        for messages in (None, [], HISTORY[:-1], [SYSTEM, SYSTEM] + HISTORY, [None]):
            with self.subTest(messages=messages), self.assertRaises(AIError):
                plan_context(messages, OUTPUT, 100)


class ContextIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SettingsStore(Path(self.temp.name) / "settings.json", Secrets())
        self.store.save_profile("cloud", "OpenRouter", "https://openrouter.ai/api/v1", "dummy-key", "model-a")
        self.store.save_profile("other", "Custom", "https://example.invalid/v1", None, "model-a")
        self.store.set_app_preferences("host", profile="cloud", max_tokens=OUTPUT)
        self.session = Mock()
        self.client = AIClient("host", self.store, session=self.session)
        self.limit = plan_context([SYSTEM, HISTORY[-1]], OUTPUT).report.estimated_input_tokens + OUTPUT
        self.store.set_context_limit("host", "cloud", "model-a", self.limit)

    def test_limits_isolated_and_exported(self):
        self.store.set_context_limit("host", "cloud", "model-b", 1000)
        self.store.set_context_limit("host", "other", "model-a", 2000)
        self.store.set_context_limit("other-app", "cloud", "model-a", 3000)
        self.assertEqual(self.store.get_context_limit("host", "cloud", "model-a"), self.limit)
        self.assertEqual(self.store.get_context_limit("host", "cloud", "model-b"), 1000)
        self.assertEqual(self.store.get_context_limit("host", "other", "model-a"), 2000)
        self.assertEqual(self.store.get_context_limit("other-app", "cloud", "model-a"), 3000)
        target = Path(self.temp.name) / "export.json"
        self.store.export_settings(target)
        other = SettingsStore(Path(self.temp.name) / "imported.json", Secrets())
        other.import_settings(target)
        self.assertEqual(other.get_context_limit("host", "cloud", "model-a"), self.limit)
        self.store.set_context_limit("host", "cloud", "model-a", None)
        self.assertIsNone(self.store.get_context_limit("host", "cloud", "model-a"))
        self.assertEqual(self.store.get_context_limit("host", "cloud", "model-b"), 1000)

    def test_invalid_settings_do_not_write(self):
        original = self.store.path.read_bytes()
        for limits in (None, [], {"cloud": []}, {"cloud": {"model-a": True}}, {"cloud": {"": 100}}, {"cloud": {"model-a": None}}):
            with self.subTest(limits=limits), self.assertRaises(AIError):
                self.store.set_app_preferences("host", context_limits=limits)
            self.assertEqual(self.store.path.read_bytes(), original)
        with self.assertRaises(AIError):
            self.store.set_context_limit("host", "cloud", "model-a", -1)
        self.assertEqual(self.store.path.read_bytes(), original)

    def test_preview_is_offline_and_does_not_access_credentials(self):
        with patch.object(self.store.secrets, "get", side_effect=AssertionError("credential accessed")):
            plan = self.client.preview_context(messages=HISTORY, system=SYSTEM["content"])
        self.session.request.assert_not_called()
        self.assertEqual(plan.messages, [SYSTEM, HISTORY[-1]])
        self.assertEqual(plan.report.removed_turns, 2)
        self.assertEqual(plan.report.context_limit, self.limit)

    def test_generate_stream_match_preview_and_report(self):
        preview = self.client.preview_context(messages=HISTORY, system=SYSTEM["content"])
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                self.session.reset_mock()
                self.session.request.return_value = response(
                    {"choices": [{"message": {"content": "answer"}}]},
                    lines=['data: {"choices":[{"delta":{"content":"answer"}}]}', 'data: [DONE]'])
                reports = []
                kwargs = dict(messages=HISTORY, system=SYSTEM["content"], on_context=reports.append)
                if streaming:
                    self.assertEqual("".join(event.text for event in self.client.stream(**kwargs)), "answer")
                else:
                    self.assertEqual(self.client.generate(**kwargs).text, "answer")
                payload = self.session.request.call_args.kwargs["json"]
                self.assertEqual(payload["messages"], preview.messages)
                self.assertEqual(payload["max_tokens"], OUTPUT)
                self.assertEqual(reports, [preview.report])

    def test_overflow_sends_no_request(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming), self.assertRaises(AIError) as caught:
                kwargs = dict(messages=HISTORY, system=SYSTEM["content"], context_limit=self.limit - 1)
                if streaming:
                    list(self.client.stream(**kwargs))
                else:
                    self.client.generate(**kwargs)
            self.assertEqual(caught.exception.category, "context_overflow")
        self.session.request.assert_not_called()

    def test_override_disable_and_explicit_warning(self):
        self.session.request.return_value = response({"choices": [{"message": {"content": "ok"}}]})
        with self.assertWarns(ContextTrimWarning):
            self.client.generate(messages=HISTORY, system=SYSTEM["content"])
        self.client.generate(messages=HISTORY, system=SYSTEM["content"], context_limit=None)
        self.assertEqual(self.session.request.call_args.kwargs["json"]["messages"], [SYSTEM] + HISTORY)
        self.assertIsNone(self.client.preview_context(messages=HISTORY, model="model-b").report.context_limit)
        self.assertIsNone(self.client.preview_context(messages=HISTORY, profile="other").report.context_limit)

    def test_runner_stats_and_retry_snapshot(self):
        chat = Conversation()
        chat.messages = copy.deepcopy(HISTORY[:-1])
        options = RequestOptions(system=SYSTEM["content"], max_tokens=OUTPUT, streaming=False, context_limit=self.limit)
        draft = RequestDraft.create(chat, HISTORY[-1]["content"], [], options, "Custom", "cloud", "model-a")
        self.store.set_context_limit("host", "cloud", "model-a", None)
        self.session.request.return_value = response({"choices": [{"message": {"content": "answer"}}],
                                                      "usage": {"prompt_tokens": 8, "completion_tokens": 2}})
        stats = []
        result = run_request(self.client, draft.messages, draft.options, draft.profile, draft.model,
                             threading.Event(), on_stats=stats.append)
        self.assertEqual(result.stats.status, "complete")
        self.assertEqual(result.stats.total_tokens, 10)
        self.assertEqual(result.stats.context.removed_turns, 2)
        self.assertEqual(stats[0].context, result.stats.context)
        self.assertIn("2 older complete turn(s) omitted", DemoApp.format_stats(result.stats))
        self.assertEqual(chat.messages, HISTORY[:-1])
        draft.commit(chat, result.text)
        self.assertEqual(chat.messages, HISTORY + [{"role": "assistant", "content": "answer"}])
        self.assertNotIn("context_limit", options.preferences())

    def test_latest_attachment_is_not_truncated(self):
        chat = Conversation()
        chat.messages = copy.deepcopy(HISTORY[:-1])
        attached = Attachment("source.txt", "Important attachment " * 100, 2000, ".txt")
        options = RequestOptions(system=SYSTEM["content"], max_tokens=OUTPUT)
        draft = RequestDraft.create(chat, "Analyze", [attached], options, "Custom", "cloud", "model-a")
        full = self.client.preview_context(messages=draft.messages, system=draft.options.system, context_limit=None)
        self.assertIn(attached.text, full.messages[-1]["content"])
        with self.assertRaises(AIError) as caught:
            self.client.generate(messages=draft.messages, system=draft.options.system)
        self.assertEqual(caught.exception.category, "context_overflow")
        self.session.request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
