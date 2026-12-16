"""Protocol tests use an isolated fake subprocess; never launch or operate QQ."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_transport import QQClient, QQError, validate_runtime


FAKE_MCP = r'''
import json, sys, time
initialized = False
calls = 0
def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method == 'initialize':
        emit({'jsonrpc':'2.0', 'id':request['id'], 'result':{
            'protocolVersion':'2024-11-05', 'capabilities':{},
            'serverInfo':{'name':'fake-qq','version':'test'}}})
        continue
    if method == 'notifications/initialized':
        initialized = True
        continue
    calls += 1
    args = request['params']['arguments']
    mode = args.get('mode')
    if mode == 'timeout':
        time.sleep(5)
    if mode == 'disconnect':
        sys.exit(0)
    if mode == 'bad_json':
        print('this is not JSON', flush=True)
        continue
    if mode == 'wrong_id':
        emit({'jsonrpc':'2.0', 'id':999999, 'result':{'wrong':True}})
        emit({'jsonrpc':'2.0', 'method':'notifications/test'})
    if mode == 'error':
        result = {'isError':True, 'content':[{'type':'text','text':'qq_target_not_found'}]}
    elif mode == 'sensitive_error':
        result = {'isError':True, 'content':[{'type':'text','text':'正文：不应回显 secret'}]}
    else:
        payload = {'initialized':initialized, 'call_index':calls, 'request_id':request['id'],
                   'tool':request['params']['name'], 'arguments':args}
        result = {'content':[{'type':'text','text':json.dumps(payload,ensure_ascii=False)}]}
    emit({'jsonrpc':'2.0', 'id':request['id'], 'result':result})
'''


class TransportTests(unittest.TestCase):
    def client(self, **kwargs):
        client = QQClient(command=[sys.executable, '-u', '-c', FAKE_MCP], **kwargs)
        self.addCleanup(client.close)
        return client

    def test_validation_only_checks_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            expected = {'home':str(Path(directory).resolve()),
                        'python_exists':False, 'server_exists':False}
            self.assertEqual(validate_runtime(Path(directory)), expected)
            client = QQClient(Path(directory))
            self.assertIsNone(client._process)
            with self.assertRaises(QQError) as context:
                client.call('qq_status')
            self.assertEqual(context.exception.code, 'runtime_missing')

    def test_lazy_handshake_and_unicode_round_trip(self):
        client = self.client()
        self.assertIsNone(client._process)
        result = client.call('qq_find_contacts', {'query':'测试联系人'})
        self.assertTrue(result['initialized'])
        self.assertEqual(result['arguments']['query'], '测试联系人')
        self.assertEqual(result['call_index'], 1)

    def test_rejects_private_tools_before_start(self):
        client = self.client()
        with self.assertRaises(QQError) as context:
            client.call('execute_script', {})
        self.assertEqual(context.exception.code, 'tool_not_allowed')
        self.assertIsNone(client._process)

    def test_wait_uses_nonblocking_poll_without_mutating_input(self):
        client = self.client()
        arguments = {'contact_id':'qq:private:123'}
        result = client.call('qq_wait_messages', arguments)
        self.assertEqual(result['arguments']['timeout'], 0)
        self.assertNotIn('timeout', arguments)
        with self.assertRaises(QQError) as context:
            client.call('qq_wait_messages', {'timeout':30})
        self.assertEqual(context.exception.code, 'poll_timeout_must_be_zero')

    def test_tool_error_and_sensitive_text_redaction(self):
        client = self.client()
        with self.assertRaises(QQError) as context:
            client.call('qq_status', {'mode':'error'})
        self.assertEqual(context.exception.code, 'qq_target_not_found')
        with self.assertRaises(QQError) as context:
            client.call('qq_status', {'mode':'sensitive_error'})
        self.assertNotIn('secret', str(context.exception))
        self.assertEqual(context.exception.code, 'qq_tool_error')

    def test_request_id_matching_ignores_notifications(self):
        result = self.client().call('qq_status', {'mode':'wrong_id'})
        self.assertEqual(result['tool'], 'qq_status')
        self.assertNotIn('wrong', result)

    def test_concurrent_calls_are_serialized_and_matched(self):
        client = self.client()
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda index: client.call('qq_status', {'index':index}), range(10)))
        self.assertEqual([result['arguments']['index'] for result in results], list(range(10)))
        self.assertEqual(sorted(result['call_index'] for result in results), list(range(1,11)))
        self.assertEqual(len({result['request_id'] for result in results}), 10)

    def test_send_timeout_is_uncertain_and_not_retried(self):
        client = self.client(timeout=1.0)
        client.call('qq_status')
        process = client._process
        with self.assertRaises(QQError) as context:
            client.call('qq_send_text', {'mode':'timeout', 'request_id':'stable-id', 'text':'测试'})
        self.assertTrue(context.exception.uncertain)
        self.assertEqual(context.exception.code, 'adapter_timeout')
        self.assertIn('request_id', str(context.exception))
        self.assertIsNone(client._process)
        self.assertIsNotNone(process.poll())

    def test_send_disconnect_and_bad_response_are_uncertain(self):
        for mode, code in [('disconnect','adapter_disconnected'), ('bad_json','invalid_json')]:
            with self.subTest(mode=mode):
                client = self.client()
                with self.assertRaises(QQError) as context:
                    client.call('qq_send_text', {'mode':mode})
                self.assertEqual(context.exception.code, code)
                self.assertTrue(context.exception.uncertain)

    def test_close_terminates_own_child_and_is_idempotent(self):
        client = self.client()
        client.call('qq_status')
        process = client._process
        client.close()
        client.close()
        self.assertIsNotNone(process.poll())
        with self.assertRaises(QQError) as context:
            client.call('qq_status')
        self.assertEqual(context.exception.code, 'client_closed')


if __name__ == '__main__':
    unittest.main()
