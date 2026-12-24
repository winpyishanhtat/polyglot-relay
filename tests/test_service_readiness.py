import unittest
from unittest.mock import patch
import queue
import threading
from types import SimpleNamespace
import hermetic
from common import service_health
from web_ui import DashboardRuntime
from translator_worker import TranslatorWorker


class ReliabilityTests(unittest.TestCase):
    def test_cached_result_wins_over_inflight_cleanup(self):
        worker = SimpleNamespace(_dedupe_lock=threading.Lock(), _queued_ids={'one'},
            _finished={'one': {'type': 'translated_chunk', 'chunk_id': 'one', 'text': 'hello'}})
        sent = []
        worker._send_broker = lambda broker, result: sent.append(result)
        TranslatorWorker._accept_chunk(worker, None, {'chunk_id': 'one'})
        self.assertEqual(sent[0]['text'], 'hello')

    def test_error_causes_are_safe_and_actionable(self):
        for text, code, retry in [
            ('No Gemini API key', 'missing_key', False),
            ('User location is not supported', 'unsupported_location', False),
            ('API_KEY_INVALID secret-value', 'credentials', False),
            ('RESOURCE_EXHAUSTED PerDay', 'daily_quota', False),
            ('RESOURCE_EXHAUSTED retryDelay: 20s', 'rate_limit', True),
            ('connection reset secret-value', 'network', True),
        ]:
            with self.subTest(code=code):
                result = service_health.classify(RuntimeError(text))
                self.assertEqual(result['error_code'], code)
                self.assertEqual(result['retryable'], retry)
                self.assertNotIn('secret-value', result['detail'])

    def runtime(self):
        runtime = DashboardRuntime()
        self.addCleanup(runtime.producer.close)
        self.addCleanup(runtime._pivot_pool.shutdown, wait=False)
        return runtime

    def test_retry_only_failed_and_reject_double_click(self):
        runtime = self.runtime()
        state = runtime.room('hall')
        state.record_original('hall~one', 'hello', 'en')
        state.chunks['hall~one']['targets']['my'] = {'status': 'failed'}
        state.chunks['hall~one']['targets']['th'] = {'status': 'completed'}
        self.assertEqual(runtime.retry_failed('hall~one', 'hall'), ['my'])
        self.assertEqual(runtime.outbox.get_nowait(), ('hello', 'en', 'hall', 'hall~one', ['my']))
        self.assertEqual(state.chunks['hall~one']['targets']['th']['status'], 'completed')
        with self.assertRaises(ValueError):
            runtime.retry_failed('hall~one', 'hall')
        with self.assertRaises(ValueError):
            runtime.retry_failed('hall~one', 'main')

    def test_full_queue_preserves_retryable_state(self):
        runtime = self.runtime()
        runtime.outbox = queue.Queue(maxsize=1)
        runtime.outbox.put(('occupied', 'en'))
        runtime.state.record_original('one', 'hello', 'en')
        runtime.state.chunks['one']['targets']['my'] = {'status': 'failed'}
        with self.assertRaises(ValueError):
            runtime.retry_failed('one')
        self.assertEqual(runtime.state.chunks['one']['targets']['my']['status'], 'failed')

    def test_retry_dispatch_preserves_caption_and_selected_targets(self):
        runtime = self.runtime()
        runtime.state.record_original('one', 'hello', 'en')
        runtime.state.chunks['one']['targets']['my'] = {'status': 'failed'}
        runtime.retry_failed('one')
        with patch.object(runtime.producer, 'send', side_effect=lambda *a, **kw: runtime.stop_event.set()) as send:
            runtime._send_loop()
        send.assert_called_once_with('hello', 'one', source_lang='en', targets=['my'])
        self.assertEqual(runtime.state.sequence, 1)
        self.assertEqual(runtime.state.pending, 0)

    def test_connected_cluster_does_not_imply_ai_available(self):
        runtime = self.runtime()
        with patch.dict('os.environ', {}, clear=True), patch.object(runtime, 'broker_status', return_value=[]):
            snapshot = runtime.status()
        self.assertEqual(snapshot['ai_readiness']['transcription']['my']['status'], 'blocked')
        self.assertEqual(snapshot['ai_readiness']['translation']['my']['status'], 'untested')

    def test_stale_failure_does_not_replace_queued_retry(self):
        runtime = self.runtime()
        runtime.state.record_original('one', 'hello', 'en')
        runtime.state.chunks['one']['targets']['my'] = {'status': 'failed'}
        runtime.retry_failed('one')
        leader = {'id': 3, 'online': True, 'leader': True, 'jobs': [
            {'chunk_id': 'one', 'lang': 'my', 'status': 'failed', 'updated_at': 1}]}
        with patch.object(runtime, 'broker_status', return_value=[leader]):
            runtime.status()
        self.assertEqual(runtime.state.chunks['one']['targets']['my']['status'], 'retrying')
