"""No user recordings, API keys or real cloud requests."""
import contextlib
import io
import json
import os
import pathlib
import shutil
import sys
import subprocess
import socket
import tempfile
import unittest
import wave
from unittest.mock import patch
from urllib.error import HTTPError

import minis_summary
import openai_transcribe as asr
import openai_workflow as workflow

TEST_ENTRY = '-'.join(('0'*8, '0'*4, '0'*4, '0'*4, '0'*12)) + '/gpt-6.1-sol'


class ContractTests(unittest.TestCase):
    def test_request_shape(self):
        class FakeResponse(io.BytesIO):
            pass
        with tempfile.TemporaryDirectory() as td:
            fixture = pathlib.Path(td) / 'fixture.flac'
            fixture.write_bytes(b'fLaC')
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture-key'}), \
                    patch('openai_transcribe.urllib.request.build_opener') as opener:
                opener.return_value.open.return_value = FakeResponse(b'{"text":"hello"}')
                self.assertEqual(asr.transcribe(fixture, 'zh-tw'), 'hello')
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.full_url, 'https://api.openai.com/v1/audio/transcriptions')
                self.assertIn(b'name="languages[]"\r\n\r\nzh-tw\r\n', request.data)
                self.assertIn(b'name="response_format"\r\n\r\njson\r\n', request.data)
                self.assertNotIn(b'timestamp', request.data)
                self.assertIn(b'name="model"\r\n\r\ngpt-transcribe', request.data)

    def test_quota_stops_without_retry(self):
        with tempfile.TemporaryDirectory() as td:
            fixture = pathlib.Path(td) / 'fixture.flac'
            fixture.write_bytes(b'fLaC')
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture-key'}), \
                    patch('openai_transcribe.urllib.request.build_opener') as opener, \
                    patch('openai_transcribe.time.sleep') as sleep:
                opener.return_value.open.side_effect = HTTPError(asr.ENDPOINT, 429, 'limit',
                    {'Retry-After': '3600'}, io.BytesIO())
                with self.assertRaisesRegex(asr.ProviderError, '3600'):
                    asr.transcribe(fixture, 'auto')
                self.assertEqual(opener.return_value.open.call_count, 1)
                sleep.assert_not_called()

    def test_summary_model_rejects_wrong_identifier(self):
        self.assertTrue(minis_summary.valid_entry(TEST_ENTRY))
        self.assertFalse(minis_summary.valid_entry('gpt-6.1-sol'))
        self.assertFalse(minis_summary.valid_entry(TEST_ENTRY.replace('6.1', '6.2')))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = pathlib.Path(temporary.name)
        self.inputs = self.root / 'inputs'
        self.inputs.mkdir()
        self.destination = self.root / 'results'
        self.source = self.inputs / '測試錄音.wav'
        self.summary_calls = self.root / 'summary-count'
        for item in (self.source, self.inputs / '第二份.wav'):
            with wave.open(str(item), 'wb') as file:
                file.setparams((1, 2, 16_000, 0, 'NONE', 'not compressed'))
                file.writeframes(b'\x00\x00' * 40_000)
        environment = patch.dict(os.environ, {'MINIS_CODEX_SOL_ENTRY': TEST_ENTRY})
        environment.start()
        self.addCleanup(environment.stop)
        for target, replacement in [
            ('minis_summary.shutil.which', lambda name: '/mock/' + name),
            ('minis_summary.subprocess.run', self.bridge),
            ('openai_transcribe.media_tool', lambda name: 'ffmpeg'),
            ('openai_transcribe.duration', lambda *args: 2.5),
            ('openai_transcribe.convert', lambda source, target, *args: target.write_bytes(b'fLaC'))]:
            mock = patch(target, replacement)
            mock.start()
            self.addCleanup(mock.stop)

    def bridge(self, args, **kwargs):
        assert args[0] == 'minis-model-use'
        if args[1:] == ['list']:
            data = {'models': [{'entry_id': TEST_ENTRY,
                    'model_id': minis_summary.MODEL, 'provider_type': 'OpenAI',
                    'modalities': ['text_input', 'text_output']}]}
            return subprocess.CompletedProcess(args, 0, json.dumps({'ok': True, 'data': data}), '')
        assert args[1] == 'run'
        def flag(k): return args[args.index(k) + 1]
        assert flag('--model') == TEST_ENTRY
        assert flag('--system') == (minis_summary.PROMPT + '\n\n' + minis_summary.ANTI_INJECTION)
        body = json.loads(pathlib.Path(flag('--input')).read_text(encoding='utf-8'))
        assert '第一段' in body['messages'][0]['content']
        with self.summary_calls.open('a') as f: f.write('1')
        if os.getenv('TEST_FAIL_SUMMARY'):
            return subprocess.CompletedProcess(args, 1, '{"ok":false}', '')
        text = '# 繁體測試摘要'
        pathlib.Path(flag('--output')).write_text(json.dumps({'content': text, 'model_id': minis_summary.MODEL}))
        return subprocess.CompletedProcess(args, 0, json.dumps({'ok': True, 'data': {
            'stop_reason': 'end_turn', 'model_id': minis_summary.MODEL, 'output_text': text}}), '')

    def run_workflow(self, *options):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return workflow.main(['--source', str(self.inputs), '--output', str(self.destination),
                                  '--chunk-seconds', '1', '--backend', 'ffmpeg', *options])

    def test_interrupted_batch_reuses_chunk_and_outputs_txt_and_summary(self):
        with patch('openai_transcribe.transcribe', side_effect=[
                '第一段', asr.ProviderError('HTTP 429')]) as api:
            self.assertEqual(self.run_workflow('--all'), 1)
            self.assertEqual(api.call_count, 2)
        folder = next(self.destination.iterdir())
        self.assertFalse(asr.read_json(folder / 'metadata.json')['complete'])
        self.assertTrue((folder / 'chunk_000.json').exists())
        self.assertEqual(self.run_workflow('--file', self.source.name, '--summary-only'), 1)
        self.assertFalse(self.summary_calls.exists())
        with patch('openai_transcribe.transcribe', side_effect=['第二段', '最後一句']) as api:
            self.assertEqual(self.run_workflow('--file', self.source.name), 0)
            self.assertEqual(api.call_count, 2)
        self.assertEqual((folder / '測試錄音_逐字稿.txt').read_text(encoding='utf-8'),
                         '第一段\n\n第二段\n\n最後一句\n')
        self.assertFalse(list(folder.glob('*.srt')))
        self.assertTrue((folder / '測試錄音_摘要.md').exists())
        self.assertEqual(self.summary_calls.read_text(encoding='utf-8'), '1')
        with patch('openai_transcribe.transcribe') as api:
            self.assertEqual(self.run_workflow('--file', self.source.name), 0)
            api.assert_not_called()
        self.assertEqual(self.summary_calls.read_text(encoding='utf-8'), '1')

    def test_summary_failure_leaves_transcript_and_summary_only_retries(self):
        with patch.dict(os.environ, {'TEST_FAIL_SUMMARY': '1'}), \
                patch('openai_transcribe.transcribe', return_value='第一段') as api:
            self.assertEqual(self.run_workflow('--file', self.source.name), 1)
            self.assertEqual(api.call_count, 3)
        with patch('openai_transcribe.transcribe') as api:
            self.assertEqual(self.run_workflow('--file', self.source.name, '--summary-only'), 0)
            api.assert_not_called()
        folder = next(self.destination.iterdir())
        (folder / '測試錄音_逐字稿.txt').write_text('tampered', encoding='utf-8')
        self.assertEqual(self.run_workflow('--file', self.source.name, '--summary-only'), 1)

    def test_cli_lists_sol61_without_inference(self):
        with patch('openai_transcribe.transcribe') as api:
            self.assertEqual(self.run_workflow('--check-summary-model'), 0)
            with self.assertRaises(SystemExit) as invalid:
                self.run_workflow('--check-summary-model', '--summary-model-entry',
                                  TEST_ENTRY.replace('6.1', '6.2'))
            self.assertEqual(invalid.exception.code, 2)
            api.assert_not_called()
        self.assertFalse(self.summary_calls.exists())
        self.assertFalse(self.destination.exists())

    def test_preview_does_not_create_files_or_check_provider(self):
        os.environ.pop('MINIS_CODEX_SOL_ENTRY', None)
        with patch('openai_transcribe.transcribe') as api, patch('minis_summary.preflight') as check:
            self.assertEqual(self.run_workflow('--dry-run'), 0)
            api.assert_not_called()
            check.assert_not_called()
        self.assertFalse(self.destination.exists())


    def test_empty_chunks_quality_and_all_empty_fail_closed(self):
        with patch('openai_transcribe.transcribe', side_effect=['第一段', '', '最後一句']):
            self.assertEqual(self.run_workflow('--file', self.source.name, '--transcribe-only'), 0)
        folder = next(self.destination.iterdir())
        meta = asr.read_json(folder / 'metadata.json')
        self.assertEqual(meta['empty_chunks'], [{'index': 1, 'start_seconds': 1, 'end_seconds': 2}])
        self.assertTrue(meta['warnings'])
        self.assertEqual(asr.read_json(folder / 'quality_report.json')['empty_chunks'], meta['empty_chunks'])
        self.assertNotIn('1:', (folder / '測試錄音_逐字稿.txt').read_text(encoding='utf-8'))
        with patch('openai_transcribe.transcribe', return_value=''):
            self.assertEqual(self.run_workflow('--file', '第二份.wav', '--transcribe-only'), 1)
        other = next(p for p in self.destination.iterdir() if p != folder)
        self.assertFalse(asr.read_json(other / 'metadata.json')['complete'])
        self.assertEqual(len(asr.read_json(other / 'quality_report.json')['empty_chunks']), 3)
        self.assertFalse(list(other.glob('*_逐字稿.txt')))
        self.assertFalse((other / '摘要設定.json').exists())

    def test_corrupt_missing_and_whitespace_chunks(self):
        with patch('openai_transcribe.transcribe', return_value='第一段'):
            self.assertEqual(self.run_workflow('--file', self.source.name, '--transcribe-only'), 0)
        folder = next(self.destination.iterdir())
        (folder / 'chunk_000.json').write_text('{corrupt')
        (folder / 'chunk_001.json').unlink()
        self.assertEqual(self.run_workflow('--file', self.source.name, '--summary-only'), 1)
        with patch('openai_transcribe.transcribe', side_effect=[' ', '修復']) as api:
            self.assertEqual(self.run_workflow('--file', self.source.name, '--transcribe-only'), 0)
            self.assertEqual(api.call_count, 2)
        self.assertEqual(asr.read_json(folder / 'metadata.json')['empty_chunks'][0]['index'], 0)
        settings = asr.read_json(folder / 'metadata.json')['settings']
        self.assertTrue(asr.completed(folder, self.source, settings))

    def test_incomplete_summary_preserves_prior_outputs(self):
        with patch('openai_transcribe.transcribe', return_value='第一段'):
            self.assertEqual(self.run_workflow('--file', self.source.name), 0)
        folder = next(self.destination.iterdir())
        dest = folder / '測試錄音_摘要.md'
        marker = folder / '摘要設定.json'
        old_text, old_marker = dest.read_bytes(), marker.read_bytes()
        # A new style requires another completion; never overwrite a prior success on failure.
        def incomplete(args, **kwargs):
            out = pathlib.Path(args[args.index('--output') + 1])
            asr.put_json(out, {'content': 'partial', 'model_id': minis_summary.MODEL})
            return subprocess.CompletedProcess(args, 0, json.dumps({'ok': True, 'data': {
                'stop_reason': 'max_tokens', 'output_text': 'partial', 'model_id': minis_summary.MODEL}}), '')
        with patch('minis_summary.subprocess.run', side_effect=incomplete):
            with self.assertRaises(RuntimeError):
                minis_summary.run(folder, '測試錄音', 'cautious', TEST_ENTRY)
        self.assertEqual(dest.read_bytes(), old_text)
        self.assertEqual(marker.read_bytes(), old_marker)
        self.assertFalse(minis_summary.ready(folder, '測試錄音', minis_summary.identity(
            folder / '測試錄音_逐字稿.txt', 'cautious', TEST_ENTRY)))


class FailClosedTests(unittest.TestCase):
    def test_network_and_process_guards(self):
        for operation in (lambda: socket.create_connection(('127.0.0.1', 9)),
                          lambda: socket.socket(), lambda: subprocess.run(['minis-model-use', 'list']),
                          lambda: subprocess.Popen(['minis-model-use', 'list']),
                          lambda: asr.urllib.request.urlopen('https://example.invalid'),
                          lambda: os.system('minis-model-use list')):
            with self.assertRaisesRegex(AssertionError, 'external network/process forbidden'):
                operation()

    def test_summary_envelope_rejection_matrix(self):
        import copy
        good = {'ok': True, 'data': {'stop_reason': 'end_turn', 'model_id': minis_summary.MODEL,
                                    'output_text': 'complete'}}
        output = {'content': 'complete', 'model_id': minis_summary.MODEL}
        self.assertEqual(minis_summary.validate_result(good, output), 'complete')
        cases = []
        for status in (None, '', 'length', 'max_tokens', 'incomplete', 'tool_use', 'unknown'):
            bad = copy.deepcopy(good)
            bad['data']['stop_reason'] = status
            cases.append((bad, output))
        for value in (False, None, 1, 'true'):
            bad = copy.deepcopy(good)
            bad['ok'] = value
            cases.append((bad, output))
        bad = copy.deepcopy(good)
        del bad['ok']
        cases.append((bad, output))
        bad = copy.deepcopy(good)
        del bad['data']['stop_reason']
        cases.append((bad, output))
        for target in ('root', 'data', 'output'):
            for key, value in [('warnings', ['output truncated']), ('warnings', ['max length reached']),
                               ('truncated', True), ('incomplete_details', {'reason': 'max_output_tokens'}),
                               ('finish_reason', 'length'), ('status', 'incomplete')]:
                bad, out = copy.deepcopy(good), copy.deepcopy(output)
                obj = bad if target == 'root' else bad['data'] if target == 'data' else out
                obj[key] = value
                cases.append((bad, out))
        for out in (None, {}, {'content': '', 'model_id': minis_summary.MODEL},
                    {'content': 'different', 'model_id': minis_summary.MODEL}):
            cases.append((good, out))
        self.assertEqual(len(cases), 35)
        for index, (envelope, out) in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                minis_summary.validate_result(envelope, out)

    def test_preflight_metadata_and_no_auth_claim(self):
        model = {'entry_id': TEST_ENTRY, 'model_id': minis_summary.MODEL,
                 'provider_type': 'OpenAI', 'modalities': ['text_input', 'text_output']}
        def call(models, ok=True):
            return subprocess.CompletedProcess([], 0, json.dumps({'ok': ok, 'data': {'models': models}}), '')
        with patch('minis_summary.shutil.which', return_value='/mock/minis-model-use'):
            for models, ok in [([model], True), ([], True), ([model], False),
                               ([dict(model, provider_type='Anthropic')], True),
                               ([dict(model, modalities=['text_input'])], True),
                               ([dict(model, provider_type=None)], True), ([model, model], True)]:
                with self.subTest(models=models, ok=ok), patch('minis_summary.subprocess.run', return_value=call(models, ok)):
                    if models == [model] and ok:
                        minis_summary.preflight(TEST_ENTRY)
                    else:
                        with self.assertRaises(RuntimeError):
                            minis_summary.preflight(TEST_ENTRY)


def deny_external(*args, **kwargs):
    raise AssertionError('OFFLINE TEST: external network/process forbidden')


def setUpModule():
    # Global deny-first barriers; each expected subprocess bridge is patched directly.
    # No PATH fake, real minis, ffmpeg, shell or socket can run in this suite.
    global _guards
    _guards = [patch(target, side_effect=deny_external) for target in (
        'subprocess.Popen', 'subprocess.run', 'subprocess.check_output',
        'os.system', 'socket.socket', 'socket.create_connection',
        'urllib.request.urlopen', 'urllib.request.OpenerDirector.open')]
    for guard in _guards:
        guard.start()


def tearDownModule():
    for guard in reversed(_guards):
        guard.stop()


if __name__ == '__main__':
    unittest.main()
