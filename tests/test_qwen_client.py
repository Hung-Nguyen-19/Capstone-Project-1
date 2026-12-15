"""Provider routing and Qwen wire format; all HTTP is mocked."""
import io
import http.client
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from dashboard.llm_client import call_llm, get_llm_config, BASE_URL, MODEL
from chatbot.chatbot_service import get_chatbot_status, ask_chatbot
from dashboard.tests.test_app_smoke import _dispatch


class QwenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.env').write_text('OPENAI_API_KEY=openai-secret\nQWEN_API_KEY=qwen-secret\n'
            'QWEN_BASE_URL=http://127.0.0.1:8000/v1\nQWEN_MODEL=toponetai-qwen\nQWEN_MAX_TOKENS=800\n')
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def response(self):
        return io.BytesIO(json.dumps({'choices': [{'message': {'content': 'Qwen answer'}, 'finish_reason': 'stop'}]}).encode())

    def test_qwen_uses_its_own_url_token_model_and_supported_parameters(self):
        history = [{'role': 'user', 'text': str(i)} for i in range(40)]
        with patch('urllib.request.urlopen', return_value=self.response()) as request:
            answer, meta = call_llm('BO3?', 'live evidence', provider='qwen', root=self.root, history=history)
        req = request.call_args.args[0]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, 'http://127.0.0.1:8000/v1/chat/completions')
        self.assertEqual(req.get_header('Authorization'), 'Bearer qwen-secret')
        self.assertEqual(body['model'], 'toponetai-qwen')
        self.assertEqual(body['max_tokens'], 800)
        self.assertEqual(len(body['messages']), 10)
        self.assertEqual(body['messages'][1]['content'], '32')
        self.assertEqual(body['messages'][-2]['content'], '39')
        self.assertIn('live evidence', body['messages'][-1]['content'])
        self.assertIn('TRẢ LỜI CÂU HỎI HIỆN TẠI: BO3?', body['messages'][-1]['content'])
        self.assertIn('không chép JSON nguồn', body['messages'][0]['content'])
        self.assertNotIn('reasoning_effort', body)
        self.assertNotIn('max_completion_tokens', body)
        self.assertEqual(answer, 'Qwen answer')
        self.assertEqual(meta['provider'], 'qwen')
        self.assertNotIn('qwen-secret', json.dumps(meta))

    def test_qwen_omits_source_appendix_without_hiding_incomplete_answers(self):
        def response(content):
            return io.BytesIO(json.dumps({'choices': [{'message': {'content': content},
                'finish_reason': 'length'}]}).encode())
        with patch('urllib.request.urlopen', return_value=response(
                'BO3: e0/0 up; e0/1 up.\n\n-Sources: {"configuration": {"nodes": [1, 2')):
            answer, meta = call_llm('Trạng thái cổng BO3?', 'live evidence',
                                    provider='qwen', root=self.root)
        self.assertEqual(answer, 'BO3: e0/0 up; e0/1 up.')
        self.assertEqual(meta['status'], 'ok')
        self.assertTrue(meta['source_appendix_omitted'])
        with patch('urllib.request.urlopen', return_value=response('BO3: e0/0 up; e0/1')):
            answer, meta = call_llm('Trạng thái cổng BO3?', 'live evidence',
                                    provider='qwen', root=self.root)
        self.assertEqual(meta['status'], 'truncated')

    def test_openai_does_not_take_qwen_endpoint_or_token(self):
        with patch('urllib.request.urlopen', return_value=self.response()) as request:
            call_llm('BO3?', 'evidence', provider='openai', root=self.root)
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, BASE_URL + '/chat/completions')
        self.assertEqual(req.get_header('Authorization'), 'Bearer openai-secret')
        self.assertEqual(json.loads(req.data)['model'], MODEL)

    def test_missing_qwen_configuration_never_falls_back_to_openai(self):
        (self.root / '.env').write_text('OPENAI_API_KEY=openai-secret\n')
        with patch('urllib.request.urlopen') as request:
            answer, meta = call_llm('question', 'data', provider='qwen', root=self.root)
        request.assert_not_called()
        self.assertIsNone(answer)
        self.assertEqual(meta['status'], 'not_configured')
        self.assertIn('QWEN_BASE_URL', meta['error'])

    def test_qwen_fastapi_error_is_redacted_and_has_provider_specific_hint(self):
        for status, detail, kind in [(401, 'Invalid token qwen-secret', 'authentication'),
                                     (429, 'GPU busy', 'rate_limit'),
                                     (400, 'Input 8000 tokens exceeds 6144', 'context_limit')]:
            exc = urllib.error.HTTPError('http://localhost', status, 'Error', {},
                io.BytesIO(json.dumps({'detail': detail}).encode()))
            with patch('urllib.request.urlopen', side_effect=exc):
                answer, meta = call_llm('question', 'data', provider='qwen', root=self.root)
            self.assertIsNone(answer)
            self.assertEqual(meta['error_kind'], kind)
            self.assertNotIn('qwen-secret', json.dumps(meta))
            self.assertNotIn('OPENAI_API_KEY', meta['hint'])

    def test_ssh_banner_on_http_port_is_reported_as_connection_error(self):
        exc = http.client.BadStatusLine('SSH-2.0-OpenSSH_8.9p1')
        with patch('urllib.request.urlopen', side_effect=exc):
            answer, meta = call_llm('hello', 'live evidence', provider='qwen', root=self.root)
        self.assertIsNone(answer)
        self.assertEqual(meta['error_kind'], 'connection')
        self.assertIn('BadStatusLine', meta['error'])

    def test_provider_and_endpoint_are_validated(self):
        with self.assertRaises(ValueError):
            get_llm_config(self.root, 'arbitrary')
        with self.assertRaises(ValueError):
            ask_chatbot('hi', provider='arbitrary', root=self.root)
        with patch.dict(os.environ, {'QWEN_BASE_URL': 'file:///private'}):
            self.assertFalse(get_llm_config(self.root, 'qwen')['enabled'])
        status, _, _ = _dispatch('POST', '/api/chat', {'prompt': 'hi', 'provider': 'arbitrary'})
        self.assertEqual(status, 400)

    def test_status_never_exposes_either_api_token(self):
        status = get_chatbot_status(self.root)
        self.assertEqual(set(status['providers']), {'openai', 'qwen'})
        self.assertNotIn('qwen-secret', json.dumps(status))
        self.assertNotIn('openai-secret', json.dumps(status))

    def test_api_passes_selected_provider_and_returns_model_metadata(self):
        result = {'answer': 'test', 'mode': 'live:qwen:toponetai-qwen',
                  'llm': {'provider': 'qwen', 'model': 'toponetai-qwen', 'api_key': 'qwen-secret'}}
        with patch('dashboard.api_server.ask_chatbot', return_value=result) as ask:
            status, _, raw = _dispatch('POST', '/api/chat', {'prompt': 'BO3?', 'provider': 'qwen'})
        self.assertEqual(status, 200)
        self.assertEqual(ask.call_args.kwargs['provider'], 'qwen')
        self.assertNotIn('qwen-secret', raw.decode())


if __name__ == '__main__':
    unittest.main()
