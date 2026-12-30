import importlib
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
EXPECTED_TOOLS = {
    'get_guide', 'connection_query', 'resource_query', 'exec', 'job_query',
    'job_control', 'file_query', 'workspace_write', 'download_query', 'download_control',
    'upload_query', 'upload_control', 'shell_query', 'shell_control',
}
BASELINE_TOOLS_LIST_UTF8_BYTES = 11863
BASELINE_SCHEMAS = json.loads('''{
"connect":{"type":"object","properties":{"server":{"type":"string"},"wait_sec":{"type":"integer","minimum":0,"maximum":120}}},
"diagnose":{"type":"object","properties":{"server":{"type":"string"},"timeout_sec":{"type":"integer"}}},
"status":{"type":"object","properties":{"server":{"type":"string"},"all":{"type":"boolean"},"verbose":{"type":"boolean"}}},
"exec":{"type":"object","properties":{"command":{"type":"string"},"server":{"type":"string"},"cwd":{"type":"string"},"conda_env":{"type":"string"},"gpus":{"type":"string"},"timeout_sec":{"type":"integer"},"max_output_chars":{"type":"integer","minimum":256,"maximum":30000}},"required":["command"]},
"run_background":{"type":"object","properties":{"command":{"type":"string"},"name":{"type":"string"},"project":{"type":"string"},"server":{"type":"string"},"cwd":{"type":"string"},"conda_env":{"type":"string"},"gpus":{"type":"string"}},"required":["command","name"]},
"jobs":{"type":"object","properties":{"server":{"type":"string"},"project":{"type":"string"},"limit":{"type":"integer"},"verbose":{"type":"boolean"}}},
"tail_log":{"type":"object","properties":{"job":{"type":"string"},"project":{"type":"string"},"lines":{"type":"integer"},"cursor":{"type":"string"},"max_chars":{"type":"integer","minimum":256,"maximum":12000},"server":{"type":"string"},"query":{"type":"string"},"errors":{"type":"boolean"},"context_lines":{"type":"integer","minimum":0,"maximum":10}},"required":["job"]},
"stop_job":{"type":"object","properties":{"job":{"type":"string"},"project":{"type":"string"},"force":{"type":"boolean"},"server":{"type":"string"}},"required":["job"]},
"gpus":{"type":"object","properties":{"server":{"type":"string"}}},
"conda_envs":{"type":"object","properties":{"server":{"type":"string"}}},
"init_project":{"type":"object","properties":{"project":{"type":"string"},"server":{"type":"string"}},"required":["project"]},
"list_files":{"type":"object","properties":{"path":{"type":"string"},"server":{"type":"string"},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":1000}},"required":["path"],"additionalProperties":false},
"read_file":{"type":"object","properties":{"path":{"type":"string"},"server":{"type":"string"},"start_line":{"type":"integer","minimum":1},"max_lines":{"type":"integer","minimum":1,"maximum":1000},"ranges":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","properties":{"start_line":{"type":"integer","minimum":1},"max_lines":{"type":"integer","minimum":1,"maximum":1000}},"required":["start_line","max_lines"],"additionalProperties":false}},"max_chars":{"type":"integer","minimum":256,"maximum":20000},"compact":{"type":"boolean"}},"required":["path"],"additionalProperties":false},
"edit_file":{"type":"object","properties":{"path":{"type":"string"},"server":{"type":"string"},"expected_sha256":{"type":"string"},"edits":{"type":"array","minItems":1,"maxItems":100,"items":{"type":"object","properties":{"old_text":{"type":"string"},"new_text":{"type":"string"}},"required":["old_text","new_text"],"additionalProperties":false}},"include_diff":{"type":"boolean"},"max_chars":{"type":"integer","minimum":256,"maximum":6000}},"required":["path","edits","expected_sha256"],"additionalProperties":false},
"download_file":{"type":"object","properties":{"remote_path":{"type":"string"},"server":{"type":"string"},"local_path":{"type":"string"}},"required":["remote_path"],"additionalProperties":false},
"download_status":{"type":"object","properties":{"task_id":{"type":"string"},"wait_sec":{"type":"integer","minimum":0,"maximum":10},"verbose":{"type":"boolean"},"verify_local":{"type":"boolean"}},"required":["task_id"],"additionalProperties":false},
"list_downloads":{"type":"object","properties":{"state":{"type":"string","enum":["cancelled","completed","interrupted","running","starting"]},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":100},"verbose":{"type":"boolean"}},"required":[],"additionalProperties":false},
"download_control":{"type":"object","properties":{"task_id":{"type":"string"},"action":{"type":"string","enum":["cancel","resume"]}},"required":["task_id","action"],"additionalProperties":false},
"get_guide":{"type":"object","properties":{"topic":{"type":"string","enum":["index","workspace","connection","downloads","environment","files","jobs","maintenance","troubleshooting"]},"start_line":{"type":"integer","minimum":1},"max_lines":{"type":"integer","minimum":1,"maximum":200}},"additionalProperties":false},
"search_text":{"type":"object","required":["path","query"],"additionalProperties":false,"properties":{"path":{"type":"string"},"query":{"type":"string"},"server":{"type":"string"},"file_glob":{"type":"string"},"context_lines":{"type":"integer","minimum":0,"maximum":10},"limit":{"type":"integer","minimum":1,"maximum":100},"max_chars":{"type":"integer","minimum":256,"maximum":12000},"case_sensitive":{"type":"boolean"},"include_sha256":{"type":"boolean"}}},
"read_project":{"type":"object","required":["path"],"additionalProperties":false,"properties":{"path":{"type":"string"},"server":{"type":"string"},"files":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","required":["path"],"additionalProperties":false,"properties":{"path":{"type":"string"},"start_line":{"type":"integer","minimum":1},"max_lines":{"type":"integer","minimum":1,"maximum":2000}}}},"depth":{"type":"integer","minimum":0,"maximum":10},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":500},"max_chars":{"type":"integer","minimum":512,"maximum":20000}}}
}''')


class ContextBudgetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-context-budget-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.conf = self.config_dir / 'remote-ws.conf'
        self.conda = self.base / 'conda'
        self.conf.write_text(
            'FORMAT_VERSION=2\nDEFAULT_SERVER=budget-alpha\n'
            f'CODE_ROOT={self.base}/code\nDATA_ROOT={self.base}/data\n'
            f'CONDA_ROOT={self.conda}\n', encoding='utf-8')
        (self.config_dir / 'ssh_config').write_text(
            'Host srv-budget-alpha\n HostName alpha.invalid\n'
            'Host srv-budget-beta\n HostName beta.invalid\n', encoding='utf-8')
        (self.config_dir / 'known_hosts').write_text('# isolated fixture\n', encoding='utf-8')
        self.env = {
            'HOME': str(self.base / 'home'), 'PATH': os.defpath,
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'context-budget', 'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': '', 'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.patch(mock.patch.dict(os.environ, self.env, clear=True))
        self.patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        names = {'local_connection', 'file_tools', 'job_tools', 'project_tools',
                 'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp', 'remote_ws'}
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.real_run = subprocess.run
        self.real_popen = subprocess.Popen
        for target in ('subprocess.run', 'subprocess.Popen', 'subprocess.call',
                       'subprocess.check_call', 'subprocess.check_output',
                       'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system'):
            self.patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.entry = importlib.import_module('remote_ws_mcp')
        self.commands = importlib.import_module('remote_ws.commands')
        self.guides = importlib.import_module('guide_tools')

    def patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def tearDown(self):
        self.assertFalse((self.base / 'home').exists())
        self.assertFalse((self.base / 'state').exists())
        self.assertFalse((self.base / 'downloads').exists())
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def rpc(self, tool_name, **arguments):
        return self.entry.handle(dict(method='tools/call', params=dict(name=tool_name, arguments=arguments)))

    def test_fourteen_tools_and_structural_schema_contract(self):
        tools = self.entry.handle({'method': 'tools/list'})['tools']
        self.assertEqual(len(tools), 14)
        self.assertEqual({tool['name'] for tool in tools}, EXPECTED_TOOLS)

        def constraints(value):
            if isinstance(value, dict):
                return {key: constraints(item) for key, item in value.items()
                        if key not in {'description', 'default', 'minimum', 'maximum', 'minItems', 'maxItems'}}
            if isinstance(value, list):
                return [constraints(item) for item in value]
            return value

        def aggregate(selector, branches):
            properties = {selector: {'type': 'string', 'enum': list(branches)}}
            for schema in branches.values():
                properties.update(schema['properties'])
            return dict(type='object', properties=properties, required=[selector],
                        additionalProperties=False)

        expected = constraints(json.loads(json.dumps(BASELINE_SCHEMAS)))
        expected.pop('connect')
        expected['connection_query'] = aggregate('action', dict(
            status=expected.pop('status'), diagnose=expected.pop('diagnose')))
        expected['exec']['additionalProperties'] = False
        expected['exec']['properties']['confirmed'] = {'type': 'boolean'}
        expected['run_background']['properties']['confirmed'] = {'type': 'boolean'}
        expected['job_control'] = aggregate('action', dict(
            start=expected.pop('run_background'), stop=expected.pop('stop_job')))
        expected['list_files']['properties']['compact'] = {'type': 'boolean'}
        expected['search_text']['properties']['files_only'] = {'type': 'boolean'}
        expected['search_text']['properties']['queries'] = {
            'type': 'array', 'items': {'type': 'string'},
        }
        expected['read_project']['properties']['files']['items']['properties']['ranges'] = (
            expected['read_file']['properties']['ranges']
        )
        expected['file_query'] = aggregate('action', dict(
            list=expected.pop('list_files'), read=expected.pop('read_file'),
            search=expected.pop('search_text'), project=expected.pop('read_project'),
            outline=dict(type='object', properties=dict(
                path={'type': 'string'}, server={'type': 'string'},
                max_chars={'type': 'integer'}, include_sha256={'type': 'boolean'}),
                required=['path'], additionalProperties=False)))
        expected['workspace_write'] = aggregate('action', dict(
            edit=expected.pop('edit_file'),
            create=dict(type='object', properties=dict(
                path={'type': 'string'}, server={'type': 'string'},
                content={'type': 'string'}, create_parents={'type': 'boolean'},
                executable={'type': 'boolean'}), required=['path', 'content'], additionalProperties=False),
            init=expected.pop('init_project')))
        control = expected.pop('download_control')
        control['properties'].pop('action')
        expected['download_control'] = aggregate('action', dict(
            start=expected.pop('download_file'), cancel=control, resume=control))
        expected['conda_envs']['properties'].update(
            details={'type': 'boolean'}, name={'type': 'string'})
        expected['job_query'] = aggregate('action', dict(
            list=expected.pop('jobs'), tail=expected.pop('tail_log')))
        expected['resource_query'] = aggregate('resource', dict(
            gpus=expected.pop('gpus'), conda=expected.pop('conda_envs')))
        expected['download_query'] = aggregate('action', dict(
            list=expected.pop('list_downloads'), status=expected.pop('download_status')))
        expected['upload_query'] = aggregate('action', dict(
            list=dict(type='object', properties=dict(
                state={'type': 'string', 'enum': ['cancelled', 'completed', 'interrupted', 'running', 'starting']},
                offset={'type': 'integer'}, limit={'type': 'integer'},
                verbose={'type': 'boolean'}),
                required=[], additionalProperties=False),
            status=dict(type='object', properties=dict(
                task_id={'type': 'string'}, wait_sec={'type': 'integer'},
                verbose={'type': 'boolean'}),
                required=['task_id'], additionalProperties=False)))
        expected['upload_control'] = aggregate('action', dict(
            start=dict(type='object', properties=dict(
                local_path={'type': 'string'}, remote_path={'type': 'string'},
                server={'type': 'string'}, create_parents={'type': 'boolean'},
                executable={'type': 'boolean'}),
                required=['local_path', 'remote_path'], additionalProperties=False),
            cancel=dict(type='object', properties=dict(task_id={'type': 'string'}),
                        required=['task_id'], additionalProperties=False),
            resume=dict(type='object', properties=dict(task_id={'type': 'string'}),
                        required=['task_id'], additionalProperties=False)))
        expected['shell_query'] = aggregate('action', dict(
            list=dict(type='object', properties=dict(server={'type': 'string'}),
                      required=[], additionalProperties=False),
            read=dict(type='object', properties=dict(
                server={'type': 'string'}, session_id={'type': 'string'},
                cursor={'type': 'integer'}, max_chars={'type': 'integer'},
                tail={'type': 'boolean'}, raw={'type': 'boolean'},
                wait_ms={'type': 'integer'}, idle_ms={'type': 'integer'},
                expect={'type': 'string'}),
                required=['session_id'], additionalProperties=False)))
        expected['shell_control'] = aggregate('action', dict(
            open=dict(type='object', properties=dict(
                server={'type': 'string'}, command={'type': 'string'},
                cwd={'type': 'string'}, conda_env={'type': 'string'},
                gpus={'type': 'string'}, cols={'type': 'integer'},
                rows={'type': 'integer'}, wait_ms={'type': 'integer'},
                idle_ms={'type': 'integer'}, expect={'type': 'string'},
                max_chars={'type': 'integer'}, confirmed={'type': 'boolean'}),
                required=[], additionalProperties=False),
            write=dict(type='object', properties=dict(
                session_id={'type': 'string'}, text={'type': 'string'},
                keys={'type': 'array', 'items': {'type': 'string'}},
                raw={'type': 'boolean'}, wait_ms={'type': 'integer'},
                idle_ms={'type': 'integer'}, expect={'type': 'string'},
                max_chars={'type': 'integer'}, confirmed={'type': 'boolean'}),
                required=['session_id'], additionalProperties=False),
            resize=dict(type='object', properties=dict(
                session_id={'type': 'string'}, cols={'type': 'integer'},
                rows={'type': 'integer'}),
                required=['session_id', 'cols', 'rows'], additionalProperties=False),
            close=dict(type='object', properties=dict(session_id={'type': 'string'}),
                       required=['session_id'], additionalProperties=False)))
        expected['get_guide']['properties']['topic']['enum'] = [
            'index', 'workspace', 'connection', 'downloads', 'environment',
            'files', 'jobs', 'maintenance', 'shell', 'troubleshooting', 'uploads',
        ]
        expected['get_guide']['properties'].update(
            server={'type': 'string'}, verbose={'type': 'boolean'})
        expected['file_query']['required'] = ['action', 'path']
        self.assertEqual({tool['name']: tool['inputSchema'] for tool in tools}, expected)

    def test_server_description_is_configuration_independent(self):
        config = self.entry.config
        with mock.patch.object(config, 'resolve_server', side_effect=AssertionError('description resolved server')), \
                mock.patch.object(config, 'read_config', side_effect=AssertionError('description read config')):
            description = config.server_arg_desc()
        self.assertIn('srv-', description)
        self.assertIn('项目', description)
        self.assertIn('共享配置', description)
        self.assertNotIn('budget-alpha', description)
        self.assertNotIn('budget-beta', description)
        self.assertNotIn('4090a', description)
        before = self.entry.handle({'method': 'tools/list'})
        self.conf.write_text(self.conf.read_text().replace('budget-alpha', 'budget-beta'), encoding='utf-8')
        after = self.entry.handle({'method': 'tools/list'})
        self.assertEqual(before, after)
        self.assertEqual(config.server_arg_desc(), description)
        for tool in after['tools']:
            server = tool['inputSchema'].get('properties', {}).get('server')
            if server:
                text = server.get('description', '')
                self.assertNotIn('budget-alpha', text, tool['name'])
                self.assertNotIn('budget-beta', text, tool['name'])
                self.assertNotIn('4090a', text, tool['name'])

    def test_initialize_preserves_safety_floor_and_version(self):
        value = self.entry.handle(dict(method='initialize', params={'protocolVersion': '2025-06-18'}))
        self.assertEqual(value['serverInfo'], {'name': 'remote-ws', 'version': '0.22.0'})
        self.assertEqual(value['protocolVersion'], '2025-06-18')
        self.assertFalse(value['capabilities']['tools']['listChanged'])
        instructions = value['instructions']
        for pattern in (r'密码[^；]*仅用户[^；]*终端输入[^；]*不索取/保存',
                        r'禁装服务器组件',
                        r'写限所选服务器授权 CODE_ROOT/DATA_ROOT/临时目录',
                        r'越界先获准[^。]*同参 confirmed=true',
                        r'超时/断线/部分失败状态不确定[^。]*先查任务/日志/文件[^。]*勿重复执行',
                        r'任务按项目[^；]*下载按 REMOTE_WS_TASK 隔离',
                        r'勿关闭共享 SSH'):
            with self.subTest(pattern=pattern):
                self.assertRegex(instructions, pattern)
        self.assertLessEqual(len(instructions.encode('utf-8')), 650)

    def test_tools_list_wire_utf8_measurement(self):
        response = dict(jsonrpc='2.0', id=2, result=self.entry.handle({'method': 'tools/list'}))
        expected = json.dumps(response, ensure_ascii=False, separators=(',', ':'))
        import io
        output = io.StringIO()
        with mock.patch.object(sys, 'stdout', output):
            self.entry.send(response)
        wire = output.getvalue().removesuffix('\n')
        self.assertEqual(wire, expected)
        self.assertGreater(len(wire.encode('utf-8')), len(wire))
        result_bytes = len(json.dumps(response['result'], ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8'))
        schema_bytes = len(json.dumps([tool['inputSchema'] for tool in response['result']['tools']],
                                     ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        self.assertLessEqual(result_bytes, 12259)
        self.assertLessEqual(schema_bytes, 9174)
        self.assertEqual(BASELINE_TOOLS_LIST_UTF8_BYTES, 11863)

    def test_read_ranges_exclusions_fail_before_remote_access(self):
        files = self.entry.file_tools
        for extra in ({'start_line': 1}, {'max_lines': 2}, {'compact': False}):
            with self.subTest(extra=extra), mock.patch.object(files, 'remote_json') as remote:
                value = self.rpc('file_query', action='read', path='sample.py',
                                 ranges=[{'start_line': 1, 'max_lines': 2}], **extra)
                self.assertTrue(value['isError'], value)
                self.assertIn('ranges', value['content'][0]['text'])
                remote.assert_not_called()

    def make_conda_fixture(self, initialized):
        self.calls = self.base / 'python-calls'
        for name, folder in [('base', self.conda), ('science', self.conda / 'envs/science'),
                             ('other', self.conda / 'envs/other')]:
            binary = folder / 'bin'
            binary.mkdir(parents=True, exist_ok=True)
            python = binary / 'python'
            python.write_text('#!/bin/bash\nprintf "%s\\n" "' + name +
                              ':$*" >> "' + str(self.calls) + '"\nprintf "fixture-python\\n"\n',
                              encoding='utf-8')
            python.chmod(0o700)
        conda = self.conda / 'bin/conda'
        conda.write_text(
            '#!/bin/bash\n[ "$1 $2" = "env list" ] || exit 91\n'
            'printf "%s\\n" "# conda environments:" '
            '"base * ' + str(self.conda) + '" '
            '"science ' + str(self.conda / 'envs/science') + '" '
            '"other ' + str(self.conda / 'envs/other') + '"\n', encoding='utf-8')
        conda.chmod(0o700)
        if initialized:
            init = self.base / 'conda-init.sh'
            init.write_text('export PATH="' + str(self.conda / 'bin') + ':$PATH"\n', encoding='utf-8')
            self.conf.write_text(self.conf.read_text() + f'CONDA_INIT={init}\n', encoding='utf-8')

    def run_conda(self, **arguments):
        scripts = []

        def run(server, script, timeout, **kwargs):
            self.assertEqual(server, 'budget-alpha')
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 120)
            self.assertEqual(kwargs, {'max_output_chars': 6000})
            self.assertNotRegex(script, r'\b(?:sudo|kill|mkdir|touch|rm|tee)\b|conda\s+(?:install|create)')
            scripts.append(script)
            with mock.patch.object(subprocess, 'Popen', self.real_popen):
                result = self.real_run(['/bin/bash', '-c', script], env=self.env,
                                       text=True, capture_output=True, timeout=10, cwd=self.base)
            return result.returncode, result.stdout, result.stderr, 0

        with mock.patch.object(self.entry, 'ssh_run', side_effect=run) as ssh:
            result = self.rpc('resource_query', resource='conda', **arguments)
        ssh.assert_called_once()
        return result, scripts[0]

    def test_conda_details_false_never_probes_python_or_torch(self):
        for initialized in (False, True):
            with self.subTest(initialized=initialized):
                self.make_conda_fixture(initialized)
                for arguments in ({}, {'name': 'science'}, {'details': False},
                                  {'details': False, 'name': 'science'}):
                    value, script = self.run_conda(**arguments)
                    self.assertFalse(value['isError'], value)
                    self.assertIn('science', value['content'][0]['text'])
                    self.assertNotIn('import torch', script)
                    self.assertNotIn('python -c', script)
                    self.assertNotIn('bin/python', script)
                    self.assertFalse(self.calls.exists())

    def test_conda_named_environment_is_selected_and_missing_name_fails(self):
        for initialized in (False, True):
            with self.subTest(initialized=initialized):
                self.make_conda_fixture(initialized)
                if self.calls.exists():
                    self.calls.unlink()
                value, _ = self.run_conda(name='science', details=True)
                self.assertFalse(value['isError'], value)
                self.assertIn('science', value['content'][0]['text'])
                calls = self.calls.read_text(encoding='utf-8').splitlines()
                self.assertTrue(calls)
                self.assertTrue(all(line.startswith('science:') for line in calls), calls)
                self.calls.unlink()
                value, _ = self.run_conda(name='missing-environment', details=False)
                self.assertTrue(value['isError'], value)
                self.assertIn('missing-environment', value['content'][0]['text'])
                self.assertFalse(self.calls.exists())

    def test_conda_rejects_invalid_types_and_names_before_ssh(self):
        cases = ({'details': 0}, {'details': 'false'}, {'details': None},
                 {'name': ''}, {'name': '../science'}, {'name': 'science;true'},
                 {'name': 3}, {'name': False})
        with mock.patch.object(self.entry, 'ssh_run') as ssh:
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    self.assertTrue(self.rpc('resource_query', resource='conda', **arguments)['isError'])
        ssh.assert_not_called()

    def test_workspace_summary_and_verbose_are_read_only(self):
        def snapshot():
            return {str(path.relative_to(self.base)): (path.stat().st_mode,
                    path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                    for path in self.base.rglob('*')}

        before = snapshot()
        with mock.patch('os.mkdir', side_effect=AssertionError('guide created directory')), \
                mock.patch('os.chmod', side_effect=AssertionError('guide changed permissions')), \
                mock.patch.object(self.guides, '_read_text', side_effect=AssertionError('workspace loaded guide')):
            summary_raw = self.guides.get_guide({'topic': 'workspace'})
            full_raw = self.guides.get_guide({'topic': 'workspace', 'verbose': True})
        self.assertEqual(snapshot(), before)
        summary, full = json.loads(summary_raw), json.loads(full_raw)
        self.assertEqual(summary['server'], 'budget-alpha')
        self.assertEqual(summary['task'], 'context-budget')
        self.assertIsNone(summary['project'])
        self.assertEqual(summary['server_source'], 'DEFAULT_SERVER')
        self.assertEqual(summary['code_root'], str(self.base / 'code'))
        self.assertEqual(summary['data_root'], str(self.base / 'data'))
        for key in ('servers', 'tool_root', 'config_directory', 'state_directory',
                    'project_config', 'config_source', 'download_root'):
            with self.subTest(key=key):
                self.assertNotIn(key, summary)
                self.assertIn(key, full)
        for key in ('default_server', 'source', 'directories', 'topic', 'status', 'configuration_status'):
            self.assertNotIn(key, summary)
            self.assertNotIn(key, full)
        self.assertEqual(full['servers'], ['budget-alpha', 'budget-beta'])
        for key, value in summary.items():
            self.assertEqual(full[key], value)
        self.assertLess(len(summary_raw.encode('utf-8')), len(full_raw.encode('utf-8')))

    def test_stdio_initialize_list_success_and_failure_have_no_side_effects(self):
        guard = self.base / 'guard'
        guard.mkdir()
        (guard / 'sitecustomize.py').write_text(
            'import sys\n'
            'def deny(event, args):\n'
            '    if event.startswith("socket.") or event in ("subprocess.Popen", "os.mkdir", "os.chmod"):\n'
            '        raise RuntimeError("context contract forbids: " + event)\n'
            'sys.addaudithook(deny)\n', encoding='utf-8')
        requests = [dict(jsonrpc='2.0', id=1, method='initialize', params={}),
                    dict(jsonrpc='2.0', id=2, method='tools/list')]
        for identifier, arguments in enumerate(({'topic': 'workspace'},
                                                {'topic': 'workspace', 'verbose': True},
                                                {'topic': 'files', 'verbose': False},
                                                {'topic': 'workspace', 'server': '../unsafe'}), 3):
            requests.append(dict(jsonrpc='2.0', id=identifier, method='tools/call',
                                 params=dict(name='get_guide', arguments=arguments)))
        with mock.patch.object(subprocess, 'Popen', self.real_popen):
            result = self.real_run([sys.executable, '-B', '-u', str(MCP / 'remote_ws_mcp.py')],
                                   input=''.join(json.dumps(item) + '\n' for item in requests),
                                   text=True, capture_output=True,
                                   env=dict(self.env, PYTHONPATH=str(guard)), cwd=self.base, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([item['id'] for item in responses], list(range(1, 7)))
        self.assertEqual(responses[0]['result']['serverInfo']['version'], '0.22.0')
        self.assertEqual(len(responses[1]['result']['tools']), 14)
        for response in responses[2:4]:
            self.assertFalse(response['result']['isError'], response)
        for response in responses[4:]:
            self.assertTrue(response['result']['isError'], response)


if __name__ == '__main__':
    unittest.main()
