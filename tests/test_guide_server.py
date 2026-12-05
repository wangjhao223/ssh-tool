import importlib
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


class GuideServerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-guide-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf = self.config_dir / 'remote-ws.conf'
        self.conf.write_text('DEFAULT_SERVER=alpha\nCODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\n'
                             'CONDA_ROOT=/home/wjh/miniconda3\nCONDA_INIT_ALPHA=/opt/acd\n',
                             encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n HostName alpha.invalid\nHost srv-beta\n HostName beta.invalid\n',
            encoding='utf-8')
        self.patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'), 'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'guide-test', 'REMOTE_WS_PROJECT': '', 'REMOTE_WS_SERVER': '',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('guide_tools', 'local_connection', 'file_tools', 'remote_ws') or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.guide = importlib.import_module('guide_tools')
        self.patch(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))
        self.patch(mock.patch('socket.create_connection', side_effect=AssertionError('unexpected network')))
        self.patch(mock.patch('subprocess.run', side_effect=AssertionError('unexpected subprocess')))
        self.patch(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess')))
        self.patch(mock.patch.object(self.guide.file_tools, 'downloads_dir',
                                     side_effect=AssertionError('unexpected download directory')))
        self.patch(mock.patch.object(self.guide.config, 'ensure_user_dir',
                                     side_effect=AssertionError('unexpected directory creation')))

    def patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def call(self, **args):
        return json.loads(self.guide.get_guide(args))

    def notes(self, name='alpha', text='alpha selected notes\n'):
        folder = self.config_dir / 'server-guides'
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / (name + '.md')
        path.write_text(text, encoding='utf-8')
        return path

    def snapshot(self):
        return {str(path.relative_to(self.base)): (
            path.lstat().st_mode, path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() and not path.is_symlink() else None)
                for path in self.base.rglob('*')}

    def test_index_never_parses_configuration_or_reads_files(self):
        with mock.patch.object(self.guide.config, 'resolve_context', side_effect=AssertionError), \
                mock.patch.object(self.guide.config, 'read_config', side_effect=AssertionError), \
                mock.patch.object(self.guide, '_read_text', side_effect=AssertionError):
            topics = self.call()['topics']
        self.assertEqual([item['topic'] for item in topics], ['workspace', *self.guide.TITLES])

    def test_parameter_combinations_are_rejected_before_io(self):
        cases = [dict(topic='files', server='alpha'), dict(topic='index', verbose=False),
                 dict(topic='connection', verbose=True), dict(topic='../files'),
                 dict(topic='workspace', server='../alpha'), dict(topic='workspace', server=3),
                 dict(topic='environment', server=''), dict(topic='workspace', verbose=1),
                 dict(topic='files', start_line=0), dict(topic='jobs', max_lines=201),
                 dict(topic='jobs', max_lines=True), dict(path='arbitrary')]
        for args in cases:
            with self.subTest(args=args), self.assertRaises((self.guide.file_tools.FileToolError,
                                                           self.guide.config.LoginError)):
                self.guide.get_guide(args)

    def test_workspace_v1_preserves_fields_without_side_effects(self):
        before = self.snapshot()
        with mock.patch('os.mkdir', side_effect=AssertionError('unexpected mkdir')), \
                mock.patch('os.chmod', side_effect=AssertionError('unexpected chmod')):
            value = self.call(topic='workspace')
            full = self.call(topic='workspace', verbose=True)
        self.assertEqual(value['server'], 'alpha')
        self.assertEqual(value['server_source'], 'DEFAULT_SERVER')
        self.assertIsNone(value['project'])
        for key in ('default_server', 'source', 'directories', 'topic', 'status', 'configuration_status'):
            self.assertNotIn(key, value)
            self.assertNotIn(key, full)
        self.assertEqual(value['conda_init'], '/opt/acd')
        self.assertEqual(value['code_root'], '/home/wjh')
        self.assertEqual(value['download_directory'], str(self.base / 'downloads' / 'guide-test'))
        self.assertEqual(value['task'], 'guide-test')
        self.assertIn('conda_root', value)
        for key in ('servers', 'tool_root', 'config_directory', 'state_directory', 'project_config'):
            self.assertNotIn(key, value)
            self.assertIn(key, full)
        for key, item in value.items():
            self.assertEqual(full[key], item)
        self.assertEqual(before, self.snapshot())

    def test_server_project_precedence_and_sources(self):
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'srv-beta', 'REMOTE_WS_PROJECT': 'demo'}):
            value = self.call(topic='workspace')
            self.assertEqual((value['server'], value['project']), ('beta', 'demo'))
            self.assertEqual(value['server_source'], 'REMOTE_WS_SERVER')
            self.assertEqual(value['project_source'], 'REMOTE_WS_PROJECT')
            value = self.call(topic='workspace', server='srv-alpha', verbose=True)
            self.assertEqual(value['server'], 'alpha')
            self.assertEqual(value['server_source'], 'explicit')
            self.assertIn('config_source', value)

    def test_workspace_uses_resolve_context_and_selected_v2_config_only(self):
        self.conf.write_text('FORMAT_VERSION=2\nDEFAULT_SERVER=alpha\nCODE_ROOT=/home/wjh\n'
                             'DATA_ROOT=/data/wjh\nCONDA_ROOT=/opt/conda\n', encoding='utf-8')
        servers = self.config_dir / 'servers.d'
        servers.mkdir(mode=0o700)
        (servers / 'alpha.conf').write_text('CODE_ROOT=/home/wjh/alpha\nDATA_ROOT=/data/wjh/alpha\n'
                                           'CONDA_ROOT=/opt/alpha\nCONDA_INIT=/opt/init\n', encoding='utf-8')
        (servers / 'beta.conf').write_bytes(b'\xffmalformed unselected config')
        self.notes('beta').write_bytes(b'\xffmalformed unselected notes')
        before = self.snapshot()
        with mock.patch.object(self.guide.config, 'resolve_context', wraps=self.guide.config.resolve_context) as resolve:
            value = self.call(topic='workspace', server='alpha')
        resolve.assert_called_once_with('alpha', allow_unconfigured=True)
        self.assertEqual(value['code_root'], '/home/wjh/alpha')
        self.assertEqual(value['data_root'], '/data/wjh/alpha')
        self.assertEqual(value['conda_root'], '/opt/alpha')
        self.assertEqual(value['conda_init'], '/opt/init')
        self.assertEqual(before, self.snapshot())

    def v3_config(self):
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        servers = self.config_dir / 'servers.d'
        servers.mkdir(mode=0o700)
        (servers / 'alpha.conf').write_text(
            'CODE_ROOT=/home/wjh/alpha\nDATA_ROOT=/data/wjh/alpha\n'
            'CONDA_ROOT=/opt/alpha\nCONDA_INIT=\n', encoding='utf-8')
        return servers

    def test_workspace_v3_configured_and_catalog_only_servers(self):
        self.v3_config()
        before = self.snapshot()
        configured = self.call(topic='workspace', server='alpha')
        self.assertIs(configured['configured'], True)
        self.assertNotIn('status', configured)
        self.assertEqual(configured['code_root'], '/home/wjh/alpha')
        self.assertEqual(configured['data_root'], '/data/wjh/alpha')
        self.assertEqual(configured['conda_root'], '/opt/alpha')
        self.assertEqual(configured['conda_init'], '')
        for verbose in (False, True):
            value = self.call(topic='workspace', server='beta', verbose=verbose)
            self.assertIs(value['configured'], False)
            self.assertIn('未配置', value['unconfigured_reason'])
            for key in ('status', 'configuration_status', 'directories'):
                self.assertNotIn(key, value)
            for key in ('code_root', 'data_root', 'conda_root', 'conda_init'):
                self.assertIsNone(value[key])
            if verbose:
                self.assertEqual(value['servers'], ['alpha', 'beta'])
        self.assertEqual(before, self.snapshot())

    def test_environment_v3_catalog_only_server_can_read_notes(self):
        self.v3_config()
        self.notes('beta', 'catalog-only-notes\n')
        before = self.snapshot()
        for verbose in (False, True):
            with self.subTest(verbose=verbose), mock.patch.object(
                    self.guide.config, 'resolve_context', wraps=self.guide.config.resolve_context) as resolve:
                value = self.call(topic='environment', server='beta', verbose=verbose)
            resolve.assert_called_once_with('beta', allow_unconfigured=True)
            self.assertIs(value['configured'], False)
            self.assertEqual(value['status'], 'unconfigured')
            self.assertIn('未配置', value['configuration_status'])
            self.assertTrue(value['server_notes_available'])
            self.assertEqual('catalog-only-notes' in value['text'], verbose)
            for key in ('code_root', 'data_root', 'conda_root', 'conda_init'):
                self.assertNotIn(key, value)
        self.assertEqual(before, self.snapshot())
        (self.config_dir / 'server-guides' / 'beta.md').unlink()
        for verbose in (False, True):
            value = self.call(topic='environment', server='beta', verbose=verbose)
            self.assertFalse(value['server_notes_available'])
            self.assertIs(value['configured'], False)

    def test_v3_malformed_selected_config_is_not_treated_as_catalog_only(self):
        servers = self.v3_config()
        (servers / 'beta.conf').write_text('CODE_ROOT=relative\n', encoding='utf-8')
        for topic in ('workspace', 'environment'):
            with self.subTest(topic=topic), self.assertRaises(self.guide.config.LoginError):
                self.call(topic=topic, server='beta')

    def test_each_general_topic_reads_only_its_own_file(self):
        with mock.patch.object(self.guide.config, 'resolve_context', side_effect=AssertionError):
            for topic in self.guide.TOPICS - {'environment'}:
                with self.subTest(topic=topic), mock.patch.object(
                        self.guide, '_read_text', wraps=self.guide._read_text) as read:
                    value = self.call(topic=topic, max_lines=1)
                    self.assertEqual(value['topic'], topic)
                    read.assert_called_once_with(self.guide.TOPIC_DIR.parent, ('topics', topic + '.md'))

    def test_environment_missing_notes_is_success_and_does_not_create(self):
        before = self.snapshot()
        for verbose in (False, True):
            value = self.call(topic='environment', verbose=verbose)
            self.assertFalse(value['server_notes_available'])
            self.assertEqual(value['server'], 'alpha')
            self.assertEqual('server_notes_path' in value, verbose)
            self.assertIn('conda_env', value['text'])
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.config_dir / 'server-guides').exists())

    def test_environment_default_checks_metadata_without_reading_notes(self):
        self.notes().write_bytes(b'\xfftext\x00binary')
        self.notes('beta').write_bytes(b'\xff')
        before = self.snapshot()
        with mock.patch.object(self.guide, '_read_text', wraps=self.guide._read_text) as read:
            value = self.call(topic='environment')
        read.assert_called_once_with(self.guide.TOPIC_DIR.parent, ('topics', 'environment.md'))
        self.assertTrue(value['server_notes_available'])
        self.assertNotIn('server_notes_path', value)
        self.assertNotIn('本地服务器说明（非实时诊断）', value['text'])
        self.assertEqual(before, self.snapshot())
        with self.assertRaises(self.guide.file_tools.FileToolError):
            self.call(topic='environment', verbose=True)

    def test_environment_reads_selected_notes_only_and_paginates(self):
        self.notes(text='selected-marker\nsecond-note\n')
        self.notes('beta').write_bytes(b'\xff')
        before = self.snapshot()
        for verbose in (False, True):
            with self.subTest(verbose=verbose):
                full = self.call(topic='environment', verbose=verbose)
                self.assertTrue(full['server_notes_available'])
                self.assertEqual('selected-marker' in full['text'], verbose)
                if verbose:
                    self.assertTrue(full['server_notes_path'].endswith('/server-guides/alpha.md'))
                parts, start = [], 1
                while start is not None:
                    value = self.call(topic='environment', verbose=verbose, start_line=start, max_lines=2)
                    parts.append(value['text'])
                    start = value['next_line']
                self.assertEqual(''.join(parts), full['text'])
                self.assertEqual(self.call(topic='environment', verbose=verbose, start_line=100000)['text'], '')
        self.assertEqual(before, self.snapshot())

    def test_notes_reject_unsafe_types_permissions_size_and_encoding(self):
        path = self.notes()
        def directory():
            path.mkdir()
        def fifo():
            os.mkfifo(path)
        def symlink():
            path.symlink_to(self.conf)
        def hardlink():
            os.link(self.conf, path)
        def insecure():
            path.write_text('unsafe', encoding='utf-8')
            path.chmod(0o666)
        def oversized():
            path.write_bytes(b'x' * (self.guide.MAX_FILE_BYTES + 1))
        def invalid_utf8():
            path.write_bytes(b'\xff')
        def binary():
            path.write_bytes(b'text\x00binary')
        for create in (directory, fifo, symlink, hardlink, insecure, oversized, invalid_utf8, binary):
            path.unlink()
            create()
            for verbose in (False, True):
                with self.subTest(case=create.__name__, verbose=verbose):
                    if not verbose and create in (invalid_utf8, binary):
                        self.assertTrue(self.call(topic='environment')['server_notes_available'])
                    else:
                        with self.assertRaises(self.guide.file_tools.FileToolError):
                            self.call(topic='environment', verbose=verbose)
            if path.is_dir():
                path.rmdir()
                path.touch()
        path.unlink()
        folder = path.parent
        folder.rmdir()
        folder.symlink_to(self.base, target_is_directory=True)
        for verbose in (False, True):
            with self.subTest(verbose=verbose), self.assertRaises(self.guide.file_tools.FileToolError):
                self.call(topic='environment', verbose=verbose)

    def test_unsafe_notes_directory_is_not_chmodded(self):
        self.notes().parent.chmod(0o777)
        for verbose in (False, True):
            with self.subTest(verbose=verbose), self.assertRaises(self.guide.file_tools.FileToolError):
                self.call(topic='environment', verbose=verbose)
        self.assertEqual((self.config_dir / 'server-guides').stat().st_mode & 0o777, 0o777)

    def test_topic_character_budget_and_unsafe_topic_path(self):
        docs = self.base / 'docs'
        topics = docs / 'topics'
        topics.mkdir(parents=True)
        path = topics / 'files.md'
        path.write_text('a' * 2000 + '\n' + 'b' * 2000 + '\n' + 'c' * 2000 + '\n', encoding='utf-8')
        with mock.patch.object(self.guide, 'TOPIC_DIR', topics):
            value = self.call(topic='files')
            self.assertEqual(value['next_line'], 3)
            self.assertLessEqual(len(json.dumps(value, ensure_ascii=False)), 7500)
            path.write_text('x' * 6001, encoding='utf-8')
            with self.assertRaises(self.guide.file_tools.FileToolError):
                self.call(topic='files')
            path.unlink()
            path.symlink_to(self.conf)
            with self.assertRaises(self.guide.file_tools.FileToolError):
                self.call(topic='files')

    def test_jsonrpc_success_and_failure_without_network_or_writes(self):
        guard = self.base / 'guard'
        guard.mkdir()
        (guard / 'sitecustomize.py').write_text(
            'import sys\n'
            'def deny(event, args):\n'
            '    if event.startswith("socket.") or event in ("subprocess.Popen", "os.mkdir", "os.chmod"):\n'
            '        raise RuntimeError("guide contract forbids: " + event)\n'
            'sys.addaudithook(deny)\n', encoding='utf-8')
        env = dict(os.environ, PYTHONPATH=str(guard))
        before = self.snapshot()
        requests = [dict(jsonrpc='2.0', id=1, method='initialize', params={}),
                    dict(jsonrpc='2.0', id=2, method='tools/list')]
        for identifier, args in enumerate((dict(topic='workspace', server='beta', verbose=True),
                                            dict(topic='environment', server='alpha'),
                                            dict(topic='files', server='alpha'),
                                            dict(topic='environment', server='../alpha')), 3):
            requests.append(dict(jsonrpc='2.0', id=identifier, method='tools/call',
                                 params=dict(name='get_guide', arguments=args)))
        with mock.patch('subprocess.Popen', self.original_popen):
            result = self.original_run([sys.executable, '-B', '-u', str(MCP / 'remote_ws_mcp.py')],
                                       input=''.join(json.dumps(item) + '\n' for item in requests),
                                       text=True, capture_output=True, env=env, cwd=self.base, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        schema = next(tool for tool in responses[1]['result']['tools'] if tool['name'] == 'get_guide')
        self.assertIn('server', schema['inputSchema']['properties'])
        self.assertIn('verbose', schema['inputSchema']['properties'])
        for response in responses[2:4]:
            self.assertFalse(response['result']['isError'], response)
        for response in responses[4:]:
            self.assertTrue(response['result']['isError'], response)
        self.assertEqual(before, self.snapshot())

    original_run = staticmethod(subprocess.run)
    original_popen = subprocess.Popen


if __name__ == '__main__':
    unittest.main()
