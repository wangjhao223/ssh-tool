import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
sys.path.insert(0, str(MCP))

import file_tools
import job_tools
import local_connection
import project_tools
import remote_ws_mcp
import text_tools
from remote_ws import worker_pool
from remote_ws.sources import outline, upload


class RemoteSourceTests(unittest.TestCase):
    def test_embedded_sources_compile(self):
        sources = {
            'file': file_tools.REMOTE_SOURCE,
            'job': job_tools.REMOTE_SOURCE,
            'project': project_tools.REMOTE_SOURCE,
            'text': text_tools.REMOTE_SOURCE,
            'outline': outline.REMOTE_SOURCE,
            'upload': upload.REMOTE_SOURCE,
            'worker_pool': worker_pool.worker_source(120.0),
        }
        for name, source in sources.items():
            with self.subTest(name=name):
                compile(source, '<remote-' + name + '>', 'exec')


class ProjectContextTests(unittest.TestCase):
    def test_project_default_and_explicit_override(self):
        with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': 'env-project'}):
            self.assertEqual(remote_ws_mcp.checked_project(None, required=True), 'env-project')
            self.assertEqual(remote_ws_mcp.checked_project('explicit-project', required=True), 'explicit-project')

    def test_missing_and_invalid_project(self):
        with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': ''}):
            self.assertIsNone(remote_ws_mcp.checked_project(None))
            with self.assertRaises(remote_ws_mcp.ToolError):
                remote_ws_mcp.checked_project(None, required=True)
        with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': '../bad'}):
            with self.assertRaises(remote_ws_mcp.ToolError):
                remote_ws_mcp.checked_project(None)


class HistoricalLookupTests(unittest.TestCase):
    def test_full_id_uses_unbounded_prefix_lookup(self):
        task_id = '0123456789abcdef0123456789abcdef'
        row = {'job_id': task_id, 'name': 'old-job'}
        ctx = {'SERVER': '4090a', 'PROJECT': 'old-project', 'DATA_ROOT': '/data/wjh'}
        with mock.patch.object(remote_ws_mcp.job_tools, 'request', return_value={'jobs': [row]}) as request, \
                mock.patch.object(remote_ws_mcp.config, 'resolve_context', return_value=ctx), \
                mock.patch.object(remote_ws_mcp, 'list_jobs') as recent:
            result = remote_ws_mcp.find_job('4090a', task_id, 'old-project')
        self.assertIs(result, row)
        self.assertIsNone(request.call_args.kwargs['limit'])
        self.assertEqual(request.call_args.kwargs['id_prefix'], task_id[:12])
        self.assertEqual(request.call_args.kwargs['project'], 'old-project')
        recent.assert_not_called()

    def test_prefix_ambiguity_is_rejected_before_recent_lookup(self):
        prefix = 'abcdef012345'
        rows = [{'job_id': prefix + '0' * 20}, {'job_id': prefix + '1' * 20}]
        ctx = {'SERVER': '4090a', 'PROJECT': 'old-project', 'DATA_ROOT': '/data/wjh'}
        with mock.patch.object(remote_ws_mcp.job_tools, 'request', return_value={'jobs': rows}), \
                mock.patch.object(remote_ws_mcp.config, 'resolve_context', return_value=ctx), \
                mock.patch.object(remote_ws_mcp, 'list_jobs') as recent:
            with self.assertRaises(remote_ws_mcp.ToolError):
                remote_ws_mcp.find_job('4090a', prefix, 'old-project')
        recent.assert_not_called()


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config = self.root / 'config'
        self.config.mkdir(mode=0o700)
        (self.config / 'ssh_config').write_text('Host srv-test\n  HostName 127.0.0.1\n', encoding='utf-8')
        self.valid = ('DEFAULT_SERVER=test\nCODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\n'
                      'CONDA_ROOT=/home/wjh/miniconda3\nCONDA_INIT_TEST=/opt/acd\n')
        (self.config / 'remote-ws.conf').write_text(self.valid, encoding='utf-8')

    def tearDown(self):
        self.temporary.cleanup()

    def resolve(self):
        env = dict(os.environ, REMOTE_WS_CONFIG_DIR=str(self.config))
        env.pop('REMOTE_WS_SERVER', None)
        return subprocess.run([sys.executable, '-B', str(MCP / 'local_connection.py'), 'resolve-server'],
                              env=env, text=True, capture_output=True, timeout=10)

    def test_valid_config(self):
        result = self.resolve()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'test')

    def test_invalid_configs(self):
        cases = {
            'duplicate': (self.valid + 'DEFAULT_SERVER=test\n', '重复配置'),
            'unknown': (self.valid + 'UNKNOWN=1\n', '未知配置项'),
            'relative': (self.valid.replace('CODE_ROOT=/home/wjh', 'CODE_ROOT=relative'), '绝对路径'),
        }
        for name, (contents, message) in cases.items():
            with self.subTest(name=name):
                (self.config / 'remote-ws.conf').write_text(contents, encoding='utf-8')
                result = self.resolve()
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)

    def test_insecure_config_directory(self):
        self.config.chmod(0o755)
        result = self.resolve()
        self.assertEqual(result.returncode, 2)
        self.assertIn('0700', result.stderr)


class LocalVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.patches = [
            mock.patch.object(file_tools.connection, 'DOWNLOAD_ROOT', str(self.root)),
            mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'test-task'}),
        ]
        for patch in self.patches:
            patch.start()
        self.base = self.root / 'test-task'
        self.base.mkdir(parents=True)
        self.final = self.base / 'result.bin'
        self.data = b'remote-ws-test-data'
        self.final.write_bytes(self.data)
        self.task_id = 'a' * 32
        self.state = {
            'task_id': self.task_id,
            'state': 'completed',
            'local_path': str(self.final),
            'total_size': len(self.data),
            'sha256': hashlib.sha256(self.data).hexdigest(),
            'downloaded_bytes': len(self.data),
            'created_at': 1.0,
        }

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temporary.cleanup()

    def test_verify_local_states(self):
        self.assertEqual(file_tools.verify_local_file(self.state)['status'], 'verified')
        self.final.write_bytes(b'x' * len(self.data))
        self.assertEqual(file_tools.verify_local_file(self.state)['status'], 'sha256_mismatch')
        self.final.write_bytes(b'short')
        self.assertEqual(file_tools.verify_local_file(self.state)['status'], 'size_mismatch')
        self.final.unlink()
        self.assertEqual(file_tools.verify_local_file(self.state)['status'], 'missing')

    def test_download_status_verify_local(self):
        file_tools.atomic_state(self.state)
        result = json.loads(file_tools.download_status({'task_id': self.task_id, 'verify_local': True}))
        self.assertEqual(result['local_verification']['status'], 'verified')
        self.assertNotIn('local_verification', json.loads(file_tools.download_status({'task_id': self.task_id})))
        with self.assertRaises(file_tools.FileToolError):
            file_tools.download_status({'task_id': self.task_id, 'verify_local': 'yes'})


class JsonRpcTests(unittest.TestCase):
    def test_v3_stdio_configured_success_and_unconfigured_execution_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / 'config'
            config.mkdir(mode=0o700)
            (config / 'ssh_config').write_text('Host srv-test srv-unconfigured\n', encoding='utf-8')
            (config / 'remote-ws.conf').write_text(
                'FORMAT_VERSION=3\nDEFAULT_SERVER=test\n', encoding='utf-8')
            servers = config / 'servers.d'
            servers.mkdir(mode=0o700)
            (servers / 'test.conf').write_text(
                'CODE_ROOT=/home/independent\nDATA_ROOT=/data/independent\n'
                'CONDA_ROOT=/opt/independent\nCONDA_INIT=\n', encoding='utf-8')
            guard = base / 'guard'
            guard.mkdir()
            (guard / 'sitecustomize.py').write_text(
                'import sys\n'
                'def deny(event, args):\n'
                '    if event.startswith("socket.") or event in ("subprocess.Popen", "os.mkdir", "os.chmod"):\n'
                '        raise RuntimeError("v3 contract forbids: " + event)\n'
                'sys.addaudithook(deny)\n', encoding='utf-8')
            env = dict(os.environ, REMOTE_WS_CONFIG_DIR=str(config),
                       REMOTE_WS_STATE_DIR=str(base / 'state'),
                       REMOTE_WS_DOWNLOAD_ROOT=str(base / 'downloads'), REMOTE_WS_TASK='v3-rpc',
                       REMOTE_WS_PROJECT='', REMOTE_WS_SERVER='', PYTHONPATH=str(guard))
            requests = [dict(jsonrpc='2.0', id=1, method='initialize', params={}),
                        dict(jsonrpc='2.0', id=2, method='tools/list')]
            calls = [('get_guide', {'topic': 'workspace'}),
                     ('exec', {'server': 'unconfigured', 'command': 'true'}),
                     ('resource_query', {'resource': 'conda', 'server': 'unconfigured'}),
                     ('exec', {'server': 'missing', 'command': 'true'})]
            for identifier, (name, arguments) in enumerate(calls, 3):
                requests.append(dict(jsonrpc='2.0', id=identifier, method='tools/call',
                                     params=dict(name=name, arguments=arguments)))
            result = subprocess.run([sys.executable, '-B', '-u', str(MCP / 'remote_ws_mcp.py')],
                                    input=''.join(json.dumps(request) + '\n' for request in requests),
                                    env=env, text=True, capture_output=True, timeout=20, check=True)
            self.assertEqual(result.stderr, '')
            raw_responses = [json.loads(line) for line in result.stdout.splitlines()]
            by_id = {item['id']: item for item in raw_responses}
            self.assertEqual(set(by_id), set(range(1, 7)))
            responses = [by_id[index] for index in range(1, 7)]
            self.assertEqual(responses[0]['result']['serverInfo']['version'], '0.22.0')
            self.assertEqual(len(responses[1]['result']['tools']), 14)
            self.assertFalse(responses[2]['result']['isError'])
            workspace = json.loads(responses[2]['result']['content'][0]['text'])
            self.assertEqual(workspace['code_root'], '/home/independent')
            self.assertEqual(workspace['data_root'], '/data/independent')
            self.assertEqual(workspace['conda_root'], '/opt/independent')
            for response in responses[3:5]:
                self.assertTrue(response['result']['isError'], response)
                self.assertIn('未配置', response['result']['content'][0]['text'])
            self.assertTrue(responses[5]['result']['isError'])
            self.assertIn('未知服务器', responses[5]['result']['content'][0]['text'])
            self.assertFalse((base / 'state').exists())
            self.assertFalse((base / 'downloads').exists())
            self.assertEqual(list(base.rglob('__pycache__')), [])

    def test_initialize_schema_and_local_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / 'config'
            config.mkdir(mode=0o700)
            (config / 'ssh_config').write_text('Host srv-test\n  HostName 127.0.0.1\n', encoding='utf-8')
            (config / 'remote-ws.conf').write_text(
                'DEFAULT_SERVER=test\nCODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\n', encoding='utf-8')
            env = dict(os.environ,
                       REMOTE_WS_CONFIG_DIR=str(config), REMOTE_WS_STATE_DIR=str(base / 'state'),
                       REMOTE_WS_DOWNLOAD_ROOT=str(base / 'downloads'), REMOTE_WS_TASK='rpc-test',
                       REMOTE_WS_PROJECT='', REMOTE_WS_SERVER='')
            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                 'params': {'name': 'get_guide', 'arguments': {'topic': 'workspace'}}},
                {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                 'params': {'name': 'job_control', 'arguments': {'action': 'start', 'command': 'true', 'name': 'missing-project'}}},
            ]
            result = subprocess.run([sys.executable, '-B', '-u', str(MCP / 'remote_ws_mcp.py')],
                                    input=''.join(json.dumps(request) + '\n' for request in requests),
                                    env=env, text=True, capture_output=True, timeout=20, check=True)
            raw_responses = [json.loads(line) for line in result.stdout.splitlines()]
            by_id = {item['id']: item for item in raw_responses}
            responses = [by_id[index] for index in range(1, 5)]
            self.assertEqual(responses[0]['result']['serverInfo']['version'], '0.22.0')
            tools = {tool['name']: tool for tool in responses[1]['result']['tools']}
            self.assertEqual(tools['job_control']['inputSchema']['required'], ['action'])
            self.assertIn('verify_local', tools['download_query']['inputSchema']['properties'])
            workspace = json.loads(responses[2]['result']['content'][0]['text'])
            self.assertEqual(workspace['task'], 'rpc-test')
            self.assertIsNone(workspace['project'])
            self.assertTrue(responses[3]['result']['isError'])


if __name__ == '__main__':
    unittest.main()
