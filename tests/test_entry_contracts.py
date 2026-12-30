import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
EXPECTED_TOOLS = {
    'get_guide', 'connection_query', 'resource_query', 'exec', 'job_query',
    'job_control', 'file_query', 'workspace_write', 'download_query', 'download_control',
    'upload_query', 'upload_control', 'shell_query', 'shell_control',
}


class EntryContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-contract-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.cwd = self.base / 'business-project'
        self.cwd.mkdir()
        self.config = self.base / 'config'
        self.config.mkdir(mode=0o700)
        self.state = self.base / 'state'
        self.home = self.base / 'home'
        self.home.mkdir()
        self.config_files = {
            'remote-ws.conf': (
                'DEFAULT_SERVER=contract\nCODE_ROOT=/home/wjh\n'
                'DATA_ROOT=/data/wjh\nCONDA_ROOT=/home/wjh/miniconda3\n'
            ),
            'ssh_config': (
                'Host srv-contract\n  HostName contract.invalid\n'
                'Host srv-alternate\n  HostName alternate.invalid\n'
            ),
            'known_hosts': '# isolated contract fixture\n',
        }
        for name, contents in self.config_files.items():
            (self.config / name).write_text(contents, encoding='utf-8')
        guard = self.base / 'guard'
        guard.mkdir()
        (guard / 'sitecustomize.py').write_text(
            'import sys\n'
            'def deny_external_access(event, args):\n'
            '    if event.startswith("socket.") or event in (\n'
            '        "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"\n'
            '    ):\n'
            '        raise RuntimeError("contract test forbids external access: " + event)\n'
            'sys.addaudithook(deny_external_access)\n', encoding='utf-8')
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(('REMOTE_WS_', 'PYTHON', 'XDG_', 'SSH'))
        }
        self.env.update(
            HOME=str(self.home),
            XDG_CONFIG_HOME=str(self.home / '.config'),
            XDG_STATE_HOME=str(self.home / '.local' / 'state'),
            XDG_DATA_HOME=str(self.home / '.local' / 'share'),
            REMOTE_WS_CONFIG_DIR=str(self.config),
            REMOTE_WS_STATE_DIR=str(self.state),
            REMOTE_WS_DOWNLOAD_ROOT=str(self.base / 'downloads'),
            REMOTE_WS_TASK='entry-contract',
            REMOTE_WS_SERVER='',
            REMOTE_WS_PROJECT='',
            PYTHONDONTWRITEBYTECODE='1',
            PYTHONPATH=str(guard),
        )

    def tearDown(self):
        for name, contents in self.config_files.items():
            self.assertEqual((self.config / name).read_text(encoding='utf-8'), contents)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def run_python(self, *arguments, input=None, overrides=None):
        env = dict(self.env)
        env.update(overrides or {})
        return subprocess.run(
            [sys.executable, '-B', *arguments], cwd=self.cwd, env=env,
            input=input, text=True, capture_output=True, timeout=20,
        )

    def run_cli(self, *arguments, overrides=None):
        return self.run_python(str(MCP / 'local_connection.py'), *arguments,
                               overrides=overrides)

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, '')

    def test_stdio_entry_from_non_tool_cwd(self):
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                        'clientInfo': {'name': 'contract-test', 'version': '1'}}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
             'params': {'name': 'get_guide', 'arguments': {'topic': 'workspace'}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'contract_missing_tool', 'arguments': {}}},
        ]
        result = self.run_python(
            '-u', str(MCP / 'remote_ws_mcp.py'),
            input=''.join(json.dumps(request) + '\n' for request in requests),
        )
        self.assert_success(result)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([response['id'] for response in responses], [1, 2, 3, 4])
        self.assertTrue(all(response['jsonrpc'] == '2.0' for response in responses))
        initialized = responses[0]['result']
        self.assertEqual(initialized['protocolVersion'], '2025-06-18')
        self.assertEqual(initialized['serverInfo']['name'], 'remote-ws')
        self.assertIsInstance(initialized['serverInfo']['version'], str)
        self.assertIn('tools', initialized['capabilities'])
        names = [tool['name'] for tool in responses[1]['result']['tools']]
        self.assertEqual(len(names), 14)
        self.assertEqual(set(names), EXPECTED_TOOLS)
        schemas = {tool['name']: tool['inputSchema'] for tool in responses[1]['result']['tools']}
        self.assertEqual(schemas['job_query']['required'], ['action'])
        self.assertEqual(schemas['download_query']['required'], ['action'])
        self.assertEqual(schemas['upload_query']['required'], ['action'])
        self.assertEqual(schemas['upload_control']['required'], ['action'])
        for schema in schemas.values():
            self.assertNotIn('oneOf', schema)
            self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schemas['resource_query']['required'], ['resource'])
        self.assertEqual(schemas['resource_query']['properties']['resource']['enum'], ['gpus', 'conda'])
        self.assertNotIn('oneOf', schemas['resource_query'])
        guide = responses[2]['result']
        self.assertFalse(guide['isError'])
        workspace = json.loads(guide['content'][0]['text'])
        self.assertEqual(workspace['task'], 'entry-contract')
        self.assertIsNone(workspace['project'])
        self.assertEqual(responses[3]['error']['code'], -32601)

    def test_local_path_cli(self):
        cases = {
            'config-dir': self.config,
            'ssh-config': self.config / 'ssh_config',
            'known-hosts': self.config / 'known_hosts',
            'state-dir': self.state,
        }
        for action, expected in cases.items():
            with self.subTest(action=action):
                result = self.run_cli(action)
                self.assert_success(result)
                self.assertEqual(result.stdout, str(expected) + '\n')
        self.assertTrue(self.state.is_dir())
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o700)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_resolve_server_cli_precedence_and_prefix(self):
        cases = [
            ([], {}, 'contract'),
            (['srv-contract'], {}, 'contract'),
            ([], {'REMOTE_WS_SERVER': 'srv-alternate'}, 'alternate'),
            (['contract'], {'REMOTE_WS_SERVER': 'srv-alternate'}, 'contract'),
        ]
        for arguments, overrides, expected in cases:
            with self.subTest(arguments=arguments, overrides=overrides):
                result = self.run_cli('resolve-server', *arguments, overrides=overrides)
                self.assert_success(result)
                self.assertEqual(result.stdout, expected + '\n')

    def test_local_cli_failure_boundaries(self):
        cases = [
            (['resolve-server', 'unconfigured'], '未知服务器'),
            (['resolve-server', '../invalid'], '未知服务器'),
            (['contract-unknown-action'], 'Unknown local action'),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                result = self.run_cli(*arguments)
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertEqual(result.stdout, '')
                self.assertIn(message, result.stderr)
                self.assertNotIn('Traceback', result.stderr)

    def test_public_remote_sources_compile(self):
        script = (
            'import importlib, json, sys\n'
            'sys.path.insert(0, sys.argv[1])\n'
            'sources = [("remote_common", "SOURCE"), ("file_tools", "REMOTE_SOURCE"),\n'
            '           ("job_tools", "REMOTE_SOURCE"), ("project_tools", "REMOTE_SOURCE"),\n'
            '           ("text_tools", "REMOTE_SOURCE"),\n'
            '           ("remote_ws.sources.outline", "REMOTE_SOURCE"),\n'
            '           ("remote_ws.sources.upload", "REMOTE_SOURCE"),\n'
            '           ("remote_ws.worker_pool", "WORKER_LOOP_TEMPLATE")]\n'
            'for name, attribute in sources:\n'
            '    source = getattr(importlib.import_module(name), attribute)\n'
            '    assert isinstance(source, str) and source.strip(), name\n'
            '    compile(source, "<" + name + "." + attribute + ">", "exec")\n'
            'pool = importlib.import_module("remote_ws.worker_pool")\n'
            'compile(pool.worker_source(120.0), "<remote_ws.worker_pool.worker_source>", "exec")\n'
            'print(json.dumps([name for name, attribute in sources]))\n'
        )
        result = self.run_python('-c', script, str(MCP))
        self.assert_success(result)
        self.assertEqual(json.loads(result.stdout), [
            'remote_common', 'file_tools', 'job_tools', 'project_tools', 'text_tools',
            'remote_ws.sources.outline', 'remote_ws.sources.upload', 'remote_ws.worker_pool',
        ])


if __name__ == '__main__':
    unittest.main()
