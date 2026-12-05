import contextlib
import hashlib
import json
import os
from pathlib import Path
import unittest
from unittest import mock

import test_download_modules as download_tests


class SharedDownloadPoolTests(unittest.TestCase):
    start_patch = download_tests.DownloadModuleTests.start_patch
    owner = download_tests.DownloadModuleTests.owner
    patch = download_tests.DownloadModuleTests.patch
    state = download_tests.DownloadModuleTests.state
    save = download_tests.DownloadModuleTests.save
    worker_wire = download_tests.DownloadModuleTests.worker_wire
    run_worker = download_tests.DownloadModuleTests.run_worker
    tearDown = download_tests.DownloadModuleTests.tearDown

    def setUp(self):
        download_tests.DownloadModuleTests.setUp(self)
        del os.environ['REMOTE_WS_TASK']
        self.target = self.files.downloads_dir() / 'result.bin'
        self.partial = self.files.jobs_dir() / (self.task_id + '.part')

    def test_unset_task_uses_default_shared_pool(self):
        self.assertEqual(self.files.task_name(), 'default')
        self.assertEqual(self.files.downloads_dir(), self.base / 'downloads' / 'default')
        self.assertEqual(self.files.jobs_dir(), self.base / 'downloads' / 'default' / '.jobs')
        with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'default'}):
            self.assertEqual(self.files.downloads_dir(), self.target.parent)

    def test_default_history_is_visible_across_projects_and_working_directories(self):
        self.target.write_bytes(b'shared')
        self.save(state='completed', total_size=6, downloaded_bytes=6,
                  sha256=hashlib.sha256(b'shared').hexdigest())
        record = self.files.task_path(self.task_id)
        before = (record.read_bytes(), record.stat().st_mtime_ns)
        original_cwd = Path.cwd()
        with contextlib.ExitStack() as stack:
            stack.callback(os.chdir, original_cwd)
            for project in ('first-project', 'second-project'):
                cwd = self.base / project
                cwd.mkdir()
                os.chdir(cwd)
                with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': project}):
                    listing = json.loads(self.files.download_query({'action': 'list'}))
                    self.assertEqual([row['task_id'] for row in listing['tasks']], [self.task_id])
                    status = json.loads(self.files.download_query({
                        'action': 'status', 'task_id': self.task_id, 'verify_local': True}))
                    self.assertEqual(status['local_verification']['status'], 'verified')
        self.assertEqual((record.read_bytes(), record.stat().st_mtime_ns), before)

    def test_explicit_tasks_isolate_history_status_cancel_and_resume(self):
        self.save(state='cancelled')
        default_directory = self.files.downloads_dir()
        for task in ('task-one', 'task-two'):
            with self.subTest(task=task), mock.patch.dict(os.environ, {'REMOTE_WS_TASK': task}):
                self.assertNotEqual(self.files.downloads_dir(), default_directory)
                self.assertEqual(json.loads(self.files.download_query({'action': 'list'}))['tasks'], [])
                with self.assertRaises(self.files.FileToolError):
                    self.files.download_query({'action': 'status', 'task_id': self.task_id})
                for action in ('cancel', 'resume'):
                    with self.assertRaises(self.files.FileToolError):
                        self.files.download_control({'action': action, 'task_id': self.task_id})
        self.assertEqual(self.files.load_state(self.task_id)['state'], 'cancelled')

    def test_same_task_different_uuid_locks_coexist_and_release_independently(self):
        descriptors = []
        try:
            for task_id in (self.task_id, 'b' * 32):
                descriptor = self.files.active_lock(task_id)
                self.assertIsNotNone(descriptor)
                descriptors.append(descriptor)
                self.assertIsNone(self.files.active_lock(task_id))
                self.assertTrue(self.files.task_path(task_id).with_suffix('.lock').is_file())
            os.close(descriptors.pop(0))
            released = self.files.active_lock(self.task_id)
            self.assertIsNotNone(released)
            descriptors.append(released)
            self.assertIsNone(self.files.active_lock('b' * 32))
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    def test_same_uuid_lock_is_independent_in_explicit_task(self):
        default_fd = self.files.active_lock(self.task_id)
        self.assertIsNotNone(default_fd)
        try:
            with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'isolated'}):
                other_fd = self.files.active_lock(self.task_id)
                self.assertIsNotNone(other_fd)
                try:
                    self.assertIsNone(self.files.active_lock(self.task_id))
                finally:
                    os.close(other_fd)
            self.assertIsNone(self.files.active_lock(self.task_id))
        finally:
            os.close(default_fd)

    def test_same_task_starts_two_workers_with_independent_inherited_locks(self):
        retained = []
        launched = []

        def launch(state, descriptor):
            os.fstat(descriptor)
            self.assertIsNone(self.files.active_lock(state['task_id']))
            retained.append(os.dup(descriptor))
            launched.append((dict(state), descriptor))
            self.files.atomic_state(state)
            return self.files.report(state)

        try:
            with self.patch('download_file', 'ensure_login') as login, \
                    self.patch('download_file', 'start_worker', side_effect=launch):
                results = [json.loads(self.files.download_control({
                    'action': 'start', 'server': 'beta', 'remote_path': name}))
                    for name in ('first.bin', 'second.bin')]
            self.assertEqual([row['state'] for row in results], ['starting', 'starting'])
            self.assertEqual(len({row['task_id'] for row in results}), 2)
            self.assertEqual(login.call_args_list, [mock.call('beta'), mock.call('beta')])
            self.assertEqual(len(list(self.files.jobs_dir().glob('*.part'))), 2)
            for state, descriptor in launched:
                with self.assertRaises(OSError):
                    os.fstat(descriptor)
                self.assertIsNone(self.files.active_lock(state['task_id']))
                self.assertEqual(Path(state['partial_path']).read_bytes(), b'')
                self.assertEqual(state['partial_sha256'], hashlib.sha256(b'').hexdigest())
                self.assertEqual(state['roots'][:2], ['/home/wjh/beta', '/data/wjh/beta'])
        finally:
            for descriptor in retained:
                os.close(descriptor)
        for state, _ in launched:
            descriptor = self.files.active_lock(state['task_id'])
            self.assertIsNotNone(descriptor)
            os.close(descriptor)

    def test_same_uuid_concurrent_resume_is_busy_and_preserves_checkpoint(self):
        self.partial.write_bytes(b'saved')
        original = self.save(state='cancelled', downloaded_bytes=5,
                             partial_sha256=hashlib.sha256(b'saved').hexdigest())
        retained = []
        nested = []

        def launch(state, descriptor):
            retained.append(os.dup(descriptor))
            nested.append(json.loads(self.files.download_control({
                'action': 'resume', 'task_id': self.task_id})))
            return self.files.report(state)

        before = self.files.task_path(self.task_id).read_bytes()
        try:
            with self.patch('download_control', 'ensure_login') as login, \
                    self.patch('download_control', 'start_worker', side_effect=launch) as start, \
                    mock.patch.object(self.config, 'resolve_context',
                                      side_effect=AssertionError('resume must use roots snapshot')):
                result = json.loads(self.files.download_control({'action': 'resume', 'task_id': self.task_id}))
            self.assertEqual(result['phase'], 'verifying_local')
            self.assertEqual(nested[0]['state'], 'busy')
            self.assertEqual(nested[0]['task_id'], self.task_id)
            login.assert_called_once_with('beta')
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0]['roots'], original['roots'])
            self.assertEqual(self.files.task_path(self.task_id).read_bytes(), before)
            self.assertEqual(self.partial.read_bytes(), b'saved')
        finally:
            for descriptor in retained:
                os.close(descriptor)

    def test_worker_terminal_states_release_uuid_lock_without_unlocking_other_worker(self):
        for terminal in ('completed', 'interrupted', 'cancelled'):
            with self.subTest(terminal=terminal):
                if self.target.exists():
                    self.target.unlink()
                self.partial.write_bytes(b'')
                self.save()
                other_fd = self.files.active_lock('b' * 32)
                self.assertIsNotNone(other_fd)
                try:
                    callback = None
                    if terminal == 'cancelled':
                        import signal

                        def callback(handlers, source):
                            handlers[signal.SIGTERM](signal.SIGTERM, None)
                    wire = b'' if terminal == 'interrupted' else self.worker_wire(suffix=b'payload')
                    state, _, _, _ = self.run_worker(wire, on_read=callback)
                    self.assertEqual(state['state'], terminal)
                    self.assertIsNone(self.files.active_lock('b' * 32))
                    descriptor = self.files.active_lock(self.task_id)
                    self.assertIsNotNone(descriptor)
                    os.close(descriptor)
                    if terminal != 'completed':
                        self.assertTrue(self.partial.exists())
                        self.assertFalse(self.target.exists())
                finally:
                    os.close(other_fd)

    def test_invalid_uuid_cannot_create_lock(self):
        before = set(self.files.jobs_dir().iterdir())
        for task_id in (None, '', '../escape', 'A' * 32, 'a' * 31):
            with self.subTest(task_id=task_id), self.assertRaises(self.files.FileToolError):
                self.files.active_lock(task_id)
        self.assertEqual(set(self.files.jobs_dir().iterdir()), before)


if __name__ == '__main__':
    unittest.main()
