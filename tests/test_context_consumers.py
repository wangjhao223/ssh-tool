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


class ContextConsumerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-context-consumers-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf_file = self.config_dir / 'remote-ws.conf'
        self.common = ('DEFAULT_SERVER=alpha\nCODE_ROOT=/home/wjh/common\n'
                       'DATA_ROOT=/data/wjh/common\nCONDA_ROOT=/home/wjh/conda-common\n')
        self.conf_file.write_text('FORMAT_VERSION=2\n' + self.common, encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-beta\n  HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# isolated fixture\n', encoding='utf-8')
        (self.config_dir / 'servers.d').mkdir()
        for server in ('alpha', 'beta'):
            self.write_profile(server)
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_SERVER': 'alpha',
            'REMOTE_WS_PROJECT': 'env-project',
            'REMOTE_WS_TASK': 'context-consumers',
            'REMOTE_WS_LOGIN_GUI': '0',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        names = {'local_connection', 'file_tools', 'job_tools', 'project_tools',
                 'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp', 'remote_ws'}
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.start_patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.config = importlib.import_module('remote_ws.config')
        self.files = importlib.import_module('file_tools')
        self.jobs = importlib.import_module('job_tools')
        self.projects = importlib.import_module('project_tools')
        self.text = importlib.import_module('text_tools')
        self.tools = importlib.import_module('remote_ws_mcp')
        self.transport = importlib.import_module('remote_ws.transport')
        self.roots = ['/home/wjh/beta', '/data/wjh/beta', '/tmp', '/var/tmp', '/dev/shm']

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'home').exists())

    def write_profile(self, server, init=''):
        (self.config_dir / 'servers.d' / (server + '.conf')).write_text(
            f'CODE_ROOT=/home/wjh/{server}\nDATA_ROOT=/data/wjh/{server}\n'
            f'CONDA_ROOT=/home/wjh/conda-{server}\nCONDA_INIT={init}\n', encoding='utf-8')

    def file_cases(self):
        return [
            ('list', lambda args: self.files.file_call('list', args), {}),
            ('read', lambda args: self.files.file_call('read', args), {}),
            ('edit', lambda args: self.files.file_call('edit', args), {
                'expected_sha256': 'a' * 64,
                'edits': [{'old_text': 'before', 'new_text': 'after'}]}),
            ('search', self.text.search_text, {'query': 'needle'}),
            ('project-index', self.projects.read_project, {}),
            ('project-read', self.projects.read_project, {'files': [{'path': 'main.py'}]}),
        ]

    def test_file_consumers_resolve_once_and_share_selected_roots(self):
        for operation, handler, extra in self.file_cases():
            for path, expected in (('work/main.py', '/home/wjh/beta/work/main.py'),
                                   ('~/work', '/home/wjh/beta/work'),
                                   ('/data/wjh/beta/result', '/data/wjh/beta/result')):
                with self.subTest(operation=operation, path=path), \
                        mock.patch.object(self.config, '_select_server', wraps=self.config._select_server) as select, \
                        mock.patch.object(self.config, '_effective_config', wraps=self.config._effective_config) as effective, \
                        mock.patch.object(self.transport, 'remote_json', return_value={}) as remote:
                    handler(dict(server='srv-beta', path=path, **extra))
                    remote.assert_called_once()
                    self.assertEqual(remote.call_args.args[0], 'beta')
                    payload = remote.call_args.args[1]
                    self.assertEqual(payload['roots'], self.roots)
                    self.assertEqual(payload['path'], expected)
                    select.assert_called_once()
                    effective.assert_called_once()

    def test_file_consumers_reject_other_context_and_conda_roots(self):
        for operation, handler, extra in self.file_cases():
            for path in ('/home/wjh/alpha/private', '/data/wjh/alpha/private',
                         '/home/wjh/conda-beta/envs', '/home/wjh/beta-other/private'):
                with self.subTest(operation=operation, path=path), \
                        mock.patch.object(self.transport, 'remote_json') as remote:
                    with self.assertRaises(self.files.FileToolError):
                        handler(dict(server='beta', path=path, **extra))
                    remote.assert_not_called()

    def test_exec_and_background_use_one_context_for_cwd_guard_and_conda(self):
        for tool in (self.tools.t_exec, self.tools.t_run_background):
            for cwd in (None, 'work'):
                for init in ('', '/opt/beta-conda-init'):
                    self.write_profile('beta', init)
                    rdir = '/home/wjh/beta' + ('/work' if cwd else '')
                    args = dict(server='srv-beta', command='true',
                                conda_env='research', name='train', project='explicit-project')
                    if tool == self.tools.t_exec:
                        args.pop('name')
                        args.pop('project')
                    if cwd:
                        args['cwd'] = cwd
                    with self.subTest(tool=tool.__name__, cwd=cwd, init=init), \
                            mock.patch.object(self.tools.write_guard, 'find_write_violations',
                                              wraps=self.tools.write_guard.find_write_violations) as guard, \
                            mock.patch.object(self.tools, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
                        tool(args)
                        guard.assert_called_once()
                        self.assertEqual(guard.call_args.args[1:3], (rdir, 'research'))
                        context = guard.call_args.args[3]
                        self.assertEqual(self.config.trusted_roots(context), self.roots)
                        self.assertEqual(context['CONDA_ROOT'], '/home/wjh/conda-beta')
                        ssh.assert_called_once()
                        self.assertEqual(ssh.call_args.args[0], 'beta')
                        script = ssh.call_args.args[1]
                        self.assertIn('cd ' + rdir, script)
                        if init:
                            self.assertIn('source ' + init, script)
                            self.assertIn('source activate research', script)
                        else:
                            self.assertIn('source /home/wjh/conda-beta/bin/activate research', script)
                        self.assertNotIn('/home/wjh/conda-common', script)
                        if tool == self.tools.t_run_background:
                            self.assertIn('/data/wjh/beta/explicit-project/logs', script)

    def test_exec_and_background_keep_write_confirmation_boundary(self):
        for tool in (self.tools.t_exec, self.tools.t_run_background):
            args = dict(server='beta', command='touch /data/wjh/alpha/private',
                        name='train', project='explicit-project')
            if tool == self.tools.t_exec:
                args.pop('name')
                args.pop('project')
            with self.subTest(tool=tool.__name__), \
                    mock.patch.object(self.tools, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
                with self.assertRaises(self.tools.ToolError):
                    tool(args)
                ssh.assert_not_called()
                result = tool(dict(args, confirmed=True))
                ssh.assert_called_once()
                self.assertIn('用户已确认', result[0])

    def job_row(self, project):
        return dict(job_id='0123456789abcdef0123456789abcdef', name='train',
                    project=project, pid='123', status='running', identity_version=2,
                    log=f'/data/wjh/beta/{project}/logs/train.log')

    def test_jobs_find_history_tail_and_stop_use_selected_data_and_project(self):
        for project_arg, project in ((None, 'env-project'), ('explicit-project', 'explicit-project')):
            row = self.job_row(project)
            cases = [
                ('jobs', lambda args: self.tools.t_jobs(args), ['jobs']),
                ('find-name', lambda args: self.tools.find_job(
                    'beta', 'train', args.get('project'),
                    context=self.config.resolve_context(args.get('server'), args.get('project'))), ['jobs']),
                ('find-history', lambda args: self.tools.find_job(
                    'beta', row['job_id'], args.get('project'),
                    context=self.config.resolve_context(args.get('server'), args.get('project'))), ['jobs']),
                ('tail', lambda args: self.tools.t_tail_log(dict(args, job='train')), ['jobs', 'tail']),
                ('stop', lambda args: self.tools.t_stop_job(dict(args, job='train')), ['jobs', 'stop']),
            ]
            for case, handler, operations in cases:
                payloads = []

                def response(server, payload, **kwargs):
                    self.assertEqual(server, 'beta')
                    payloads.append(copy.deepcopy(payload))
                    if payload['operation'] == 'jobs':
                        return {'jobs': [copy.deepcopy(row)]}
                    return {'text': 'log output', 'signalled_pids': [123]}

                args = {'server': 'srv-beta'}
                if project_arg is not None:
                    args['project'] = project_arg
                with self.subTest(case=case, project=project), \
                        mock.patch.object(self.transport, 'remote_json', side_effect=response):
                    handler(args)
                    self.assertEqual([item['operation'] for item in payloads], operations)
                    for payload in payloads:
                        self.assertEqual(payload['roots'], self.roots)
                        if payload['operation'] == 'jobs':
                            self.assertEqual(payload['data_root'], '/data/wjh/beta')
                            self.assertEqual(payload['project'], project)
                            if case == 'find-history':
                                self.assertIsNone(payload['limit'])
                                self.assertEqual(payload['id_prefix'], row['job_id'][:12])
                        else:
                            self.assertEqual(payload['log'], row['log'])
                            if payload['operation'] == 'stop':
                                self.assertEqual(payload['expected'], row)
                            else:
                                self.assertEqual(payload['job_meta'], row)
                                self.assertEqual(payload['source_server'], 'beta')

    def test_find_job_absolute_log_scope_uses_selected_data_root(self):
        row = self.job_row('explicit-project')
        context = self.config.resolve_context('beta', 'explicit-project')
        with mock.patch.object(self.transport, 'remote_json', return_value={'job': row}) as remote:
            self.assertEqual(self.tools.find_job('beta', row['log'], 'explicit-project', context=context), row)
            self.assertEqual(remote.call_args.args[0], 'beta')
            self.assertEqual(remote.call_args.args[1]['roots'], self.roots)
            remote.reset_mock()
            with self.assertRaises(self.tools.ToolError):
                self.tools.find_job('beta', '/data/wjh/alpha/explicit-project/logs/train.log',
                                    'explicit-project', context=context)
            remote.assert_not_called()

    def test_init_project_uses_selected_code_and_data_roots(self):
        with mock.patch.object(self.tools, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
            result = self.tools.t_init_project({'server': 'srv-beta', 'project': 'new-project'})
        ssh.assert_called_once()
        self.assertEqual(ssh.call_args.args[0], 'beta')
        script = ssh.call_args.args[1]
        self.assertIn('/home/wjh/beta/new-project', script)
        for directory in ('data', 'checkpoints', 'results', 'logs'):
            self.assertIn('/data/wjh/beta/new-project/' + directory, script)
        self.assertNotIn('/common/', script)
        self.assertIn('/home/wjh/beta/new-project', result)
        self.assertIn('/data/wjh/beta/new-project', result)

    def test_new_download_resolves_once_and_pins_selected_roots(self):
        with mock.patch.object(self.config, '_select_server', wraps=self.config._select_server) as select, \
                mock.patch.object(self.config, '_effective_config', wraps=self.config._effective_config) as effective, \
                mock.patch.object(self.files, 'ensure_login') as login, \
                mock.patch.object(self.files, 'start_worker', side_effect=lambda state, fd: self.files.report(state)) as start:
            result = json.loads(self.files.download_file({'server': 'srv-beta', 'remote_path': 'model.bin'}))
        login.assert_called_once_with('beta')
        select.assert_called_once()
        effective.assert_called_once()
        start.assert_called_once()
        state = start.call_args.args[0]
        self.assertEqual(state['roots'], self.roots)
        self.assertEqual(state['server'], 'beta')
        self.assertEqual(state['remote_path'], '/home/wjh/beta/model.bin')
        self.assertEqual(Path(state['partial_path']).read_bytes(), b'')
        self.assertEqual(result['server'], 'beta')
        self.assertEqual(result['remote_path'], state['remote_path'])

    def test_resume_and_worker_reuse_saved_server_and_roots_without_resolving(self):
        task_id = 'b' * 32
        target = self.files.downloads_dir() / 'resumed.bin'
        partial = self.files.jobs_dir() / (task_id + '.part')
        prefix, suffix = b'previous-', b'remaining'
        partial.write_bytes(prefix)
        frozen_roots = ['/home/wjh/frozen-beta', '/data/wjh/frozen-beta', '/tmp', '/var/tmp', '/dev/shm']
        remote_path = '/data/wjh/frozen-beta/model.bin'
        digest = self.files.hashlib.sha256(prefix + suffix).hexdigest()
        state = dict(task_id=task_id, server='beta', roots=frozen_roots, remote_path=remote_path,
                     local_path=str(target), partial_path=str(partial), state='interrupted',
                     downloaded_bytes=len(prefix), total_size=len(prefix + suffix), created_at=1.0,
                     partial_sha256=self.files.hashlib.sha256(prefix).hexdigest(),
                     identity={'size': len(prefix + suffix)})
        self.files.atomic_state(state)
        forbidden = AssertionError('resume must not resolve current configuration')
        with mock.patch.object(self.config, 'resolve_context', side_effect=forbidden) as context, \
                mock.patch.object(self.config, 'effective_config', side_effect=forbidden) as effective, \
                mock.patch.object(self.config, '_select_server', side_effect=forbidden) as select, \
                mock.patch.object(self.files, 'roots_config', side_effect=forbidden) as roots, \
                mock.patch.object(self.files, 'ensure_login') as login, \
                mock.patch.object(self.files, 'start_worker', side_effect=lambda value, fd: self.files.report(value)) as start:
            self.files.download_control({'task_id': task_id, 'action': 'resume'})
            resumed = start.call_args.args[0]
            self.assertEqual(resumed['roots'], frozen_roots)
            self.assertEqual(resumed['server'], 'beta')
            login.assert_called_once_with('beta')
            header = dict(ok=True, protocol=1, offset=len(prefix), path=remote_path,
                          identity=state['identity'], length=len(suffix))
            trailer = dict(ok=True, stable=True, sha256=digest)
            wire = io.BytesIO(json.dumps(header).encode() + b'\n' + suffix + json.dumps(trailer).encode() + b'\n')
            child = mock.Mock()
            child.stdin = io.BytesIO()
            child.stdin.close = mock.Mock()
            child.stdout.fileno.return_value = 123456
            child.wait.return_value = 0
            child.poll.return_value = 0
            fd = self.files.active_lock(task_id)
            self.assertIsNotNone(fd)
            stream = importlib.import_module('remote_ws.download_stream')
            with mock.patch.object(self.files, 'ssh_command', return_value=['fixture-ssh']) as ssh, \
                    mock.patch.object(stream.subprocess, 'Popen', return_value=child), \
                    mock.patch.object(stream.subprocess, 'run', side_effect=OSError('no wslpath in fixture')), \
                    mock.patch.object(stream.signal, 'signal'), \
                    mock.patch.object(stream.select, 'select', return_value=([child.stdout], [], [])), \
                    mock.patch.object(stream.os, 'read', side_effect=lambda descriptor, length: wire.read(length)):
                self.files.worker(task_id, fd)
            ssh.assert_called_once_with('beta')
            payload = json.loads(child.stdin.getvalue())
            self.assertEqual(payload['roots'], frozen_roots)
            self.assertEqual(payload['path'], remote_path)
            self.assertEqual(payload['offset'], len(prefix))
            self.assertEqual(target.read_bytes(), prefix + suffix)
            self.assertEqual(self.files.load_state(task_id)['state'], 'completed')
            for resolver in (context, effective, select, roots):
                resolver.assert_not_called()

    def test_v1_default_and_explicit_default_server_have_identical_consumers(self):
        self.conf_file.write_text(self.common + 'CONDA_INIT_ALPHA=/opt/legacy-alpha\n', encoding='utf-8')
        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': ''}):
            for operation, handler, extra in self.file_cases():
                with self.subTest(operation=operation), \
                        mock.patch.object(self.transport, 'remote_json', return_value={}) as remote:
                    handler(dict(path='work', **extra))
                    implicit = copy.deepcopy((remote.call_args.args, remote.call_args.kwargs))
                    handler(dict(server='srv-alpha', path='work', **extra))
                    self.assertEqual((remote.call_args.args, remote.call_args.kwargs), implicit)
                    self.assertEqual(implicit[0][1]['roots'], [
                        '/home/wjh/common', '/data/wjh/common', '/tmp', '/var/tmp', '/dev/shm'])
            for tool in (self.tools.t_exec, self.tools.t_run_background, self.tools.t_init_project):
                with self.subTest(tool=tool.__name__), \
                        mock.patch.object(self.tools.uuid, 'uuid4', return_value=mock.Mock(hex='c' * 32)), \
                        mock.patch.object(self.tools, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
                    args = dict(command='true', name='train', project='v1-project', conda_env='research')
                    if tool == self.tools.t_exec:
                        args.pop('name')
                        args.pop('project')
                    tool(args)
                    implicit = copy.deepcopy((ssh.call_args.args, ssh.call_args.kwargs))
                    tool(dict(args, server='srv-alpha'))
                    self.assertEqual((ssh.call_args.args, ssh.call_args.kwargs), implicit)
                    if tool != self.tools.t_init_project:
                        self.assertIn('source /opt/legacy-alpha', implicit[0][1])
                    self.assertNotIn('/home/wjh/alpha/', implicit[0][1])
            row = self.job_row('v1-project')
            row['log'] = '/data/wjh/common/v1-project/logs/train.log'
            for tool in (self.tools.t_jobs, self.tools.t_tail_log, self.tools.t_stop_job):
                with self.subTest(tool=tool.__name__), \
                        mock.patch.object(self.transport, 'remote_json',
                                          side_effect=lambda *args, **kwargs: {'jobs': [copy.deepcopy(row)]}) as remote:
                    args = dict(project='v1-project', job='train')
                    tool(args)
                    implicit = copy.deepcopy([(call.args, call.kwargs) for call in remote.call_args_list])
                    remote.reset_mock()
                    tool(dict(args, server='srv-alpha'))
                    self.assertEqual([(call.args, call.kwargs) for call in remote.call_args_list], implicit)
                    for call_args, _ in implicit:
                        self.assertEqual(call_args[0], 'alpha')
                        self.assertEqual(call_args[1]['roots'][:2], ['/home/wjh/common', '/data/wjh/common'])

    def test_v1_new_download_default_and_explicit_server_match(self):
        self.conf_file.write_text(self.common, encoding='utf-8')
        snapshots = []

        def capture(state, fd):
            snapshots.append({key: state[key] for key in ('server', 'roots', 'remote_path', 'local_path')})
            return self.files.report(state)

        with mock.patch.dict(os.environ, {'REMOTE_WS_SERVER': ''}), \
                mock.patch.object(self.files, 'ensure_login') as login, \
                mock.patch.object(self.files, 'start_worker', side_effect=capture):
            self.files.download_file({'remote_path': 'model.bin'})
            self.files.download_file({'server': 'srv-alpha', 'remote_path': 'model.bin'})
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[0]['server'], 'alpha')
        self.assertEqual(snapshots[0]['remote_path'], '/home/wjh/common/model.bin')
        self.assertEqual(snapshots[0]['roots'], [
            '/home/wjh/common', '/data/wjh/common', '/tmp', '/var/tmp', '/dev/shm'])
        self.assertEqual(login.call_args_list, [mock.call('alpha'), mock.call('alpha')])

    def test_v1_explicit_server_overrides_environment_with_legacy_conda_init(self):
        self.conf_file.write_text(self.common + 'CONDA_INIT_BETA=/opt/legacy-beta\n', encoding='utf-8')
        with mock.patch.object(self.tools, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
            self.tools.t_exec({'server': 'srv-beta', 'command': 'true', 'conda_env': 'research'})
        self.assertEqual(ssh.call_args.args[0], 'beta')
        self.assertIn('cd /home/wjh/common', ssh.call_args.args[1])
        self.assertIn('source /opt/legacy-beta', ssh.call_args.args[1])
        self.assertIn('source activate research', ssh.call_args.args[1])


if __name__ == '__main__':
    unittest.main()
