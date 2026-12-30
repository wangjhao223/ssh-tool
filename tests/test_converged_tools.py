import copy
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
REMOVED_TOOLS = {
    'connect', 'status', 'diagnose', 'run_background', 'stop_job', 'list_files',
    'read_file', 'search_text', 'read_project', 'edit_file', 'init_project',
    'download_file', 'jobs', 'tail_log', 'gpus', 'conda_envs', 'list_downloads',
    'download_status',
}
BRANCHES = {
    'connection_query': {
        'status': ({}, {'all': True, 'verbose': True}),
        'diagnose': ({}, {'timeout_sec': 3}),
    },
    'job_control': {
        'start': ({'command': 'true', 'name': 'train'},
                  {'project': 'research', 'cwd': 'research', 'conda_env': 'science',
                   'gpus': '0', 'confirmed': False}),
        'stop': ({'job': 'a' * 32}, {'project': 'research', 'force': False}),
    },
    'file_query': {
        'list': ({'path': 'research'}, {'offset': 0, 'limit': 50, 'compact': True}),
        'read': ({'path': 'research/app.py'}, {'start_line': 1, 'max_lines': 200,
                                            'max_chars': 6000, 'compact': True}),
        'search': ({'path': 'research', 'query': 'needle'},
                   {'queries': ['needle'], 'file_glob': '*.py', 'context_lines': 2, 'limit': 20,
                    'max_chars': 6000, 'case_sensitive': True, 'include_sha256': False,
                    'files_only': False}),
        'project': ({'path': 'research'}, {'depth': 4, 'offset': 0, 'limit': 150,
                                         'max_chars': 12000}),
        'outline': ({'path': 'research/app.py'}, {'max_chars': 2500, 'include_sha256': False}),
    },
    'workspace_write': {
        'edit': ({'path': 'research/app.py', 'expected_sha256': 'a' * 64,
                  'edits': [{'old_text': 'old', 'new_text': 'new'}]},
                 {'include_diff': True, 'max_chars': 1000}),
        'create': ({'path': 'research/new.py', 'content': 'print(1)\n'},
                   {'create_parents': True, 'executable': False}),
        'init': ({'project': 'research'}, {}),
    },
    'download_control': {
        'start': ({'remote_path': 'research/model.bin'}, {'local_path': 'model.bin'}),
        'cancel': ({'task_id': 'a' * 32}, {}),
        'resume': ({'task_id': 'a' * 32}, {}),
    },
    'job_query': {
        'list': ({}, {'project': 'research', 'limit': 10, 'verbose': False}),
        'tail': ({'job': 'a' * 32}, {'project': 'research', 'lines': 20,
                                    'cursor': 'cursor', 'max_chars': 6000,
                                    'query': 'error', 'errors': False, 'context_lines': 2}),
    },
    'resource_query': {
        'gpus': ({}, {}),
        'conda': ({}, {'name': 'science', 'details': False}),
    },
    'download_query': {
        'list': ({}, {'state': 'completed', 'offset': 0, 'limit': 10, 'verbose': False}),
        'status': ({'task_id': 'a' * 32}, {'wait_sec': 0, 'verbose': False,
                                        'verify_local': False}),
    },
    'upload_query': {
        'list': ({}, {'state': 'completed', 'offset': 0, 'limit': 10, 'verbose': False}),
        'status': ({'task_id': 'a' * 32}, {'wait_sec': 0, 'verbose': False}),
    },
    'upload_control': {
        'start': ({'local_path': 'model.bin', 'remote_path': 'research/model.bin'},
                  {'server': 'alpha', 'create_parents': True, 'executable': False}),
        'cancel': ({'task_id': 'a' * 32}, {}),
        'resume': ({'task_id': 'a' * 32}, {}),
    },
    'shell_query': {
        'list': ({}, {}),
        'read': ({'session_id': 'sh_0123abcd'}, {'cursor': 0, 'max_chars': 4000, 'tail': False,
                                                 'raw': False, 'wait_ms': 0, 'idle_ms': 250,
                                                 'expect': 'ready'}),
    },
}


class ConvergedToolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-converged-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        (self.config_dir / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n HostName alpha.invalid\n', encoding='utf-8')
        (self.config_dir / 'servers.d').mkdir()
        (self.config_dir / 'servers.d' / 'alpha.conf').write_text(
            'CODE_ROOT=/home/wjh\nDATA_ROOT=/data/wjh\nCONDA_ROOT=/opt/conda\nCONDA_INIT=\n',
            encoding='utf-8')
        self.patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'), 'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'converged-tests', 'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': 'research', 'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        names = {'local_connection', 'file_tools', 'job_tools', 'project_tools',
                 'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp', 'remote_ws'}
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'socket.socket',
                       'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.entry = importlib.import_module('remote_ws_mcp')
        self.files = importlib.import_module('file_tools')
        self.jobs = importlib.import_module('job_tools')
        self.projects = importlib.import_module('project_tools')
        self.text = importlib.import_module('text_tools')
        self.downloads = importlib.import_module('remote_ws.downloads')

    def patch(self, patch):
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'home').exists())

    def rpc(self, calls):
        requests = [dict(jsonrpc='2.0', id=index, method='tools/call',
                         params=dict(name=name, arguments=arguments))
                    for index, (name, arguments) in enumerate(calls, 1)]
        output = io.StringIO()
        with mock.patch.object(sys, 'stdin', io.StringIO(''.join(json.dumps(item) + '\n' for item in requests))), \
                mock.patch.object(sys, 'stdout', output):
            self.entry.main()
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        by_id = {item['id']: item for item in responses}
        self.assertEqual(set(by_id), set(range(1, len(calls) + 1)))
        return [by_id[index] for index in range(1, len(calls) + 1)]

    def call(self, name, arguments):
        result = self.rpc([(name, arguments)])[0]
        self.assertNotIn('error', result, result)
        return result['result']

    def test_removed_tools_are_not_registered_or_callable_over_json_rpc(self):
        names = {tool['name'] for tool in self.entry.handle({'method': 'tools/list'})['tools']}
        self.assertTrue(REMOVED_TOOLS.isdisjoint(names))
        responses = self.rpc([(name, {}) for name in sorted(REMOVED_TOOLS)])
        for response in responses:
            self.assertEqual(response['error']['code'], -32601, response)

    def test_schema_is_flat_typed_closed_and_not_deferred(self):
        forbidden = {'oneOf', 'anyOf', 'allOf', 'default', 'description',
                     'minimum', 'maximum', 'minItems', 'maxItems'}

        def check(schema):
            self.assertFalse(forbidden & set(schema), schema)
            self.assertIn('type', schema)
            if schema['type'] == 'object':
                self.assertIs(schema['additionalProperties'], False)
                self.assertTrue(set(schema.get('required', [])) <= set(schema['properties']))
                for item in schema['properties'].values():
                    check(item)
            elif schema['type'] == 'array':
                check(schema['items'])

        tools = self.entry.handle({'method': 'tools/list'})['tools']
        self.assertEqual(len(tools), 14)
        for tool in tools:
            self.assertNotIn('deferred', tool)
            self.assertNotIn('defer_loading', tool)
            check(tool['inputSchema'])
        schemas = {tool['name']: tool['inputSchema'] for tool in tools}
        for name in ('exec', 'job_control', 'shell_control'):
            self.assertEqual(schemas[name]['properties']['confirmed'], {'type': 'boolean'})
        self.assertEqual(schemas['shell_control']['required'], ['action'])
        self.assertEqual(schemas['shell_control']['properties']['action']['enum'],
                         ['open', 'write', 'resize', 'close'])
        for name, branches in BRANCHES.items():
            selector = 'resource' if name == 'resource_query' else 'action'
            required = [selector, 'path'] if name == 'file_query' else [selector]
            self.assertEqual(schemas[name]['required'], required)
            self.assertEqual(schemas[name]['properties'][selector]['enum'], list(branches))

    def test_all_selectors_required_known_and_strictly_typed(self):
        calls = []
        for name in BRANCHES:
            selector = 'resource' if name == 'resource_query' else 'action'
            calls.append((name, {}))
            calls.extend((name, {selector: value}) for value in
                         (None, '', 'unknown', True, 1, [], {}))
        for response in self.rpc(calls):
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('unexpected external access', response['result']['content'][0]['text'])
            self.assertNotIn('TypeError:', response['result']['content'][0]['text'])

    def test_cross_branch_fields_rejected_even_when_null_or_false(self):
        calls = []
        for name, branches in BRANCHES.items():
            selector = 'resource' if name == 'resource_query' else 'action'
            all_fields = set().union(*(set(required) | set(optional) for required, optional in branches.values()))
            for action, (required, optional) in branches.items():
                valid = dict(required, **{selector: action})
                rejected = all_fields - set(required) - set(optional)
                rejected.add('unknown')
                if name in ('download_query', 'upload_query'):
                    rejected.add('server')
                for field in rejected:
                    for value in (None, False):
                        calls.append((name, dict(valid, **{field: value})))
        for response in self.rpc(calls):
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('unexpected external access', response['result']['content'][0]['text'])

    def test_branch_required_fields_rejected_before_external_access(self):
        calls = []
        for name, branches in BRANCHES.items():
            selector = 'resource' if name == 'resource_query' else 'action'
            for action, (required, _) in branches.items():
                for field in required:
                    invalid = dict(required, **{selector: action})
                    del invalid[field]
                    calls.append((name, invalid))
        for response in self.rpc(calls):
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('unexpected external access', response['result']['content'][0]['text'])

    def test_branch_field_types_rejected_before_external_access(self):
        calls = []
        for name, branches in BRANCHES.items():
            selector = 'resource' if name == 'resource_query' else 'action'
            for action, (required, optional) in branches.items():
                for field, sample in dict(required, **optional).items():
                    for invalid in (None, 1 if type(sample) is bool else True, {}, []):
                        if type(invalid) is type(sample):
                            continue
                        calls.append((name, dict(required, **{selector: action, field: invalid})))
        for response in self.rpc(calls):
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('unexpected external access', response['result']['content'][0]['text'])
            self.assertNotIn('AttributeError:', response['result']['content'][0]['text'])
            self.assertNotIn('TypeError:', response['result']['content'][0]['text'])

    def test_connection_status_and_diagnose_keep_output_and_no_login(self):
        connection = self.entry.local_connection
        report = dict(state='network_failure', server='alpha', endpoint='alpha.invalid:22', summary='fixture diagnosis')
        with mock.patch.object(self.entry, 'connected', return_value=True) as connected, \
                mock.patch.object(connection, 'diagnose', return_value=report) as diagnose, \
                mock.patch.object(connection, 'request_login') as login:
            status = self.call('connection_query', {'action': 'status'})
            self.assertFalse(status['isError'], status)
            self.assertIn('alpha: session_present', status['content'][0]['text'])
            diagnosis = self.call('connection_query', {'action': 'diagnose'})
            self.assertFalse(diagnosis['isError'], diagnosis)
            self.assertIn('fixture diagnosis', diagnosis['content'][0]['text'])
        connected.assert_called_once_with('srv-alpha')
        diagnose.assert_called_once_with('alpha', timeout=3)
        login.assert_not_called()

    def test_file_branches_dispatch_and_preserve_arguments(self):
        search_req, search_opt = BRANCHES['file_query']['search']
        search_common = {k: v for k, v in search_opt.items() if k != 'queries'}
        cases = [
            ('list', self.files, 'file_call', ('list',),
             dict(action='list', server='alpha', **BRANCHES['file_query']['list'][0],
                  **BRANCHES['file_query']['list'][1])),
            ('read', self.files, 'file_call', ('read',),
             dict(action='read', server='alpha', **BRANCHES['file_query']['read'][0],
                  **BRANCHES['file_query']['read'][1])),
            ('search-query', self.text, 'search_text', (),
             dict(action='search', server='alpha', **search_req, **search_common)),
            ('search-queries', self.text, 'search_text', (),
             dict(action='search', server='alpha', path='research',
                  queries=['needle', 'other'], **search_common)),
            ('project-index', self.projects, 'read_project', (),
             dict(action='project', server='alpha', **BRANCHES['file_query']['project'][0],
                  **BRANCHES['file_query']['project'][1])),
            ('project-ranges', self.projects, 'read_project', (),
             dict(action='project', server='alpha', path='research',
                  files=[dict(path='app.py', ranges=[dict(start_line=1, max_lines=5)])],
                  max_chars=4000)),
            ('outline', self.files, 'outline_file', (),
             dict(action='outline', server='alpha', **BRANCHES['file_query']['outline'][0],
                  **BRANCHES['file_query']['outline'][1])),
        ]
        for label, module, method, prefix, arguments in cases:
            original = copy.deepcopy(arguments)
            with self.subTest(case=label), mock.patch.object(module, method, return_value='unchanged output') as handler:
                result = self.call('file_query', arguments)
                self.assertEqual(result, dict(content=[dict(type='text', text='unchanged output')], isError=False))
                handler.assert_called_once_with(*prefix, {key: value for key, value in arguments.items() if key != 'action'})
                self.assertEqual(arguments, original)

    def test_workspace_branches_dispatch_and_preserve_arguments(self):
        for action, module, method, prefix in (
                ('edit', self.files, 'file_call', ('edit',)),
                ('init', self.projects, 't_init_project', ())):
            required, optional = BRANCHES['workspace_write'][action]
            arguments = dict(action=action, **required, **optional)
            with self.subTest(action=action), mock.patch.object(module, method, return_value=('unchanged failure', True)) as handler:
                result = self.call('workspace_write', arguments)
                self.assertTrue(result['isError'])
                self.assertEqual(result['content'][0]['text'], 'unchanged failure')
                handler.assert_called_once_with(*prefix, {key: value for key, value in arguments.items() if key != 'action'})

    def test_nested_structures_and_exclusions_rejected(self):
        calls = [
            ('file_query', dict(action='read', path='a', ranges=[{}])),
            ('file_query', dict(action='read', path='a', ranges=[dict(start_line=True, max_lines=1)])),
            ('file_query', dict(action='read', path='a', ranges=[dict(start_line=1, max_lines=1, unknown=None)])),
            ('file_query', dict(action='read', path='a', ranges=[dict(start_line=1, max_lines=1)], compact=False)),
            ('file_query', dict(action='project', path='a', files=[{}])),
            ('file_query', dict(action='project', path='a', files=[dict(path='b', unknown=False)])),
            ('file_query', dict(action='project', path='a', files=[dict(path='b')], depth=4)),
            ('file_query', dict(action='project', path='a', files=[
                dict(path='b', start_line=1, ranges=[dict(start_line=1, max_lines=1)])])),
            ('file_query', dict(action='project', path='a', files=[dict(path='b', ranges=[{}])])),
            ('file_query', dict(action='project', path='a', files=[
                dict(path='b', ranges=[dict(start_line=1, max_lines=1, unknown=None)])])),
            ('file_query', dict(action='search', path='a', query='x', queries=['y'])),
            ('file_query', dict(action='search', path='a', queries=[])),
            ('file_query', dict(action='search', path='a', queries=[1])),
            ('file_query', dict(action='outline', path='a', compact=True)),
            ('workspace_write', dict(action='edit', path='a', expected_sha256='a' * 64, edits=[{}])),
            ('workspace_write', dict(action='edit', path='a', expected_sha256='a' * 64,
                                     edits=[dict(old_text='old', new_text='new', unknown=None)])),
        ]
        for response in self.rpc(calls):
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('unexpected external access', response['result']['content'][0]['text'])

    def test_exec_confirmed_is_boolean_and_unknown_fields_rejected(self):
        for arguments in ({'command': 'true', 'confirmed': 1},
                          {'command': 'true', 'confirmed': None},
                          {'command': 'true', 'unknown': False},
                          {'command': True}):
            with self.subTest(arguments=arguments):
                result = self.call('exec', arguments)
                self.assertTrue(result['isError'], result)
                self.assertNotIn('unexpected external access', result['content'][0]['text'])
    def test_job_start_stop_success_and_identity_failure_over_json_rpc(self):
        with mock.patch.object(self.entry, 'ssh_run', return_value=(0, 'pid=123 status=running', '', 0)) as ssh:
            started = self.call('job_control', dict(action='start', command='true', name='train'))
        self.assertFalse(started['isError'], started)
        self.assertIn('project=research name=train task_id=', started['content'][0]['text'])
        ssh.assert_called_once()
        self.assertEqual(ssh.call_args.args[0], 'alpha')
        self.assertIn('/data/wjh/research/logs', ssh.call_args.args[1])
        self.assertIn('setsid bash -c', ssh.call_args.args[1])
        row = dict(job_id='a' * 32, name='train', project='research', pid='123',
                   status='running', identity_version=2, log='/data/wjh/research/logs/train.log')
        with mock.patch.object(self.jobs, 'find_job', return_value=row) as find, \
                mock.patch.object(self.jobs, 'request', return_value=dict(signalled_pids=[123], remaining_pids=[])) as remote:
            stopped = self.call('job_control', dict(action='stop', job='a' * 32, force=True))
        self.assertFalse(stopped['isError'], stopped)
        self.assertEqual(json.loads(stopped['content'][0]['text'])['signalled_pids'], [123])
        self.assertIs(find.call_args.kwargs['unique'], True)
        remote.assert_called_once_with('alpha', 'stop', log=row['log'], expected=row, force=True)
        for status in ('legacy/unverified', 'identity_mismatch'):
            with self.subTest(status=status), mock.patch.object(self.jobs, 'find_job', return_value=dict(row, status=status)), \
                    mock.patch.object(self.jobs, 'request') as remote:
                result = self.call('job_control', dict(action='stop', job='a' * 32))
                self.assertTrue(result['isError'])
                self.assertIn('未发送信号', result['content'][0]['text'])
                remote.assert_not_called()

    def test_job_start_confirmed_preserves_write_guard_over_json_rpc(self):
        arguments = dict(action='start', command='touch /etc/forbidden', name='train')
        with mock.patch.object(self.entry, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
            denied = self.call('job_control', arguments)
            self.assertTrue(denied['isError'], denied)
            ssh.assert_not_called()
            confirmed = self.call('job_control', dict(arguments, confirmed=True))
            self.assertFalse(confirmed['isError'], confirmed)
            self.assertIn('用户已确认', confirmed['content'][0]['text'])
            ssh.assert_called_once()

    def test_download_start_cancel_resume_use_current_task_and_saved_roots(self):
        launched = []

        def launch(state, fd):
            launched.append((copy.deepcopy(state), fd))
            self.files.atomic_state(state)
            return self.files.report(state)

        with mock.patch.object(self.files, 'ensure_login') as login, \
                mock.patch.object(self.files, 'start_worker', side_effect=launch):
            result = self.call('download_control', dict(action='start', remote_path='research/model.bin',
                                                       local_path='model.bin'))
            self.assertFalse(result['isError'], result)
            started = json.loads(result['content'][0]['text'])
            task_id = started['task_id']
            record = json.loads(self.files.task_path(task_id).read_text(encoding='utf-8'))
            self.assertEqual(record['remote_path'], '/home/wjh/research/model.bin')
            self.assertEqual(Path(record['partial_path']).parent, self.files.jobs_dir())
            self.assertEqual(Path(record['partial_path']).name, task_id + '.part')
            self.assertEqual(record['state'], 'starting')
            self.assertEqual(len(launched), 1)
            with self.assertRaises(OSError):
                os.fstat(launched[0][1])
            record.update(state='cancelled', phase='transferring')
            self.files.atomic_state(record)
            cancelled = self.call('download_control', dict(action='cancel', task_id=task_id))
            self.assertFalse(cancelled['isError'], cancelled)
            self.assertEqual(json.loads(cancelled['content'][0]['text'])['state'], 'cancelled')
            record_bytes = self.files.task_path(task_id).read_bytes()
            status = self.call('download_query', dict(action='status', task_id=task_id))
            listing = self.call('download_query', dict(action='list'))
            self.assertFalse(status['isError'], status)
            self.assertFalse(listing['isError'], listing)
            self.assertEqual(json.loads(listing['content'][0]['text'])['tasks'][0]['task_id'], task_id)
            self.assertEqual(self.files.task_path(task_id).read_bytes(), record_bytes)
            with mock.patch.object(self.entry.config, 'resolve_context', side_effect=AssertionError('resume must use saved roots')):
                resumed = self.call('download_control', dict(action='resume', task_id=task_id))
            self.assertFalse(resumed['isError'], resumed)
            self.assertEqual(json.loads(resumed['content'][0]['text'])['phase'], 'verifying_local')
            self.assertEqual(launched[1][0]['roots'], record['roots'])
            self.assertEqual(login.call_args_list, [mock.call('alpha'), mock.call('alpha')])
            with self.assertRaises(OSError):
                os.fstat(launched[1][1])
            with mock.patch.dict(os.environ, {'REMOTE_WS_TASK': 'other-task'}):
                inaccessible = self.call('download_control', dict(action='cancel', task_id=task_id))
                self.assertTrue(inaccessible['isError'], inaccessible)
    def test_file_queries_and_edit_execute_real_remote_sources_end_to_end(self):
        code = self.base / 'code'
        data = self.base / 'data'
        project = code / 'research'
        project.mkdir(parents=True)
        data.mkdir()
        source = project / 'app.py'
        source.write_text('def greet(name):\n    return "needle old"\nsecond line\n', encoding='utf-8')
        (self.config_dir / 'servers.d' / 'alpha.conf').write_text(
            f'CODE_ROOT={code}\nDATA_ROOT={data}\nCONDA_ROOT=/opt/conda\nCONDA_INIT=\n',
            encoding='utf-8')

        def execute(server, payload, timeout=120, source=None):
            self.assertEqual(server, 'alpha')
            self.assertGreater(timeout, 0)
            output = io.BytesIO()
            with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                    mock.patch.object(sys, 'stdout', mock.Mock(buffer=output)):
                exec(compile(source, '<converged-remote-source>', 'exec'), {})
            value = json.loads(output.getvalue())
            self.assertTrue(value['ok'], value)
            return value

        with mock.patch.object(self.entry.transport, 'remote_json', side_effect=execute) as remote:
            listing = self.call('file_query', dict(action='list', path='research'))
            self.assertFalse(listing['isError'], listing)
            listing_val = json.loads(listing['content'][0]['text'])
            self.assertIn('index', listing_val)
            self.assertNotIn('entries', listing_val)
            self.assertIn('file "app.py"', listing_val['index'])
            legacy_list = self.call('file_query', dict(action='list', path='research', compact=False))
            self.assertFalse(legacy_list['isError'], legacy_list)
            self.assertEqual(json.loads(legacy_list['content'][0]['text'])['entries'][0]['name'], 'app.py')
            outlined = self.call('file_query', dict(action='outline', path='research/app.py',
                                                    include_sha256=True))
            self.assertFalse(outlined['isError'], outlined)
            outline_val = json.loads(outlined['content'][0]['text'])
            self.assertEqual(outline_val['language'], 'python')
            self.assertIn('def greet(name)', outline_val['outline'])
            self.assertEqual(outline_val['symbols'], 1)
            read = self.call('file_query', dict(action='read', path='research/app.py',
                                               ranges=[dict(start_line=2, max_lines=1)]))
            self.assertFalse(read['isError'], read)
            value = json.loads(read['content'][0]['text'])
            self.assertEqual(value['blocks'][0]['text'], '    return "needle old"\n')
            digest = value['sha256']
            self.assertEqual(outline_val['sha256'], digest)
            search = self.call('file_query', dict(action='search', path='research', query='needle'))
            self.assertFalse(search['isError'], search)
            search_val = json.loads(search['content'][0]['text'])
            self.assertEqual(search_val['matches'], 1)
            self.assertNotIn('matched_queries', search_val['files'][0])
            multi_search = self.call('file_query', dict(action='search', path='research',
                                                        queries=['needle', 'second']))
            self.assertFalse(multi_search['isError'], multi_search)
            multi_val = json.loads(multi_search['content'][0]['text'])
            self.assertEqual(multi_val['matches'], 2)
            self.assertEqual(multi_val['files'][0]['matched_queries'], ['needle', 'second'])
            index = self.call('file_query', dict(action='project', path='research'))
            self.assertFalse(index['isError'], index)
            self.assertIn('app.py', json.loads(index['content'][0]['text'])['index'])
            batch = self.call('file_query', dict(action='project', path='research',
                                                files=[dict(path='app.py', start_line=3, max_lines=1)]))
            self.assertFalse(batch['isError'], batch)
            batch_value = json.loads(batch['content'][0]['text'])
            self.assertTrue(batch_value['complete'])
            self.assertEqual(batch_value['files'][0]['blocks'][0]['text'], 'second line\n')
            multi_batch = self.call('file_query', dict(
                action='project', path='research',
                files=[dict(path='app.py', ranges=[
                    dict(start_line=1, max_lines=1), dict(start_line=3, max_lines=1)])]))
            self.assertFalse(multi_batch['isError'], multi_batch)
            multi_batch_val = json.loads(multi_batch['content'][0]['text'])
            self.assertTrue(multi_batch_val['complete'])
            self.assertEqual([b['text'] for b in multi_batch_val['files'][0]['blocks']],
                             ['def greet(name):\n', 'second line\n'])
            edited = self.call('workspace_write', dict(action='edit', path='research/app.py',
                                                       expected_sha256=digest,
                                                       edits=[dict(old_text='old', new_text='new')]))
            self.assertFalse(edited['isError'], edited)
            self.assertEqual(source.read_text(encoding='utf-8'),
                             'def greet(name):\n    return "needle new"\nsecond line\n')
            self.assertEqual(remote.call_count, 10)


if __name__ == '__main__':
    unittest.main()
