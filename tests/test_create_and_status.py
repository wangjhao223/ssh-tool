import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class WorkspaceCreateAndStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-create-status-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.outside = self.base / 'outside'
        for d in (self.code, self.data, self.outside):
            d.mkdir(mode=0o700)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        (self.config_dir / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-catalog\n  HostName catalog.invalid\n'
            'Host srv-broken\n  HostName broken.invalid\n', encoding='utf-8')
        servers = self.config_dir / 'servers.d'
        servers.mkdir(mode=0o700)
        (servers / 'alpha.conf').write_text(
            f'CODE_ROOT={self.code}\nDATA_ROOT={self.data}\n'
            f'CONDA_ROOT={self.base}/conda\nCONDA_INIT=\n', encoding='utf-8')
        (servers / 'broken.conf').write_text('CODE_ROOT=not-absolute\n', encoding='utf-8')
        for p in (self.config_dir / 'remote-ws.conf', self.config_dir / 'ssh_config',
                  servers / 'alpha.conf', servers / 'broken.conf'):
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
                        'guide_tools', 'project_tools', 'text_tools', 'remote_common', 'remote_ws') \
                    or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.entry = importlib.import_module('remote_ws_mcp')
        self.files = importlib.import_module('file_tools')
        self.transport = importlib.import_module('remote_ws.transport')
        self.conn = importlib.import_module('local_connection')

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def run_local_remote_json(self, server, payload, timeout=120, source=None):
        src = self.files.REMOTE_SOURCE if source is None else source
        proc = subprocess.run(
            [sys.executable, '-B', '-c', src],
            input=json.dumps(payload).encode('utf-8'),
            capture_output=True,
            timeout=10,
        )
        value = json.loads(proc.stdout.decode('utf-8'))
        if not value.get('ok'):
            raise self.files.FileToolError(value.get('error', 'failed'))
        value.pop('ok', None)
        return value

    def test_create_atomic_chain_to_edit_and_executable_mode(self):
        with mock.patch.object(self.files, 'remote_json', side_effect=self.run_local_remote_json):
            created = json.loads(self.files.workspace_write({
                'action': 'create',
                'path': 'demo/run.sh',
                'content': '#!/usr/bin/env bash\necho hi\n',
                'create_parents': True,
                'executable': True,
            }))
            target = self.code / 'demo' / 'run.sh'
            self.assertEqual(created['path'], str(target))
            expected_sha = hashlib.sha256(b'#!/usr/bin/env bash\necho hi\n').hexdigest()
            self.assertEqual(created['sha256'], expected_sha)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o755)

            edited = json.loads(self.files.workspace_write({
                'action': 'edit',
                'path': 'demo/run.sh',
                'expected_sha256': created['sha256'],
                'edits': [{'old_text': 'echo hi', 'new_text': 'echo ok'}],
            }))
            self.assertEqual(target.read_text(encoding='utf-8'), '#!/usr/bin/env bash\necho ok\n')
            self.assertEqual(edited['sha256'], hashlib.sha256(b'#!/usr/bin/env bash\necho ok\n').hexdigest())

    def test_create_rejects_overwrite_symlinks_missing_parents_and_bad_content(self):
        (self.code / 'existing.txt').write_text('keep\n', encoding='utf-8')
        os.symlink(str(self.outside / 'target.txt'), str(self.code / 'dangling.txt'))
        os.symlink('/etc', str(self.code / 'escape_dir'))
        os.symlink('/etc/remote-ws-nonexistent-escape', str(self.code / 'escape_dangling'))

        with mock.patch.object(self.files, 'remote_json', side_effect=self.run_local_remote_json):
            with self.assertRaisesRegex(self.files.FileToolError, '已存在'):
                self.files.workspace_write({'action': 'create', 'path': 'existing.txt', 'content': 'overwrite'})
            self.assertEqual((self.code / 'existing.txt').read_text(encoding='utf-8'), 'keep\n')

            with self.assertRaisesRegex(self.files.FileToolError, '已存在'):
                self.files.workspace_write({'action': 'create', 'path': 'dangling.txt', 'content': 'nope'})
            self.assertFalse((self.outside / 'target.txt').exists())

            with self.assertRaisesRegex(self.files.FileToolError, '越界'):
                self.files.workspace_write({
                    'action': 'create', 'path': 'escape_dir/sub/pwn.txt',
                    'content': 'nope', 'create_parents': True,
                })

            with self.assertRaises(self.files.FileToolError):
                self.files.workspace_write({
                    'action': 'create', 'path': 'escape_dangling/sub/pwn.txt',
                    'content': 'nope', 'create_parents': True,
                })

            with self.assertRaises(self.files.FileToolError):
                self.files.workspace_write({'action': 'create', 'path': 'missing_dir/a.txt', 'content': 'hi'})

            with self.assertRaisesRegex(self.files.FileToolError, '空字节|UTF-8'):
                self.files.workspace_write({'action': 'create', 'path': 'bin.txt', 'content': 'a\x00b'})

            with self.assertRaisesRegex(self.files.FileToolError, '根目录'):
                self.files.workspace_write({'action': 'create', 'path': str(self.code), 'content': 'x'})

            with self.assertRaisesRegex(self.files.FileToolError, '4 MiB'):
                self.files.workspace_write({'action': 'create', 'path': 'big.txt', 'content': 'a' * (4 * 1024 * 1024 + 1)})

    def test_v3_status_verbose_never_leaks_legacy_default_roots(self):
        with mock.patch.object(self.entry, 'connected', return_value=False), \
                mock.patch.object(self.conn, 'login_busy', return_value=False), \
                mock.patch.object(self.entry, 'ssh_params', return_value={'user': 'u', 'hostname': 'h', 'port': '22'}):
            configured = self.entry.t_status({'server': 'alpha', 'verbose': True})
            self.assertIn(f'CODE_ROOT={self.code}', configured)
            self.assertNotIn('/home/wjh', configured)
            self.assertNotIn('/data/wjh', configured)

            catalog = self.entry.t_status({'server': 'catalog', 'verbose': True})
            self.assertIn('未配置', catalog)
            self.assertNotIn('/home/wjh', catalog)

            all_out = self.entry.t_status({'all': True, 'verbose': True})
            self.assertIn('alpha: needs_login', all_out)
            self.assertIn('catalog: needs_login', all_out)
            self.assertIn('broken: needs_login', all_out)
            self.assertNotIn('/home/wjh', all_out)
            self.assertNotIn('CODE_ROOT=', all_out)

    def test_socket_scope_tool_vs_config_and_invalid_rejected(self):
        with mock.patch.dict(os.environ, {'REMOTE_WS_SOCKET_SCOPE': 'tool'}):
            tool_dir = self.conn.runtime_dir()
        with mock.patch.dict(os.environ, {'REMOTE_WS_SOCKET_SCOPE': 'config'}):
            cfg_dir = self.conn.runtime_dir()
        self.assertNotEqual(tool_dir, cfg_dir)
        self.assertTrue(os.path.isdir(tool_dir))
        self.assertTrue(os.path.isdir(cfg_dir))
        with mock.patch.dict(os.environ, {'REMOTE_WS_SOCKET_SCOPE': 'invalid'}):
            with self.assertRaises(self.conn.LoginError):
                self.conn.runtime_dir()

    def test_search_files_only_and_nonzero_skipped_and_project_trimming(self):
        proj = self.code / 'demo'
        proj.mkdir()
        (proj / 'train.py').write_text('batch_size = 16\nprint(batch_size)\n', encoding='utf-8')
        (proj / 'bin.dat').write_bytes(b'\x00\x01\x02')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.run_local_remote_json):
            search_out = json.loads(self.files.file_query({
                'action': 'search', 'path': 'demo', 'query': 'batch_size',
                'files_only': True, 'include_sha256': True,
            }))
            self.assertEqual(search_out['matches'], 2)
            self.assertEqual(len(search_out['files']), 1)
            hit = search_out['files'][0]
            self.assertNotIn('blocks', hit)
            self.assertEqual(hit['match_lines'], [1, 2])
            self.assertEqual(hit['sha256'], hashlib.sha256(b'batch_size = 16\nprint(batch_size)\n').hexdigest())
            self.assertEqual(search_out.get('skipped'), {'binary': 1})

            proj_out = json.loads(self.files.file_query({'action': 'project', 'path': 'demo'}))
            self.assertFalse(proj_out['incomplete'])
            for key in ('reason', 'excluded', 'restricted', 'depth_limited'):
                self.assertNotIn(key, proj_out)

    def test_carriage_return_folding_in_transport_and_job_tail(self):
        fold = self.transport.fold_carriage_returns
        self.assertEqual(fold('  0%| |\r 50%|##|\r100%|####|\n'), '100%|####|\n')
        self.assertEqual(fold('win1\r\nwin2\r\n'), 'win1\r\nwin2\r\n')
        self.assertEqual(fold('step1\rstep2\r\nok\n'), 'step2\r\nok\n')
        self.assertEqual(fold('a\rb\r'), 'b')

        logs = self.data / 'demo' / 'logs'
        logs.mkdir(parents=True)
        log_file = logs / 'train.log'
        raw_first = b'  0%| |\r 50%|##|\r100%|####| done\nloss=0.12\n'
        log_file.write_bytes(raw_first)

        jobs_mod = importlib.import_module('job_tools')
        from remote_ws.sources.jobs import REMOTE_SOURCE as JOBS_SOURCE
        payload = {
            'operation': 'tail',
            'roots': [str(self.code), str(self.data), '/tmp', '/var/tmp', '/dev/shm'],
            'log': str(log_file), 'lines': 10, 'max_chars': 2000,
            'cursor': None, 'source_server': 'alpha', 'job_meta': None,
            'query': None, 'errors': False, 'context_lines': 2,
        }
        first = self.run_local_remote_json('alpha', payload, source=JOBS_SOURCE)
        self.assertEqual(first['text'], '100%|####| done\nloss=0.12\n')
        self.assertFalse(first['more'])

        with open(log_file, 'ab') as f:
            f.write(b'ep2 10%\rep2 100%\n')
        payload['cursor'] = first['cursor']
        second = self.run_local_remote_json('alpha', payload, source=JOBS_SOURCE)
        self.assertEqual(second['text'], 'ep2 100%\n')


if __name__ == '__main__':
    unittest.main()
