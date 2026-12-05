import importlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock


MCP = Path(__file__).resolve().parents[1] / 'mcp'


class ServerConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-server-config-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf = self.config_dir / 'remote-ws.conf'
        self.ssh = self.config_dir / 'ssh_config'
        self.ssh.write_text(
            'Host srv-default srv-environment srv-explicit\n'
            'Host srv-GPU.a srv-gpu.a\n'
            'Host srv-not* !srv-negated bare-name\n', encoding='utf-8')
        self.v1 = (
            'DEFAULT_SERVER=default\nCODE_ROOT=/home/shared\n'
            'DATA_ROOT=/data/shared\nCONDA_ROOT=/home/shared/conda\n'
            'CONDA_INIT_DEFAULT=/opt/default-init\n'
            'CONDA_INIT_GPU.A=/opt/gpu-init\n'
        )
        self.v2 = (
            'FORMAT_VERSION=2\nDEFAULT_SERVER=default\n'
            'CODE_ROOT=/home/shared\nDATA_ROOT=/data/shared\n'
            'CONDA_ROOT=/home/shared/conda\nCONDA_INIT=/opt/shared-init\n'
        )
        self.conf.write_text(self.v1, encoding='utf-8')
        self.patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name == 'remote_ws' or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.patch(mock.patch('socket.socket', side_effect=AssertionError('network forbidden')))
        self.patch(mock.patch('socket.create_connection', side_effect=AssertionError('network forbidden')))
        self.patch(mock.patch('subprocess.run', side_effect=AssertionError('subprocess forbidden')))
        self.patch(mock.patch('subprocess.Popen', side_effect=AssertionError('subprocess forbidden')))
        self.config = importlib.import_module('remote_ws.config')

    def patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'home').exists())
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'downloads').exists())

    def server_file(self, server='default', text='', mode=0o644):
        directory = self.config_dir / 'servers.d'
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / (server + '.conf')
        path.write_text(text, encoding='utf-8')
        path.chmod(mode)
        return path

    def use_v2(self):
        self.conf.write_text(self.v2, encoding='utf-8')

    def test_v1_public_interface_and_raw_dictionary(self):
        expected = {
            'DEFAULT_SERVER': 'default', 'CODE_ROOT': '/home/shared',
            'DATA_ROOT': '/data/shared', 'CONDA_ROOT': '/home/shared/conda',
            'CONDA_INIT_DEFAULT': '/opt/default-init', 'CONDA_INIT_GPU.A': '/opt/gpu-init',
        }
        self.assertEqual(self.config.read_config(), expected)
        for name in ('user_path', 'ensure_user_dir', 'check_config_dir', 'read_config',
                     'configured_servers', 'configured_project', 'resolve_server', 'server_arg_desc'):
            self.assertTrue(callable(getattr(self.config, name)))
        self.assertEqual(set(self.config.configured_servers()),
                         {'default', 'environment', 'explicit', 'GPU.a', 'gpu.a'})
        self.assertIn('srv-', self.config.server_arg_desc())
        self.assertNotIn('default', self.config.server_arg_desc())
        self.assertIn('项目/共享配置', self.config.server_arg_desc())
        self.assertEqual(self.config.check_config_dir(), str(self.config_dir))

    def test_v1_legacy_quotes_empty_values_and_ignored_lines(self):
        self.conf.write_text(
            '# comment\nignored legacy line\nDEFAULT_SERVER="srv-default"\n'
            "CODE_ROOT='/home/quoted root'\nDATA_ROOT=\nCONDA_ROOT=\nCONDA_INIT_DEFAULT=\n",
            encoding='utf-8')
        raw = self.config.read_config()
        self.assertEqual(raw['DATA_ROOT'], '')
        self.assertEqual(raw['DEFAULT_SERVER'], 'srv-default')
        context = self.config.resolve_context()
        self.assertEqual(context['SERVER'], 'default')
        self.assertEqual(context['CODE_ROOT'], '/home/quoted root')
        self.assertEqual(context['DATA_ROOT'], '/data/wjh')
        self.assertEqual(context['CONDA_ROOT'], '/home/wjh/miniconda3')
        self.assertEqual(context['CONDA_INIT'], '')

    def test_v1_global_roots_and_uppercase_init_ignore_server_files(self):
        self.server_file('GPU.a', 'BROKEN=value\n', mode=0o666)
        first = self.config.effective_config('srv-GPU.a')
        second = self.config.effective_config('gpu.a')
        self.assertEqual(first, second)
        self.assertEqual(first, {
            'CODE_ROOT': '/home/shared', 'DATA_ROOT': '/data/shared',
            'CONDA_ROOT': '/home/shared/conda', 'CONDA_INIT': '/opt/gpu-init',
        })
        self.assertEqual(self.config.effective_config('environment')['CONDA_INIT'], '')

    def test_explicit_v1_version_is_supported(self):
        self.conf.write_text('FORMAT_VERSION=1\n' + self.v1, encoding='utf-8')
        self.assertEqual(self.config.resolve_context()['CONDA_INIT'], '/opt/default-init')

    def test_four_layers_defaults_shared_server_and_project(self):
        self.conf.write_text('FORMAT_VERSION=2\nDEFAULT_SERVER=default\n', encoding='utf-8')
        self.assertEqual(self.config.effective_config('default'), {
            'CODE_ROOT': '/home/wjh', 'DATA_ROOT': '/data/wjh',
            'CONDA_ROOT': '/home/wjh/miniconda3', 'CONDA_INIT': '',
        })
        self.use_v2()
        shared = self.config.effective_config('default')
        self.assertEqual(shared['CODE_ROOT'], '/home/shared')
        self.assertEqual(shared['CONDA_INIT'], '/opt/shared-init')
        self.server_file(text='CODE_ROOT=/home/server\nCONDA_INIT=\n')
        with mock.patch.dict(os.environ, {
            'REMOTE_WS_PROJECT': 'environment-project', 'REMOTE_WS_CODE_ROOT': '/',
            'REMOTE_WS_DATA_ROOT': '/', 'REMOTE_WS_CONDA_ROOT': '/etc',
            'REMOTE_WS_CONDA_INIT': '/etc/init', 'CODE_ROOT': '/', 'DATA_ROOT': '/',
        }):
            context = self.config.resolve_context(project='explicit-project')
        self.assertEqual(context, {
            'SERVER': 'default', 'PROJECT': 'explicit-project',
            'SERVER_SOURCE': 'DEFAULT_SERVER', 'PROJECT_SOURCE': 'explicit',
            'CODE_ROOT': '/home/server', 'DATA_ROOT': '/data/shared',
            'CONDA_ROOT': '/home/shared/conda', 'CONDA_INIT': '',
        })
        self.assertEqual(self.config.trusted_roots(context),
                         ['/home/server', '/data/shared', '/tmp', '/var/tmp', '/dev/shm'])
        self.assertEqual(self.config.effective_config('environment'), shared)

    def test_server_and_project_sources_and_precedence(self):
        context = self.config.resolve_context()
        self.assertEqual((context['SERVER_SOURCE'], context['PROJECT'], context['PROJECT_SOURCE']),
                         ('DEFAULT_SERVER', None, None))
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'srv-environment',
                                         'REMOTE_WS_PROJECT': 'env-project'}):
            context = self.config.resolve_context()
            self.assertEqual((context['SERVER'], context['SERVER_SOURCE']),
                             ('environment', 'REMOTE_WS_SERVER'))
            self.assertEqual((context['PROJECT'], context['PROJECT_SOURCE']),
                             ('env-project', 'REMOTE_WS_PROJECT'))
            context = self.config.resolve_context('srv-explicit', 'chosen-project')
            self.assertEqual((context['SERVER'], context['SERVER_SOURCE']), ('explicit', 'explicit'))
            self.assertEqual((context['PROJECT'], context['PROJECT_SOURCE']), ('chosen-project', 'explicit'))
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'unknown', 'REMOTE_WS_PROJECT': '../bad'}):
            self.assertEqual(self.config.resolve_context('explicit', 'good')['PROJECT'], 'good')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': '', 'REMOTE_WS_PROJECT': '   '}):
            self.assertIsNone(self.config.resolve_context()['PROJECT_SOURCE'])
            self.assertEqual(self.config.resolve_server(''), 'default')

    def test_invalid_selectors_and_unregistered_servers(self):
        for server in ('unknown', '../default', 'DEFAULT', 'not*', 123):
            with self.subTest(server=server), self.assertRaises(self.config.LoginError):
                self.config.resolve_context(server)
        for project in ('', '../bad', 'a' * 65, 12, 'a/b'):
            with self.subTest(project=project), self.assertRaises(self.config.LoginError):
                self.config.resolve_context(project=project)
        with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': '../bad'}):
            with self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
        self.conf.write_text('DEFAULT_SERVER=\n', encoding='utf-8')
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()
        self.assertEqual(self.config.resolve_context('explicit')['SERVER'], 'explicit')

    def test_v2_all_server_overrides_and_exact_case_filename(self):
        self.use_v2()
        self.server_file('GPU.a', 'CODE_ROOT=/home/upper\nDATA_ROOT=/data/upper\n'
                         'CONDA_ROOT=/opt/upper\nCONDA_INIT=/opt/upper-init\n')
        self.server_file('gpu.a', 'CODE_ROOT=/home/lower\n')
        upper = self.config.resolve_context('srv-GPU.a')
        self.assertEqual(upper['CODE_ROOT'], '/home/upper')
        self.assertEqual(upper['DATA_ROOT'], '/data/upper')
        self.assertEqual(upper['CONDA_ROOT'], '/opt/upper')
        self.assertEqual(upper['CONDA_INIT'], '/opt/upper-init')
        self.assertEqual(self.config.resolve_context('gpu.a')['CODE_ROOT'], '/home/lower')

    def test_v2_missing_or_empty_server_file_inherits(self):
        self.use_v2()
        expected = self.config.effective_config('default')
        self.server_file(text='# empty overlay\n')
        self.assertEqual(self.config.effective_config('default'), expected)
        self.server_file(text='DATA_ROOT=/data/default\n')
        changed = self.config.effective_config('default')
        self.assertEqual(changed, dict(expected, DATA_ROOT='/data/default'))

    def test_unselected_bad_files_do_not_affect_current_server(self):
        self.use_v2()
        bad = self.server_file('environment', 'CODE_ROOT=\n')
        bad.write_bytes(b'\xff')
        self.server_file('unknown', 'UNKNOWN=bad\n', mode=0o666)
        self.assertEqual(self.config.resolve_context()['CODE_ROOT'], '/home/shared')
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('environment')

    def test_v3_shared_file_only_contains_version_and_selector(self):
        shared = 'FORMAT_VERSION=3\nDEFAULT_SERVER=default\n'
        self.conf.write_text(shared, encoding='utf-8')
        self.assertEqual(self.config.read_config(), {'FORMAT_VERSION': '3', 'DEFAULT_SERVER': 'default'})
        for key in ('CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT', 'CONDA_INIT',
                    'CONDA_INIT_DEFAULT', 'UNKNOWN'):
            with self.subTest(key=key):
                self.conf.write_text(shared + key + '=/opt/not-shared\n', encoding='utf-8')
                with self.assertRaisesRegex(self.config.LoginError, '未知配置项'):
                    self.config.resolve_context(allow_unconfigured=True)
        self.conf.write_text(shared + 'broken line\n', encoding='utf-8')
        with self.assertRaisesRegex(self.config.LoginError, '配置格式错误'):
            self.config.resolve_context(allow_unconfigured=True)

    def test_v3_complete_selected_file_has_no_defaults_or_environment_overrides(self):
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=default\n', encoding='utf-8')
        expected = {'CODE_ROOT': '/home/independent', 'DATA_ROOT': '/data/independent',
                    'CONDA_ROOT': '/opt/independent', 'CONDA_INIT': ''}
        self.server_file(text=''.join(key + '=' + value + '\n' for key, value in expected.items()))
        with mock.patch.dict(os.environ, {'REMOTE_WS_CODE_ROOT': '/etc',
                                         'REMOTE_WS_DATA_ROOT': '/etc',
                                         'REMOTE_WS_CONDA_ROOT': '/etc',
                                         'REMOTE_WS_CONDA_INIT': '/etc/init'}), \
                mock.patch.object(self.config, 'DEFAULT_ROOTS', {'CODE_ROOT': '/never/default'}):
            self.assertEqual(self.config.effective_config('default'), expected)
            context = self.config.resolve_context(project='chosen')
            self.assertEqual(context, dict(expected, SERVER='default', PROJECT='chosen',
                                          SERVER_SOURCE='DEFAULT_SERVER', PROJECT_SOURCE='explicit',
                                          CONFIGURED=True))
            self.assertEqual(self.config.resolve_context(project='chosen', allow_unconfigured=True), context)
            self.assertEqual(self.config.trusted_roots(context),
                             ['/home/independent', '/data/independent', '/tmp', '/var/tmp', '/dev/shm'])
        self.server_file(text=''.join(key + '=' + value + '\n' for key, value in
                                     dict(expected, CONDA_INIT='/opt/independent/init').items()))
        self.assertEqual(self.config.effective_config('default')['CONDA_INIT'], '/opt/independent/init')

    def test_v3_missing_file_and_each_required_field_are_unconfigured(self):
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=default\n', encoding='utf-8')
        fields = {'CODE_ROOT': '/home/independent', 'DATA_ROOT': '/data/independent',
                  'CONDA_ROOT': '/opt/independent', 'CONDA_INIT': ''}
        fixtures = [None, '', *[''.join(key + '=' + value + '\n' for key, value in fields.items()
                                       if key != missing) for missing in fields]]
        for contents in fixtures:
            with self.subTest(contents=contents):
                if contents is not None:
                    self.server_file(text=contents)
                with self.assertRaisesRegex(self.config.LoginError, '未配置'):
                    self.config.resolve_context()
                with self.assertRaisesRegex(self.config.LoginError, '未配置'):
                    self.config.effective_config('default')
                with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'srv-default',
                                                 'REMOTE_WS_PROJECT': 'env-project'}):
                    context = self.config.resolve_context(allow_unconfigured=True)
                self.assertEqual(context, dict(SERVER='default', PROJECT='env-project',
                                              SERVER_SOURCE='REMOTE_WS_SERVER',
                                              PROJECT_SOURCE='REMOTE_WS_PROJECT', CONFIGURED=False,
                                              **{key: None for key in fields}))
                with self.assertRaises(self.config.LoginError):
                    self.config.trusted_roots(context)

    def test_v3_only_reads_the_selected_server_and_never_inherits_other_servers(self):
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=default\n', encoding='utf-8')
        self.server_file(text='CODE_ROOT=/home/independent\nDATA_ROOT=/data/independent\n'
                              'CONDA_ROOT=/opt/independent\nCONDA_INIT=\n')
        bad = self.server_file('GPU.a', 'UNKNOWN=bad\n', mode=0o666)
        bad.write_bytes(b'\xff')
        read = self.config._read_text
        with mock.patch.object(self.config, '_read_text', wraps=read) as reader:
            self.assertTrue(self.config.resolve_context()['CONFIGURED'])
        server_reads = [call.args[0] for call in reader.call_args_list if '/servers.d/' in call.args[0]]
        self.assertEqual(server_reads, [str(self.config_dir / 'servers.d/default.conf')])
        context = self.config.resolve_context('environment', 'chosen', allow_unconfigured=True)
        self.assertEqual((context['SERVER'], context['PROJECT'], context['SERVER_SOURCE'],
                          context['PROJECT_SOURCE'], context['CONFIGURED']),
                         ('environment', 'chosen', 'explicit', 'explicit', False))
        self.assertIsNone(context['CODE_ROOT'])
        with self.assertRaisesRegex(self.config.LoginError, '未配置'):
            self.config.effective_config('environment')
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('GPU.a', allow_unconfigured=True)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('unknown', allow_unconfigured=True)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(project='../bad', allow_unconfigured=True)

    def test_v3_unconfigured_mode_does_not_suppress_validation_or_safety_errors(self):
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=default\n', encoding='utf-8')
        valid = ('CODE_ROOT=/home/independent\nDATA_ROOT=/data/independent\n'
                 'CONDA_ROOT=/opt/independent\nCONDA_INIT=\n')
        for contents in ('UNKNOWN=value\n', 'broken line\n', valid + 'CODE_ROOT=/home/duplicate\n',
                         *[valid.replace(key + '=' + value, key + '=' + invalid)
                           for key, value in (('CODE_ROOT', '/home/independent'),
                                              ('DATA_ROOT', '/data/independent'),
                                              ('CONDA_ROOT', '/opt/independent'), ('CONDA_INIT', ''))
                           for invalid in (['relative', '/', '//bad/root', '/bad/../root']
                                           + ([] if key == 'CONDA_INIT' else ['']))]):
            with self.subTest(contents=contents):
                self.server_file(text=contents)
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context(allow_unconfigured=True)
        path = self.server_file(text=valid)
        for content in (b'\xff', b'#' * (self.config.MAX_CONFIG_BYTES + 1)):
            path.write_bytes(content)
            with self.assertRaises(self.config.LoginError):
                self.config.resolve_context(allow_unconfigured=True)
        path.write_text(valid, encoding='utf-8')
        path.chmod(0o666)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)
        path.chmod(0o600)
        fstat = os.fstat
        inode = path.stat().st_ino

        def wrong_owner(descriptor):
            info = fstat(descriptor)
            if info.st_ino == inode:
                fields = list(info)
                fields[4] = os.getuid() + 1
                return os.stat_result(fields)
            return info

        with mock.patch.object(self.config.os, 'fstat', side_effect=wrong_owner):
            with self.assertRaises(self.config.LoginError):
                self.config.resolve_context(allow_unconfigured=True)
        path.unlink()
        path.symlink_to(self.base / 'missing-target')
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)
        path.unlink()
        os.mkfifo(path, mode=0o600)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)
        path.unlink()
        path.mkdir()
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)
        path.rmdir()
        path.parent.chmod(0o777)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)
        path.parent.chmod(0o700)
        target = self.base / 'server-target'
        path.parent.rename(target)
        (self.config_dir / 'servers.d').symlink_to(target, target_is_directory=True)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context(allow_unconfigured=True)

    def test_versions_are_explicit_and_never_fall_back(self):
        for contents in (
            'FORMAT_VERSION=4\n' + self.v1,
            'FORMAT_VERSION=\n' + self.v1,
            self.v2 + 'FORMAT_VERSION=1\n',
            self.v2 + 'CONDA_INIT_DEFAULT=/opt/legacy\n',
            self.v2.replace('FORMAT_VERSION=2\n', ''),
            self.v2 + 'broken new-format line\n',
            self.v2 + 'UNKNOWN=1\n',
            self.v1 + 'CONDA_INIT=/opt/new\n',
        ):
            with self.subTest(contents=contents):
                self.conf.write_text(contents, encoding='utf-8')
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context('explicit')

    def test_v2_overlay_allowed_keys_duplicates_and_syntax(self):
        self.use_v2()
        for contents in ('DEFAULT_SERVER=explicit\n', 'FORMAT_VERSION=2\n',
                         'CONDA_INIT_DEFAULT=/opt/legacy\n', 'UNKNOWN=x\n',
                         'CODE_ROOT=/home/a\nCODE_ROOT=/home/b\n', 'broken line\n'):
            with self.subTest(contents=contents):
                self.server_file(text=contents)
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context()

    def test_v2_rejects_empty_and_invalid_roots_in_both_layers(self):
        for key in ('CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT'):
            for value in ('', '/', 'relative', '~/root', '/home/../other', '/home/root/', '//home/root', '/bad\x00root'):
                with self.subTest(key=key, value=value):
                    self.conf.write_text('FORMAT_VERSION=2\nDEFAULT_SERVER=default\n'
                                         + key + '=' + value + '\n', encoding='utf-8')
                    with self.assertRaises(self.config.LoginError):
                        self.config.resolve_context()
                    self.use_v2()
                    self.server_file(text=key + '=' + value + '\n')
                    with self.assertRaises(self.config.LoginError):
                        self.config.resolve_context()
        self.server_file(text='')

    def test_conda_init_empty_clears_but_invalid_path_is_rejected(self):
        self.use_v2()
        for contents in ('CONDA_INIT=relative\n', 'CONDA_INIT=/\n', 'CONDA_INIT=~/init\n'):
            self.server_file(text=contents)
            with self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
        self.server_file(text='CONDA_INIT=""\n')
        self.assertEqual(self.config.effective_config('default')['CONDA_INIT'], '')
        self.server_file(text='')
        self.conf.write_text(self.v2.replace('CONDA_INIT=/opt/shared-init', 'CONDA_INIT='), encoding='utf-8')
        self.assertEqual(self.config.effective_config('default')['CONDA_INIT'], '')

    def test_values_are_literal_without_interpolation_or_shell_expansion(self):
        self.use_v2()
        literal = '/home/$USER/${HOME}/$(never-run)/`never-run`/%(root)s'
        self.server_file(text='CODE_ROOT="' + literal + '"\n')
        self.assertEqual(self.config.resolve_context()['CODE_ROOT'], literal)
        self.assertEqual(self.config.trusted_roots(self.config.resolve_context())[0], literal)

    def test_trusted_roots_reject_invalid_context_and_exclude_conda_project(self):
        context = self.config.resolve_context(project='project')
        self.assertNotIn(context['CONDA_ROOT'], self.config.trusted_roots(context))
        self.assertNotIn('/home/shared/project', self.config.trusted_roots(context))
        for value in ('/', '', '/home/../etc', 12):
            with self.subTest(value=value), self.assertRaises(self.config.LoginError):
                self.config.trusted_roots(dict(context, CODE_ROOT=value))

    def test_utf8_and_size_limits_apply_to_shared_server_and_ssh_files(self):
        self.use_v2()
        overlay = self.server_file(text='')
        for path in (self.conf, overlay, self.ssh):
            original = path.read_bytes()
            for invalid in (b'\xff', b'#' * (self.config.MAX_CONFIG_BYTES + 1)):
                with self.subTest(path=path.name, invalid=invalid[:8]):
                    path.write_bytes(invalid)
                    with self.assertRaises(self.config.LoginError):
                        self.config.resolve_context()
            path.write_bytes(original)
        overlay.write_bytes(b'#' * self.config.MAX_CONFIG_BYTES)
        self.assertEqual(self.config.resolve_context()['CODE_ROOT'], '/home/shared')

    def test_file_modes_allow_readable_but_reject_group_or_world_writable(self):
        self.use_v2()
        overlay = self.server_file(text='')
        for path in (self.conf, overlay, self.ssh):
            for mode in (0o600, 0o640, 0o644):
                path.chmod(mode)
                self.config.resolve_context()
            for mode in (0o620, 0o602, 0o666):
                with self.subTest(path=path.name, mode=oct(mode)):
                    path.chmod(mode)
                    with self.assertRaises(self.config.LoginError):
                        self.config.resolve_context()
                    self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
            path.chmod(0o644)

    def test_wrong_file_owners_are_rejected_without_chown(self):
        self.use_v2()
        overlay = self.server_file(text='')
        fstat = os.fstat
        for path in (self.conf, overlay, self.ssh):
            inode = path.stat().st_ino

            def wrong_owner(descriptor):
                info = fstat(descriptor)
                if info.st_ino == inode:
                    fields = list(info)
                    fields[4] = os.getuid() + 1
                    return os.stat_result(fields)
                return info

            with self.subTest(path=path.name), mock.patch.object(self.config.os, 'fstat', side_effect=wrong_owner):
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context()

    def test_symlink_and_nonregular_files_are_rejected_without_blocking(self):
        self.use_v2()
        overlay = self.server_file(text='')
        for path in (self.conf, overlay, self.ssh):
            original = path.read_bytes()
            target = self.base / 'symlink-target'
            target.write_bytes(original)
            path.unlink()
            path.symlink_to(target)
            with self.subTest(path=path.name, kind='symlink'), self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
            path.unlink()
            path.mkdir()
            with self.subTest(path=path.name, kind='directory'), self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
            path.rmdir()
            os.mkfifo(path, mode=0o600)
            with self.subTest(path=path.name, kind='fifo'), self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
            path.unlink()
            path.write_bytes(original)

    def test_servers_directory_safety(self):
        self.use_v2()
        path = self.server_file(text='')
        directory = path.parent
        directory.chmod(0o777)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o777)
        directory.chmod(0o700)
        target = self.base / 'server-target'
        directory.rename(target)
        directory.symlink_to(target, target_is_directory=True)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()

    def test_missing_shared_file_is_not_optional(self):
        self.conf.unlink()
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('explicit')

    def test_symlink_ancestor_of_configuration_is_rejected(self):
        alias = self.base / 'config-alias'
        alias.symlink_to(self.config_dir, target_is_directory=True)
        with mock.patch.object(self.config, 'CONFIG_DIR', str(alias)), \
                mock.patch.object(self.config, 'CONF_FILE', str(alias / 'remote-ws.conf')):
            with self.assertRaises(self.config.LoginError):
                self.config.read_config()


if __name__ == '__main__':
    unittest.main()
