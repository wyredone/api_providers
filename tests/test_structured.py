import unittest
import threading
from unittest.mock import Mock
from api_providers.structured import OutputPolicy
from api_providers.types import AIError
from api_providers.execution import RequestOptions, run_request
from api_providers.tasks import preset_options
import test_execution


class OutputTests(unittest.TestCase):
    def test_strict_json(self):
        policy = OutputPolicy("json")
        self.assertEqual(policy.parse('{"x": [1, true, null]}'), {"x": [1, True, None]})
        for text in ('{"x":1,"x":2}', 'NaN', 'Infinity', '1e999', '{} trailing', '[] []', '```json\n{}\n```'):
            with self.subTest(text=text), self.assertRaises(AIError) as error:
                policy.parse(text)
            self.assertEqual(error.exception.category, "output_validation")

    def test_fences(self):
        policy = OutputPolicy("json", allow_fences=True)
        self.assertEqual(policy.parse('```json\n{"x":1}\n```'), {"x": 1})
        with self.assertRaises(AIError):
            policy.parse('prose\n```json\n{}\n```')

    def test_schema(self):
        policy = OutputPolicy("schema", {"type": "object", "required": ["x"],
                                        "properties": {"x": {"type": "integer", "minimum": 1}}})
        self.assertEqual(policy.parse('{"x":2}'), {"x":2})
        for text in ('{}', '{"x":true}', '{"x":0}'):
            with self.assertRaises(AIError):
                policy.parse(text)

    def test_configuration_and_remote_refs(self):
        for policy in (OutputPolicy("unknown"), OutputPolicy("schema", {"type": "bogus"})):
            with self.assertRaises(AIError) as error:
                policy.validator()
            self.assertEqual(error.exception.category, "configuration")
        with self.assertRaises(AIError):
            OutputPolicy("schema", {"$ref":"https://example.invalid/schema"}).parse('{}')

    def test_preset_and_transient_preferences(self):
        options = preset_options(RequestOptions(), "Extract JSON")
        self.assertEqual(options.output_policy.mode, "json")
        self.assertNotIn("output_policy", options.preferences())
        self.assertEqual(preset_options(RequestOptions(), "Custom").output_policy.mode, "disabled")


class OutputIntegrationTests(unittest.TestCase):
    def setUp(self):
        test_execution.ExecutionTests.setUp(self)

    def test_invalid_output_is_failed_request(self):
        from test_package import response
        for streaming in (False, True):
            self.session.request.return_value = response(
                {"choices":[{"message":{"content":"invalid"}}]},
                lines=['data: {"choices":[{"delta":{"content":"invalid"}}]}', 'data: [DONE]'])
            result = run_request(self.client, self.messages,
                                 RequestOptions(streaming=streaming, output_policy=OutputPolicy("json")),
                                 "cloud", "m", threading.Event())
            self.assertEqual(result.category, "output_validation")
            self.assertEqual(result.stats.status, "error")

    def test_valid_output(self):
        from test_package import response
        self.session.request.return_value = response({"choices":[{"message":{"content":"{\"x\":1}"}}]})
        result = run_request(self.client, self.messages,
                             RequestOptions(streaming=False, output_policy=OutputPolicy("json")),
                             "cloud", "m", threading.Event())
        self.assertEqual(result.stats.status, "complete")
        self.assertEqual(result.parsed_output, {"x":1})

    def test_invalid_schema_before_network(self):
        result = run_request(self.client, self.messages,
                             RequestOptions(output_policy=OutputPolicy("schema", {"type":"bad"})),
                             "cloud", "m", threading.Event())
        self.assertEqual(result.category, "configuration")
        self.session.request.assert_not_called()
