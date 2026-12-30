import concurrent.futures
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class WorkerPoolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-worker-pool-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.config_dir = self.base / 'config'
        for d in (self.code, self.data, self.config_dir):
            d.mkdir(mode=0o700)
        (self.config_dir / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-beta\n  HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# fixture\n', encoding='utf-8')
        servers = self.config_dir / 'servers.d'
        servers.mkdir(mode=0o700)
        for name in ('alpha', 'beta'):
            (servers / f'{name}.conf').write_text(
                f'CODE_ROOT={self.code}\nDATA_ROOT={self.data}\n'
                f'CONDA_ROOT={self.base}/conda\nCONDA_INIT=\n', encoding='utf-8')
        for p in (
            self.config_dir / 'remote-ws.conf',
            self.config_dir / 'ssh_config',
            self.config_dir / 'known_hosts',
            servers / 'alpha.conf',
            servers / 'beta.conf',
        ):
            p.chmod(0o600)

        self.real_popen = subprocess.Popen
        self.spawned = []
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_LOGIN_GUI': '0',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('remote_ws_mcp', 'local_connection', 'file_tools', 'job_tools',
                        'guide_tools', 'project_tools', 'text_tools', 'remote_common', 'remote_ws') \
                    or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.start_patch(mock.patch('subprocess.run', side_effect=AssertionError('unexpected subprocess.run')))
        self.start_patch(mock.patch('subprocess.Popen', side_effect=AssertionError('unexpected subprocess.Popen')))
        self.start_patch(mock.patch('socket.create_connection', side_effect=AssertionError('unexpected network')))
        self.start_patch(mock.patch('socket.socket', side_effect=AssertionError('unexpected network')))

        self.connection = importlib.import_module('local_connection')
        self.transport = importlib.import_module('remote_ws.transport')
        self.worker_pool = importlib.import_module('remote_ws.worker_pool')
        self.files = importlib.import_module('file_tools')
        self.text_tools = importlib.import_module('text_tools')
        self.project_tools = importlib.import_module('project_tools')
        self.job_tools = importlib.import_module('job_tools')
        self.start_patch(mock.patch.object(self.connection, 'runtime_dir', return_value=str(self.base / 'runtime')))
        self.addCleanup(self._cleanup_workers)

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def _cleanup_workers(self):
        self.worker_pool.shutdown_all()
        for proc in self.spawned:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)

    def tearDown(self):
        self.worker_pool.shutdown_all()
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def _local_worker_popen(self, cmd, **kwargs):
        """Translate `ssh ... srv-<name> python3 -S -B -u -c <src>` into local python3 -S -B -u -c <src>."""
        remote_parts = shlex.split(cmd[-1])
        self.assertEqual(remote_parts[:5], ['python3', '-S', '-B', '-u', '-c'])
        local_cmd = [sys.executable, '-S', '-B', '-u', '-c', remote_parts[5]]
        proc = self.real_popen(local_cmd, **kwargs)
        self.spawned.append(proc)
        return proc

    def test_worker_command_preserves_fixed_ssh_options_and_python_flags(self):
        cmd = self.worker_pool.worker_command('alpha', 120)
        self.assertEqual(cmd[0], 'ssh')
        self.assertEqual(cmd[cmd.index('-F') + 1], str(self.config_dir / 'ssh_config'))
        options = [cmd[i + 1] for i, v in enumerate(cmd[:-1]) if v == '-o']
        self.assertIn('UserKnownHostsFile=' + str(self.config_dir / 'known_hosts'), options)
        self.assertIn('ControlPath=' + str(self.base / 'runtime' / 'cm-%C'), options)
        self.assertIn('BatchMode=yes', options)
        self.assertIn('ConnectTimeout=10', options)
        self.assertIn('-T', cmd)
        self.assertEqual(cmd[-2], 'srv-alpha')
        parts = shlex.split(cmd[-1])
        self.assertEqual(parts[:5], ['python3', '-S', '-B', '-u', '-c'])
        compile(parts[5], '<worker-loop>', 'exec')

    def test_worker_idle_sec_parsing_and_clamping(self):
        cases = (
            ('', 120.0),
            ('0', 0.0),
            ('-1', 0.0),
            ('invalid', 0.0),
            ('nan', 0.0),
            ('inf', 0.0),
            ('0.5', 0.5),
            ('45', 45.0),
            ('99999', 3600.0),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw), mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': raw}):
                self.assertEqual(self.worker_pool.worker_idle_sec(), expected)

    def test_worker_reuses_process_compiles_once_and_isolates_globals(self):
        pid_source = (
            "import json, os, sys\n"
            "a = json.load(sys.stdin)\n"
            "leaked = 'MUTATED' in globals()\n"
            "MUTATED = a.get('tag')\n"
            "sys.stdout.buffer.write((json.dumps({'ok': True, 'pid': os.getpid(), 'leaked': leaked, 'tag': a.get('tag')}) + '\\n').encode())\n"
            "sys.stdout.buffer.flush()\n"
        )
        sent_frames = []
        orig_call = self.worker_pool._Worker.call

        def spy_call(worker_self, req_bytes, timeout):
            sent_frames.append(json.loads(req_bytes.decode('utf-8')))
            return orig_call(worker_self, req_bytes, timeout)

        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen, \
                mock.patch.object(self.worker_pool._Worker, 'call', spy_call):
            first = self.transport.remote_json('alpha', {'operation': 'read', 'tag': 'one'}, source=pid_source)
            second = self.transport.remote_json('alpha', {'operation': 'read', 'tag': 'two'}, source=pid_source)

        popen.assert_called_once()
        self.assertEqual(first['pid'], second['pid'])
        self.assertFalse(first['leaked'])
        self.assertFalse(second['leaked'])
        self.assertEqual(first['tag'], 'one')
        self.assertEqual(second['tag'], 'two')
        # First call transmits source; second call reuses compiled key without resending source.
        self.assertIn('source', sent_frames[0])
        self.assertNotIn('source', sent_frames[1])
        self.assertEqual(sent_frames[0]['key'], hashlib.sha256(pid_source.encode('utf-8')).hexdigest()[:16])
        self.assertEqual(sent_frames[0]['key'], sent_frames[1]['key'])

    def test_real_remote_sources_end_to_end_and_lazy_stdlib_imports(self):
        # Verify real files/outline/search/project/jobs sources run smoothly on one persistent worker.
        outline_mod = importlib.import_module('remote_ws.sources.outline')
        roots = [str(self.code), str(self.data), '/tmp', '/var/tmp', '/dev/shm']
        (self.code / 'proj').mkdir()
        (self.code / 'proj' / 'app.py').write_text('def alpha():\n    return 1\n', encoding='utf-8')
        logs = self.data / 'demo' / 'logs'
        logs.mkdir(parents=True)
        (logs / 'run.log').write_text('line1\nline2\n', encoding='utf-8')

        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            # 1. list (default compact + explicit compact=False) -> lazy hashlib/codecs/difflib
            listed = self.files.remote_json('alpha', {
                'operation': 'list', 'roots': roots, 'path': str(self.code / 'proj'), 'offset': 0, 'limit': 10,
            })
            self.assertNotIn('entries', listed)
            self.assertIn('file "app.py"', listed['index'])
            listed_legacy = self.files.remote_json('alpha', {
                'operation': 'list', 'roots': roots, 'path': str(self.code / 'proj'),
                'offset': 0, 'limit': 10, 'compact': False,
            })
            self.assertEqual([e['name'] for e in listed_legacy['entries']], ['app.py'])

            # 2. create
            created = self.files.remote_json('alpha', {
                'operation': 'create', 'roots': roots, 'path': str(self.code / 'proj' / 'new.txt'),
                'content': 'hello\nworld\n', 'create_parents': False, 'executable': False,
            })
            self.assertEqual(created['sha256'], hashlib.sha256(b'hello\nworld\n').hexdigest())

            # 3. read
            read_res = self.files.remote_json('alpha', {
                'operation': 'read', 'roots': roots, 'path': str(self.code / 'proj' / 'new.txt'),
                'ranges': [{'start_line': 1, 'max_lines': 10}], 'multi_range': False,
                'compact': True, 'max_chars': 3000,
            })
            self.assertEqual(read_res['blocks'][0]['text'], 'hello\nworld\n')

            # 4. edit with include_diff=True (exercises lazy difflib)
            edited = self.files.remote_json('alpha', {
                'operation': 'edit', 'roots': roots, 'path': str(self.code / 'proj' / 'new.txt'),
                'expected_sha256': created['sha256'],
                'edits': [{'old_text': 'world', 'new_text': 'worker'}],
                'include_diff': True, 'max_chars': 1000,
            })
            self.assertIn('-world', edited['diff'])
            self.assertIn('+worker', edited['diff'])

            # 5. search (exercises text_tools.REMOTE_SOURCE)
            searched = self.transport.remote_json('alpha', {
                'operation': 'search', 'roots': roots, 'path': str(self.code / 'proj'),
                'query': 'worker', 'file_glob': '*', 'case_sensitive': True,
                'include_sha256': True, 'files_only': False, 'context_lines': 0,
                'limit': 10, 'max_chars': 1800,
            }, source=self.text_tools.REMOTE_SOURCE)
            self.assertEqual(searched['matches'], 1)
            self.assertEqual(searched['files'][0]['sha256'], edited['sha256'])

            # 6. project (exercises project_tools.REMOTE_SOURCE)
            proj = self.transport.remote_json('alpha', {
                'operation': 'project', 'roots': roots, 'path': str(self.code / 'proj'),
                'depth': 2, 'offset': 0, 'limit': 20, 'max_chars': 4000,
            }, source=self.project_tools.REMOTE_SOURCE)
            self.assertIn('app.py', proj['index'])
            self.assertIn('new.txt', proj['index'])

            # 7. outline (exercises remote_ws.sources.outline.REMOTE_SOURCE)
            outlined = self.transport.remote_json('alpha', {
                'operation': 'outline', 'roots': roots, 'path': str(self.code / 'proj' / 'app.py'),
                'max_chars': 2500, 'include_sha256': False,
            }, source=outline_mod.REMOTE_SOURCE)
            self.assertEqual(outlined['language'], 'python')
            self.assertIn('def alpha()', outlined['outline'])

            # 8. job tail (exercises job_tools.REMOTE_SOURCE)
            tailed = self.transport.remote_json('alpha', {
                'operation': 'tail', 'roots': roots, 'log': str(logs / 'run.log'),
                'lines': 10, 'max_chars': 2000, 'cursor': None, 'source_server': 'alpha',
                'job_meta': None, 'query': None, 'errors': False, 'context_lines': 2,
            }, source=self.job_tools.REMOTE_SOURCE)
            self.assertEqual(tailed['text'], 'line1\nline2\n')

            # 9. Application error (SystemExit(1)) keeps worker alive & reusable!
            with self.assertRaisesRegex(self.files.FileToolError, '已存在'):
                self.files.remote_json('alpha', {
                    'operation': 'create', 'roots': roots, 'path': str(self.code / 'proj' / 'new.txt'),
                    'content': 'dup', 'create_parents': False, 'executable': False,
                })
            # Follow-up read still reuses the exact same worker!
            after = self.files.remote_json('alpha', {
                'operation': 'list', 'roots': roots, 'path': str(self.code / 'proj'), 'offset': 0, 'limit': 10,
            })
            self.assertEqual(after['total'], 2)
            self.assertEqual(len(after['index'].splitlines()), 2)

        # All 11 calls across 5 distinct remote sources ran on 1 persistent worker!
        popen.assert_called_once()

    def test_remote_common_lazy_imports_defer_difflib_and_hashlib(self):
        remote_common = importlib.import_module('remote_common')
        probe = remote_common.SOURCE + (
            "\nimport json, sys\n"
            "a = json.load(sys.stdin)\n"
            "before = {'difflib': 'difflib' in sys.modules, 'hashlib': 'hashlib' in sys.modules}\n"
            "if a.get('touch_hashlib'):\n"
            "    _ = hashlib.sha256(b'x').hexdigest()\n"
            "if a.get('touch_difflib'):\n"
            "    _ = list(difflib.unified_diff(['a\\n'], ['b\\n']))\n"
            "if a.get('touch_codecs'):\n"
            "    _ = codecs.getincrementaldecoder('utf-8')().decode(b'ok', final=True)\n"
            "after = {'difflib': 'difflib' in sys.modules, 'hashlib': 'hashlib' in sys.modules}\n"
            "emit({'ok': True, 'before': before, 'after': after})\n"
        )
        proc = self.real_popen(
            [sys.executable, '-S', '-B', '-c', probe],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out, err = proc.communicate(json.dumps({'touch_hashlib': False, 'touch_difflib': False}).encode(), timeout=10)
        self.assertEqual(proc.returncode, 0, err.decode('utf-8', 'replace'))
        data = json.loads(out)
        self.assertFalse(data['before']['difflib'])
        self.assertFalse(data['before']['hashlib'])
        self.assertFalse(data['after']['difflib'])
        self.assertFalse(data['after']['hashlib'])

        proc2 = self.real_popen(
            [sys.executable, '-S', '-B', '-c', probe],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        out2, err2 = proc2.communicate(
            json.dumps({'touch_hashlib': True, 'touch_difflib': True, 'touch_codecs': True}).encode(), timeout=10)
        self.assertEqual(proc2.returncode, 0, err2.decode('utf-8', 'replace'))
        data2 = json.loads(out2)
        self.assertTrue(data2['after']['difflib'])
        self.assertTrue(data2['after']['hashlib'])

    def test_idle_worker_auto_exits_and_subsequent_call_respawns(self):
        pid_source = (
            "import json, os, sys\n"
            "json.load(sys.stdin)\n"
            "print(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        )
        with mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0.25'}), \
                mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            first = self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(popen.call_count, 1)
            first_proc = self.spawned[0]
            # Wait for the remote select.select idle timeout to auto-exit cleanly.
            rc = first_proc.wait(timeout=3.0)
            self.assertEqual(rc, 0)
            second = self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(popen.call_count, 2)
            self.assertNotEqual(first['pid'], second['pid'])

    def test_shutdown_all_closes_all_workers_across_servers(self):
        pid_source = "import json, os, sys\njson.load(sys.stdin)\nprint(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen):
            self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.transport.remote_json('beta', {'operation': 'read'}, source=pid_source)
        self.assertEqual(len(self.spawned), 2)
        self.assertTrue(all(p.poll() is None for p in self.spawned))
        self.worker_pool.shutdown_all()
        for p in self.spawned:
            self.assertEqual(p.poll(), 0)

    def test_concurrent_requests_bounded_to_three_workers_per_server(self):
        slow_source = (
            "import json, os, sys, time\n"
            "a = json.load(sys.stdin)\n"
            "time.sleep(0.08)\n"
            "print(json.dumps({'ok': True, 'seq': a['seq'], 'pid': os.getpid()}))\n"
        )
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                futs = [
                    ex.submit(self.transport.remote_json, 'alpha', {'operation': 'read', 'seq': i}, source=slow_source)
                    for i in range(9)
                ]
                results = [f.result(timeout=10) for f in futs]

        self.assertEqual(sorted(r['seq'] for r in results), list(range(9)))
        self.assertLessEqual(popen.call_count, self.worker_pool.MAX_WORKERS_PER_SERVER)
        self.assertLessEqual(len({r['pid'] for r in results}), self.worker_pool.MAX_WORKERS_PER_SERVER)

    def test_timeout_kills_and_discards_worker_and_preserves_uncertainty_messages(self):
        hang_source = (
            "import json, os, sys, time\n"
            "a = json.load(sys.stdin)\n"
            "if a.get('hang'):\n"
            "    time.sleep(5)\n"
            "print(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        )
        cases = (
            ('read', '读取超时'),
            ('edit', '不得自动重写'),
            ('create', '不得自动重写'),
            ('stop', '不得自动重复停止'),
        )
        for op, expected in cases:
            self.worker_pool.shutdown_all()
            self.spawned.clear()
            with self.subTest(op=op), \
                    mock.patch.object(self.connection, 'is_connected', return_value=True), \
                    mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
                with self.assertRaisesRegex(self.files.FileToolError, expected):
                    self.transport.remote_json('alpha', {'operation': op, 'hang': True}, timeout=0.25, source=hang_source)
                popen.assert_called_once()
                timed_out_proc = self.spawned[0]
                self.assertIsNotNone(timed_out_proc.poll())  # killed immediately
                # Subsequent call must spawn a brand-new worker (never reuse timed-out one).
                ok = self.transport.remote_json('alpha', {'operation': 'read', 'hang': False}, timeout=5, source=hang_source)
                self.assertEqual(popen.call_count, 2)
                self.assertNotEqual(ok['pid'], timed_out_proc.pid)

    def test_mutations_never_retry_on_stale_worker_eof_or_broken_pipe(self):
        # Prime a cached worker, then make it die right when the next mutation arrives.
        die_on_second = (
            "import json, os, sys\n"
            "a = json.load(sys.stdin)\n"
            "if a.get('die'):\n"
            "    os._exit(0)\n"
            "print(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        )
        for op, expected in (('edit', '不自动重写'), ('create', '不自动重写'), ('stop', '不自动重复停止')):
            self.worker_pool.shutdown_all()
            self.spawned.clear()
            with self.subTest(op=op), \
                    mock.patch.object(self.connection, 'is_connected', return_value=True), \
                    mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
                # Warm the pool with a normal read.
                self.transport.remote_json('alpha', {'operation': 'read', 'die': False}, source=die_on_second)
                self.assertEqual(popen.call_count, 1)
                # Mutation encounters abrupt EOF on cached worker -> MUST NOT retry!
                with self.assertRaisesRegex(self.files.FileToolError, expected):
                    self.transport.remote_json('alpha', {'operation': op, 'die': True}, source=die_on_second)
                self.assertEqual(popen.call_count, 1)
                self.assertIsNotNone(self.spawned[0].poll())

    def test_read_only_transparently_respawns_once_on_stale_cached_worker_write_error(self):
        pid_source = "import json, os, sys\njson.load(sys.stdin)\nprint(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            first = self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(popen.call_count, 1)
            # Simulate a race where the cached worker fails immediately on write (BrokenPipe)
            # despite passing checkout check.
            orig_call = self.worker_pool._Worker.call
            first_failed = {'done': False}

            def fail_once(worker_self, req_bytes, timeout):
                if not first_failed['done']:
                    first_failed['done'] = True
                    raise self.worker_pool._WorkerWriteError(BrokenPipeError('stale'), 0, b'')
                return orig_call(worker_self, req_bytes, timeout)

            with mock.patch.object(self.worker_pool._Worker, 'call', fail_once):
                second = self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)

            self.assertEqual(popen.call_count, 2)
            self.assertNotEqual(first['pid'], second['pid'])

    def test_mutation_does_not_retry_even_on_cached_worker_write_error(self):
        pid_source = "import json, os, sys\njson.load(sys.stdin)\nprint(json.dumps({'ok': True, 'pid': os.getpid()}))\n"
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(popen.call_count, 1)

            def fail_write(worker_self, req_bytes, timeout):
                raise self.worker_pool._WorkerWriteError(BrokenPipeError('broken'), 0, b'')

            with mock.patch.object(self.worker_pool._Worker, 'call', fail_write):
                with self.assertRaisesRegex(self.files.FileToolError, '不自动重写'):
                    self.transport.remote_json('alpha', {'operation': 'edit'}, source=pid_source)
            self.assertEqual(popen.call_count, 1)

    def test_invalid_frame_and_id_mismatch_kill_worker_and_raise(self):
        def spawn_bad_frame(cmd, **kwargs):
            # Emits invalid JSON line on stdout
            proc = self.real_popen(
                [sys.executable, '-S', '-B', '-u', '-c', 'import sys; sys.stdin.readline(); print("not-json-frame", flush=True)'],
                **kwargs,
            )
            self.spawned.append(proc)
            return proc

        def spawn_wrong_id(cmd, **kwargs):
            proc = self.real_popen(
                [sys.executable, '-S', '-B', '-u', '-c',
                 'import json, sys; sys.stdin.readline(); print(json.dumps({"id": 999, "rc": 0, "out": "{\\"ok\\":true}"}), flush=True)'],
                **kwargs,
            )
            self.spawned.append(proc)
            return proc

        for spawner in (spawn_bad_frame, spawn_wrong_id):
            self.worker_pool.shutdown_all()
            self.spawned.clear()
            with self.subTest(spawner=spawner.__name__), \
                    mock.patch.object(self.connection, 'is_connected', return_value=True), \
                    mock.patch('subprocess.Popen', side_effect=spawner) as popen:
                with self.assertRaisesRegex(self.files.FileToolError, 'connection_query'):
                    self.transport.remote_json('alpha', {'operation': 'read'}, source='pass')
                popen.assert_called_once()
                self.assertIsNotNone(self.spawned[0].poll())

    def test_ssh_disconnect_invalidates_cache_discards_pool_and_does_not_retry(self):
        # Populate positive cache and warm pool on alpha.
        ok_check = subprocess.CompletedProcess([], 0, b'', b'')
        pid_source = "import json, os, sys\njson.load(sys.stdin)\nprint(json.dumps({'ok': True, 'pid': os.getpid()}))\n"

        with mock.patch.dict(os.environ, {'REMOTE_WS_CONN_CACHE_SEC': '30'}), \
                mock.patch('subprocess.run', return_value=ok_check) as check_run, \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen):
            self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(check_run.call_count, 1)
            # Second call hits positive cache (no new ssh -O check).
            self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
            self.assertEqual(check_run.call_count, 1)

            # Now simulate an SSH exit 255 / host_key_error on a fresh worker (e.g. beta).
            def spawn_ssh_255(cmd, **kwargs):
                proc = self.real_popen(
                    [sys.executable, '-S', '-B', '-u', '-c',
                     'import sys; sys.stderr.write("Host key verification failed.\\n"); sys.exit(255)'],
                    **kwargs,
                )
                self.spawned.append(proc)
                return proc

            with mock.patch('subprocess.Popen', side_effect=spawn_ssh_255) as popen255:
                # Discard alpha's idle worker first so next alpha call hits spawn_ssh_255.
                self.worker_pool.discard_server('alpha')
                with self.assertRaisesRegex(self.files.FileToolError, 'host_key_error'):
                    self.transport.remote_json('alpha', {'operation': 'read'}, source=pid_source)
                popen255.assert_called_once()

            # Positive cache for srv-alpha MUST have been invalidated!
            self.assertTrue(self.connection.is_connected('srv-alpha'))
            self.assertEqual(check_run.call_count, 2)

    def test_invalid_utf8_output_and_uncertain_application_error(self):
        bad_utf8_src = "import sys; sys.stdout.buffer.write(b'\\xff\\xfe'); sys.stdout.buffer.flush()\n"
        uncertain_src = (
            "import json, sys\n"
            "json.load(sys.stdin)\n"
            "sys.stdout.buffer.write(json.dumps({'ok': False, 'error': 'mid-write fail', 'uncertain': True}).encode() + b'\\n')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.exit(1)\n"
        )
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            with self.assertRaises(self.files.FileToolError):
                self.transport.remote_json('alpha', {'operation': 'read'}, source=bad_utf8_src)
            with self.assertRaisesRegex(self.files.FileToolError, '不自动重写'):
                self.transport.remote_json('alpha', {'operation': 'edit'}, source=uncertain_src)
            with self.assertRaisesRegex(self.files.FileToolError, '不自动重复停止'):
                self.transport.remote_json('alpha', {'operation': 'stop'}, source=uncertain_src)
        popen.assert_called_once()

    def test_not_connected_never_spawns_worker(self):
        with mock.patch.object(self.connection, 'is_connected', return_value=False), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            with self.assertRaises(self.files.FileToolError):
                self.transport.remote_json('alpha', {'operation': 'read'}, source='pass')
        popen.assert_not_called()

    def test_mcp_main_shuts_down_worker_pool_on_exit_without_eager_import(self):
        # Fresh import of remote_ws_mcp must NOT import remote_ws.worker_pool.
        for name in list(sys.modules):
            if name in ('remote_ws_mcp', 'remote_ws.worker_pool'):
                del sys.modules[name]
        entry = importlib.import_module('remote_ws_mcp')
        self.assertNotIn('remote_ws.worker_pool', sys.modules)
        entry.handle({'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}})
        entry.handle({'method': 'tools/list'})
        self.assertNotIn('remote_ws.worker_pool', sys.modules)

        # When main() exits after only initialize/tools/list, worker_pool is still not imported.
        out = io.StringIO()
        reqs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        ]
        with mock.patch.object(sys, 'stdin', io.StringIO('\n'.join(json.dumps(r) for r in reqs) + '\n')), \
                mock.patch.object(sys, 'stdout', out):
            entry.main()
        self.assertNotIn('remote_ws.worker_pool', sys.modules)

        # When worker_pool IS loaded during a session, main() calls shutdown_all() on exit.
        wp = importlib.import_module('remote_ws.worker_pool')
        with mock.patch.object(wp, 'shutdown_all') as shutdown, \
                mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(reqs[0]) + '\n')), \
                mock.patch.object(sys, 'stdout', io.StringIO()):
            entry.main()
        shutdown.assert_called_once_with()

    def test_oneshot_mode_disabled_pool_uses_subprocess_run_and_skips_worker_pool(self):
        # Remove worker_pool from sys.modules to prove REMOTE_WS_WORKER_IDLE_SEC=0 never touches it.
        sys.modules.pop('remote_ws.worker_pool', None)
        ok = subprocess.CompletedProcess([], 0, b'{"ok": true, "v": 1}\n', b'')
        with mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0'}), \
                mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.run', return_value=ok) as run:
            res = self.transport.remote_json('alpha', {'operation': 'read'}, source='pass')
        self.assertEqual(res, {'v': 1})
        run.assert_called_once()
        self.assertNotIn('remote_ws.worker_pool', sys.modules)

    def test_large_payload_and_response_exceeding_pipe_buffer_never_deadlock(self):
        # > 256 KiB payload & response forces multi-chunk non-blocking writes/reads on both sides.
        echo_source = (
            "import json, sys\n"
            "a = json.load(sys.stdin)\n"
            "sys.stdout.buffer.write(json.dumps({'ok': True, 'len': len(a['blob']), 'echo': a['blob']}).encode('utf-8') + b'\\n')\n"
            "sys.stdout.buffer.flush()\n"
        )
        blob = '中A' * (128 * 1024)  # 256K chars (~512 KiB UTF-8)
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=self._local_worker_popen) as popen:
            res = self.transport.remote_json('alpha', {'operation': 'create', 'blob': blob}, timeout=10, source=echo_source)
            res2 = self.transport.remote_json('alpha', {'operation': 'read', 'blob': 'ok'}, timeout=10, source=echo_source)
        popen.assert_called_once()
        self.assertEqual(res['len'], len(blob))
        self.assertEqual(res['echo'], blob)
        self.assertEqual(res2['echo'], 'ok')

    def test_exec_and_download_stream_never_use_worker_pool(self):
        # Verify ssh_run uses subprocess.run / bounded_run and never calls worker_pool.execute.
        ok = subprocess.CompletedProcess([], 0, b'hi\n', b'')
        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch.object(self.worker_pool, 'execute', side_effect=AssertionError('pool forbidden')), \
                mock.patch('subprocess.run', return_value=ok) as run:
            rc, out, err, _ = self.transport.ssh_run('alpha', 'echo hi', 5)
        self.assertEqual((rc, out, err), (0, 'hi\n', ''))
        run.assert_called_once()

        # Verify download_stream uses transport.ssh_command (one-shot python3 -S -B -c), never worker_pool.
        cmd = self.transport.ssh_command('alpha', self.files.REMOTE_SOURCE)
        self.assertEqual(shlex.split(cmd[-1])[:4], ['python3', '-S', '-B', '-c'])

    def test_fresh_worker_eof_on_read_only_is_not_retried(self):
        def spawn_immediate_eof(cmd, **kwargs):
            proc = self.real_popen([sys.executable, '-S', '-B', '-u', '-c', 'import sys; sys.exit(0)'], **kwargs)
            self.spawned.append(proc)
            return proc

        with mock.patch.object(self.connection, 'is_connected', return_value=True), \
                mock.patch('subprocess.Popen', side_effect=spawn_immediate_eof) as popen:
            with self.assertRaises(self.files.FileToolError):
                self.transport.remote_json('alpha', {'operation': 'read'}, source='pass')
        popen.assert_called_once()


if __name__ == '__main__':
    unittest.main()
