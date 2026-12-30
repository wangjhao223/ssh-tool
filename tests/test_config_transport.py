import importlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


def optional_module(name):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as error:
        if error.name != name:
            raise
        return None


class ConfigTransportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-config-transport-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf_file = self.config_dir / 'remote-ws.conf'
        self.valid_config = (
            'DEFAULT_SERVER=default\nCODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\n'
            'CONDA_ROOT=/home/wjh/miniconda3\nCONDA_INIT_DEFAULT=/opt/acd\n'
        )
        self.conf_file.write_text(self.valid_config, encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-default\n  HostName default.invalid\n'
            'Host srv-environment\n  HostName environment.invalid\n'
            'Host srv-explicit\n  HostName explicit.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# isolated fixture\n', encoding='utf-8')
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': '',
            'REMOTE_WS_LOGIN_GUI': '0',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('local_connection', 'file_tools', 'remote_ws') or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.start_patch(mock.patch('subprocess.run', side_effect=AssertionError('unexpected subprocess')))
        self.start_patch(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')))
        self.start_patch(mock.patch('socket.create_connection', side_effect=AssertionError('unexpected network')))
        self.start_patch(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        self.connection = importlib.import_module('local_connection')
        self.files = importlib.import_module('file_tools')
        self.config = optional_module('remote_ws.config')
        self.transport = optional_module('remote_ws.transport')
        self.errors = optional_module('remote_ws.errors')
        for module in (self.connection, self.config, self.transport):
            if module is not None and hasattr(module, 'runtime_dir'):
                self.start_patch(mock.patch.object(module, 'runtime_dir', return_value=str(self.base / 'runtime')))

    def start_patch(self, patch):
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def test_tool_root_is_not_the_package_directory(self):
        self.assertEqual(Path(self.connection.PROJECT_ROOT).resolve(), ROOT)
        if self.config is not None:
            self.assertEqual(Path(self.config.PROJECT_ROOT).resolve(), ROOT)

    def test_public_configuration_interface_remains_available(self):
        for name in ('read_config', 'check_config_dir', 'configured_servers',
                     'configured_project', 'resolve_server', 'server_arg_desc',
                     'user_path', 'ensure_user_dir', 'runtime_dir', 'ssh_args'):
            with self.subTest(function=name):
                self.assertTrue(callable(getattr(self.connection, name)))
        expected_paths = {
            'CONFIG_DIR': self.config_dir,
            'CONF_FILE': self.conf_file,
            'SSH_CONFIG': self.config_dir / 'ssh_config',
            'KNOWN_HOSTS': self.config_dir / 'known_hosts',
            'STATE_DIR': self.base / 'state',
            'DOWNLOAD_ROOT': self.base / 'downloads',
        }
        for name, expected in expected_paths.items():
            with self.subTest(constant=name):
                self.assertEqual(Path(getattr(self.connection, name)), expected)
        self.assertTrue(issubclass(self.connection.LoginError, Exception))

    def test_exception_reexports_keep_class_identity(self):
        self.assertIs(self.files.connection.LoginError, self.connection.LoginError)
        if self.config is not None:
            self.assertIs(self.config.LoginError, self.connection.LoginError)
        if self.transport is not None:
            self.assertIs(self.transport.FileToolError, self.files.FileToolError)
        if self.errors is not None:
            self.assertIs(self.errors.LoginError, self.connection.LoginError)
            self.assertIs(self.errors.FileToolError, self.files.FileToolError)

    def test_read_temporary_config_and_known_servers(self):
        config = self.connection.read_config()
        self.assertEqual(config['DEFAULT_SERVER'], 'default')
        self.assertEqual(config['CODE_ROOT'], '/home/wjh')
        self.assertEqual(config['CONDA_INIT_DEFAULT'], '/opt/acd')
        self.assertEqual(set(self.connection.configured_servers()), {'default', 'environment', 'explicit'})

    def test_default_environment_and_explicit_server_precedence(self):
        self.assertEqual(self.connection.resolve_server(), 'default')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'srv-environment'}):
            self.assertEqual(self.connection.resolve_server(), 'environment')
            self.assertEqual(self.connection.resolve_server('srv-explicit'), 'explicit')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'unknown'}):
            self.assertEqual(self.connection.resolve_server('explicit'), 'explicit')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': ''}):
            self.assertEqual(self.connection.resolve_server(), 'default')

    def test_unknown_and_invalid_servers_are_rejected(self):
        for server in ('unknown', '../invalid', 123):
            with self.subTest(server=server), self.assertRaises(self.connection.LoginError):
                self.connection.resolve_server(server)
        self.conf_file.write_text(self.valid_config.replace('DEFAULT_SERVER=default', 'DEFAULT_SERVER='),
                                  encoding='utf-8')
        with self.assertRaises(self.connection.LoginError):
            self.connection.resolve_server()

    def test_unknown_and_duplicate_config_keys_are_rejected(self):
        for suffix, message in (('UNKNOWN=1\n', '未知配置项'),
                                ('DEFAULT_SERVER=explicit\n', '重复配置')):
            with self.subTest(suffix=suffix):
                self.conf_file.write_text(self.valid_config + suffix, encoding='utf-8')
                with self.assertRaisesRegex(self.connection.LoginError, message):
                    self.connection.read_config()

    def test_invalid_config_paths_are_rejected(self):
        for value in ('relative', '/', '/home/wjh/../other'):
            with self.subTest(value=value):
                self.conf_file.write_text(self.valid_config.replace('CODE_ROOT=/home/wjh', 'CODE_ROOT=' + value),
                                          encoding='utf-8')
                with self.assertRaises(self.connection.LoginError):
                    self.connection.read_config()

    def test_insecure_config_directory_is_rejected_without_chmod(self):
        self.config_dir.chmod(0o755)
        with self.assertRaisesRegex(self.connection.LoginError, '0700'):
            self.connection.read_config()
        self.assertEqual(self.config_dir.stat().st_mode & 0o777, 0o755)

    def test_symlink_config_directory_is_rejected(self):
        target = self.base / 'config-target'
        self.config_dir.rename(target)
        self.config_dir.symlink_to(target, target_is_directory=True)
        with self.assertRaises(self.connection.LoginError):
            self.connection.read_config()

    def assert_fixed_ssh_options(self, command):
        self.assertEqual(command[0], 'ssh')
        self.assertEqual(command[command.index('-F') + 1], str(self.config_dir / 'ssh_config'))
        options = [command[index + 1] for index, value in enumerate(command[:-1]) if value == '-o']
        self.assertIn('UserKnownHostsFile=' + str(self.config_dir / 'known_hosts'), options)
        self.assertIn('ControlPath=' + str(self.base / 'runtime' / 'cm-%C'), options)
        return options

    def test_ssh_commands_keep_fixed_config_host_keys_and_control_path(self):
        self.assert_fixed_ssh_options(self.connection.ssh_args())
        command = self.files.ssh_command('explicit')
        options = self.assert_fixed_ssh_options(command)
        self.assertIn('BatchMode=yes', options)
        self.assertIn('-T', command)
        self.assertIn('srv-explicit', command)
        self.assertEqual(shlex.split(command[-1])[:4], ['python3', '-S', '-B', '-c'])

    def remote_call(self, payload, result=None, error=None, **kwargs):
        if result is None:
            result = subprocess.CompletedProcess([], 0, b'{"ok": true, "value": "received"}', b'')
        with mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0'}), \
                mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.run', return_value=result, side_effect=error) as run:
            value = self.files.remote_json('explicit', payload, **kwargs)
        return value, run

    def test_remote_json_uses_stdin_without_interpolating_user_values(self):
        payload = {'operation': 'read', 'path': "/home/wjh/含空格 ' ; $(never-run)",
                   'nested': {'text': 'line one\nline two'}}
        original = json.loads(json.dumps(payload))
        value, run = self.remote_call(payload, timeout=17)
        self.assertEqual(value, {'value': 'received'})
        self.assertEqual(payload, original)
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertIn('BatchMode=yes', self.assert_fixed_ssh_options(command))
        self.assertEqual(json.loads(run.call_args.kwargs['input']), payload)
        self.assertNotIn(payload['path'], ' '.join(command))
        self.assertEqual(run.call_args.kwargs['timeout'], 17)
        self.assertTrue(run.call_args.kwargs['capture_output'])

    def test_custom_remote_source_preserves_quoting(self):
        source = "import json; print(json.dumps({'quoted': \"a'b\"}))\n"
        _, run = self.remote_call({'operation': 'read'}, source=source)
        self.assertEqual(shlex.split(run.call_args.args[0][-1]), ['python3', '-S', '-B', '-c', source])

    def test_not_connected_does_not_execute_or_open_login_window(self):
        with mock.patch.object(self.connection, 'is_connected', return_value=False), \
                mock.patch.object(self.connection, 'ensure_connected') as login, \
                mock.patch.object(self.connection, 'request_login') as request, \
                mock.patch('subprocess.run') as run:
            with self.assertRaises(self.files.FileToolError):
                self.files.remote_json('explicit', {'operation': 'read'})
        run.assert_not_called()
        login.assert_not_called()
        request.assert_not_called()

    def test_remote_error_is_exposed_as_public_file_error(self):
        result = subprocess.CompletedProcess([], 0, b'{"ok": false, "error": "fixture denied"}', b'')
        with self.assertRaisesRegex(self.files.FileToolError, 'fixture denied'):
            self.remote_call({'operation': 'read'}, result=result)

    def test_invalid_json_and_invalid_utf8_responses_use_public_error(self):
        for response in (b'not json', b'\xff'):
            with self.subTest(response=response), self.assertRaises(self.files.FileToolError):
                self.remote_call({'operation': 'read'}, result=subprocess.CompletedProcess([], 255, response, b''))

    def test_ssh_error_classification_survives_transport_boundary(self):
        result = subprocess.CompletedProcess([], 255, b'', b'Host key verification failed.')
        with self.assertRaisesRegex(self.files.FileToolError, 'host_key_error'):
            self.remote_call({'operation': 'read'}, result=result)

    def test_timeouts_preserve_read_edit_and_stop_boundaries(self):
        cases = (('read', '超时'), ('edit', '不得自动重写'), ('create', '不得自动重写'), ('stop', '不得自动重复停止'))
        for operation, message in cases:
            with self.subTest(operation=operation):
                with mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0'}), \
                        mock.patch.object(self.connection, 'is_connected', return_value=True), \
                        mock.patch('subprocess.run', side_effect=subprocess.TimeoutExpired('ssh', 3)) as run:
                    with self.assertRaisesRegex(self.files.FileToolError, message):
                        self.files.remote_json('explicit', {'operation': operation}, timeout=3)
                run.assert_called_once()

    def test_uncertain_mutations_are_not_retried(self):
        for operation, message in (('edit', '不自动重写'), ('create', '不自动重写'), ('stop', '不自动重复停止')):
            with self.subTest(operation=operation):
                result = subprocess.CompletedProcess(
                    [], 0, b'{"ok": false, "error": "fixture interrupted", "uncertain": true}', b'')
                with mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0'}), \
                        mock.patch.object(self.connection, 'is_connected', return_value=True), \
                        mock.patch('subprocess.run', return_value=result) as run:
                    with self.assertRaisesRegex(self.files.FileToolError, message):
                        self.files.remote_json('explicit', {'operation': operation})
                run.assert_called_once()

    def test_connection_positive_cache_ttl_disable_and_invalidation(self):
        self.connection.invalidate_connection_cache()
        ok = subprocess.CompletedProcess([], 0, b'', b'')
        down = subprocess.CompletedProcess([], 255, b'', b'Control socket connect: No such file')

        # Positive result is cached within TTL; negative result is never cached.
        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '5'}), \
                mock.patch('subprocess.run', side_effect=[down, down, ok, ok]) as run, \
                mock.patch.object(self.connection.time, 'monotonic',
                                  side_effect=[100.0, 100.5, 101.0, 101.1, 104.0, 107.0, 107.1]):
            self.assertFalse(self.connection.is_connected('srv-explicit'))
            self.assertFalse(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 2)  # negative never cached
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 3)
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 3)  # cache hit
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 4)  # expired after 5s

        # REMOTE_WS_CONN_CACHE_SEC=0 disables caching completely.
        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '0'}), \
                mock.patch('subprocess.run', return_value=ok) as run:
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 2)

        # close_master invalidates positive cache immediately.
        self.connection.invalidate_connection_cache()
        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '10'}), \
                mock.patch('subprocess.run', return_value=ok) as run:
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 1)
            self.connection.close_master('srv-explicit')
            self.assertEqual(run.call_count, 2)
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 3)

    def test_disconnect_in_ssh_run_and_diagnose_invalidates_connection_cache(self):
        self.connection.invalidate_connection_cache()
        ok = subprocess.CompletedProcess([], 0, b'', b'')
        ssh_255 = subprocess.CompletedProcess([], 255, b'', b'Connection closed by remote host')

        # Populate positive cache, then fail ssh_run with rc=255 -> cache invalidated.
        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '10'}), \
                mock.patch('subprocess.run', return_value=ok) as run:
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 1)
            with mock.patch('subprocess.run', return_value=ssh_255):
                with self.assertRaisesRegex(self.transport.ToolError, 'connection_lost'):
                    self.transport.ssh_run('explicit', 'true', 5)
            # Cache must be invalidated so next check invokes ssh -O check again.
            self.assertTrue(self.connection.is_connected('srv-explicit'))
            self.assertEqual(run.call_count, 2)

        # diagnose() failure must also invalidate cache and never trust stale cache.
        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '10'}), \
                mock.patch.object(self.connection, 'ssh_params',
                                  return_value={'user': 'u', 'hostname': 'h', 'port': '22'}):
            with mock.patch('subprocess.run', side_effect=[ok, ssh_255, ok]) as run:
                report = self.connection.diagnose('explicit', timeout=2)
                self.assertEqual(report['state'], 'connection_lost')
                # Next is_connected must NOT be served from cache.
                self.assertTrue(self.connection.is_connected('srv-explicit'))
                self.assertEqual(run.call_count, 3)


if __name__ == '__main__':
    unittest.main()
