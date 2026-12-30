import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class InitConfigAndPluginExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-plugin-tests-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def test_init_config_creates_strict_perms_never_overwrites_and_checks(self):
        cfg_dir = self.base / 'remote-ws-cfg'
        env = {
            'PATH': os.environ.get('PATH', os.defpath),
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(cfg_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
        }
        # Run under permissive umask 0000 to verify script enforces 0700 / 0600 itself
        init_res = subprocess.run(
            ['bash', '-c', f'umask 0000 && bash "{ROOT / "scripts" / "init-config.sh"}"'],
            env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        self.assertEqual(stat.S_IMODE(cfg_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((cfg_dir / 'remote-ws.conf').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((cfg_dir / 'ssh_config').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((cfg_dir / 'servers.d' / '4090a.conf').stat().st_mode), 0o600)

        check_res = subprocess.run(
            ['bash', str(ROOT / 'scripts' / 'init-config.sh'), '--check'],
            env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(check_res.returncode, 0, check_res.stdout + check_res.stderr)
        self.assertIn('FORMAT_VERSION=3', check_res.stdout)
        self.assertIn('4090a', check_res.stdout)

        # Customize file and re-run init to verify zero overwrites
        custom = 'FORMAT_VERSION=3\nDEFAULT_SERVER=4090a\n# custom marker\n'
        (cfg_dir / 'remote-ws.conf').write_text(custom, encoding='utf-8')
        (cfg_dir / 'remote-ws.conf').chmod(0o600)
        second = subprocess.run(
            ['bash', str(ROOT / 'scripts' / 'init-config.sh')],
            env=env, text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual((cfg_dir / 'remote-ws.conf').read_text(encoding='utf-8'), custom)
        self.assertEqual(list(ROOT.rglob('__pycache__')), [])

    def test_export_plugin_profiles_hooks_and_verification(self):
        out_core = self.base / 'staging-core'
        res = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts' / 'export-plugin.py'),
             '--output', str(out_core)],
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        summary = json.loads(res.stdout)
        self.assertEqual(summary['name'], 'remote-ws')
        self.assertEqual(summary['version'], '0.22.0')
        self.assertEqual(summary['tools'], 14)
        self.assertTrue(summary['verified'])
        self.assertEqual(summary['eagerTools'], ['exec', 'file_query', 'workspace_write'])
        self.assertEqual(summary['keepaliveSec'], 300)
        self.assertFalse(summary['hookIncluded'])
        self.assertFalse((out_core / 'hooks.json').exists())
        self.assertTrue((out_core / 'skills' / 'remote-ws' / 'references' / 'setup.md').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'worker_pool.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'sources' / 'outline.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'shell_sessions.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'shell_tools.py').is_file())
        self.assertTrue((out_core / 'docs' / 'topics' / 'shell.md').is_file())
        self.assertTrue((out_core / 'mcp' / 'upload_worker.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'uploads.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'upload_state.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'upload_stream.py').is_file())
        self.assertTrue((out_core / 'mcp' / 'remote_ws' / 'sources' / 'upload.py').is_file())
        self.assertTrue((out_core / 'docs' / 'topics' / 'uploads.md').is_file())
        core_cfg = json.loads((out_core / 'mcp_config.json').read_text(encoding='utf-8'))['mcpServers']['ssh']
        self.assertEqual(core_cfg['env']['REMOTE_WS_KEEPALIVE_SEC'], '300')
        self.assertFalse((out_core / 'tests').exists())
        self.assertFalse((out_core / '.kimi-code').exists())
        self.assertFalse((out_core / 'scripts' / 'export-plugin.py').exists())

        out_lazy = self.base / 'staging-lazy'
        res_lazy = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts' / 'export-plugin.py'),
             '--output', str(out_lazy), '--tool-profile', 'lazy',
             '--no-wsl-gui', '--socket-scope', 'config', '--keepalive-sec', '0', '--include-hook'],
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(res_lazy.returncode, 0, res_lazy.stdout + res_lazy.stderr)
        mcp_cfg = json.loads((out_lazy / 'mcp_config.json').read_text(encoding='utf-8'))['mcpServers']['ssh']
        self.assertNotIn('tools', mcp_cfg)
        self.assertEqual(mcp_cfg['env'], {'REMOTE_WS_SOCKET_SCOPE': 'config'})
        self.assertTrue((out_lazy / 'hooks.json').is_file())
        hooks = json.loads((out_lazy / 'hooks.json').read_text(encoding='utf-8'))
        self.assertIs(hooks['remote-ws-keepalive']['enabled'], False)
        self.assertEqual(list(out_core.rglob('__pycache__')), [])
        self.assertEqual(list(out_lazy.rglob('__pycache__')), [])

        out_tpl = self.base / 'staging-tpl'
        res_tpl = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'scripts' / 'export-plugin.py'),
             '--output', str(out_tpl), '--with-project-template'],
            text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(res_tpl.returncode, 0, res_tpl.stdout + res_tpl.stderr)
        tpl_summary = json.loads(res_tpl.stdout)
        self.assertEqual(tpl_summary['templateFiles'], 5)
        tpl_root = out_tpl / 'template' / '.agents' / 'plugins' / 'remote-ws'
        tpl_cfg = json.loads((tpl_root / 'mcp_config.json').read_text(encoding='utf-8'))['mcpServers']['ssh']
        self.assertEqual(tpl_cfg['args'][-1], str(out_tpl.resolve() / 'mcp' / 'remote_ws_mcp.py'))
        self.assertIn('冷启动竞态', (tpl_root / 'rules' / 'AGENTS.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
