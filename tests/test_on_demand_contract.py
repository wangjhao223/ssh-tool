import builtins
from contextlib import ExitStack, contextmanager
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class OnDemandContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-on-demand-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.conf_file = self.config_dir / 'remote-ws.conf'
        self.common_config = (
            'DEFAULT_SERVER=alpha\nCODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\n'
            'CONDA_ROOT=/home/wjh/miniconda3\n')
        self.conf_file.write_text(self.common_config, encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-beta\n  HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# isolated fixture\n', encoding='utf-8')
        self.server_dir = self.config_dir / 'servers.d'
        self.notes_dir = self.config_dir / 'server-guides'
        self.server_dir.mkdir()
        self.notes_dir.mkdir()
        for server in ('alpha', 'beta'):
            (self.server_dir / (server + '.conf')).write_text(
                'CODE_ROOT=/home/wjh/' + server + '\n'
                'DATA_ROOT=/data/wjh/' + server + '\n'
                'CONDA_ROOT=/home/wjh/miniconda3\n', encoding='utf-8')
            (self.notes_dir / (server + '.md')).write_text(
                server + '-notes-marker\n' + server + '-second-line\n', encoding='utf-8')
        self.topic_dir = self.base / 'docs' / 'topics'
        self.topic_dir.mkdir(parents=True)
        self.guide_lines = ['first 中文\n', 'second "quoted" \\ path\n', 'third\n', 'fourth\n']
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.home),
            'XDG_CONFIG_HOME': str(self.home / '.config'),
            'XDG_STATE_HOME': str(self.home / '.local' / 'state'),
            'XDG_DATA_HOME': str(self.home / '.local' / 'share'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'on-demand-contract',
            'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': '',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('local_connection', 'file_tools', 'guide_tools', 'remote_ws') or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.start_patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.config = importlib.import_module('remote_ws.config')
        self.connection = importlib.import_module('local_connection')
        self.files = importlib.import_module('file_tools')
        self.guides = importlib.import_module('guide_tools')
        self.write_guide(self.guide_lines)
        self.start_patch(mock.patch.object(self.guides, 'TOPIC_DIR', self.topic_dir))

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'downloads').exists())
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def write_guide(self, lines):
        topics = {'connection', 'files', 'downloads', 'uploads', 'jobs', 'shell', 'troubleshooting', 'environment', 'maintenance'}
        for topic in topics:
            (self.topic_dir / (topic + '.md')).write_text(''.join(lines), encoding='utf-8')

    def require_context(self):
        resolver = self.config.resolve_context
        self.assertTrue(callable(resolver))
        self.conf_file.write_text('FORMAT_VERSION=2\n' + self.common_config, encoding='utf-8')
        return resolver

    def require_server_guide(self):
        schema = self.guides.tools()[0][3]
        self.assertIn('server', schema['properties'])

    @contextmanager
    def read_only(self):
        with ExitStack() as stack:
            for target in ('os.mkdir', 'os.makedirs', 'os.chmod'):
                stack.enter_context(mock.patch(target, side_effect=AssertionError('unexpected directory mutation: ' + target)))
            for module in (self.config, self.connection, self.files, self.guides):
                for name in ('ensure_user_dir', 'downloads_dir', 'runtime_dir', 'ssh_args',
                             'ssh_params', 'ensure_connected', 'ensure_login', 'request_login',
                             'is_connected', 'remote_json'):
                    if hasattr(module, name):
                        stack.enter_context(mock.patch.object(
                            module, name, side_effect=AssertionError('unexpected side effect: ' + name)))
            yield

    @contextmanager
    def observed_reads(self):
        reads = []
        descriptors = {}
        original_open = os.open

        def wrap(opener):
            def checked(path, mode='r', *args, **kwargs):
                self.assertFalse(any(flag in mode for flag in 'wax+'), 'unexpected write: ' + str(path))
                if not isinstance(path, int):
                    reads.append(Path(os.fsdecode(path)).absolute())
                return opener(path, mode, *args, **kwargs)
            return checked

        def checked_open(path, flags, *args, **kwargs):
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            resolved = Path(os.fsdecode(path))
            if not resolved.is_absolute():
                directory = kwargs.get('dir_fd')
                resolved = descriptors[directory] / resolved if directory is not None else resolved.absolute()
            reads.append(resolved)
            descriptor = original_open(path, flags, *args, **kwargs)
            descriptors[descriptor] = resolved
            return descriptor

        with mock.patch('builtins.open', side_effect=wrap(builtins.open)), \
                mock.patch('io.open', side_effect=wrap(io.open)), \
                mock.patch('os.open', side_effect=checked_open):
            yield reads

    def guide(self, **args):
        with self.read_only():
            return json.loads(self.guides.get_guide(args))

    def assert_selected_reads(self, reads, server, notes=False):
        selected = self.notes_dir if notes else self.server_dir
        extension = '.md' if notes else '.conf'
        relevant = [path for path in reads if selected in path.parents]
        self.assertEqual(set(relevant), {selected / (server + extension)}, reads)
        if not notes:
            self.assertFalse(any(self.notes_dir in path.parents for path in reads), reads)

    def test_index_works_with_broken_default_configuration(self):
        self.conf_file.write_text('UNKNOWN=broken\nDEFAULT_SERVER=../bad\n', encoding='utf-8')
        (self.server_dir / 'alpha.conf').write_text('CODE_ROOT=relative\n', encoding='utf-8')
        with self.observed_reads() as reads:
            value = self.guide(topic='index')
        self.assertIn('workspace', [topic['topic'] for topic in value['topics']])
        self.assertIn('environment', [topic['topic'] for topic in value['topics']])
        self.assertFalse(any(self.config_dir in path.parents for path in reads), reads)

    def test_environment_is_local_read_only_in_v1_and_v2(self):
        for prefix in ('', 'FORMAT_VERSION=2\n'):
            with self.subTest(version=prefix or 'implicit v1'):
                self.conf_file.write_text(prefix + self.common_config, encoding='utf-8')
                with self.observed_reads() as reads:
                    value = self.guide(topic='environment')
                self.assertEqual(value['topic'], 'environment')
                self.assertTrue(value['text'])
                self.assertFalse(any(self.notes_dir / 'beta.md' == path for path in reads), reads)

    def test_workspace_is_local_read_only_with_v1_configuration(self):
        self.require_server_guide()
        with self.observed_reads() as reads:
            value = self.guide(topic='workspace')
        self.assertEqual(value['code_root'], '/home/wjh')
        self.assertEqual(value['data_root'], '/data/wjh')
        self.assertNotIn('directories', value)
        self.assertEqual(value['download_directory'], str(self.base / 'downloads' / 'on-demand-contract'))
        self.assertFalse(any(self.server_dir in path.parents or self.notes_dir in path.parents for path in reads), reads)

    def test_context_reads_only_selected_server_configuration(self):
        resolver = self.require_context()
        with self.read_only(), self.observed_reads() as reads:
            value = resolver('srv-alpha')
        self.assertIsNotNone(value)
        self.assert_selected_reads(reads, 'alpha')

    def test_invalid_unselected_server_configuration_does_not_block_context(self):
        resolver = self.require_context()
        (self.server_dir / 'beta.conf').write_text('CODE_ROOT=relative\nUNKNOWN=bad\n', encoding='utf-8')
        with self.read_only(), self.observed_reads() as reads:
            self.assertIsNotNone(resolver('alpha'))
        self.assert_selected_reads(reads, 'alpha')

    def test_workspace_is_read_only_and_does_not_load_server_notes(self):
        self.require_context()
        self.require_server_guide()
        (self.server_dir / 'beta.conf').write_text('CODE_ROOT=relative\n', encoding='utf-8')
        with self.observed_reads() as reads:
            value = self.guide(topic='workspace', server='alpha')
        self.assertNotIn('topic', value)
        self.assertNotIn('directories', value)
        self.assertEqual(value['code_root'], '/home/wjh/alpha')
        self.assertEqual(value['data_root'], '/data/wjh/alpha')
        self.assertEqual(value['download_directory'], str(self.base / 'downloads' / 'on-demand-contract'))
        self.assert_selected_reads(reads, 'alpha')

    def test_environment_reads_only_selected_server_config_and_notes(self):
        self.require_context()
        self.require_server_guide()
        (self.server_dir / 'beta.conf').write_text('CODE_ROOT=relative\n', encoding='utf-8')
        (self.notes_dir / 'beta.md').write_bytes(b'\xff')
        for verbose in (False, True):
            with self.subTest(verbose=verbose), self.observed_reads() as reads:
                value = self.guide(topic='environment', server='srv-alpha', verbose=verbose)
            self.assertEqual(value['topic'], 'environment')
            self.assertEqual('alpha-notes-marker' in value['text'], verbose)
            self.assertNotIn('beta-notes-marker', value['text'])
            self.assertEqual(set(path for path in reads if self.server_dir in path.parents),
                             {self.server_dir / 'alpha.conf'}, reads)
            if verbose:
                self.assert_selected_reads(reads, 'alpha', notes=True)
            else:
                self.assert_selected_reads(reads, 'alpha')
            self.assertTrue(value['server_notes_available'])

    def test_server_notes_available_tracks_missing_and_present_notes(self):
        self.require_server_guide()
        for present in (True, False):
            if not present:
                (self.notes_dir / 'alpha.md').unlink()
            for verbose in (False, True):
                with self.subTest(present=present, verbose=verbose), self.observed_reads() as reads:
                    value = self.guide(topic='environment', server='alpha', verbose=verbose)
                self.assertIs(value['server_notes_available'], present)
                self.assertEqual('alpha-notes-marker' in value['text'], present and verbose)
                if verbose:
                    self.assert_selected_reads(reads, 'alpha', notes=True)
                else:
                    self.assertFalse(any(self.notes_dir in path.parents for path in reads), reads)

    def test_v3_guides_read_only_selected_catalog_entry(self):
        self.conf_file.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        with (self.server_dir / 'alpha.conf').open('a', encoding='utf-8') as stream:
            stream.write('CONDA_INIT=\n')
        (self.server_dir / 'beta.conf').unlink()
        with self.observed_reads() as reads:
            value = self.guide(topic='workspace', server='beta', verbose=True)
        self.assertIs(value['configured'], False)
        self.assertIn('未配置', value['unconfigured_reason'])
        for key in ('status', 'configuration_status', 'directories'):
            self.assertNotIn(key, value)
        self.assertIsNone(value['code_root'])
        self.assertIsNone(value['data_root'])
        self.assertIsNone(value['conda_root'])
        self.assertIsNone(value['conda_init'])
        self.assertEqual(value['servers'], ['alpha', 'beta'])
        self.assert_selected_reads(reads, 'beta')
        for verbose in (False, True):
            with self.subTest(verbose=verbose), self.observed_reads() as reads:
                value = self.guide(topic='environment', server='beta', verbose=verbose)
            self.assertIs(value['configured'], False)
            self.assertEqual(value['status'], 'unconfigured')
            self.assertTrue(value['server_notes_available'])
            self.assertEqual('beta-notes-marker' in value['text'], verbose)
            self.assertEqual(set(path for path in reads if self.server_dir in path.parents),
                             {self.server_dir / 'beta.conf'}, reads)
            if verbose:
                self.assert_selected_reads(reads, 'beta', notes=True)
            else:
                self.assert_selected_reads(reads, 'beta')
        with self.observed_reads() as reads:
            value = self.guide(topic='workspace', server='alpha')
        self.assertIs(value['configured'], True)
        self.assertEqual(value['code_root'], '/home/wjh/alpha')
        self.assert_selected_reads(reads, 'alpha')

    def test_context_rejects_invalid_server_and_path_traversal(self):
        resolver = self.require_context()
        for server in ('../alpha', 'srv-../alpha', 'alpha/../../beta', '/alpha',
                       'alpha\\beta', 'alpha\x00', 'unknown', 123, ['alpha']):
            with self.subTest(server=server), self.read_only(), self.observed_reads() as reads:
                with self.assertRaises(self.config.LoginError):
                    resolver(server)
                self.assertFalse(any(self.server_dir in path.parents or self.notes_dir in path.parents
                                     for path in reads), reads)

    def test_guide_rejects_invalid_server_and_path_traversal(self):
        self.require_server_guide()
        for server in ('../alpha', 'srv-../alpha', 'alpha/../../beta', '/alpha',
                       'alpha\\beta', 'alpha\x00', 'unknown', 123, ['alpha']):
            with self.subTest(server=server), self.observed_reads() as reads:
                with self.assertRaises((self.files.FileToolError, self.config.LoginError)):
                    self.guide(topic='environment', server=server)
                self.assertFalse(any(self.server_dir in path.parents or self.notes_dir in path.parents
                                     for path in reads), reads)

    def test_other_topics_reject_server_argument(self):
        for topic in ('index', 'connection', 'files', 'downloads', 'uploads', 'jobs', 'shell', 'troubleshooting', 'maintenance'):
            with self.subTest(topic=topic), self.observed_reads() as reads:
                with self.assertRaises(self.files.FileToolError):
                    self.guide(topic=topic, server='alpha')
                self.assertEqual(reads, [])

    def test_guide_rejects_unknown_arguments_and_invalid_pagination(self):
        cases = ({'topic': '../guide'}, {'topic': '/etc/passwd'}, {'topic': 123},
                 {'path': '../guide.md'}, {'start_line': 0}, {'start_line': True},
                 {'start_line': '1'}, {'max_lines': 0}, {'max_lines': 201}, {'max_lines': False})
        for args in cases:
            with self.subTest(args=args), self.observed_reads() as reads:
                with self.assertRaises(self.files.FileToolError):
                    self.guide(**args)
                self.assertEqual(reads, [])

    def test_guide_pagination_preserves_lines_and_continuation(self):
        first = self.guide(topic='files', max_lines=2)
        self.assertEqual(first['text'], ''.join(self.guide_lines[:2]))
        self.assertEqual(first['start_line'], 1)
        self.assertEqual(first['next_line'], 3)
        second = self.guide(topic='files', start_line=first['next_line'], max_lines=2)
        self.assertEqual(second['text'], ''.join(self.guide_lines[2:]))
        self.assertIsNone(second['next_line'])
        exhausted = self.guide(topic='files', start_line=99, max_lines=2)
        self.assertEqual(exhausted['text'], '')
        self.assertIsNone(exhausted['next_line'])

    def test_guide_character_budget_counts_json_escaping(self):
        line = '中"\\\t' * 200 + '\n'
        lines = [line] * 10
        self.write_guide(lines)
        cost = len(json.dumps(line, ensure_ascii=False))
        expected_count = min(len(lines), self.guides.MAX_CHARS // cost)
        self.assertGreater(expected_count, 0)
        self.assertLess(expected_count, len(lines))
        with self.read_only():
            raw = self.guides.get_guide({'topic': 'files', 'max_lines': 200})
        value = json.loads(raw)
        self.assertEqual(value['text'], line * expected_count)
        self.assertEqual(value['next_line'], expected_count + 1)
        self.assertLessEqual(len(raw), self.guides.MAX_CHARS + 1500)
        following = self.guide(topic='files', start_line=value['next_line'], max_lines=200)
        self.assertTrue(following['text'])
        self.assertEqual(following['start_line'], value['next_line'])

    def test_guide_rejects_single_line_over_budget(self):
        self.write_guide(['x' * (self.guides.MAX_CHARS + 1) + '\n'])
        with self.assertRaises(self.files.FileToolError):
            self.guide(topic='files')

    def test_selected_server_notes_obey_pagination_and_character_budget(self):
        self.require_server_guide()
        line = 'alpha-note "\\\t" ' * 100 + '\n'
        (self.notes_dir / 'alpha.md').write_text(line * 12, encoding='utf-8')
        with self.read_only():
            raw = self.guides.get_guide({'topic': 'environment', 'server': 'alpha',
                                         'verbose': True, 'max_lines': 200})
        value = json.loads(raw)
        self.assertLessEqual(len(raw), self.guides.MAX_CHARS + 1500)
        self.assertTrue(value['server_notes_available'])
        self.assertIsNotNone(value['next_line'])
        following = self.guide(topic='environment', server='alpha', verbose=True,
                               start_line=value['next_line'], max_lines=1)
        self.assertEqual(following['start_line'], value['next_line'])
        self.assertEqual(following['text'], line)
        self.assertTrue(value['text'])
        self.assertTrue(following['server_notes_available'])


if __name__ == '__main__':
    unittest.main()
