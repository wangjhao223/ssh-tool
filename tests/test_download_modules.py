import hashlib
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class DownloadModuleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-download-tests-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.config_text = (
            'FORMAT_VERSION=2\nDEFAULT_SERVER=alpha\n'
            'CODE_ROOT=/home/wjh/default\nDATA_ROOT=/data/wjh/default\n'
        )
        (self.config_dir / 'remote-ws.conf').write_text(self.config_text, encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-beta\n  HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'servers.d').mkdir()
        (self.config_dir / 'servers.d' / 'beta.conf').write_text(
            'CODE_ROOT=/home/wjh/beta\nDATA_ROOT=/data/wjh/beta\n', encoding='utf-8')
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'task-one',
            'REMOTE_WS_SERVER': 'alpha',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if name in ('file_tools', 'local_connection', 'remote_common', 'remote_ws', 'download_worker') or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.start_patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.files = importlib.import_module('file_tools')
        self.config = importlib.import_module('remote_ws.config')
        self.task_id = 'a' * 32
        self.target = self.files.downloads_dir() / 'result.bin'
        self.partial = self.files.jobs_dir() / (self.task_id + '.part')
        self.roots = ['/home/wjh/saved', '/data/wjh/saved', '/tmp', '/var/tmp', '/dev/shm']

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def owner(self, name):
        module = inspect.getmodule(getattr(self.files, name))
        if module is self.files:
            if name == 'worker':
                return importlib.import_module('remote_ws.download_stream')
            if name in ('destination', 'start_worker', 'download_file', 'download_status',
                        'list_downloads', 'download_control'):
                return importlib.import_module('remote_ws.downloads')
        return module

    def patch(self, function, name, **kwargs):
        module = self.files if name in ('ensure_login', 'start_worker', 'ssh_command') else self.owner(function)
        return mock.patch.object(module, name, **kwargs)

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'home').exists())
        self.assertEqual((self.config_dir / 'remote-ws.conf').read_text(encoding='utf-8'), self.config_text)

    def state(self, **updates):
        result = dict(
            task_id=self.task_id, server='beta', roots=self.roots,
            remote_path='/data/wjh/saved/model.bin', local_path=str(self.target),
            partial_path=str(self.partial), state='interrupted', phase='transferring',
            downloaded_bytes=0, total_size=None, created_at=1.0, updated_at=2.0,
            partial_sha256=hashlib.sha256(b'').hexdigest(), identity=None,
        )
        result.update(updates)
        return result

    def save(self, **updates):
        state = self.state(**updates)
        self.files.atomic_state(state)
        return state

    def worker_wire(self, prefix=b'', suffix=b'\x00\xff\n{"ok":false}\n', **header_updates):
        head = dict(ok=True, protocol=1, offset=len(prefix), path='/data/wjh/saved/model.bin',
                    identity={'size': len(prefix + suffix)}, length=len(suffix))
        head.update(header_updates)
        tail = dict(ok=True, stable=True, sha256=hashlib.sha256(prefix + suffix).hexdigest())
        return json.dumps(head).encode() + b'\n' + suffix + json.dumps(tail).encode() + b'\n'

    def run_worker(self, wire, on_read=None, child_status=0, write_limit=None, before_publish=None):
        source = io.BytesIO(wire)
        child = mock.Mock()
        child.stdin = io.BytesIO()
        child.stdin.close = mock.Mock()
        child.stdout.fileno.return_value = 987654
        child.wait.return_value = child_status
        child.poll.return_value = child_status
        handlers = {}
        real_read = os.read
        real_link = os.link
        real_write = child.stdin.write
        if write_limit:
            child.stdin.write = lambda data: real_write(data[:write_limit])

        def read(fd, size):
            if fd != 987654:
                return real_read(fd, size)
            if on_read:
                on_read(handlers, source)
            return source.read(size)

        def link(source_path, target, **kwargs):
            if before_publish:
                before_publish()
            return real_link(source_path, target, **kwargs)

        worker_module = self.owner('worker')
        fd = self.files.active_lock(self.task_id)
        self.assertIsNotNone(fd)
        with self.patch('worker', 'ssh_command', return_value=['isolated-ssh']) as ssh, \
                mock.patch.object(worker_module.subprocess, 'Popen', return_value=child) as popen, \
                mock.patch.object(worker_module.subprocess, 'run', side_effect=OSError('no wslpath')), \
                mock.patch.object(worker_module.signal, 'signal', side_effect=lambda sig, handler: handlers.__setitem__(sig, handler)), \
                mock.patch.object(worker_module.select, 'select', return_value=([child.stdout], [], [])), \
                mock.patch.object(worker_module.os, 'read', side_effect=read), \
                mock.patch.object(worker_module.os, 'link', side_effect=link):
            self.files.worker(self.task_id, fd)
        with self.assertRaises(OSError):
            os.fstat(fd)
        return self.files.load_state(self.task_id), child, ssh, popen

    def test_legacy_internal_download_exports_remain_callable(self):
        names = (
            'task_name', 'downloads_dir', 'safe_local', 'jobs_dir', 'task_path', 'atomic_state',
            'pid_identity', 'alive', 'load_state', 'verbosity', 'report_state', 'report',
            'verify_local_file', 'list_downloads', 'busy_report', 'active_lock', 'destination',
            'start_worker', 'download_file', 'download_status', 'download_control', 'worker',
        )
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(callable(getattr(self.files, name)))
        self.assertTrue(issubclass(self.files.Cancelled, Exception))
        self.assertEqual(self.files.ACTIVE, {'starting', 'running'})
        self.assertIs(self.files.FileToolError, importlib.import_module('remote_ws.validation').FileToolError)

    def test_download_query_registration_and_branch_schema(self):
        tools = {name: (handler, schema) for name, handler, _, schema in self.files.tools()}
        self.assertNotIn('download_file', tools)
        self.assertIn('download_control', tools)
        self.assertNotIn('download_status', tools)
        self.assertNotIn('list_downloads', tools)
        handler, schema = tools['download_query']
        self.assertIs(handler, self.files.download_query)
        self.assertEqual(schema['required'], ['action'])
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['properties']['action']['enum'], ['list', 'status'])
        self.assertEqual(set(schema['properties']), {
            'action', 'state', 'offset', 'limit', 'task_id', 'wait_sec', 'verbose', 'verify_local',
        })
        self.assertEqual(schema['properties']['task_id'], {'type': 'string'})
        self.assertNotIn('oneOf', schema)

    def test_download_query_delegates_without_changing_arguments_or_output(self):
        module = importlib.import_module('remote_ws.downloads')
        cases = (
            ('list', 'list_downloads', dict(state='completed', offset=2, limit=3, verbose=True)),
            ('status', 'download_status', dict(task_id=self.task_id, wait_sec=10, verbose=True, verify_local=True)),
        )
        for action, name, parameters in cases:
            arguments = dict(action=action, **parameters)
            original = dict(arguments)
            with self.subTest(action=action), mock.patch.object(module, name, return_value='unchanged-json') as handler:
                self.assertEqual(self.files.download_query(arguments), 'unchanged-json')
                handler.assert_called_once_with(parameters)
                self.assertEqual(arguments, original)

    def test_download_query_rejects_missing_unknown_and_cross_branch_arguments_before_dispatch(self):
        module = importlib.import_module('remote_ws.downloads')
        invalid = [None, [], {}, {'action': None}, {'action': 'other'}, {'action': []},
                   {'action': {}}, {'action': 'status'}]
        for field in ('task_id', 'wait_sec', 'verify_local', 'server', 'resource', 'unknown'):
            for value in (None, False):
                invalid.append(dict(action='list', **{field: value}))
        for field in ('state', 'offset', 'limit', 'server', 'resource', 'unknown'):
            for value in (None, False):
                invalid.append(dict(action='status', task_id=self.task_id, **{field: value}))
        with mock.patch.object(module, 'list_downloads') as listing, \
                mock.patch.object(module, 'download_status') as status:
            for arguments in invalid:
                with self.subTest(arguments=arguments), self.assertRaises(self.files.FileToolError):
                    self.files.download_query(arguments)
            listing.assert_not_called()
            status.assert_not_called()

    def test_download_query_preserves_task_scoping_records_and_verification(self):
        data = b'query-completed-data'
        self.target.write_bytes(data)
        self.save(state='completed', downloaded_bytes=len(data), total_size=len(data),
                  sha256=hashlib.sha256(data).hexdigest())
        record = self.files.task_path(self.task_id)
        before = record.read_bytes()
        self.assertEqual(self.files.download_query({'action': 'list'}), self.files.list_downloads({}))
        self.assertEqual(self.files.download_query({'action': 'status', 'task_id': self.task_id}),
                         self.files.download_status({'task_id': self.task_id}))
        result = json.loads(self.files.download_query({'action': 'status', 'task_id': self.task_id,
                                                      'verify_local': True}))
        self.assertEqual(result['local_verification']['status'], 'verified')
        self.assertEqual(record.read_bytes(), before)
        with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'task-two'}):
            self.assertEqual(json.loads(self.files.download_query({'action': 'list'}))['tasks'], [])
            with self.assertRaises(self.files.FileToolError):
                self.files.download_query({'action': 'status', 'task_id': self.task_id})

    def test_download_query_preserves_branch_value_validation(self):
        self.save(state='cancelled')
        invalid = (
            {'action': 'list', 'limit': 0}, {'action': 'list', 'offset': -1},
            {'action': 'list', 'verbose': 'yes'}, {'action': 'list', 'state': 'failed'},
            {'action': 'status', 'task_id': None}, {'action': 'status', 'task_id': '../escape'},
            {'action': 'status', 'task_id': self.task_id, 'verify_local': 'yes'},
            {'action': 'status', 'task_id': self.task_id, 'verbose': 1},
            {'action': 'status', 'task_id': self.task_id, 'wait_sec': True},
            {'action': 'status', 'task_id': self.task_id, 'wait_sec': 11},
        )
        for arguments in invalid:
            with self.subTest(arguments=arguments), self.assertRaises(self.files.FileToolError):
                self.files.download_query(arguments)

    def test_state_record_format_and_atomic_replacement(self):
        state = self.save(message='中文状态', downloaded_bytes=3)
        record = self.files.task_path(self.task_id)
        self.assertEqual(record, self.files.downloads_dir() / '.jobs' / (self.task_id + '.json'))
        self.assertEqual(json.loads(record.read_text(encoding='utf-8')), state)
        self.assertEqual(self.files.load_state(self.task_id), state)
        state['downloaded_bytes'] = 4
        self.files.atomic_state(state)
        self.assertEqual(self.files.load_state(self.task_id)['downloaded_bytes'], 4)
        self.assertEqual(list(self.files.jobs_dir().glob('*.tmp')), [])

    def test_failed_atomic_replace_keeps_previous_record_and_removes_temporary(self):
        original = self.save()
        with mock.patch.object(self.owner('atomic_state').os, 'replace',
                               side_effect=OSError('fixture replace failure')):
            with self.assertRaisesRegex(OSError, 'fixture replace failure'):
                self.files.atomic_state(dict(original, downloaded_bytes=9))
        self.assertEqual(self.files.load_state(self.task_id), original)
        self.assertEqual(list(self.files.jobs_dir().glob('*.tmp')), [])

    def test_invalid_state_records_are_rejected(self):
        invalid = [[], {}, self.state(task_id='b' * 32), self.state(state='failed'),
                   self.state(downloaded_bytes=-1), self.state(downloaded_bytes=True),
                   self.state(created_at='yesterday')]
        for state in invalid:
            with self.subTest(state=state):
                self.files.task_path(self.task_id).write_text(json.dumps(state), encoding='utf-8')
                with self.assertRaises(self.files.FileToolError):
                    self.files.load_state(self.task_id)
        for task_id in (None, '../escape', 'A' * 32, 'a' * 31):
            with self.subTest(task_id=task_id), self.assertRaises(self.files.FileToolError):
                self.files.task_path(task_id)

    def test_stale_worker_is_interrupted_without_rewriting_record(self):
        original = self.save(state='running', pid=456, pid_token='saved-token')
        record = self.files.task_path(self.task_id)
        before = record.read_bytes()
        with self.patch('alive', 'pid_identity', return_value='other-token'):
            state = self.files.load_state(self.task_id)
        self.assertEqual(state['state'], 'interrupted')
        self.assertIn('手动续传', state['message'])
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(json.loads(before), original)

    def test_launcher_grace_and_process_identity_preserve_active_state(self):
        self.save(state='starting', launcher_pid=456, launcher_token='launch', launch_at=99)
        with self.patch('load_state', 'pid_identity', return_value='launch'), \
                mock.patch.object(self.owner('load_state').time, 'time', return_value=100):
            self.assertEqual(self.files.load_state(self.task_id)['state'], 'starting')
        self.save(state='running', pid=456, pid_token='worker')
        with self.patch('alive', 'pid_identity', return_value='worker'):
            self.assertEqual(self.files.load_state(self.task_id)['state'], 'running')

    def test_same_uuid_lock_is_exclusive_and_different_uuids_and_tasks_are_independent(self):
        self.save()
        fd = self.files.active_lock(self.task_id)
        self.assertIsNotNone(fd)
        try:
            self.assertIsNone(self.files.active_lock(self.task_id))
            other = self.files.active_lock('b' * 32)
            self.assertIsNotNone(other)
            os.close(other)
            with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'task-two'}):
                other = self.files.active_lock(self.task_id)
                self.assertIsNotNone(other)
                os.close(other)
                with self.assertRaises(self.files.FileToolError):
                    self.files.load_state(self.task_id)
        finally:
            os.close(fd)
        released = self.files.active_lock(self.task_id)
        self.assertIsNotNone(released)
        os.close(released)
        self.assertFalse((self.files.jobs_dir() / 'active.lock').exists())

    def test_records_and_list_pagination_are_task_scoped(self):
        self.save(state='completed', created_at=1)
        self.save(task_id='b' * 32, state='cancelled', created_at=2, message='retained')
        self.save(task_id='c' * 32, state='completed', created_at=2)
        (self.files.jobs_dir() / ('d' * 32 + '.json')).write_text('{}', encoding='utf-8')
        (self.files.jobs_dir() / 'ignored.json').write_text('{}', encoding='utf-8')
        first = json.loads(self.files.list_downloads({'limit': 1}))
        self.assertEqual(first['total'], 3)
        self.assertEqual(first['next_offset'], 1)
        self.assertEqual(first['tasks'][0]['task_id'], 'c' * 32)
        self.assertEqual(first['unreadable_task_ids'], ['d' * 32])
        second = json.loads(self.files.list_downloads({'offset': 1, 'limit': 2, 'verbose': True}))
        self.assertIsNone(second['next_offset'])
        self.assertEqual(second['tasks'][0]['message'], 'retained')
        self.assertIn('created_at', second['tasks'][0])
        self.assertNotIn('local_path', second['tasks'][0])
        filtered = json.loads(self.files.list_downloads({'state': 'completed'}))
        self.assertEqual(filtered['total'], 2)
        with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'task-two'}):
            self.assertEqual(json.loads(self.files.list_downloads({}))['tasks'], [])

    def test_task_names_and_local_escape_are_rejected(self):
        for task in ('../escape', '', '/absolute', 'a' * 65):
            with self.subTest(task=task), mock.patch.dict(os.environ, {'REMOTE_WS_TASK': task}), \
                    self.assertRaises(self.files.FileToolError):
                self.files.downloads_dir()
        for path in (self.files.downloads_dir(), self.base / 'outside',
                     self.files.downloads_dir() / '..' / 'escape',
                     self.files.downloads_dir().with_name('task-one-other') / 'file'):
            with self.subTest(path=path), self.assertRaises(self.files.FileToolError):
                self.files.safe_local(path, create=True)

    def test_symlinks_are_rejected_for_local_components_and_internal_paths(self):
        outside = self.base / 'outside'
        outside.mkdir()
        linked = self.files.downloads_dir() / 'linked'
        linked.symlink_to(outside, target_is_directory=True)
        final = self.files.downloads_dir() / 'final-link'
        final.symlink_to(outside / 'missing')
        for path in (linked / 'file', final):
            with self.subTest(path=path), self.assertRaises(self.files.FileToolError):
                self.files.safe_local(path, create=True)
        record = self.files.task_path(self.task_id)
        record.symlink_to(outside / 'record')
        with self.assertRaises(self.files.FileToolError):
            self.files.atomic_state(self.state())
        record.unlink()
        lock = record.with_suffix('.lock')
        lock.symlink_to(outside / 'lock')
        with self.assertRaises(self.files.FileToolError):
            self.files.active_lock(self.task_id)
        self.assertEqual(list(outside.iterdir()), [])

    def test_destination_layout_no_overwrite_and_reserved_jobs_directory(self):
        expected = self.files.downloads_dir() / 'beta' / 'data' / 'wjh' / 'model.bin'
        self.assertEqual(self.files.destination('beta', '/data/wjh/model.bin', None), expected)
        self.assertEqual(self.files.destination('beta', '/ignored', 'nested/model.bin'),
                         self.files.downloads_dir() / 'nested/model.bin')
        self.target.write_bytes(b'existing')
        with self.assertRaisesRegex(self.files.FileToolError, '不自动覆盖'):
            self.files.destination('beta', '/ignored', str(self.target))
        with self.assertRaises(self.files.FileToolError):
            self.files.destination('beta', '/ignored', '.jobs/private.bin')
        self.assertEqual(self.target.read_bytes(), b'existing')

    def test_default_and_verbose_summaries_keep_secrets_private(self):
        state = self.state(state='completed', phase='completed', downloaded_bytes=4, total_size=4,
                           verified_bytes=4, sha256='f' * 64, pid=45, pid_token='secret',
                           launcher_pid=12, launcher_token='launch', launch_at=1,
                           message='done', speed_bytes_sec=123, eta_sec=0)
        summary = self.files.report_state(state)
        self.assertEqual(summary['progress'], 100)
        self.assertNotIn('phase', summary)
        self.assertNotIn('verified_bytes', summary)
        self.assertNotIn('speed_bytes_sec', summary)
        self.assertNotIn('message', summary)
        detailed = json.loads(self.files.report(state, True))
        self.assertEqual(detailed['pid'], 45)
        self.assertEqual(detailed['partial_path'], str(self.partial))
        self.assertEqual(detailed['message'], 'done')
        for value in (summary, detailed):
            for key in ('roots', 'pid_token', 'launcher_token', 'launcher_pid', 'launch_at'):
                self.assertNotIn(key, value)
            self.assertTrue(all(item is not None for item in value.values()))
        self.assertNotIn('progress', self.files.report_state(self.state()))
        self.assertEqual(self.files.report_state(self.state(state='completed', total_size=0))['progress'], 100)

    def test_summary_verification_progress_stale_speed_and_error_messages(self):
        state = self.state(state='running', phase='verifying_local', downloaded_bytes=4, verified_bytes=2)
        value = self.files.report_state(state)
        self.assertEqual(value['verification_progress'], 50)
        state.update(phase='transferring', total_size=8, speed_bytes_sec=2, eta_sec=2)
        with mock.patch.object(self.owner('report_state').time, 'time', return_value=3):
            self.assertEqual(self.files.report_state(state)['speed_bytes_sec'], 2)
        with mock.patch.object(self.owner('report_state').time, 'time', return_value=5):
            stale = self.files.report_state(state)
            self.assertEqual(stale['speed_bytes_sec'], 0)
            self.assertNotIn('eta_sec', stale)
        for status in ('cancelled', 'interrupted'):
            self.assertEqual(self.files.report_state(self.state(state=status, message='reason'))['message'], 'reason')

    def test_status_verification_is_opt_in_and_does_not_rewrite_records(self):
        data = b'completed-data'
        self.target.write_bytes(data)
        self.save(state='completed', downloaded_bytes=len(data), total_size=len(data),
                  sha256=hashlib.sha256(data).hexdigest())
        record = self.files.task_path(self.task_id)
        before = record.read_bytes()
        with mock.patch.object(self.owner('verify_local_file').hashlib, 'sha256', wraps=hashlib.sha256) as verify:
            self.assertNotIn('local_verification', json.loads(self.files.download_status({'task_id': self.task_id})))
            verify.assert_not_called()
            result = json.loads(self.files.download_status({'task_id': self.task_id, 'verify_local': True}))
            self.assertEqual(result['local_verification']['status'], 'verified')
            verify.assert_called_once()
        self.assertEqual(record.read_bytes(), before)

    def test_verify_local_present_missing_size_hash_and_regular_file_states(self):
        data = b'verification'
        state = self.state(state='completed', total_size=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.assertEqual(self.files.verify_local_file(state)['status'], 'missing')
        self.target.write_bytes(data)
        self.assertEqual(self.files.verify_local_file(state)['status'], 'verified')
        self.assertEqual(self.files.verify_local_file(dict(state, sha256=None))['status'], 'present')
        self.target.write_bytes(b'x' * len(data))
        self.assertEqual(self.files.verify_local_file(state)['status'], 'sha256_mismatch')
        self.target.write_bytes(b'x')
        self.assertEqual(self.files.verify_local_file(state)['status'], 'size_mismatch')
        self.target.unlink()
        os.mkfifo(self.target)
        self.assertEqual(self.files.verify_local_file(state)['status'], 'not_regular_file')
        self.target.unlink()
        self.target.symlink_to(self.base / 'missing')
        with self.assertRaises(self.files.FileToolError):
            self.files.verify_local_file(state)

    def test_verify_local_detects_mutation_during_hash(self):
        data = b'original'
        self.target.write_bytes(data)
        state = self.state(state='completed', total_size=len(data), sha256=hashlib.sha256(data).hexdigest())
        real_sha256 = hashlib.sha256

        def mutate():
            digest = real_sha256()
            original_update = digest.update
            value = mock.Mock(wraps=digest)

            def update(chunk):
                original_update(chunk)
                self.target.write_bytes(b'changed-during-verification')

            value.update.side_effect = update
            return value

        with mock.patch.object(self.owner('verify_local_file').hashlib, 'sha256', side_effect=mutate):
            self.assertEqual(self.files.verify_local_file(state)['status'], 'changed_during_check')

    def test_verify_local_rejects_noncompleted_states_and_invalid_arguments(self):
        for status in ('starting', 'running', 'cancelled', 'interrupted'):
            with self.subTest(status=status), self.assertRaises(self.files.FileToolError):
                self.files.verify_local_file(self.state(state=status))
        self.save(state='cancelled')
        for args in ({'verify_local': 'yes'}, {'verbose': 1}, {'wait_sec': True}, {'wait_sec': 11}):
            with self.subTest(args=args), self.assertRaises(self.files.FileToolError):
                self.files.download_status(dict(task_id=self.task_id, **args))
        for args in ({'limit': 0}, {'offset': -1}, {'verbose': 'yes'}, {'state': 'failed'}):
            with self.subTest(args=args), self.assertRaises(self.files.FileToolError):
                self.files.list_downloads(args)

    def test_start_worker_entry_uses_python_B_detachment_and_inherited_lock_fd(self):
        state = self.state(state='starting')
        fd = self.files.active_lock(self.task_id)
        child = mock.Mock(pid=43210)

        def launch(*args, **kwargs):
            handed = json.loads(self.files.task_path(self.task_id).read_text(encoding='utf-8'))
            self.assertEqual(handed['launcher_pid'], os.getpid())
            self.assertTrue(handed['launcher_token'])
            handed['pid'] = child.pid
            handed['pid_token'] = 'worker-token'
            handed['state'] = 'running'
            self.files.atomic_state(handed)
            return child

        try:
            with mock.patch.object(self.owner('start_worker').subprocess, 'Popen', side_effect=launch) as popen:
                result = json.loads(self.files.start_worker(state, fd))
            command = popen.call_args.args[0]
            self.assertEqual(command[:2], [sys.executable, '-B'])
            self.assertEqual(Path(command[2]), MCP / 'download_worker.py')
            self.assertEqual(command[3:], [self.task_id, str(fd)])
            self.assertEqual(popen.call_args.kwargs['pass_fds'], (fd,))
            self.assertTrue(popen.call_args.kwargs['start_new_session'])
            for channel in ('stdin', 'stdout', 'stderr'):
                self.assertEqual(popen.call_args.kwargs[channel], self.owner('start_worker').subprocess.DEVNULL)
            self.assertEqual(result['state'], 'running')
            os.fstat(fd)
        finally:
            os.close(fd)

    def test_worker_script_entry_passes_task_id_and_integer_fd(self):
        with mock.patch.object(sys, 'argv', [str(MCP / 'download_worker.py'), self.task_id, '17']), \
                mock.patch.object(self.owner('worker'), 'worker') as worker:
            runpy.run_path(str(MCP / 'download_worker.py'), run_name='__main__')
        worker.assert_called_once()
        self.assertEqual(worker.call_args.args, (self.task_id, 17))

    def test_start_worker_failure_retains_record_for_manual_recovery(self):
        fd = self.files.active_lock(self.task_id)
        child = mock.Mock(pid=43210)
        child.poll.return_value = 1
        try:
            with mock.patch.object(self.owner('start_worker').subprocess, 'Popen', return_value=child), \
                    self.assertRaisesRegex(self.files.FileToolError, '任务状态保留'):
                self.files.start_worker(self.state(state='starting'), fd)
            self.assertTrue(self.files.task_path(self.task_id).exists())
            os.fstat(fd)
        finally:
            os.close(fd)

    def test_new_download_pins_v2_context_and_closes_request_fd(self):
        captured = []

        def start(state, fd):
            os.fstat(fd)
            captured.append((dict(state), fd))
            self.files.atomic_state(state)
            return self.files.report(state)

        with self.patch('download_file', 'ensure_login') as login, \
                self.patch('download_file', 'start_worker', side_effect=start), \
                mock.patch.object(self.config, 'resolve_context', wraps=self.config.resolve_context) as resolve:
            result = json.loads(self.files.download_file({'server': 'srv-beta', 'remote_path': 'model.bin'}))
        resolve.assert_called_once_with('srv-beta')
        login.assert_called_once_with('beta')
        state, fd = captured[0]
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertEqual(state['roots'][:2], ['/home/wjh/beta', '/data/wjh/beta'])
        self.assertEqual(state['remote_path'], '/home/wjh/beta/model.bin')
        self.assertEqual(Path(state['partial_path']).read_bytes(), b'')
        self.assertEqual(state['partial_sha256'], hashlib.sha256(b'').hexdigest())
        self.assertEqual(result['state'], 'starting')

    def test_busy_resume_does_not_log_in_launch_or_change_partial(self):
        self.partial.write_bytes(b'keep')
        self.save(state='cancelled', downloaded_bytes=4,
                  partial_sha256=hashlib.sha256(b'keep').hexdigest())
        before = self.files.task_path(self.task_id).read_bytes()
        fd = self.files.active_lock(self.task_id)
        try:
            with self.patch('download_control', 'ensure_login') as login, \
                    self.patch('download_control', 'start_worker') as start:
                result = json.loads(self.files.download_control({'action': 'resume', 'task_id': self.task_id}))
            self.assertEqual(result['state'], 'busy')
            self.assertEqual(result['task_id'], self.task_id)
            login.assert_not_called()
            start.assert_not_called()
            self.assertEqual(self.files.task_path(self.task_id).read_bytes(), before)
            self.assertEqual(self.partial.read_bytes(), b'keep')
        finally:
            os.close(fd)

    def test_cancel_uses_pidfd_identity_not_process_groups_and_keeps_partial(self):
        self.partial.write_bytes(b'keep')
        self.save(state='running', pid=456, pid_token='token', downloaded_bytes=4)
        control_module = self.owner('download_control')
        pidfd = os.open(self.partial, os.O_RDONLY)
        with self.patch('alive', 'pid_identity', return_value='token'), \
                mock.patch.object(control_module.os, 'pidfd_open', return_value=pidfd) as open_pid, \
                mock.patch.object(control_module.signal, 'pidfd_send_signal') as send, \
                self.patch('download_control', 'download_status', return_value='cancel pending') as status, \
                mock.patch.object(control_module.os, 'kill') as kill, \
                mock.patch.object(control_module.os, 'killpg') as killpg:
            self.assertEqual(self.files.download_control({'task_id': self.task_id, 'action': 'cancel'}), 'cancel pending')
        open_pid.assert_called_once_with(456)
        send.assert_called_once_with(pidfd, signal.SIGTERM)
        status.assert_called_once()
        self.assertEqual(status.call_args.args, (dict(task_id=self.task_id, wait_sec=2),))
        kill.assert_not_called()
        killpg.assert_not_called()
        self.assertEqual(self.partial.read_bytes(), b'keep')
        with self.assertRaises(OSError):
            os.fstat(pidfd)

    def test_cancel_rechecks_identity_before_signal_and_terminal_cancel_is_noop(self):
        state = self.save(state='running', pid=456, pid_token='token')
        pidfd = os.open(self.files.task_path(self.task_id), os.O_RDONLY)
        module = self.owner('download_control')
        with self.patch('download_control', 'load_state', return_value=state), \
                self.patch('download_control', 'alive', side_effect=[True, False]), \
                mock.patch.object(module.os, 'pidfd_open', return_value=pidfd), \
                mock.patch.object(module.signal, 'pidfd_send_signal') as send, \
                self.patch('download_control', 'download_status', return_value='identity changed'):
            self.files.download_control({'task_id': self.task_id, 'action': 'cancel'})
        send.assert_not_called()
        for status in ('completed', 'cancelled', 'interrupted'):
            self.save(state=status)
            with mock.patch.object(module.signal, 'pidfd_send_signal') as send:
                result = json.loads(self.files.download_control({'task_id': self.task_id, 'action': 'cancel'}))
            self.assertEqual(result['state'], status)
            send.assert_not_called()

    def test_resume_reuses_saved_server_roots_and_defers_prefix_validation(self):
        self.partial.write_bytes(b'saved')
        original = self.save(state='cancelled', downloaded_bytes=5, partial_sha256=hashlib.sha256(b'saved').hexdigest())
        captured = []

        def start(state, fd):
            captured.append((dict(state), fd))
            return self.files.report(state)

        with mock.patch.object(self.config, 'resolve_context', side_effect=AssertionError('must use saved context')), \
                self.patch('download_control', 'ensure_login') as login, \
                self.patch('download_control', 'start_worker', side_effect=start):
            result = json.loads(self.files.download_control({'task_id': self.task_id, 'action': 'resume'}))
        login.assert_called_once_with('beta')
        resumed, fd = captured[0]
        self.assertEqual(resumed['roots'], original['roots'])
        self.assertEqual(resumed['remote_path'], original['remote_path'])
        self.assertEqual(resumed['downloaded_bytes'], 5)
        self.assertEqual(result['phase'], 'verifying_local')
        self.assertEqual(self.partial.read_bytes(), b'saved')
        with self.assertRaises(OSError):
            os.fstat(fd)

    def test_resume_rejects_completed_running_existing_target_and_invalid_action(self):
        for status in ('completed', 'running'):
            self.save(state=status, pid=os.getpid(), pid_token=self.files.pid_identity(os.getpid()))
            with self.subTest(status=status), self.assertRaises(self.files.FileToolError):
                self.files.download_control({'task_id': self.task_id, 'action': 'resume'})
        self.save()
        self.target.write_bytes(b'not overwritten')
        with self.assertRaisesRegex(self.files.FileToolError, '不自动覆盖'):
            self.files.download_control({'task_id': self.task_id, 'action': 'resume'})
        self.assertEqual(self.target.read_bytes(), b'not overwritten')
        with self.assertRaises(self.files.FileToolError):
            self.files.download_control({'task_id': self.task_id, 'action': 'retry'})
        fd = self.files.active_lock(self.task_id)
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_worker_binary_protocol_saved_context_and_uncheckpointed_tail(self):
        prefix, suffix = b'previous-', b'\x00\xff\n{"ok":false}\n'
        self.partial.write_bytes(prefix + b'uncheckpointed-crash-tail')
        original = self.save(downloaded_bytes=len(prefix), partial_sha256=hashlib.sha256(prefix).hexdigest(),
                             identity={'size': len(prefix + suffix)})
        with mock.patch.object(self.config, 'resolve_context', side_effect=AssertionError('must use saved context')):
            state, child, ssh, popen = self.run_worker(self.worker_wire(prefix, suffix), write_limit=3)
        self.assertEqual(state['state'], 'completed')
        self.assertEqual(self.target.read_bytes(), prefix + suffix)
        self.assertFalse(self.partial.exists())
        ssh.assert_called_once_with('beta')
        self.assertEqual(popen.call_count, 1)
        payload = json.loads(child.stdin.getvalue())
        self.assertEqual(payload, dict(operation='download', path=original['remote_path'], roots=self.roots,
                                       offset=len(prefix), identity=original['identity'], prefix_sha256=original['partial_sha256']))
        self.assertEqual(state['sha256'], hashlib.sha256(prefix + suffix).hexdigest())
        child.stdin.close.assert_called_once()

    def test_worker_rejects_truncated_and_corrupt_prefix_before_ssh(self):
        for data, expected in ((b'x', '截短'), (b'wrong', '损坏')):
            self.partial.write_bytes(data)
            self.save(downloaded_bytes=5, partial_sha256=hashlib.sha256(b'valid').hexdigest())
            with self.subTest(data=data):
                state, _, ssh, popen = self.run_worker(b'')
                self.assertEqual(state['state'], 'interrupted')
                self.assertIn(expected, state['message'])
                self.assertEqual(self.partial.read_bytes(), data)
                self.assertFalse(self.target.exists())
                ssh.assert_not_called()
                popen.assert_not_called()

    def test_worker_protocol_offset_length_and_header_errors_do_not_publish(self):
        cases = [self.worker_wire(protocol=2), self.worker_wire(offset=1), self.worker_wire(length=999),
                 b'{"ok": false, "error": "source changed"}\n', b'', b'not-json\n']
        for wire in cases:
            with self.subTest(wire=wire):
                self.partial.write_bytes(b'')
                self.save()
                state, _, _, popen = self.run_worker(wire)
                self.assertEqual(state['state'], 'interrupted')
                self.assertFalse(self.target.exists())
                self.assertEqual(popen.call_count, 1)

    def test_worker_header_disconnect_recommends_current_diagnostic_query(self):
        from test_user_visible_contract import REMOVED_HINT

        self.partial.write_bytes(b'')
        self.save()
        state, _, _, popen = self.run_worker(b'')
        self.assertEqual(state['state'], 'interrupted')
        self.assertIn('connection_query', state['message'])
        self.assertIn('diagnose', state['message'])
        self.assertIsNone(REMOVED_HINT.search(state['message']), state['message'])
        self.assertFalse(self.target.exists())
        self.assertEqual(popen.call_count, 1)

    def test_worker_interruption_keeps_checkpoint_and_never_reconnects(self):
        head = dict(ok=True, protocol=1, offset=0, path='/data/wjh/saved/model.bin', identity={'size': 10}, length=10)
        wire = json.dumps(head).encode() + b'\n' + b'first'
        self.partial.write_bytes(b'')
        self.save()
        state, _, _, popen = self.run_worker(wire)
        self.assertEqual(state['state'], 'interrupted')
        self.assertEqual(state['downloaded_bytes'], 5)
        self.assertEqual(state['partial_sha256'], hashlib.sha256(b'first').hexdigest())
        self.assertEqual(self.partial.read_bytes(), b'first')
        self.assertFalse(self.target.exists())
        self.assertEqual(popen.call_count, 1)

    def test_worker_cancellation_commits_consistent_partial_and_closes_only_child(self):
        self.partial.write_bytes(b'')
        self.save()
        triggered = []

        def cancel(handlers, stream):
            if not triggered:
                triggered.append(True)
                handlers[signal.SIGTERM](signal.SIGTERM, None)

        state, _, _, popen = self.run_worker(self.worker_wire(), on_read=cancel)
        self.assertEqual(state['state'], 'cancelled')
        self.assertEqual(state['downloaded_bytes'], 0)
        self.assertEqual(state['partial_sha256'], hashlib.sha256(b'').hexdigest())
        self.assertTrue(self.partial.exists())
        self.assertFalse(self.target.exists())
        self.assertEqual(popen.call_count, 1)

    def test_worker_bad_trailer_or_child_exit_keeps_partial_unpublished(self):
        original_wire = self.worker_wire(suffix=b'payload')
        cases = [(original_wire.replace(b'"stable": true', b'"stable": false'), 0),
                 (original_wire.replace(hashlib.sha256(b'payload').hexdigest().encode(), b'0' * 64), 0),
                 (original_wire, 1)]
        for wire, status in cases:
            with self.subTest(status=status, wire=wire):
                self.partial.write_bytes(b'')
                self.save()
                state, _, _, _ = self.run_worker(wire, child_status=status)
                self.assertEqual(state['state'], 'interrupted')
                self.assertEqual(self.partial.read_bytes(), b'payload')
                self.assertFalse(self.target.exists())

    def test_worker_publish_race_never_overwrites_competing_destination(self):
        self.partial.write_bytes(b'')
        self.save()
        state, _, _, _ = self.run_worker(self.worker_wire(suffix=b'payload'),
                                          before_publish=lambda: self.target.write_bytes(b'competitor'))
        self.assertEqual(state['state'], 'interrupted')
        self.assertEqual(self.target.read_bytes(), b'competitor')
        self.assertEqual(self.partial.read_bytes(), b'payload')

    def run_remote_source(self, payload):
        output = io.BytesIO()
        stdout = io.TextIOWrapper(output, encoding='utf-8')
        with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, 'stdout', stdout):
            try:
                exec(compile(self.files.REMOTE_SOURCE, '<download-remote-source>', 'exec'), {})
            except SystemExit as error:
                self.assertEqual(error.code, 1)
        stdout.flush()
        result = output.getvalue()
        stdout.detach()
        return result

    def test_remote_download_source_emits_json_binary_json_and_validates_prefix(self):
        code, data = self.base / 'remote-code', self.base / 'remote-data'
        code.mkdir()
        data.mkdir()
        source = data / 'binary.bin'
        content = b'prefix\x00\xff\n{"ok":false}\n'
        source.write_bytes(content)
        payload = dict(operation='download', path=str(source), roots=[str(code), str(data)], offset=6,
                       identity=None, prefix_sha256=hashlib.sha256(content[:6]).hexdigest())
        wire = self.run_remote_source(payload)
        head_bytes, rest = wire.split(b'\n', 1)
        head = json.loads(head_bytes)
        self.assertEqual(head['protocol'], 1)
        self.assertEqual(head['offset'], 6)
        self.assertEqual(head['length'], len(content) - 6)
        self.assertEqual(rest[:head['length']], content[6:])
        trailer = json.loads(rest[head['length']:])
        self.assertEqual(trailer, dict(ok=True, sha256=hashlib.sha256(content).hexdigest(), stable=True))
        for updates in ({'prefix_sha256': '0' * 64}, {'identity': {'size': 999}}, {'offset': 999}):
            with self.subTest(updates=updates):
                error = json.loads(self.run_remote_source(dict(payload, **updates)))
                self.assertFalse(error['ok'])
                self.assertFalse(error['uncertain'])

    def test_remote_download_source_rejects_escape_and_outside_symlinks(self):
        allowed = self.base / 'allowed'
        allowed.mkdir()
        outside = self.base / 'outside.bin'
        outside.write_bytes(b'must not leak')
        linked = allowed / 'linked.bin'
        linked.symlink_to(outside)
        for path in (str(outside), str(linked), str(allowed / '..' / outside.name)):
            with self.subTest(path=path):
                result = json.loads(self.run_remote_source(dict(operation='download', path=path,
                                                               roots=[str(allowed), str(allowed)], offset=0)))
                self.assertFalse(result['ok'])
                self.assertIn('越界', result['error'])
                self.assertNotIn(b'must not leak', json.dumps(result).encode())


if __name__ == '__main__':
    unittest.main()
