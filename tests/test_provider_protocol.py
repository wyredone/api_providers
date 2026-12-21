"""Regression tests for malformed provider data and resource cleanup."""
import json
import unittest
from unittest.mock import Mock

from api_providers.providers import Adapter, AnthropicAdapter, OllamaAdapter
from api_providers.types import AIError
from test_package import response


class ProtocolTests(unittest.TestCase):
    def adapter(self, cls, value):
        session = Mock()
        session.request.return_value = value
        return cls('test', 'https://example.invalid/v1', session=session)

    def assert_protocol(self, cls, payload, operation):
        value = response(payload)
        with self.assertRaises(AIError) as caught:
            operation(self.adapter(cls, value))
        self.assertEqual(caught.exception.category, 'protocol')
        value.close.assert_called_once()

    def test_generation_schema(self):
        cases = [(Adapter, [{}, [], {'choices': []}, {'choices': [None]},
                            {'choices': [{'message': []}]}, {'choices': [{'message': {'content': 42}}]},
                            {'choices': [{'message': {'content': 'ok'}}], 'usage': []},
                            {'choices': [{'message': {'content': 'ok'}}], 'usage': {'total_tokens': -1}}]),
                 (AnthropicAdapter, [{'content': None}, {'content': [1]}, {'content': [{'type': 'text', 'text': []}]}]),
                 (OllamaAdapter, [{'message': []}, {'message': {'content': 1}}, {'message': {}, 'eval_count': True}])]
        for cls, payloads in cases:
            for payload in payloads:
                with self.subTest(adapter=cls, payload=payload):
                    self.assert_protocol(cls, payload, lambda a: a.generate('model', []))

    def test_model_list_schema(self):
        for cls, key, id_key in [(Adapter, 'data', 'id'), (AnthropicAdapter, 'data', 'id'), (OllamaAdapter, 'models', 'name')]:
            for payload in [{}, {key: None}, {key: {}}, {key: [None]}, {key: [{}]}, {key: [{id_key: 7}]}, {key: [{id_key: ''}]}]:
                with self.subTest(adapter=cls, payload=payload):
                    self.assert_protocol(cls, payload, lambda a: a.list_models())

    def test_stream_schema(self):
        cases = [(Adapter, [[], None, {'choices': [None]}, {'choices': [{'delta': []}]}, {'choices': [{'delta': {'content': 5}}]}, {'usage': []}]),
                 (AnthropicAdapter, [[], {'type': []}, {'type': 'message_delta', 'usage': 5}, {'type': 'content_block_delta', 'delta': None}]),
                 (OllamaAdapter, [[], {'done': 'false'}, {'done': False, 'message': []}, {'done': True, 'eval_count': -1}])]
        for cls, payloads in cases:
            for payload in payloads:
                with self.subTest(adapter=cls, payload=payload):
                    line = json.dumps(payload)
                    if cls is not OllamaAdapter:
                        line = 'data: ' + line
                    value = response(lines=[line])
                    with self.assertRaises(AIError) as caught:
                        list(self.adapter(cls, value).stream('model', []))
                    self.assertEqual(caught.exception.category, 'protocol')
                    value.close.assert_called_once()

    def test_provider_error_is_safe(self):
        for cls in (Adapter, AnthropicAdapter, OllamaAdapter):
            value = response({'type': 'error', 'error': {'message': 'private detail'}})
            with self.assertRaises(AIError) as caught:
                self.adapter(cls, value).generate('model', [])
            self.assertEqual(caught.exception.category, 'provider')
            self.assertNotIn('private detail', str(caught.exception))
            value.close.assert_called_once()

    def test_pagination_cycle(self):
        values = [response({'data': [], 'has_more': True, 'last_id': cursor}) for cursor in ('a', 'b', 'a')]
        session = Mock()
        session.request.side_effect = values
        adapter = AnthropicAdapter('test', 'https://example.invalid/v1', session=session)
        with self.assertRaises(AIError) as caught:
            adapter.list_models()
        self.assertEqual(caught.exception.category, 'protocol')
        self.assertEqual(session.request.call_count, 3)
        for value in values:
            value.close.assert_called_once()

    def test_optional_usage_and_nontext_blocks(self):
        value = response({'choices': [{'message': {'content': None}}], 'usage': None})
        result = self.adapter(Adapter, value).generate('model', [])
        self.assertEqual((result.text, result.usage), ('', {}))
        value = response({'content': [{'type': 'thinking'}, {'type': 'text', 'text': 'ok'}]})
        self.assertEqual(self.adapter(AnthropicAdapter, value).generate('model', []).text, 'ok')
