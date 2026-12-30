import hashlib
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
EXPECTED_TOOLS = {
    'get_guide', 'connection_query', 'resource_query', 'exec', 'job_query',
    'job_control', 'file_query', 'workspace_write', 'download_query', 'download_control',
    'upload_query', 'upload_control', 'shell_query', 'shell_control',
}


class CommandModuleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-command-tests-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.code = self.base / 'beta-code'
        self.data = self.base / 'beta-data'
        self.conda = self.base / 'beta-conda'
        self.config_text = (
            'FORMAT_VERSION=2\nDEFAULT_SERVER=alpha\n'
            f'CODE_ROOT={self.base}/shared-code\n'
            f'DATA_ROOT={self.base}/shared-data\n'
            f'CONDA_ROOT={self.base}/shared-conda\n'
        )
        (self.config_dir / 'remote-ws.conf').write_text(self.config_text, encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-alpha\n  HostName alpha.invalid\n'
            'Host srv-beta\n  HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# isolated fixture\n', encoding='utf-8')
        (self.config_dir / 'servers.d').mkdir()
        self.write_profile()
        self.start_patch(mock.patch.dict(os.environ, {
            'HOME': str(self.base / 'home'),
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'command-tests',
            'REMOTE_WS_SERVER': 'alpha',
            'REMOTE_WS_PROJECT': 'research',
            'REMOTE_WS_LOGIN_GUI': '0',
            'PYTHONDONTWRITEBYTECODE': '1',
        }, clear=True))
        self.start_patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.start_patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        names = {'local_connection', 'file_tools', 'job_tools', 'project_tools',
                 'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp',
                 'download_worker', 'upload_worker', 'remote_ws'}
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.real_popen = subprocess.Popen
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.start_patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.tools = importlib.import_module('remote_ws_mcp')
        self.config = importlib.import_module('remote_ws.config')
        self.validation = importlib.import_module('remote_ws.validation')
        self.transport = importlib.import_module('remote_ws.transport')
        self.connection = importlib.import_module('local_connection')
        self.files = importlib.import_module('file_tools')
        self.jobs = importlib.import_module('job_tools')

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def owner(self, name):
        if name == 'ssh_run':
            return self.transport
        if name == 'find_job':
            return self.jobs
        return inspect.getmodule(getattr(self.tools, name))

    def patch(self, function, name, **kwargs):
        if function == 'ssh_run' and name == 'connected':
            return mock.patch.object(self.connection, 'is_connected', **kwargs)
        return mock.patch.object(self.owner(function), name, **kwargs)

    def write_profile(self, init=''):
        (self.config_dir / 'servers.d' / 'beta.conf').write_text(
            f'CODE_ROOT={self.code}\nDATA_ROOT={self.data}\n'
            f'CONDA_ROOT={self.conda}\nCONDA_INIT={init}\n', encoding='utf-8')

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'home').exists())
        self.assertFalse((self.base / 'state').exists())
        self.assertEqual((self.config_dir / 'remote-ws.conf').read_text(encoding='utf-8'), self.config_text)

    def row(self, **updates):
        row = dict(job_id='0123456789abcdef0123456789abcdef', name='train',
                   project='research', pid='123', status='running', identity_version=2,
                   log=str(self.data / 'research/logs/train.log'),
                   start='2026-01-01', last_write='2026-01-02', gpus='0', conda_env='science')
        row.update(updates)
        return row

    def test_limited_text_keeps_unicode_head_tail_and_bounded_storage(self):
        buffer = self.tools.LimitedText(512)
        content = ('开始' + '中' * 10000 + '结束').encode('utf-8')
        for offset in range(0, len(content), 7):
            buffer.feed(content[offset:offset + 7])
            self.assertLessEqual(len(buffer.head) + len(buffer.tail), 512)
        buffer.feed(b'', final=True)
        rendered = buffer.render(256)
        self.assertEqual(buffer.count, 10004)
        self.assertLessEqual(len(rendered), 256)
        self.assertTrue(rendered.startswith('开始'))
        self.assertTrue(rendered.endswith('结束'))
        self.assertIn('省略', rendered)
        self.assertNotIn('\ufffd', rendered)

    def test_limited_text_preserves_short_output_and_replaces_invalid_utf8(self):
        for content, expected in ((b'', ''), ('正常'.encode(), '正常'), (b'a\xffb', 'a\ufffdb')):
            with self.subTest(content=content):
                buffer = self.tools.LimitedText(512)
                buffer.feed(content, final=True)
                self.assertEqual(buffer.render(512), expected)

    def test_bounded_run_drains_both_large_pipes_to_eof(self):
        guard = (
            'import sys\n'
            'def deny(event, args):\n'
            '    if event.startswith("socket.") or event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):\n'
            '        raise RuntimeError("external access forbidden")\n'
            'sys.addaudithook(deny)\n'
        )
        script = guard + (
            'import os, threading\n'
            'def emit(fd, label):\n'
            '    data = label + ("中" * 100000).encode() + label\n'
            '    while data:\n'
            '        data = data[os.write(fd, data):]\n'
            'threads = [threading.Thread(target=emit, args=(fd, label)) for fd, label in ((1, b"OUT"), (2, b"ERR"))]\n'
            'for thread in threads: thread.start()\n'
            'for thread in threads: thread.join()\n'
            'sys.exit(7)\n'
        )
        command = [sys.executable, '-B', '-c', script]
        children = []

        def spawn(actual, **kwargs):
            self.assertEqual(actual, command)
            children.append(self.real_popen(actual, **kwargs))
            return children[-1]

        with mock.patch.object(self.owner('bounded_run').subprocess, 'Popen', side_effect=spawn) as popen:
            rc, out, err = self.tools.bounded_run(command, 15, 1024)
        popen.assert_called_once()
        self.assertEqual(rc, 7)
        self.assertLessEqual(len(out) + len(err), 1024)
        for text, label in ((out, 'OUT'), (err, 'ERR')):
            self.assertTrue(text.startswith(label), text)
            self.assertTrue(text.endswith(label), text)
            self.assertIn('省略', text)
            self.assertNotIn('\ufffd', text)
        self.assertEqual(children[0].poll(), 7)
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(children[0].stderr.closed)

    def test_bounded_run_timeout_keeps_partial_output_and_reaps_child(self):
        module = self.owner('bounded_run')
        child = mock.Mock()
        child.stdout, child.stderr = io.BytesIO(), io.BytesIO()
        child.poll.return_value = None
        selector = mock.MagicMock()
        selector.__enter__.return_value = selector
        selector.get_map.return_value = {1: True}
        out, err = module.LimitedText(512), module.LimitedText(512)
        keys = [mock.Mock(fd=101, data=out), mock.Mock(fd=102, data=err)]

        def register(stream, events, buffer):
            keys[0 if stream is child.stdout else 1].data = buffer

        selector.register.side_effect = register
        selector.select.return_value = [(key, 1) for key in keys]
        with mock.patch.object(module.subprocess, 'Popen', return_value=child) as popen, \
                mock.patch.object(module.selectors, 'DefaultSelector', return_value=selector), \
                mock.patch.object(module.time, 'monotonic', side_effect=[0, 0, 2]), \
                mock.patch.object(module.os, 'read', side_effect=[b'partial-out', b'partial-err']):
            with self.assertRaises(subprocess.TimeoutExpired) as raised:
                self.tools.bounded_run(['fixture-only'], 1, 512)
        popen.assert_called_once()
        self.assertEqual(raised.exception.stdout, b'partial-out')
        self.assertEqual(raised.exception.stderr, b'partial-err')
        child.kill.assert_called_once_with()
        child.wait.assert_called_once_with()
        self.assertTrue(child.stdout.closed)
        self.assertTrue(child.stderr.closed)

    def test_ssh_run_timeout_is_uncertain_and_never_retried(self):
        error = subprocess.TimeoutExpired('fixture-ssh', 4, output=b'partial-out', stderr=b'partial-err')
        with self.patch('ssh_run', 'connected', return_value=True), \
                mock.patch.object(self.connection, 'ssh_args', return_value=['fixture-ssh']), \
                self.patch('ssh_run', 'bounded_run', side_effect=error) as run:
            with self.assertRaisesRegex(self.tools.ToolError, '状态不确定.*先用 job_query.*查任务/日志') as raised:
                self.tools.ssh_run('beta', 'true', 4, max_output_chars=512)
        run.assert_called_once()
        self.assertIn('勿重跑', str(raised.exception))
        self.assertIn('job_control(action=start)', str(raised.exception))
        self.assertNotIn('run_background', str(raised.exception))
        self.assertIn('partial-outpartial-err', str(raised.exception))
        self.assertIn('BatchMode=yes', run.call_args.args[0])

    def test_ssh_run_selects_bounded_and_legacy_capture_paths(self):
        module = self.owner('ssh_run')
        with self.patch('ssh_run', 'connected', return_value=True), \
                mock.patch.object(self.connection, 'ssh_args', return_value=['fixture-ssh']), \
                self.patch('ssh_run', 'bounded_run', return_value=(3, 'out', 'err')) as bounded, \
                mock.patch.object(module.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, b'legacy', b'')) as run:
            self.assertEqual(self.tools.ssh_run('beta', 'echo safe', 9, 512)[:3], (3, 'out', 'err'))
            run.assert_not_called()
            self.assertEqual(self.tools.ssh_run('beta', 'echo safe', 9)[:3], (0, 'legacy', ''))
        bounded.assert_called_once()
        run.assert_called_once()
        command = bounded.call_args.args[0]
        self.assertEqual(command[-2], 'srv-beta')
        self.assertEqual(shlex.split(command[-1]), ['bash', '-c', 'echo safe'])

    def test_exec_write_confirmation_requires_literal_true(self):
        args = dict(server='beta', command='touch /outside-command-tests/file')
        with self.patch('t_exec', 'ssh_run', return_value=(0, 'done\n', '', 0)) as ssh:
            for value in (None, False, 1, 'true'):
                with self.subTest(confirmed=value), self.assertRaises(self.tools.ToolError):
                    self.tools.t_exec(dict(args, confirmed=value))
            ssh.assert_not_called()
            text, failed = self.tools.t_exec(dict(args, confirmed=True))
        ssh.assert_called_once()
        self.assertFalse(failed)
        self.assertIn('用户已确认越界写操作', text)
        self.assertIn('/outside-command-tests/file', text)
        self.assertIn(args['command'], ssh.call_args.args[1])

    def test_exec_preserves_exit_output_cwd_and_limits(self):
        with self.patch('t_exec', 'ssh_run', return_value=(9, 'out\n', 'err\n', 5)) as ssh:
            text, failed = self.tools.t_exec(dict(server='srv-beta', command='false', cwd='work',
                                                timeout_sec=9000, max_output_chars=777))
        self.assertTrue(failed)
        self.assertIn('exit_code: 9', text)
        self.assertIn('--- stdout ---\nout', text)
        self.assertIn('--- stderr ---\nerr', text)
        self.assertEqual(ssh.call_args.args[0], 'beta')
        self.assertIn('cd ' + str(self.code / 'work'), ssh.call_args.args[1])
        self.assertEqual(ssh.call_args.args[2], 1800)
        self.assertEqual(ssh.call_args.kwargs, {'max_output_chars': 777})
        self.assertLessEqual(len(self.tools.fmt_result(0, 'o' * 50000, 'e' * 50000, 0)), 30100)

    def test_exec_rejects_invalid_arguments_before_ssh(self):
        cases = [dict(command=' '), dict(command='true', max_output_chars=True),
                 dict(command='true', max_output_chars=255),
                 dict(command='true', conda_env='../bad'), dict(command='true', gpus='0;false')]
        with self.patch('t_exec', 'ssh_run') as ssh:
            for args in cases:
                with self.subTest(args=args), self.assertRaises((self.tools.ToolError, self.files.FileToolError)):
                    self.tools.t_exec(dict(server='beta', **args))
        ssh.assert_not_called()

    def test_exec_and_background_support_both_conda_activation_modes(self):
        for init in ('', str(self.base / 'conda init.sh')):
            self.write_profile(init)
            for name in ('t_exec', 't_run_background'):
                with self.subTest(init=init, tool=name), \
                        self.patch(name, 'ssh_run', return_value=(0, '', '', 0)) as ssh:
                    args = dict(server='beta', command='true', conda_env='science', gpus='0,2')
                    if name == 't_run_background':
                        args['name'] = 'train'
                    getattr(self.tools, name)(args)
                script = ssh.call_args.args[1]
                if name == 't_run_background':
                    script = shlex.split(script.split('setsid bash -c ', 1)[1])[0]
                self.assertIn('export CUDA_VISIBLE_DEVICES=0,2', script)
                self.assertIn('exit 98', script)
                if init:
                    self.assertIn('source ' + shlex.quote(init), script)
                    self.assertIn('source activate science', script)
                else:
                    self.assertIn('source ' + str(self.conda) + '/bin/activate science', script)
                self.assertNotIn('shared-conda', script)

    def test_conda_envs_queries_both_installation_modes_without_mutation(self):
        for init in ('', str(self.base / 'conda init.sh')):
            self.write_profile(init)
            with self.subTest(init=init), \
                    self.patch('t_conda_envs', 'ssh_run', return_value=(0, 'science: python 3\n', '', 0)) as ssh:
                text, failed = self.tools.t_conda_envs({'server': 'beta', 'details': True})
            self.assertFalse(failed)
            self.assertIn('science: python 3', text)
            script = ssh.call_args.args[1]
            self.assertEqual(ssh.call_args.args[0::2], ('beta', 120))
            self.assertEqual(ssh.call_args.kwargs, {'max_output_chars': 6000})
            self.assertIn('importlib.metadata', script)
            self.assertNotIn('torch.cuda.is_available()', script)
            self.assertNotIn('conda create', script)
            self.assertNotIn('conda install', script)
            if init:
                self.assertIn('source ' + shlex.quote(init), script)
                self.assertIn('"$HOME"/.conda/envs/*/', script)
            else:
                self.assertIn(str(self.conda) + '/bin/conda env list', script)
                self.assertIn(str(self.conda) + '/envs/*', script)
            with self.subTest(init=init, named=True), \
                    self.patch('t_conda_envs', 'ssh_run', return_value=(0, 'science: python 3\n', '', 0)) as named_ssh:
                named_text, named_failed = self.tools.t_conda_envs({'server': 'beta', 'name': 'science', 'details': True})
            self.assertFalse(named_failed)
            self.assertIn('science: python 3', named_text)
            self.assertIn('cuda.is_available()', named_ssh.call_args.args[1])

    def test_gpu_query_is_read_only_and_free_requires_no_owner_and_under_1000_mib(self):
        output = (
            '0, GPU-0, Card, 999, 24000, 0\n'
            '1, GPU-1, Card, 1000, 24000, 0\n'
            '2, GPU-2, Card, 0, 24000, 0\n'
            '@@APPS\nGPU-2\t123\t0\tbob 00:01\n'
            'GPU-2\t124\t0\talice 00:01\nGPU-2\t125\t0\tbob 00:01\n'
        )
        with self.patch('t_gpus', 'ssh_run', return_value=(0, output, '', 0)) as ssh:
            text = self.tools.t_gpus({'server': 'beta'})
        self.assertIn('空闲 GPU: 0（', text)
        self.assertIn('占用: alice, bob', text)
        self.assertIn('占用: 未知进程', text)
        self.assertEqual(ssh.call_args.args[0::2], ('beta', 60))
        self.assertEqual(ssh.call_args.kwargs, {'max_output_chars': 6000})
        commands = ssh.call_args.args[1]
        self.assertIn('nvidia-smi --query-gpu=', commands)
        self.assertIn('nvidia-smi --query-compute-apps=', commands)
        self.assertIn('ps -o user=,etime=', commands)
        self.assertNotRegex(commands, r'\b(?:sudo|kill|mkdir|touch|rm|tee)\b|(?<![0-9])>\s*(?!&|/dev/null)')
        self.assertNotIn('--gpu-reset', commands)

    def test_gpu_conda_and_init_failures_preserve_error_tuple(self):
        for name in ('t_gpus', 't_conda_envs', 't_init_project'):
            with self.subTest(tool=name), self.patch(name, 'ssh_run', return_value=(2, '', 'fixture denied', 0)):
                text, failed = getattr(self.tools, name)({'server': 'beta', 'project': 'new-project'})
                self.assertTrue(failed)
                self.assertIn('exit_code: 2', text)
                self.assertIn('fixture denied', text)

    def test_background_launch_preserves_metadata_log_and_detachment_protocol(self):
        task_id = 'a' * 32
        module = self.owner('t_run_background')
        with mock.patch.object(module.uuid, 'uuid4', return_value=mock.Mock(hex=task_id)), \
                self.patch('t_run_background', 'ssh_run', return_value=(0, 'pid=123 status=running log=fixture\n', '', 0)) as ssh:
            text, failed = self.tools.t_run_background(dict(server='beta', name='train', command='echo hello'))
        self.assertFalse(failed)
        self.assertIn(f'server=beta project=research name=train task_id={task_id}', text)
        script = ssh.call_args.args[1]
        self.assertIn('mkdir -p ' + str(self.data / 'research/logs'), script)
        self.assertIn('cd ' + str(self.code), script)
        self.assertIn('train-$(date +%Y%m%d-%H%M%S)-aaaaaaaaaaaa.log', script)
        self.assertIn('> "$log" 2>&1 < /dev/null &', script)
        self.assertIn('kill -0 $pid', script)
        inner = shlex.split(script.split('setsid bash -c ', 1)[1])[0]
        metadata = json.loads(shlex.split(inner.splitlines()[0])[1].split('=', 1)[1])
        self.assertEqual(metadata, dict(job_id=task_id, name='train', project='research',
                                        cwd=str(self.code), conda_env='-', gpus='-'))
        self.assertIn(shlex.quote(self.jobs.HEADER_SOURCE), inner)
        self.assertIn('|| exit 95', inner)
        self.assertIn('echo hello', inner)
        self.assertIn(f'# remote-ws exit=$rc job_id={task_id}', inner)
        self.assertEqual(ssh.call_args.args[2], 60)
        self.assertEqual(ssh.call_args.kwargs, {'max_output_chars': 6000})

    def test_background_rejects_invalid_scope_and_requires_write_confirmation(self):
        with self.patch('t_run_background', 'ssh_run', return_value=(4, '', 'launch failed', 0)) as ssh:
            for updates in (dict(name='../bad'), dict(command=' '), dict(project='../bad')):
                args = dict(server='beta', name='train', command='true')
                args.update(updates)
                with self.subTest(args=args), self.assertRaises(self.tools.ToolError):
                    self.tools.t_run_background(args)
            with mock.patch.dict(os.environ, {'REMOTE_WS_PROJECT': ''}), self.assertRaises(self.tools.ToolError):
                self.tools.t_run_background(dict(server='beta', name='train', command='true'))
            args = dict(server='beta', name='train', command='touch /outside-command-tests/file')
            with self.assertRaises(self.tools.ToolError):
                self.tools.t_run_background(args)
            ssh.assert_not_called()
            text, failed = self.tools.t_run_background(dict(args, confirmed=True))
        ssh.assert_called_once()
        self.assertTrue(failed)
        self.assertIn('用户已确认', text)
        self.assertIn('launch failed', text)

    def test_historical_full_id_and_prefix_lookup_do_not_use_recent_limit(self):
        row = self.row()
        for job in (row['job_id'], row['job_id'][:12]):
            with self.subTest(job=job), \
                    mock.patch.object(self.jobs, 'request', return_value={'jobs': [row]}) as request, \
                    self.patch('find_job', 'list_jobs') as recent:
                self.assertIs(self.tools.find_job('beta', job, 'research'), row)
            request.assert_called_once_with('beta', 'jobs', data_root=str(self.data), limit=None,
                                            project='research', id_prefix=row['job_id'][:12])
            recent.assert_not_called()

    def test_historical_prefix_ambiguity_is_rejected_without_fallback(self):
        rows = [self.row(), self.row(job_id='0123456789ab' + 'f' * 20)]
        for unique in (False, True):
            with self.subTest(unique=unique), \
                    mock.patch.object(self.jobs, 'request', return_value={'jobs': rows}) as request, \
                    self.patch('find_job', 'list_jobs') as recent:
                with self.assertRaises(self.tools.ToolError):
                    self.tools.find_job('beta', rows[0]['job_id'][:12], 'research', unique=unique)
            request.assert_called_once()
            recent.assert_not_called()

    def test_stop_rejects_ambiguous_names_before_sending_signal(self):
        rows = [self.row(), self.row(job_id='b' * 32, pid='456', log=str(self.data / 'research/logs/second.log'))]
        with mock.patch.object(self.jobs, 'request', return_value={'jobs': rows}) as request:
            with self.assertRaisesRegex(self.tools.ToolError, '2 个候选'):
                self.tools.t_stop_job(dict(server='beta', job='train'))
        request.assert_called_once_with('beta', 'jobs', data_root=str(self.data), limit=200, project='research')

    def test_stop_verifies_saved_identity_and_force_is_literal_true(self):
        row = self.row()
        for force, expected in ((None, False), (False, False), ('true', False), (True, True)):
            with self.subTest(force=force), mock.patch.object(
                    self.jobs, 'request', side_effect=[{'jobs': [row]},
                        {'ok': True, 'signalled_pids': [123, 124], 'remaining_pids': [124]}]) as request:
                result = json.loads(self.tools.t_stop_job(dict(server='beta', job=row['job_id'], force=force)))
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args, mock.call('beta', 'stop', log=row['log'], expected=row, force=expected))
            self.assertNotIn('ok', result)
            self.assertEqual(result['signalled_pids'], [123, 124])
            self.assertIn('停止 2 个进程，剩余 1 个仍在运行', result['message'])

    def test_stop_never_signals_unverified_or_inactive_jobs(self):
        for status in ('legacy/unverified', 'identity_mismatch', 'exited', 'unknown'):
            with self.subTest(status=status), \
                    mock.patch.object(self.jobs, 'request', return_value={'jobs': [self.row(status=status)]}) as request:
                if status in ('legacy/unverified', 'identity_mismatch'):
                    with self.assertRaisesRegex(self.tools.ToolError, '未发送信号'):
                        self.tools.t_stop_job(dict(server='beta', job='train'))
                else:
                    self.assertIn('无需停止', self.tools.t_stop_job(dict(server='beta', job='train')))
            self.assertEqual(request.call_count, 1)

    def test_stop_uncertainty_is_not_retried(self):
        row = self.row()
        with mock.patch.object(self.jobs, 'request', side_effect=[{'jobs': [row]},
                self.files.FileToolError('停止执行状态不确定，不得自动重复停止')]) as request:
            with self.assertRaisesRegex(self.files.FileToolError, '不得自动重复停止'):
                self.tools.t_stop_job(dict(server='beta', job=row['job_id']))
        self.assertEqual(request.call_count, 2)

    def test_job_query_rejects_missing_invalid_and_mixed_parameters_before_context(self):
        cases = [{}, *[dict(action=value) for value in (None, '', 'stop', 1, True, [], {})],
                 *[dict(action='tail', job=value) for value in (None, '', ' ', 1, False, [], {})]]
        cases.extend(dict(action='list', **{key: None}) for key in
                     ('job', 'lines', 'cursor', 'max_chars', 'query', 'errors', 'context_lines', 'unknown'))
        cases.extend(dict(action='tail', job='train', **{key: None}) for key in
                     ('limit', 'verbose', 'force', 'unknown'))
        with mock.patch.object(self.config, 'resolve_context') as context, \
                mock.patch.object(self.jobs, 'request') as remote:
            for args in cases:
                with self.subTest(args=args), self.assertRaises(self.tools.ToolError):
                    self.tools.t_job_query(args)
        context.assert_not_called()
        remote.assert_not_called()

    def test_job_query_preserves_validation_and_project_path_safety(self):
        cases = [dict(action='list', limit=0), dict(action='list', verbose=1),
                 dict(action='tail', job='train', lines=0),
                 dict(action='tail', job='train', cursor=3),
                 dict(action='tail', job='train', query='error', errors=True),
                 dict(action='tail', job='train', context_lines=11),
                 dict(action='tail', job='/outside/log', project='research')]
        with mock.patch.object(self.jobs, 'request') as remote:
            for args in cases:
                with self.subTest(args=args), self.assertRaises((self.tools.ToolError, self.files.FileToolError)):
                    self.tools.t_job_query(dict(server='beta', **args))
        remote.assert_not_called()

    def test_resource_query_rejects_missing_invalid_and_mixed_parameters_before_context(self):
        cases = [{}, *[dict(resource=value) for value in (None, '', 'envs', 1, True, [], {})]]
        cases.extend(dict(resource='gpus', **{key: None}) for key in
                     ('name', 'details', 'project', 'action', 'unknown'))
        cases.extend(dict(resource='conda', **{key: None}) for key in
                     ('gpus', 'project', 'action', 'unknown'))
        with mock.patch.object(self.config, 'resolve_context') as context, \
                mock.patch.object(self.tools.commands, 'resolve_server') as server, \
                mock.patch.object(self.tools, 'ssh_run') as ssh:
            for args in cases:
                with self.subTest(args=args), self.assertRaises(self.tools.ToolError):
                    self.tools.t_resource_query(args)
        context.assert_not_called()
        server.assert_not_called()
        ssh.assert_not_called()

    def test_resource_query_preserves_both_error_tuples(self):
        for resource in ('gpus', 'conda'):
            with self.subTest(resource=resource), mock.patch.object(
                    self.tools, 'ssh_run', return_value=(2, '', 'fixture denied', 0)) as ssh:
                text, failed = self.tools.t_resource_query(dict(resource=resource, server='beta'))
            self.assertTrue(failed)
            self.assertIn('exit_code: 2', text)
            self.assertIn('fixture denied', text)
            ssh.assert_called_once()

    def test_jobs_summary_and_tail_keep_output_and_identity_contract(self):
        row = self.row()
        with mock.patch.object(self.jobs, 'request', return_value={'jobs': [row]}):
            summary = self.tools.t_job_query(dict(action='list', server='beta'))
            verbose = self.tools.t_job_query(dict(action='list', server='beta', verbose=True))
        self.assertIn('id=' + row['job_id'][:12], summary)
        self.assertNotIn(row['job_id'], summary)
        self.assertIn('log=train.log', summary)
        self.assertIn('id=' + row['job_id'], verbose)
        self.assertIn(row['log'], verbose)
        cursor = 'opaque-cursor'
        with mock.patch.object(self.jobs, 'request', side_effect=[{'jobs': [row]},
                {'ok': True, 'text': 'bounded log', 'cursor': cursor}]) as request:
            result = json.loads(self.tools.t_job_query(dict(action='tail', server='beta', job='train', cursor=cursor,
                                                          lines=7, max_chars=512, query='error', context_lines=1)))
        self.assertEqual(result, dict(text='bounded log', cursor=cursor,
                                      task_id=row['job_id'][:12], status='running'))
        self.assertEqual(request.call_args, mock.call('beta', 'tail', log=row['log'], lines=7,
            max_chars=512, cursor=cursor, source_server='beta', job_meta=row,
            query='error', errors=False, context_lines=1))

    def test_init_project_creates_only_configured_directories_and_is_idempotent(self):
        code = self.code / 'new-project'
        expected = [code] + [self.data / 'new-project' / name for name in ('data', 'checkpoints', 'results', 'logs')]
        code.mkdir(parents=True)
        sentinel = code / 'existing.txt'
        sentinel.write_text('keep existing', encoding='utf-8')

        def execute(server, script, timeout, **kwargs):
            self.assertEqual(server, 'beta')
            self.assertEqual(script, 'mkdir -p ' + ' '.join(str(path) for path in expected) + ' || exit 1\n')
            for path in expected:
                path.mkdir(parents=True, exist_ok=True)
            return 0, '', '', 0

        with self.patch('t_init_project', 'ssh_run', side_effect=execute) as ssh:
            first = self.tools.t_init_project(dict(server='beta', project='new-project'))
            second = self.tools.t_init_project(dict(server='beta', project='new-project'))
        self.assertEqual(first, second)
        self.assertEqual(ssh.call_count, 2)
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'keep existing')
        self.assertTrue(all(path.is_dir() for path in expected))
        self.assertEqual(set(path.name for path in (self.data / 'new-project').iterdir()),
                         {'data', 'checkpoints', 'results', 'logs'})
        self.assertIn(str(code), first)
        self.assertIn(str(self.data / 'new-project'), first)
        self.assertFalse((self.base / 'shared-code').exists())

    def test_old_public_exception_exports_preserve_identity_and_dispatch_catching(self):
        self.assertIs(self.connection.LoginError, self.validation.LoginError)
        self.assertIs(self.config.LoginError, self.validation.LoginError)
        self.assertIs(self.files.FileToolError, self.validation.FileToolError)
        self.assertIs(self.transport.FileToolError, self.validation.FileToolError)
        self.assertIs(self.validation.ToolError, self.tools.ToolError)
        self.assertIs(importlib.import_module('remote_ws.commands').ToolError, self.tools.ToolError)
        self.assertIs(self.jobs.ToolError, self.tools.ToolError)
        self.assertIs(importlib.import_module('project_tools').ToolError, self.tools.ToolError)
        self.assertIs(self.transport.ToolError, self.tools.ToolError)
        for error in (self.tools.ToolError, self.connection.LoginError, self.files.FileToolError):
            with self.subTest(error=error), mock.patch.dict(self.tools.TOOL_MAP, {
                    'exec': mock.Mock(side_effect=error('public failure'))}):
                result = self.tools.handle(dict(method='tools/call', params=dict(name='exec', arguments={})))
            self.assertEqual(result, dict(content=[dict(type='text', text='public failure')], isError=True))

    def test_query_stdio_success_errors_and_removed_tools(self):
        calls = [
            ('job_query', dict(action='list', server='beta', limit=3)),
            ('job_query', dict(action='tail', server='beta', job='train', errors=True)),
            ('resource_query', dict(resource='gpus', server='beta')),
            ('resource_query', dict(resource='conda', server='beta', details=False)),
            ('job_query', {}), ('job_query', dict(action='list', cursor=None)),
            ('job_query', dict(action='tail')),
            ('resource_query', {}), ('resource_query', dict(resource='gpus', details=False)),
            *[(name, {}) for name in ('jobs', 'tail_log', 'gpus', 'conda_envs')],
        ]
        requests = [dict(jsonrpc='2.0', id=index, method='tools/call',
                         params=dict(name=name, arguments=args))
                    for index, (name, args) in enumerate(calls, 1)]
        row = self.row()
        def fake_request(server, operation, **kwargs):
            return {'text': 'fixture log', 'cursor': 'next'} if operation == 'tail' else {'jobs': [row]}

        def fake_ssh(server, script, timeout, max_output_chars=None):
            if 'nvidia-smi' in script:
                return (0, '0, GPU-0, Card, 0, 24000, 0\n@@APPS\n', '', 0)
            return (0, 'science /fixture/conda\n', '', 0)

        stdout = io.StringIO()
        with mock.patch.object(sys, 'stdin', io.StringIO(''.join(json.dumps(item) + '\n' for item in requests))), \
                mock.patch.object(sys, 'stdout', stdout), \
                mock.patch.object(self.jobs, 'request', side_effect=fake_request) as remote, \
                mock.patch.object(self.tools, 'ssh_run', side_effect=fake_ssh) as ssh:
            self.tools.main()
        raw_responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        by_id = {item['id']: item for item in raw_responses}
        self.assertEqual(set(by_id), set(range(1, len(calls) + 1)))
        responses = [by_id[index] for index in range(1, len(calls) + 1)]
        self.assertEqual(remote.call_count, 3)
        self.assertEqual(ssh.call_count, 2)
        for response in responses[:4]:
            self.assertFalse(response['result']['isError'], response)
        self.assertIn('id=' + row['job_id'][:12], responses[0]['result']['content'][0]['text'])
        tail = json.loads(responses[1]['result']['content'][0]['text'])
        self.assertEqual(tail, dict(text='fixture log', cursor='next',
                                   task_id=row['job_id'][:12], status='running'))
        self.assertIn('空闲 GPU: 0', responses[2]['result']['content'][0]['text'])
        self.assertIn('science /fixture/conda', responses[3]['result']['content'][0]['text'])
        conda_calls = [call for call in ssh.call_args_list if 'conda env list' in call.args[1]]
        self.assertEqual(len(conda_calls), 1)
        self.assertNotIn('bin/python', conda_calls[0].args[1])
        tail_calls = [call for call in remote.call_args_list if call.args[1] == 'tail']
        self.assertEqual(len(tail_calls), 1)
        self.assertIs(tail_calls[0].kwargs['errors'], True)
        for response in responses[4:9]:
            self.assertTrue(response['result']['isError'], response)
        for response in responses[9:]:
            self.assertEqual(response['error']['code'], -32601)

    def test_stdio_protocol_success_failure_notifications_and_tool_names(self):
        requests = [
            dict(jsonrpc='2.0', id=1, method='initialize', params=dict(protocolVersion='unsupported')),
            dict(jsonrpc='2.0', method='notifications/initialized'),
            dict(jsonrpc='2.0', id=2, method='tools/list'),
            dict(jsonrpc='2.0', id=3, method='tools/call', params=dict(name='exec', arguments=dict(command='true', server='beta'))),
            dict(jsonrpc='2.0', id=4, method='tools/call', params=dict(name='exec', arguments=dict(command=''))),
            dict(jsonrpc='2.0', id=5, method='tools/call', params=dict(name='missing', arguments={})),
        ]
        stdin = io.StringIO('\n'.join(json.dumps(item) for item in requests) + '\n{bad json\n')
        stdout = io.StringIO()
        with mock.patch.object(sys, 'stdin', stdin), mock.patch.object(sys, 'stdout', stdout), \
                self.patch('t_exec', 'ssh_run', return_value=(0, 'protocol output', '', 0)) as ssh:
            self.tools.main()
        ssh.assert_called_once()
        raw_responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertTrue(all(item['jsonrpc'] == '2.0' for item in raw_responses))
        by_id = {item['id']: item for item in raw_responses}
        self.assertEqual(set(by_id), {1, 2, 3, 4, 5, None})
        responses = [by_id[key] for key in (1, 2, 3, 4, 5, None)]
        self.assertEqual(responses[0]['result']['protocolVersion'], '2025-06-18')
        tools = responses[1]['result']['tools']
        self.assertEqual(len(tools), 14)
        self.assertEqual({tool['name'] for tool in tools}, EXPECTED_TOOLS)
        self.assertFalse(responses[2]['result']['isError'])
        self.assertIn('protocol output', responses[2]['result']['content'][0]['text'])
        self.assertTrue(responses[3]['result']['isError'])
        self.assertEqual(responses[3]['result']['content'][0]['text'], 'command 不能为空')
        self.assertEqual(responses[4]['error']['code'], -32601)
        self.assertEqual(responses[5]['error']['code'], -32700)

    def test_release_tool_structural_schemas(self):
        def structural(value):
            if isinstance(value, dict):
                return {key: structural(item) for key, item in value.items() if key != 'description'}
            if isinstance(value, list):
                return [structural(item) for item in value]
            return value

        schemas = {name: structural(schema) for name, _, _, schema in self.tools.TOOLS}
        self.assertEqual(set(schemas), EXPECTED_TOOLS)
        for schema in schemas.values():
            self.assertFalse(schema['additionalProperties'])
            self.assertNotIn('oneOf', schema)
        job = schemas['job_query']
        self.assertEqual(job['required'], ['action'])
        self.assertFalse(job['additionalProperties'])
        self.assertEqual(job['properties']['action'], {'type': 'string', 'enum': ['list', 'tail']})
        self.assertEqual(set(job['properties']), {
            'action', 'server', 'project', 'limit', 'verbose', 'job', 'lines', 'cursor',
            'max_chars', 'query', 'errors', 'context_lines',
        })
        self.assertNotIn('oneOf', job)
        resource = schemas['resource_query']
        self.assertEqual(resource['required'], ['resource'])
        self.assertFalse(resource['additionalProperties'])
        self.assertEqual(resource['properties']['resource'], {'type': 'string', 'enum': ['gpus', 'conda']})
        self.assertEqual(set(resource['properties']), {'resource', 'server', 'name', 'details'})
        self.assertNotIn('oneOf', resource)

    def test_local_cli_and_worker_entries_keep_argument_and_exit_protocol(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, 'argv', [str(MCP / 'local_connection.py'), 'resolve-server', 'srv-beta']), \
                mock.patch.object(sys, 'stdout', stdout), mock.patch.object(sys, 'stderr', stderr):
            runpy.run_path(str(MCP / 'local_connection.py'), run_name='__main__')
        self.assertEqual(stdout.getvalue(), 'beta\n')
        self.assertEqual(stderr.getvalue(), '')
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, 'argv', [str(MCP / 'local_connection.py'), 'resolve-server', 'missing']), \
                mock.patch.object(sys, 'stdout', stdout), mock.patch.object(sys, 'stderr', stderr):
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(MCP / 'local_connection.py'), run_name='__main__')
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(stdout.getvalue(), '')
        self.assertIn('未知服务器', stderr.getvalue())
        stream = importlib.import_module('remote_ws.download_stream')
        with mock.patch.object(stream, 'worker') as worker, \
                mock.patch.object(sys, 'argv', [str(MCP / 'download_worker.py'), 'f' * 32, '17']):
            runpy.run_path(str(MCP / 'download_worker.py'), run_name='__main__')
        worker.assert_called_once_with('f' * 32, 17)
        upload_stream = importlib.import_module('remote_ws.upload_stream')
        with mock.patch.object(upload_stream, 'worker') as uworker, \
                mock.patch.object(sys, 'argv', [str(MCP / 'upload_worker.py'), 'e' * 32, '19']):
            runpy.run_path(str(MCP / 'upload_worker.py'), run_name='__main__')
        uworker.assert_called_once_with('e' * 32, 19)


if __name__ == '__main__':
    unittest.main()
