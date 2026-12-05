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
DOCUMENTATION_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    '192.0.2.0/24', '198.51.100.0/24', '203.0.113.0/24', '2001:db8::/32',
))
ADDRESS_RE = re.compile(
    r'(?<![\w.:])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])'
    r'|(?<![\w:])(?:[0-9a-fA-F]{0,4}:){2,}[0-9a-fA-F:.]*(?![\w:])'
)


class ConfigExamplesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-config-examples-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf = self.config_dir / 'remote-ws.conf'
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
        self.patch(mock.patch('socket.socket', side_effect=AssertionError('network forbidden')))
        self.patch(mock.patch('socket.create_connection', side_effect=AssertionError('network forbidden')))
        self.patch(mock.patch('subprocess.run', side_effect=AssertionError('subprocess forbidden')))
        self.patch(mock.patch('subprocess.Popen', side_effect=AssertionError('subprocess forbidden')))
        self.config = importlib.import_module('remote_ws.config')
        self.assertEqual(Path(self.config.CONFIG_DIR), self.config_dir)
        self.assertEqual(Path(self.config.CONF_FILE), self.conf)

    def patch(self, patcher):
        result = patcher.start()
        self.addCleanup(patcher.stop)
        return result

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        for name in ('home', 'state', 'downloads'):
            self.assertFalse((self.base / name).exists())

    def example_files(self):
        self.assertTrue(EXAMPLES.is_dir(), 'config/examples must contain distributable examples')
        files = sorted(path for path in EXAMPLES.rglob('*') if path.is_file())
        self.assertTrue(files, 'config/examples must not be empty')
        for path in EXAMPLES.rglob('*'):
            self.assertFalse(path.is_symlink(), str(path))
        return files

    def assert_no_internal_addresses(self, text):
        for match in ADDRESS_RE.finditer(text):
            try:
                address = ipaddress.ip_address(match.group())
            except ValueError:
                continue
            if any(address.version == network.version and address in network
                   for network in DOCUMENTATION_NETWORKS):
                continue
            self.assertTrue(address.is_global,
                            'non-documentation internal address: ' + str(address))

    def install_examples(self):
        self.example_files()
        for relative in ('remote-ws.conf', 'ssh_config', 'servers.d/4090a.conf'):
            source = EXAMPLES / (relative + '.example')
            self.assertTrue(source.is_file(), str(source))
            target = self.config_dir / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        self.config_dir.chmod(0o700)

    def test_examples_do_not_contain_real_internal_addresses(self):
        for path in self.example_files():
            with self.subTest(example=str(path.relative_to(EXAMPLES))):
                self.assert_no_internal_addresses(path.read_text(encoding='utf-8'))

    def test_address_check_rejects_internal_ranges_and_allows_documentation(self):
        for address in ('10.23.45.67', '172.16.8.9', '192.168.4.5',
                        '100.64.1.2', '127.0.0.1', '169.254.1.2',
                        'fd00::1', 'fe80::1', '::1'):
            with self.subTest(address=address), self.assertRaises(AssertionError):
                self.assert_no_internal_addresses('HostName ' + address)
        for address in ('192.0.2.10', '198.51.100.20', '203.0.113.30',
                        '2001:db8::1', 'server.example.invalid'):
            with self.subTest(address=address):
                self.assert_no_internal_addresses('HostName ' + address)

    def test_v3_shared_example_only_selects_default_server(self):
        self.install_examples()
        self.assertEqual(self.config.read_config(), {
            'FORMAT_VERSION': '3', 'DEFAULT_SERVER': '4090a',
        })
        servers = self.config.configured_servers()
        self.assertIn('4090a', servers)
        self.assertIn('a100', servers)
        self.assertEqual(self.config.resolve_server(), '4090a')
        overlays = self.config_dir / 'servers.d'
        for path in overlays.glob('*.conf'):
            self.assertIn(path.stem, servers, 'example config must have an SSH alias')

    def test_4090a_example_has_complete_independent_configuration(self):
        self.install_examples()
        path = self.config_dir / 'servers.d' / '4090a.conf'
        entries = {}
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                self.assertIn('=', line)
                key, value = line.split('=', 1)
                key = key.strip()
                self.assertNotIn(key, entries)
                entries[key] = value.strip().strip('\"\'')
        self.assertEqual(set(entries),
                         {'CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT', 'CONDA_INIT'})
        effective = self.config.effective_config('4090a')
        self.assertEqual(effective, entries)
        self.assertEqual(self.config.effective_config('srv-4090a'), effective)
        context = self.config.resolve_context()
        self.assertEqual(context['SERVER'], '4090a')
        self.assertTrue(context['CONFIGURED'])
        self.assertEqual({key: context[key] for key in entries}, entries)

    def test_a100_catalog_entry_has_no_example_or_inherited_configuration(self):
        self.install_examples()
        self.assertFalse((EXAMPLES / 'servers.d' / 'a100.conf.example').exists())
        self.assertFalse((self.config_dir / 'servers.d' / 'a100.conf').exists())
        self.assertEqual(self.config.resolve_server('a100'), 'a100')
        for server in ('a100', 'srv-a100'):
            with self.subTest(server=server):
                with self.assertRaisesRegex(self.config.LoginError, '未配置'):
                    self.config.effective_config(server)
                with self.assertRaisesRegex(self.config.LoginError, '未配置'):
                    self.config.resolve_context(server)
        context = self.config.resolve_context('a100', allow_unconfigured=True)
        self.assertEqual(context['SERVER'], 'a100')
        self.assertFalse(context['CONFIGURED'])
        for key in ('CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT', 'CONDA_INIT'):
            self.assertIsNone(context[key])

    def test_legacy_v1_to_v2_migration_preserves_both_servers_effective_config(self):
        self.conf.write_text(
            'DEFAULT_SERVER=4090a\n'
            'CODE_ROOT=/home/wjh\n'
            'DATA_ROOT=/data/wjh\n'
            'CONDA_ROOT=/home/wjh/miniconda3\n'
            'CONDA_INIT_A100=/opt/acd\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-4090a\n  HostName gpu-4090a.example.invalid\n'
            'Host srv-a100\n  HostName gpu-a100.example.invalid\n', encoding='utf-8')
        roots = {
            'CODE_ROOT': '/home/wjh', 'DATA_ROOT': '/data/wjh',
            'CONDA_ROOT': '/home/wjh/miniconda3',
        }
        legacy = {server: self.config.effective_config(server)
                  for server in ('4090a', 'a100')}
        self.assertEqual(legacy, {
            '4090a': dict(roots, CONDA_INIT=''),
            'a100': dict(roots, CONDA_INIT='/opt/acd'),
        })
        self.assertEqual(self.config.resolve_server(), '4090a')
        self.conf.write_text(
            'FORMAT_VERSION=2\n'
            'DEFAULT_SERVER=4090a\n'
            'CODE_ROOT=/home/wjh\n'
            'DATA_ROOT=/data/wjh\n'
            'CONDA_ROOT=/home/wjh/miniconda3\n'
            'CONDA_INIT=\n', encoding='utf-8')
        overlays = self.config_dir / 'servers.d'
        overlays.mkdir(mode=0o700)
        (overlays / 'a100.conf').write_text('CONDA_INIT=/opt/acd\n', encoding='utf-8')
        self.assertFalse((overlays / '4090a.conf').exists())
        self.assertEqual(self.config.read_config()['FORMAT_VERSION'], '2')
        self.assertEqual(self.config.resolve_server(), '4090a')
        for server, expected in legacy.items():
            with self.subTest(server=server):
                self.assertEqual(self.config.effective_config(server), expected)
                self.assertEqual(self.config.effective_config('srv-' + server), expected)
                context = self.config.resolve_context(server)
                self.assertEqual({key: context[key] for key in expected}, expected)


if __name__ == '__main__':
    unittest.main()
