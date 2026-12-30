import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class McpConcurrencyAndAnnotationsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-concurrency-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        (self.config_dir / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n', encoding='utf-8')
        servers = self.config_dir / 'servers.d'
        servers.mkdir(mode=0o700)
        (servers / 'alpha.conf').write_text(
            f'CODE_ROOT={self.base}/code\nDATA_ROOT={self.base}/data\n'
            f'CONDA_ROOT={self.base}/conda\nCONDA_INIT=\n', encoding='utf-8')
        for p in (self.config_dir / 'remote-ws.conf', self.config_dir / 'ssh_config', servers / 'alpha.conf'):
            p.chmod(0o600)
        self.patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('remote_ws_mcp', 'local_connection', 'file_tools', 'job_tools',
                        'guide_tools', 'project_tools', 'text_tools', 'shell_tools',
                        'remote_common', 'remote_ws') \
                    or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.entry = importlib.import_module('remote_ws_mcp')

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def test_handshake_and_tools_list_avoid_eager_runtime_imports(self):
        self.assertFalse(self.entry._RUNTIME_LOADED)
        lazy_mods = ('local_connection', 'file_tools', 'job_tools', 'guide_tools',
                     'text_tools', 'project_tools', 'shell_tools',
                     'remote_ws.commands', 'remote_ws.transport', 'remote_ws.shell_sessions',
                     'remote_ws.uploads', 'remote_ws.upload_state', 'remote_ws.upload_stream')
        for mod_name in lazy_mods:
            self.assertNotIn(mod_name, sys.modules)
        init_res = self.entry.handle({'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        self.assertEqual(init_res['serverInfo']['name'], 'remote-ws')
        tools_res = self.entry.handle({'method': 'tools/list'})
        self.assertEqual(len(tools_res['tools']), 14)
        self.assertFalse(self.entry._RUNTIME_LOADED)
        for mod_name in lazy_mods:
            self.assertNotIn(mod_name, sys.modules)

        # Schema metadata stays synchronized with runtime modules once loaded
        schemas = importlib.import_module('remote_ws.schemas')
        guides = importlib.import_module('guide_tools')
        files = importlib.import_module('file_tools')
        self.assertEqual(set(schemas.GUIDE_TOPICS), guides.TOPICS)
        self.assertEqual(
            schemas.DOWNLOAD_STATES,
            sorted(files.ACTIVE | {'completed', 'cancelled', 'interrupted'}),
        )

    def test_all_fourteen_tools_expose_mcp_standard_annotations(self):
        tools = self.entry.handle({'method': 'tools/list'})['tools']
        self.assertEqual(len(tools), 14)
        by_name = {tool['name']: tool for tool in tools}
        read_only = {'get_guide', 'connection_query', 'resource_query', 'job_query',
                     'file_query', 'download_query', 'upload_query'}
        read_only_cursor = {'shell_query'}
        write_ctrl = {'exec', 'job_control', 'workspace_write', 'download_control',
                      'upload_control', 'shell_control'}
        self.assertEqual(set(by_name), read_only | read_only_cursor | write_ctrl)
        for name in read_only:
            self.assertEqual(by_name[name]['annotations'], {
                'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': True,
            }, name)
        for name in read_only_cursor:
            self.assertEqual(by_name[name]['annotations'], {
                'readOnlyHint': True, 'destructiveHint': False, 'idempotentHint': False,
            }, name)
        for name in write_ctrl:
            self.assertEqual(by_name[name]['annotations'], {
                'readOnlyHint': False, 'destructiveHint': True,
            }, name)

    def test_slow_remote_call_does_not_block_parallel_fast_call_or_inline_guide(self):
        slow_entered = threading.Event()
        release_slow = threading.Event()
        completion_order = []
        order_lock = threading.Lock()

        def fake_exec(args):
            slow_entered.set()
            # Wait until fast tool finishes (proving concurrency; timeout prevents deadlock)
            self.assertTrue(release_slow.wait(timeout=3.0), 'fast call was blocked by slow exec')
            with order_lock:
                completion_order.append('slow')
            return 'slow-done', False

        def fake_resource(args):
            # Ensure slow exec has actually started before releasing it
            self.assertTrue(slow_entered.wait(timeout=3.0), 'slow exec did not start concurrently')
            with order_lock:
                completion_order.append('fast')
            release_slow.set()
            return 'fast-done'

        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'exec', 'arguments': {'command': 'sleep'}}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'resource_query', 'arguments': {'resource': 'gpus'}}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'get_guide', 'arguments': {}}},
        ]
        output = io.StringIO()
        with mock.patch.dict(self.entry.TOOL_MAP, {'exec': fake_exec, 'resource_query': fake_resource}), \
                mock.patch.object(sys, 'stdin', io.StringIO('\n'.join(json.dumps(r) for r in requests) + '\n')), \
                mock.patch.object(sys, 'stdout', output):
            self.entry.main()

        lines = [line for line in output.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        resps = {item['id']: item for item in (json.loads(line) for line in lines)}
        self.assertEqual(set(resps), {1, 2, 3})
        self.assertEqual(resps[1]['result']['content'][0]['text'], 'slow-done')
        self.assertEqual(resps[2]['result']['content'][0]['text'], 'fast-done')
        self.assertFalse(resps[3]['result']['isError'])
        self.assertEqual(completion_order, ['fast', 'slow'])

    def test_concurrent_send_never_interleaves_json_frames(self):
        def fake_exec(args):
            time.sleep(0.01)
            return 'x' * 2048 + f"-{args['command']}", False

        requests = [
            {'jsonrpc': '2.0', 'id': i, 'method': 'tools/call',
             'params': {'name': 'exec', 'arguments': {'command': str(i)}}}
            for i in range(1, 13)
        ]
        output = io.StringIO()
        with mock.patch.dict(self.entry.TOOL_MAP, {'exec': fake_exec}), \
                mock.patch.object(sys, 'stdin', io.StringIO('\n'.join(json.dumps(r) for r in requests) + '\n')), \
                mock.patch.object(sys, 'stdout', output):
            self.entry.main()

        lines = [line for line in output.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 12)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual({p['id'] for p in parsed}, set(range(1, 13)))

    def test_keepalive_interval_parsing_and_clamping(self):
        for raw, expected in (('', 0), ('0', 0), ('-5', 0), ('bad', 0),
                              ('10', 30), ('300', 300), ('99999', 3600)):
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {'REMOTE_WS_KEEPALIVE_SEC': raw}):
                self.assertEqual(self.entry._keepalive_interval(), expected)

    def test_keepalive_active_sessions_probes_connected_and_cleans_dead_only(self):
        conn = importlib.import_module('local_connection')
        import subprocess as sp

        def fake_connected(host):
            return host in {'srv-alive', 'srv-timeout', 'srv-dead255', 'srv-weird', 'srv-logging'}

        def fake_busy(host):
            return host == 'srv-logging'

        def fake_run(cmd, **kwargs):
            host = cmd[-2]
            if host == 'srv-alive':
                return mock.Mock(returncode=0)
            if host == 'srv-timeout':
                raise sp.TimeoutExpired(cmd, 7)
            if host == 'srv-dead255':
                return mock.Mock(returncode=255)
            if host == 'srv-weird':
                return mock.Mock(returncode=1)
            raise AssertionError(f'unexpected probe for {host}')

        with mock.patch.object(conn, 'configured_servers',
                               return_value=['offline', 'logging', 'alive', 'timeout', 'dead255', 'weird']), \
                mock.patch.object(conn, 'is_connected', side_effect=fake_connected), \
                mock.patch.object(conn, 'login_busy', side_effect=fake_busy), \
                mock.patch.object(conn, 'ssh_args', return_value=['ssh']), \
                mock.patch.object(conn.subprocess, 'run', side_effect=fake_run), \
                mock.patch.object(conn, 'close_master', return_value=True) as close_master:
            results = conn.keepalive_active_sessions(timeout=3)

        self.assertEqual(results, {
            'alive': 'alive',
            'timeout': 'cleaned_dead',
            'dead255': 'cleaned_dead',
            'weird': 'probe_failed',
        })
        closed_hosts = [call.args[0] for call in close_master.call_args_list]
        self.assertEqual(closed_hosts, ['srv-timeout', 'srv-dead255'])


if __name__ == '__main__':
    unittest.main()
