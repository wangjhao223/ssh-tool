import importlib
import ipaddress
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
EXAMPLES = ROOT / 'config' / 'examples'
ROOTS = {
    'CODE_ROOT': '/home/isolated-4090a/code',
    'DATA_ROOT': '/data/isolated-4090a',
    'CONDA_ROOT': '/opt/isolated-4090a/conda',
    'CONDA_INIT': '',
}
DOCUMENTATION_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '2001:db8::/32',
))
ADDRESS_RE = re.compile(
    r'(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])'
    r'|(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,}[0-9a-fA-F:.]*(?![\w:])'
)


class IndependentConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-independent-config-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf = self.config_dir / 'remote-ws.conf'
        self.ssh = self.config_dir / 'ssh_config'
        self.server_dir = self.config_dir / 'servers.d'
        self.server_dir.mkdir(mode=0o700)
        self.conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=4090a\n', encoding='utf-8')
        self.ssh.write_text(
            'Host srv-4090a\n  HostName 4090a.example.invalid\n'
            'Host srv-a100\n  HostName a100.example.invalid\n', encoding='utf-8')
        self.server_file('4090a', ROOTS)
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
            if name == 'remote_ws' or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.patch(mock.patch(target, side_effect=AssertionError('external access forbidden: ' + target)))
        self.config = importlib.import_module('remote_ws.config')
        self.assertEqual(Path(self.config.CONFIG_DIR), self.config_dir)
        self.assertEqual(Path(self.config.CONF_FILE), self.conf)
        self.assertEqual(Path(self.config.SSH_CONFIG), self.ssh)

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertEqual(list(self.base.rglob('*.pyc')), [])
        for name in ('home', 'state', 'downloads'):
            self.assertFalse((self.base / name).exists())

    def server_file(self, server, values):
        path = self.server_dir / (server + '.conf')
        text = ''.join(key + '=' + value + '\n' for key, value in values.items())
        path.write_text(text, encoding='utf-8')
        path.chmod(0o600)
        return path

    def install_examples(self):
        for relative in ('remote-ws.conf', 'ssh_config', 'servers.d/4090a.conf'):
            source = EXAMPLES / (relative + '.example')
            self.assertTrue(source.is_file(), str(source))
            target = self.config_dir / relative
            shutil.copyfile(source, target)
            target.chmod(0o600)

    def assert_roots(self, server, expected):
        self.assertEqual(self.config.effective_config(server), expected)
        context = self.config.resolve_context(server)
        self.assertEqual({key: context[key] for key in expected}, expected)
        return context

    def test_v3_examples_only_configure_4090a_and_keep_server_catalog(self):
        self.install_examples()
        self.assertEqual(self.config.read_config(), {'FORMAT_VERSION': '3', 'DEFAULT_SERVER': '4090a'})
        self.assertEqual(self.config.resolve_server(), '4090a')
        self.assertEqual(set(self.config.configured_servers()), {'4090a', 'a100'})
        self.assertEqual({path.name for path in (EXAMPLES / 'servers.d').glob('*.example')},
                         {'4090a.conf.example'})
        expected = {
            'CODE_ROOT': '/home/REPLACE_WITH_REMOTE_USER',
            'DATA_ROOT': '/data/REPLACE_WITH_REMOTE_USER',
            'CONDA_ROOT': '/home/REPLACE_WITH_REMOTE_USER/miniconda3',
            'CONDA_INIT': '',
        }
        self.assert_roots('4090a', expected)
        self.assert_roots('srv-4090a', expected)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('a100')

    def test_examples_use_only_placeholder_addresses_and_accounts(self):
        files = sorted(path for path in EXAMPLES.rglob('*') if path.is_file())
        self.assertTrue(files)
        for path in EXAMPLES.rglob('*'):
            self.assertFalse(path.is_symlink(), str(path))
        for path in files:
            with self.subTest(example=str(path.relative_to(EXAMPLES))):
                text = path.read_text(encoding='utf-8')
                for match in ADDRESS_RE.finditer(text):
                    try:
                        address = ipaddress.ip_address(match.group())
                    except ValueError:
                        continue
                    self.assertTrue(any(address.version == network.version and address in network
                                        for network in DOCUMENTATION_NETWORKS), str(address))
        ssh = (EXAMPLES / 'ssh_config.example').read_text(encoding='utf-8')
        hosts = []
        for line in ssh.splitlines():
            parts = line.split()
            if not parts or parts[0].startswith('#'):
                continue
            key = parts[0].lower()
            self.assertIn(key, {'host', 'hostname', 'user', 'port'})
            self.assertEqual(len(parts), 2)
            if key == 'host':
                hosts.append(parts[1])
            elif key == 'hostname':
                self.assertTrue(parts[1].endswith('.invalid'))
            elif key == 'user':
                self.assertEqual(parts[1], 'REPLACE_WITH_REMOTE_USER')
        self.assertEqual(set(hosts), {'srv-4090a', 'srv-a100'})

    def test_v3_server_roots_and_conda_are_independent(self):
        other = {
            'CODE_ROOT': '/srv/a100/code', 'DATA_ROOT': '/srv/a100/data',
            'CONDA_ROOT': '/opt/a100/conda', 'CONDA_INIT': '/opt/a100/init.sh',
        }
        self.server_file('a100', other)
        self.assert_roots('4090a', ROOTS)
        self.assert_roots('a100', other)
        self.server_file('a100', dict(other, DATA_ROOT='/srv/a100/changed'))
        self.assert_roots('4090a', ROOTS)

    def test_v3_missing_server_configuration_never_inherits(self):
        self.assertEqual(self.config.resolve_server('a100'), 'a100')
        for resolver in (self.config.effective_config, self.config.resolve_context):
            with self.subTest(resolver=resolver.__name__), self.assertRaises(self.config.LoginError):
                resolver('a100')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': 'a100'}):
            with self.assertRaises(self.config.LoginError):
                self.config.resolve_context()
        self.assert_roots('4090a', ROOTS)

    def test_v3_empty_or_partial_roots_never_use_builtin_defaults(self):
        for values in ({}, {'CONDA_INIT': ''}, *(
                {key: value for key, value in ROOTS.items() if key != missing}
                for missing in ROOTS)):
            with self.subTest(values=values):
                self.server_file('a100', values)
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context('a100')
        self.assert_roots('4090a', ROOTS)

    def test_v3_rejects_shared_roots_and_conda_instead_of_inheriting(self):
        original = self.conf.read_text(encoding='utf-8')
        for key, value in ROOTS.items():
            with self.subTest(key=key):
                self.conf.write_text(original + key + '=' + value + '\n', encoding='utf-8')
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context()

    def test_v3_only_reads_selected_server_configuration(self):
        bad = self.server_file('a100', ROOTS)
        bad.write_bytes(b'\xff')
        with mock.patch.object(self.config, '_read_text', wraps=self.config._read_text) as read:
            self.assert_roots('4090a', ROOTS)
        server_reads = {Path(call.args[0]) for call in read.call_args_list
                        if self.server_dir in Path(call.args[0]).parents}
        self.assertEqual(server_reads, {self.server_dir / '4090a.conf'})
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context('a100')

    def test_v3_project_environment_cannot_expand_roots(self):
        with mock.patch.dict(os.environ, {
            'REMOTE_WS_CODE_ROOT': '/etc', 'REMOTE_WS_DATA_ROOT': '/etc',
            'REMOTE_WS_CONDA_ROOT': '/etc', 'REMOTE_WS_CONDA_INIT': '/etc/init',
            'CODE_ROOT': '/etc', 'DATA_ROOT': '/etc', 'REMOTE_WS_PROJECT': 'project',
        }):
            context = self.assert_roots('4090a', ROOTS)
        self.assertEqual(context['PROJECT'], 'project')
        self.assertEqual(self.config.trusted_roots(context),
                         [ROOTS['CODE_ROOT'], ROOTS['DATA_ROOT'], '/tmp', '/var/tmp', '/dev/shm'])

    def test_v3_invalid_paths_and_server_keys_remain_rejected(self):
        for key in ROOTS:
            for value in ('/', 'relative', '~/root', '/home/../other', '/home/root/', '//home/root'):
                with self.subTest(key=key, value=value):
                    self.server_file('4090a', dict(ROOTS, **{key: value}))
                    with self.assertRaises(self.config.LoginError):
                        self.config.resolve_context()
        path = self.server_file('4090a', ROOTS)
        original = path.read_text(encoding='utf-8')
        for extra in ('DEFAULT_SERVER=a100\n', 'FORMAT_VERSION=3\n', 'UNKNOWN=x\n',
                      'CONDA_INIT_4090A=/opt/legacy\n', 'CODE_ROOT=/duplicate\n', 'broken line\n'):
            with self.subTest(extra=extra):
                path.write_text(original + extra, encoding='utf-8')
                with self.assertRaises(self.config.LoginError):
                    self.config.resolve_context()

    def test_v3_server_file_safety_is_not_weakened(self):
        path = self.server_dir / '4090a.conf'
        path.chmod(0o666)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()
        self.assertEqual(path.stat().st_mode & 0o777, 0o666)
        path.chmod(0o600)
        target = self.base / 'server-target'
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()
        path.unlink()
        path.mkdir()
        with self.assertRaises(self.config.LoginError):
            self.config.resolve_context()

    def test_v1_implicit_and_explicit_versions_ignore_independent_server_files(self):
        self.server_file('4090a', {'UNKNOWN': 'bad'})
        legacy = (
            'DEFAULT_SERVER=4090a\nCODE_ROOT=/home/legacy\nDATA_ROOT=/data/legacy\n'
            'CONDA_ROOT=/opt/legacy/conda\nCONDA_INIT_A100=/opt/legacy/init.sh\n')
        roots = {'CODE_ROOT': '/home/legacy', 'DATA_ROOT': '/data/legacy',
                 'CONDA_ROOT': '/opt/legacy/conda'}
        for prefix in ('', 'FORMAT_VERSION=1\n'):
            with self.subTest(prefix=prefix):
                self.conf.write_text(prefix + legacy, encoding='utf-8')
                self.assert_roots('4090a', dict(roots, CONDA_INIT=''))
                self.assert_roots('a100', dict(roots, CONDA_INIT='/opt/legacy/init.sh'))

    def test_v2_shared_roots_and_partial_overrides_remain_compatible(self):
        self.conf.write_text(
            'FORMAT_VERSION=2\nDEFAULT_SERVER=4090a\n'
            'CODE_ROOT=/home/shared\nDATA_ROOT=/data/shared\n'
            'CONDA_ROOT=/opt/shared/conda\nCONDA_INIT=/opt/shared/init.sh\n', encoding='utf-8')
        self.server_file('4090a', {'CONDA_INIT': ''})
        roots = {'CODE_ROOT': '/home/shared', 'DATA_ROOT': '/data/shared',
                 'CONDA_ROOT': '/opt/shared/conda'}
        self.assert_roots('4090a', dict(roots, CONDA_INIT=''))
        self.assert_roots('a100', dict(roots, CONDA_INIT='/opt/shared/init.sh'))
        self.server_file('a100', {'DATA_ROOT': '/data/a100'})
        self.assert_roots('a100', dict(roots, DATA_ROOT='/data/a100', CONDA_INIT='/opt/shared/init.sh'))


if __name__ == '__main__':
    unittest.main()
