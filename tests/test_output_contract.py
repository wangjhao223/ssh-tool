import hashlib
import importlib
import io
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


class OutputContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-output-contract-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        (self.config_dir / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=fixture\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text('Host srv-fixture\n', encoding='utf-8')
        profiles = self.config_dir / 'servers.d'
        profiles.mkdir(mode=0o700)
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.code.mkdir()
        self.data.mkdir()
        (profiles / 'fixture.conf').write_text(
            f'CODE_ROOT={self.code}\nDATA_ROOT={self.data}\n'
            f'CONDA_ROOT={self.base}/conda\nCONDA_INIT=\n', encoding='utf-8')
        self.patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'), 'PATH': os.defpath,
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'output-contract', 'REMOTE_WS_PROJECT': 'research',
            'REMOTE_WS_SERVER': '', 'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        names = {'local_connection', 'file_tools', 'job_tools', 'project_tools',
                 'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp', 'remote_ws'}
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.entry = importlib.import_module('remote_ws_mcp')
        self.files = self.entry.file_tools
        self.jobs = self.entry.job_tools
        self.projects = importlib.import_module('project_tools')
        self.text = importlib.import_module('text_tools')
        self.transport = importlib.import_module('remote_ws.transport')

    def patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'home').exists())
        self.assertFalse((self.base / 'state').exists())
        self.assertEqual(list(self.base.rglob('.remote-ws-edit-*')), [])

    def source(self, source, payload, active=False):
        output = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        namespace = {'__name__': '__remote_fixture__'}
        with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, 'stdout', output):
            if active:
                prefix, body = source.split('try:\n    a = json.load(sys.stdin)', 1)
                exec(compile(prefix, '<remote-source>', 'exec'), namespace)
                namespace['matches'] = lambda *args: True
                namespace['proc'] = lambda *args: {}
                exec(compile('try:\n    a = json.load(sys.stdin)' + body,
                             '<remote-source>', 'exec'), namespace)
            else:
                exec(compile(source, '<remote-source>', 'exec'), namespace)
        output.flush()
        value = json.loads(output.buffer.getvalue())
        output.close()
        self.assertTrue(value.get('ok'), value)
        return value

    def call(self, tool, **arguments):
        result = self.entry.handle(dict(method='tools/call', params=dict(name=tool, arguments=arguments)))
        self.assertFalse(result['isError'], result)
        return json.loads(result['content'][0]['text'])

    def remote(self, server, payload, source=None, **kwargs):
        self.assertEqual(server, 'fixture')
        return self.source(source or self.files.REMOTE_SOURCE, payload)

    def test_login_failure_hints_use_local_script_not_removed_connect_tool(self):
        from test_user_visible_contract import REMOVED_HINT

        connection = self.entry.local_connection
        with mock.patch.object(connection, 'is_connected', return_value=False):
            result = self.entry.handle(dict(method='tools/call', params=dict(
                name='file_query', arguments=dict(action='read', path='missing.py'))))
        self.assertTrue(result['isError'], result)
        text = result['content'][0]['text']
        self.assertIsNone(REMOVED_HINT.search(text), text)
        self.assertIn(self.transport.connect_cmd('fixture'), text)
        self.assertIn('尚未执行', text)
        hint = self.transport.not_connected_hint('fixture')
        self.assertIsNone(REMOVED_HINT.search(hint), hint)
        self.assertIn(self.transport.connect_cmd('fixture'), hint)

    def test_exec_failure_hints_use_current_query_and_control_tools(self):
        from test_user_visible_contract import REMOVED_HINT

        cases = [
            (subprocess.TimeoutExpired('fixture-ssh', 3, output=b'partial'),
             None, ('job_query', 'job_control', '勿重跑', 'partial')),
            (None, (255, '', 'Permission denied (publickey).'), (self.transport.connect_cmd('fixture'),)),
            (None, (255, '', 'ssh: connect to host fixture port 22: Connection refused'),
             ('connection_query', 'diagnose')),
        ]
        for error, returned, expected in cases:
            with self.subTest(expected=expected), mock.patch.object(
                    self.entry.local_connection, 'is_connected', return_value=True), \
                    mock.patch.object(self.transport, 'bounded_run', side_effect=error,
                                      return_value=returned) as remote:
                result = self.entry.handle(dict(method='tools/call', params=dict(
                    name='exec', arguments=dict(command='true'))))
            self.assertTrue(result['isError'], result)
            text = result['content'][0]['text']
            self.assertIsNone(REMOVED_HINT.search(text), text)
            for item in expected:
                self.assertIn(item, text)
            remote.assert_called_once()

    def test_remote_failure_and_empty_job_hints_use_current_tools(self):
        from test_user_visible_contract import REMOVED_HINT

        row = dict(job_id='a' * 32, name='train', project='research', pid='123',
                   status='running', identity_version=2, log=str(self.data / 'train.log'))
        digest = hashlib.sha256(b'before').hexdigest()
        calls = [
            ('file_query', dict(action='read', path='main.py'), 'connection_query'),
            ('workspace_write', dict(action='edit', path='main.py', expected_sha256=digest,
                                    edits=[dict(old_text='before', new_text='after')]), 'file_query'),
            ('job_control', dict(action='stop', job=row['job_id']), 'job_query'),
        ]
        failures = [
            (subprocess.TimeoutExpired('fixture-ssh', 3), None),
            (None, subprocess.CompletedProcess([], 255, b'not-json', b'')),
            (None, subprocess.CompletedProcess([], 0,
                b'{"ok":false,"uncertain":true,"error":"fixture interrupted"}', b'')),
        ]
        for name, arguments, expected in calls:
            for error, returned in failures:
                if name == 'file_query' and returned and returned.returncode == 0:
                    continue
                with self.subTest(tool=name, error=error, returned=returned), \
                        mock.patch.dict(os.environ, {'REMOTE_WS_WORKER_IDLE_SEC': '0'}), \
                        mock.patch.object(self.entry.local_connection, 'is_connected', return_value=True), \
                        mock.patch.object(self.jobs, 'find_job', return_value=row), \
                        mock.patch.object(self.transport.subprocess, 'run', side_effect=error,
                                          return_value=returned) as remote:
                    result = self.entry.handle(dict(method='tools/call', params=dict(
                        name=name, arguments=arguments)))
                self.assertTrue(result['isError'], result)
                text = result['content'][0]['text']
                self.assertIsNone(REMOVED_HINT.search(text), text)
                self.assertIn(expected, text)
                remote.assert_called_once()
        with mock.patch.object(self.jobs, 'request', return_value={'jobs': []}):
            result = self.entry.handle(dict(method='tools/call', params=dict(
                name='job_query', arguments=dict(action='list'))))
        self.assertFalse(result['isError'], result)
        text = result['content'][0]['text']
        self.assertIsNone(REMOVED_HINT.search(text), text)
        self.assertIn('job_control', text)

    def test_environment_default_summary_and_verbose_notes_over_tool_dispatch(self):
        guides = self.entry.guide_tools
        notes = self.config_dir / 'server-guides'
        notes.mkdir(mode=0o700)
        path = notes / 'fixture.md'
        path.write_text('fixture-notes-marker\nsecond-note\n', encoding='utf-8')
        with mock.patch.object(guides, '_read_text', wraps=guides._read_text) as read:
            default = self.call('get_guide', topic='environment')
            read.assert_called_once_with(guides.TOPIC_DIR.parent, ('topics', 'environment.md'))
        self.assertEqual(default['server'], 'fixture')
        self.assertTrue(default['configured'])
        self.assertEqual(default['status'], 'configured')
        self.assertTrue(default['server_notes_available'])
        self.assertNotIn('fixture-notes-marker', default['text'])
        self.assertNotIn('server_notes_path', default)
        with mock.patch.object(guides, '_read_text', wraps=guides._read_text) as read:
            expanded = self.call('get_guide', topic='environment', verbose=True)
            self.assertEqual(read.call_args_list, [
                mock.call(guides.TOPIC_DIR.parent, ('topics', 'environment.md')),
                mock.call(guides.config.CONFIG_DIR, ('server-guides', 'fixture.md'),
                          optional=True, private=True)])
        self.assertEqual(expanded['server_notes_path'], str(path))
        self.assertIn('fixture-notes-marker', expanded['text'])
        self.assertTrue(expanded['text'].startswith(default['text']))
        self.assertIsNone(default['next_line'])
        self.assertIsNone(expanded['next_line'])

    def test_file_defaults_and_explicit_maximums_reach_remote_payloads(self):
        cases = [
            ('list', {}, dict(offset=0, limit=25, compact=True),
             dict(offset=2, limit=1000, compact=False)),
            ('read', {}, dict(ranges=[dict(start_line=1, max_lines=100)], compact=True,
                             multi_range=False, max_chars=3000),
             dict(max_lines=1000, max_chars=20000, compact=False)),
            ('outline', {}, dict(max_chars=2500, include_sha256=False),
             dict(max_chars=20000, include_sha256=True)),
            ('search', dict(query='needle'),
             dict(query='needle', context_lines=0, limit=8, max_chars=1800, include_sha256=False),
             dict(context_lines=10, limit=100, max_chars=12000, include_sha256=True)),
            ('search', dict(queries=['alpha', 'beta']),
             dict(queries=['alpha', 'beta'], context_lines=0, limit=8, max_chars=1800, include_sha256=False),
             dict(context_lines=10, limit=100, max_chars=12000, include_sha256=True)),
            ('project', {}, dict(depth=2, offset=0, limit=60, max_chars=4000),
             dict(depth=10, offset=2, limit=500, max_chars=20000)),
            ('project', dict(files=[dict(path='main.py')]),
             dict(files=[dict(path='main.py', start_line=1, max_lines=120)], max_chars=4000),
             dict(files=[dict(path='main.py', start_line=3, max_lines=2000)], max_chars=20000)),
            ('project', dict(files=[dict(path='main.py', ranges=[dict(start_line=1, max_lines=10)])]),
             dict(files=[dict(path='main.py', ranges=[dict(start_line=1, max_lines=10)])], max_chars=4000),
             dict(files=[dict(path='main.py', ranges=[dict(start_line=1, max_lines=10),
                                                      dict(start_line=20, max_lines=1990)])],
                  max_chars=20000)),
        ]
        for action, extra, defaults, expanded in cases:
            with self.subTest(action=action, extra=extra), mock.patch.object(
                    self.transport, 'remote_json', return_value={}) as remote:
                self.call('file_query', action=action, path='.', **extra)
                payload = remote.call_args.args[1]
                for key, value in defaults.items():
                    self.assertEqual(payload[key], value, key)
                self.call('file_query', action=action, path='.', **dict(extra, **expanded))
                payload = remote.call_args.args[1]
                for key, value in expanded.items():
                    if key == 'max_lines':
                        self.assertEqual(payload['ranges'][0]['max_lines'], value)
                    else:
                        self.assertEqual(payload[key], value, key)

    def test_exec_default_budget_and_explicit_expansion_preserve_failure(self):
        for arguments, cap in (({}, 2000), ({'max_output_chars': 30000}, 30000)):
            with self.subTest(arguments=arguments), mock.patch.object(
                    self.entry, 'ssh_run', return_value=(7, 'out', 'err', 0)) as remote:
                result = self.entry.handle(dict(method='tools/call', params=dict(
                    name='exec', arguments=dict(command='false', **arguments))))
            self.assertTrue(result['isError'])
            self.assertIn('exit_code: 7', result['content'][0]['text'])
            self.assertEqual(remote.call_args.kwargs, {'max_output_chars': cap})

    def test_job_defaults_and_explicit_expansion_preserve_tail_projection(self):
        row = dict(job_id='a' * 32, name='train', project='research', pid='123',
                   status='running', identity_version=2, log=str(self.data / 'train.log'),
                   start='start', last_write='last', gpus='0', conda_env='science')
        for arguments, limit in (({}, 5), ({'limit': 500, 'verbose': True}, 500)):
            with self.subTest(arguments=arguments), mock.patch.object(
                    self.jobs, 'request', return_value={'jobs': [row]}) as remote:
                result = self.entry.handle(dict(method='tools/call', params=dict(
                    name='job_query', arguments=dict(action='list', **arguments))))
                self.assertFalse(result['isError'])
                self.assertEqual(remote.call_args.kwargs['limit'], limit)
        for arguments, lines, cap in (({}, 10, 2000),
                                     ({'lines': 2000, 'max_chars': 12000}, 2000, 12000)):
            with self.subTest(arguments=arguments), mock.patch.object(
                    self.jobs, 'request', side_effect=[{'jobs': [row]},
                    dict(text='partial', cursor='opaque', more=False, pending_line=True)]) as remote:
                value = self.call('job_query', action='tail', job='train', **arguments)
                self.assertEqual(remote.call_args.kwargs['lines'], lines)
                self.assertEqual(remote.call_args.kwargs['max_chars'], cap)
                self.assertEqual(remote.call_args.kwargs['context_lines'], 2)
                self.assertEqual(value, dict(text='partial', cursor='opaque', more=False,
                                            pending_line=True, task_id='a' * 12, status='running'))

    def test_download_default_five_and_expanded_listing_do_not_rewrite_records(self):
        for index in range(8):
            self.files.atomic_state(dict(
                task_id=f'{index:032x}', state='completed', server='fixture',
                remote_path='/saved/model.bin',
                local_path=str(self.files.downloads_dir() / f'model-{index}.bin'),
                downloaded_bytes=0, total_size=0, created_at=float(index),
                roots=['/saved'], retained_extension={'protocol': 1}))
        directory = self.files.jobs_dir()
        before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                  for path in directory.glob('*.json')}
        default = self.call('download_query', action='list')
        with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': 'another-project'}):
            self.assertEqual(self.call('download_query', action='list'), default)
        with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'another-task'}):
            self.assertEqual(self.call('download_query', action='list')['tasks'], [])
        expanded = self.call('download_query', action='list', limit=100, verbose=True)
        self.assertEqual(len(default['tasks']), 5)
        self.assertEqual(default['next_offset'], 5)
        self.assertEqual(len(expanded['tasks']), 8)
        self.assertIsNone(expanded['next_offset'])
        self.call('download_query', action='status', task_id='0' * 32, verbose=True,
                  verify_local=True)
        self.assertEqual({path.name: (path.read_bytes(), path.stat().st_mtime_ns)
                          for path in directory.glob('*.json')}, before)

    def test_read_explicit_expansion_and_structured_mode_keep_sha_and_continuation(self):
        path = self.code / 'many.py'
        lines = [f'line {index:04d}\n' for index in range(1, 901)]
        path.write_text(''.join(lines), encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            default = self.call('file_query', action='read', path=path.name)
            expanded = self.call('file_query', action='read', path=path.name,
                                 max_lines=1000, max_chars=20000)
            structured = self.call('file_query', action='read', path=path.name,
                                   compact=False, max_lines=2, max_chars=20000)
        self.assertIsNotNone(default['next_line'])
        self.assertEqual(expanded['blocks'][0]['text'], ''.join(lines))
        self.assertIsNone(expanded['next_line'])
        self.assertEqual(default['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(structured['lines'], [dict(line=i, text=lines[i-1]) for i in (1, 2)])
        self.assertEqual(structured['next_line'], 3)

    def test_search_incomplete_match_budget_and_explicit_context_sha_expansion(self):
        path = self.code / 'search.py'
        path.write_text('before\nneedle\nafter\n' * 30, encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            limited = self.call('file_query', action='search', path=path.name,
                                query='needle', limit=2, context_lines=0, max_chars=256)
            expanded = self.call('file_query', action='search', path=path.name,
                                 query='needle', limit=100, context_lines=2,
                                 max_chars=12000, include_sha256=True)
        self.assertTrue(limited['incomplete'])
        self.assertEqual(limited['reason'], 'match_limit')
        self.assertEqual(limited['matches'], 2)
        self.assertIn('scanned_bytes', limited)
        self.assertNotIn('sha256', limited['files'][0])
        self.assertFalse(expanded.get('incomplete', False))
        self.assertEqual(expanded['matches'], 30)
        self.assertEqual(expanded['files'][0]['blocks'][0]['text'], path.read_text())
        self.assertEqual(expanded['files'][0]['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_search_output_budget_marks_incomplete_instead_of_claiming_complete(self):
        path = self.code / 'long.py'
        path.write_text(('needle ' + 'x' * 90 + '\n') * 10, encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            result = self.call('file_query', action='search', path=path.name,
                               query='needle', limit=100, max_chars=256)
        self.assertTrue(result['incomplete'])
        self.assertEqual(result['reason'], 'output_limit')
        self.assertLess(len(result['files'][0]['blocks'][0]['text']), len(path.read_text()))

    def test_project_depth_incomplete_and_explicit_index_pagination(self):
        folder = self.code / 'nested'
        for name in ('a', 'b', 'c'):
            (folder / name).mkdir(parents=True)
            (folder / name / 'main.py').write_text('content\n', encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            shallow = self.call('file_query', action='project', path='nested', depth=0,
                                limit=1, max_chars=512)
            expanded = self.call('file_query', action='project', path='nested', depth=10,
                                 limit=500, max_chars=20000)
            following = self.call('file_query', action='project', path='nested', depth=0,
                                  offset=shallow['next_offset'], limit=500, max_chars=20000)
        self.assertTrue(shallow['incomplete'])
        self.assertEqual(shallow['depth_limited'], 3)
        self.assertEqual(shallow['next_offset'], 1)
        self.assertFalse(expanded['incomplete'])
        self.assertIsNone(expanded['next_offset'])
        self.assertIn('a/main.py', expanded['index'])
        self.assertEqual(len((shallow['index'] + following['index']).splitlines()), 3)

    def test_project_batch_pending_can_be_replayed_without_losing_lines(self):
        for name in ('first.py', 'second.py'):
            (self.code / name).write_text((name + ' content\n') * 100, encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            page = self.call('file_query', action='project', path='.',
                             files=[{'path': name} for name in ('first.py', 'second.py')], max_chars=512)
            self.assertFalse(page['complete'])
            self.assertTrue(page['pending'])
            pages = [page]
            for _ in range(20):
                if not pages[-1]['pending']:
                    break
                pages.append(self.call('file_query', action='project', path='.',
                                       files=pages[-1]['pending'], max_chars=20000))
        self.assertTrue(pages[-1]['complete'])
        self.assertEqual(pages[-1]['pending'], [])
        for name in ('first.py', 'second.py'):
            content = ''.join(block['text'] for item in pages for file in item['files']
                              if file['path'] == name for block in file['blocks'])
            self.assertEqual(content, (self.code / name).read_text())

    def test_edit_default_omits_diff_explicit_diff_preserves_atomic_sha_contract(self):
        path = self.code / 'edit.py'
        path.write_text('before\n', encoding='utf-8')
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.remote):
            first = self.call('workspace_write', action='edit', path=path.name,
                              expected_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                              edits=[dict(old_text='before', new_text='after')])
            self.assertEqual(path.read_text(), 'after\n')
            self.assertEqual(first['sha256'], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertNotIn('diff', first)
            self.assertNotIn('change_lines', first)
            self.assertNotIn('diff_truncated', first)
            second = self.call('workspace_write', action='edit', path=path.name,
                               expected_sha256=first['sha256'], include_diff=True, max_chars=6000,
                               edits=[dict(old_text='after', new_text='expanded')])
        self.assertIn('-after\n', second['diff'])
        self.assertIn('+expanded\n', second['diff'])
        self.assertEqual(second['change_lines'], [1])
        self.assertFalse(second['diff_truncated'])
        self.assertEqual(path.read_text(), 'expanded\n')

    def tail(self, path, **parameters):
        payload = dict(operation='tail', roots=[str(self.code), str(self.data)], log=str(path),
                       lines=2, max_chars=256, cursor=None, source_server='fixture',
                       job_meta={'pid': '123'}, query=None, errors=False, context_lines=0)
        payload.update(parameters)
        return self.source(self.jobs.REMOTE_SOURCE, payload, active=True)

    def test_tail_cursor_keeps_partial_utf8_line_pending_until_completed(self):
        path = self.data / 'active.log'
        path.write_bytes(b'first\n' + '未完成'.encode()[:-1])
        page = self.tail(path)
        self.assertEqual(page['text'], 'first\n')
        self.assertTrue(page['pending_line'])
        self.assertFalse(page['more'])
        unchanged = self.tail(path, cursor=page['cursor'])
        self.assertEqual(unchanged['cursor'], page['cursor'])
        self.assertEqual(unchanged['text'], '')
        with path.open('ab') as stream:
            stream.write('未完成'.encode()[-1:] + b'\nnext\n')
        following = self.tail(path, cursor=page['cursor'], lines=2000, max_chars=12000)
        self.assertEqual(following['text'], '未完成\nnext\n')
        self.assertFalse(following.get('pending_line', False))
        self.assertFalse(following['more'])
        self.assertNotEqual(following['cursor'], page['cursor'])

    def test_filtered_tail_keeps_incomplete_traceback_pending(self):
        path = self.data / 'traceback.log'
        prefix = 'Traceback (most recent call last):\n  File "train.py", line 1\n'
        path.write_text(prefix, encoding='utf-8')
        page = self.tail(path, errors=True, lines=2000, max_chars=12000)
        self.assertTrue(page['pending_exception'])
        self.assertFalse(page['more'])
        self.assertEqual(page['text'], '')
        with path.open('a', encoding='utf-8') as stream:
            stream.write('RuntimeError: fixture failure\n')
        following = self.tail(path, errors=True, cursor=page['cursor'], lines=2000, max_chars=12000)
        self.assertEqual(following['text'], prefix + 'RuntimeError: fixture failure\n')
        self.assertFalse(following.get('pending_exception', False))
        self.assertFalse(following['more'])


if __name__ == '__main__':
    unittest.main()
