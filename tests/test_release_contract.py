import contextlib
import json
import os
from pathlib import Path
import selectors
import statistics
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
EXPECTED_TOOLS = {
    'get_guide', 'connection_query', 'resource_query', 'exec', 'job_query',
    'job_control', 'file_query', 'workspace_write', 'download_query', 'download_control',
    'upload_query', 'upload_control', 'shell_query', 'shell_control',
}
GUARD = '''import os
import sys

def deny(event, args):
    forbidden = event.startswith('socket.') or event in {
        'subprocess.Popen', 'os.system', 'os.exec', 'os.posix_spawn',
        'os.fork', 'os.forkpty', 'os.mkdir', 'os.chmod', 'os.chown',
        'os.truncate', 'os.utime', 'os.remove', 'os.rmdir', 'os.rename',
        'os.link', 'os.symlink',
    }
    if event == 'open':
        mode, flags = args[1:3]
        forbidden = (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (
            isinstance(flags, int) and bool(flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)))
    if forbidden:
        sys.__stderr__.write('release contract forbids: ' + event + '\\n')
        raise RuntimeError('release contract forbids: ' + event)

sys.addaudithook(deny)
'''


def snapshot(folder):
    return {
        str(path.relative_to(folder)): (
            path.lstat().st_mode, path.lstat().st_size, path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in folder.rglob('*')
    }


@contextlib.contextmanager
def isolated_runtime():
    with tempfile.TemporaryDirectory(prefix='remote-ws-release-') as temporary:
        base = Path(temporary)
        cwd = base / 'business-project'
        cwd.mkdir()
        config = base / 'config'
        config.mkdir(mode=0o700)
        (config / 'remote-ws.conf').write_text(
            'FORMAT_VERSION=3\nDEFAULT_SERVER=release\n', encoding='utf-8')
        (config / 'ssh_config').write_text(
            'Host srv-release\n  HostName release.invalid\n', encoding='utf-8')
        (config / 'known_hosts').write_text('# isolated release fixture\n', encoding='utf-8')
        servers = config / 'servers.d'
        servers.mkdir(mode=0o700)
        (servers / 'release.conf').write_text(
            'CODE_ROOT=/home/wjh/selected\nDATA_ROOT=/data/wjh/selected\n'
            'CONDA_ROOT=/opt/conda\nCONDA_INIT=\n', encoding='utf-8')
        guard = base / 'guard'
        guard.mkdir()
        (guard / 'sitecustomize.py').write_text(GUARD, encoding='utf-8')
        env = {
            'PATH': os.defpath, 'HOME': str(base / 'home'),
            'XDG_CONFIG_HOME': str(base / 'home' / '.config'),
            'XDG_STATE_HOME': str(base / 'home' / '.local' / 'state'),
            'XDG_DATA_HOME': str(base / 'home' / '.local' / 'share'),
            'REMOTE_WS_CONFIG_DIR': str(config),
            'REMOTE_WS_STATE_DIR': str(base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(base / 'downloads'),
            'REMOTE_WS_TASK': 'release-contract', 'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': '', 'PYTHONPATH': str(guard),
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        yield base, cwd, env


def request(identifier, method, **params):
    return {'jsonrpc': '2.0', 'id': identifier, 'method': method, 'params': params}


def guide_request(identifier, topic, **arguments):
    return request(identifier, 'tools/call', name='get_guide',
                   arguments=dict(topic=topic, **arguments))


class ReleaseContractTests(unittest.TestCase):
    def setUp(self):
        self.base, self.cwd, self.env = self.enterContext(isolated_runtime())
        self.before = snapshot(self.base)

    def tearDown(self):
        self.assertEqual(snapshot(self.base), self.before)
        for name in ('home', 'state', 'downloads'):
            self.assertFalse((self.base / name).exists(), name)
        self.assertEqual(list(self.base.rglob('__pycache__')), [])

    def run_python(self, *arguments, input=None):
        return subprocess.run(
            [sys.executable, '-B', *arguments], cwd=self.cwd, env=self.env,
            input=input, text=True, capture_output=True, timeout=20,
        )

    def rpc(self, requests):
        result = self.run_python(
            '-u', str(MCP / 'remote_ws_mcp.py'),
            input=''.join(json.dumps(item) + '\n' for item in requests),
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, '')
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_release_version_tools_and_v3_guides_over_stdio(self):
        responses = self.rpc([
            request(1, 'initialize', protocolVersion='2025-06-18'),
            request(2, 'tools/list'),
            guide_request(3, 'index'),
            guide_request(4, 'workspace'),
            guide_request(5, 'workspace', verbose=True),
        ])
        self.assertEqual([item['id'] for item in responses], [1, 2, 3, 4, 5])
        self.assertEqual(responses[0]['result']['serverInfo'],
                         {'name': 'remote-ws', 'version': '0.22.0'})
        tools = responses[1]['result']['tools']
        self.assertEqual(len(tools), 14)
        self.assertEqual({tool['name'] for tool in tools}, EXPECTED_TOOLS)
        schemas = {tool['name']: tool['inputSchema'] for tool in tools}
        for name, selector, values in (
                ('job_query', 'action', ['list', 'tail']),
                ('resource_query', 'resource', ['gpus', 'conda']),
                ('download_query', 'action', ['list', 'status']),
                ('upload_query', 'action', ['list', 'status']),
                ('upload_control', 'action', ['start', 'cancel', 'resume'])):
            with self.subTest(tool=name):
                self.assertEqual(schemas[name]['required'], [selector])
                self.assertEqual(schemas[name]['properties'][selector], {'type': 'string', 'enum': values})
                self.assertFalse(schemas[name]['additionalProperties'])
        for schema in schemas.values():
            self.assertNotIn('oneOf', schema)
            self.assertFalse(schema['additionalProperties'])
        guides = []
        for response in responses[2:]:
            self.assertFalse(response['result']['isError'], response)
            guides.append(json.loads(response['result']['content'][0]['text']))
        self.assertIn('workspace', [topic['topic'] for topic in guides[0]['topics']])
        summary, verbose = guides[1:]
        self.assertEqual(summary['server'], 'release')
        self.assertEqual(summary['task'], 'release-contract')
        self.assertEqual(summary['code_root'], '/home/wjh/selected')
        self.assertEqual(summary['data_root'], '/data/wjh/selected')
        self.assertEqual(summary['download_directory'], str(self.base / 'downloads' / 'release-contract'))
        for key in ('servers', 'tool_root', 'config_directory', 'state_directory', 'project_config'):
            self.assertNotIn(key, summary)
            self.assertIn(key, verbose)

    def test_v3_catalog_only_guides_over_stdio(self):
        config = self.base / 'config'
        (config / 'remote-ws.conf').write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=release\n',
                                             encoding='utf-8')
        (config / 'servers.d' / 'release.conf').write_text(
            'CODE_ROOT=/home/wjh/selected\nDATA_ROOT=/data/wjh/selected\n'
            'CONDA_ROOT=/opt/conda\nCONDA_INIT=\n', encoding='utf-8')
        (config / 'ssh_config').write_text(
            'Host srv-release\n  HostName release.invalid\n'
            'Host srv-catalog\n  HostName catalog.invalid\n', encoding='utf-8')
        notes = config / 'server-guides'
        notes.mkdir(mode=0o700)
        (notes / 'catalog.md').write_text('catalog-notes-marker\n', encoding='utf-8')
        self.before = snapshot(self.base)
        responses = self.rpc([
            request(1, 'initialize'), request(2, 'tools/list'),
            guide_request(3, 'workspace'),
            guide_request(4, 'workspace', server='catalog', verbose=True),
            guide_request(5, 'environment', server='catalog'),
            guide_request(6, 'environment', server='catalog', verbose=True),
            guide_request(7, 'workspace', server='unknown'),
        ])
        for response in responses[2:6]:
            self.assertFalse(response['result']['isError'], response)
        selected, catalog, environment, expanded = [
            json.loads(response['result']['content'][0]['text']) for response in responses[2:6]]
        self.assertIs(selected['configured'], True)
        self.assertEqual(selected['code_root'], '/home/wjh/selected')
        self.assertIs(catalog['configured'], False)
        self.assertIn('未配置', catalog['unconfigured_reason'])
        self.assertEqual(catalog['servers'], ['release', 'catalog'])
        for key in ('directories', 'default_server', 'source', 'topic', 'status', 'configuration_status'):
            self.assertNotIn(key, catalog)
        for key in ('code_root', 'data_root', 'conda_root', 'conda_init'):
            self.assertIsNone(catalog[key])
        self.assertIs(environment['configured'], False)
        self.assertTrue(environment['server_notes_available'])
        self.assertNotIn('catalog-notes-marker', environment['text'])
        self.assertNotIn('server_notes_path', environment)
        self.assertIs(expanded['configured'], False)
        self.assertTrue(expanded['server_notes_available'])
        self.assertIn('catalog-notes-marker', expanded['text'])
        self.assertTrue(responses[6]['result']['isError'])

    def test_local_guide_topics_never_spawn_connect_or_write(self):
        topics = ('connection', 'downloads', 'environment', 'files', 'jobs',
                  'maintenance', 'shell', 'troubleshooting', 'uploads')
        responses = self.rpc([guide_request(index, topic)
                              for index, topic in enumerate(topics, 1)])
        self.assertEqual(len(responses), len(topics))
        for response, topic in zip(responses, topics):
            self.assertFalse(response['result']['isError'], response)
            value = json.loads(response['result']['content'][0]['text'])
            self.assertEqual(value['topic'], topic)
            self.assertTrue(value['text'])

    def test_stdio_failure_boundaries_are_read_only(self):
        responses = self.rpc([
            request(1, 'initialize', protocolVersion='unsupported'),
            request(2, 'tools/call', name='release-missing-tool', arguments={}),
            guide_request(3, '../unsafe'),
            guide_request(4, 'workspace', server='unconfigured'),
            guide_request(5, 'index', verbose=True),
            request(6, 'release-missing-method'),
        ])
        self.assertEqual(responses[0]['result']['protocolVersion'], '2025-06-18')
        self.assertEqual(responses[1]['error']['code'], -32601)
        self.assertEqual(responses[5]['error']['code'], -32601)
        for response in responses[2:5]:
            self.assertTrue(response['result']['isError'], response)

    def test_query_validation_over_stdio_never_connects_or_writes(self):
        calls = [('job_query', {}), ('job_query', dict(action='tail')),
                 ('job_query', dict(action='list', cursor=None)),
                 ('resource_query', {}), ('resource_query', dict(resource='gpus', details=False)),
                 ('resource_query', dict(resource='conda', project='release'))]
        calls.extend((name, {}) for name in ('jobs', 'tail_log', 'gpus', 'conda_envs'))
        raw = self.rpc([request(index, 'tools/call', name=name, arguments=args)
                        for index, (name, args) in enumerate(calls, 1)])
        by_id = {item['id']: item for item in raw}
        self.assertEqual(set(by_id), set(range(1, len(calls) + 1)))
        responses = [by_id[index] for index in range(1, len(calls) + 1)]
        for response in responses[:6]:
            self.assertTrue(response['result']['isError'], response)
            self.assertNotIn('release contract forbids', response['result']['content'][0]['text'])
        for response in responses[6:]:
            self.assertEqual(response['error']['code'], -32601)

    def test_index_and_registry_do_not_require_configuration(self):
        self.env['REMOTE_WS_CONFIG_DIR'] = str(self.base / 'absent-config')
        responses = self.rpc([
            request(1, 'initialize'), request(2, 'tools/list'), guide_request(3, 'index'),
        ])
        self.assertEqual(len(responses[1]['result']['tools']), 14)
        self.assertFalse(responses[2]['result']['isError'])
        self.assertFalse((self.base / 'absent-config').exists())

    def test_fixed_entries_and_public_sources(self):
        result = self.run_python(str(MCP / 'local_connection.py'), 'resolve-server')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'release\n')
        self.assertEqual(result.stderr, '')
        script = '''import importlib, json, runpy, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
root = Path(sys.argv[1])
for name in ('remote_ws_mcp.py', 'local_connection.py', 'download_worker.py',
             'upload_worker.py', 'remote_ws/worker_pool.py',
             'remote_ws/sources/outline.py', 'remote_ws/sources/upload.py'):
    compile((root / name).read_text(encoding='utf-8'), str(root / name), 'exec')
compiled = []
for name, attribute in (('remote_common', 'SOURCE'), ('file_tools', 'REMOTE_SOURCE'),
                        ('job_tools', 'REMOTE_SOURCE'), ('project_tools', 'REMOTE_SOURCE'),
                        ('text_tools', 'REMOTE_SOURCE'),
                        ('remote_ws.sources.outline', 'REMOTE_SOURCE'),
                        ('remote_ws.sources.upload', 'REMOTE_SOURCE'),
                        ('remote_ws.worker_pool', 'WORKER_LOOP_TEMPLATE')):
    source = getattr(importlib.import_module(name), attribute)
    assert isinstance(source, str) and source.strip(), name
    compile(source, '<' + name + '.' + attribute + '>', 'exec')
    compiled.append(name)
pool = importlib.import_module('remote_ws.worker_pool')
compile(pool.worker_source(120.0), '<remote_ws.worker_pool.worker_source>', 'exec')
stream = importlib.import_module('remote_ws.download_stream')
with mock.patch.object(stream, 'worker') as worker, mock.patch.object(
        sys, 'argv', [str(root / 'download_worker.py'), 'a' * 32, '17']):
    runpy.run_path(str(root / 'download_worker.py'), run_name='__main__')
worker.assert_called_once_with('a' * 32, 17)
upload_stream = importlib.import_module('remote_ws.upload_stream')
with mock.patch.object(upload_stream, 'worker') as uworker, mock.patch.object(
        sys, 'argv', [str(root / 'upload_worker.py'), 'b' * 32, '19']):
    runpy.run_path(str(root / 'upload_worker.py'), run_name='__main__')
uworker.assert_called_once_with('b' * 32, 19)
print(json.dumps(compiled))
'''
        result = self.run_python('-c', script, str(MCP))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, '')
        self.assertEqual(json.loads(result.stdout), [
            'remote_common', 'file_tools', 'job_tools', 'project_tools', 'text_tools',
            'remote_ws.sources.outline', 'remote_ws.sources.upload', 'remote_ws.worker_pool',
        ])

    def test_audit_guard_rejects_network_process_and_filesystem_mutations(self):
        actions = (
            "__import__('socket').socket()",
            "__import__('subprocess').run(['ssh', 'release.invalid'])",
            "__import__('os').mkdir('forbidden')",
            "open('forbidden', 'w')",
        )
        for action in actions:
            with self.subTest(action=action):
                result = self.run_python('-c', action)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('release contract forbids:', result.stderr)
                self.assertEqual(result.stdout, '')


@contextlib.contextmanager
def stdio_session(cwd, env):
    with subprocess.Popen(
        [sys.executable, '-B', '-u', str(MCP / 'remote_ws_mcp.py')],
        cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    ) as child, selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)

        def exchange(item):
            child.stdin.write(json.dumps(item) + '\n')
            child.stdin.flush()
            if not selector.select(timeout=20):
                raise TimeoutError('MCP response not received')
            line = child.stdout.readline()
            if not line:
                raise RuntimeError('MCP process closed output: ' + child.stderr.read())
            response = json.loads(line)
            if 'error' in response or response.get('result', {}).get('isError'):
                raise RuntimeError(response)
            return response

        try:
            yield exchange
        finally:
            child.stdin.close()
            child.wait(timeout=20)
            stderr = child.stderr.read()
            if child.returncode or stderr:
                raise RuntimeError(f'MCP exit {child.returncode}: {stderr}')


def benchmark_release(baseline_path, samples=31):
    with isolated_runtime() as (base, cwd, env):
        before = snapshot(base)
        timings = {}
        cold = []
        for _ in range(samples):
            start = time.perf_counter_ns()
            with stdio_session(cwd, env) as exchange:
                exchange(request(1, 'initialize', protocolVersion='2025-06-18'))
                exchange(request(2, 'tools/list'))
                cold.append((time.perf_counter_ns() - start) / 1_000_000)
        timings['cold_start_initialize_and_tools_list_ms'] = statistics.median(cold)
        cases = {
            'initialize_ms': request(1, 'initialize', protocolVersion='2025-06-18'),
            'tools_list_ms': request(2, 'tools/list'),
            'guide_index_ms': guide_request(3, 'index'),
            'guide_workspace_ms': guide_request(4, 'workspace'),
        }
        with stdio_session(cwd, env) as exchange:
            for name, item in cases.items():
                exchange(item)
                durations = []
                for _ in range(samples):
                    start = time.perf_counter_ns()
                    exchange(item)
                    durations.append((time.perf_counter_ns() - start) / 1_000_000)
                timings[name] = statistics.median(durations)
            current = exchange(request(5, 'tools/list'))['result']
        if snapshot(base) != before:
            raise AssertionError('benchmark modified isolated runtime')
    records = [json.loads(line) for line in Path(baseline_path).read_text(encoding='utf-8').splitlines()]
    baseline = next(item['result'] for item in records if 'tools' in item.get('result', {}))

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))

    baseline_bytes, current_bytes = size(baseline), size(current)
    return {
        'samples': samples, 'warmup_per_method': 1,
        'median_latency': timings,
        'tools_list_result_utf8_bytes': {
            'baseline': baseline_bytes, 'current': current_bytes,
            'difference': current_bytes - baseline_bytes,
            'change_percent': (current_bytes - baseline_bytes) / baseline_bytes * 100,
        },
        'tool_names_match_baseline': [tool['name'] for tool in baseline['tools']] == [tool['name'] for tool in current['tools']],
        'read_only_audit': 'passed; no network, subprocess, filesystem mutation or fixture changes',
    }


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--benchmark':
        print(json.dumps(benchmark_release(sys.argv[2]), ensure_ascii=False, indent=2))
    else:
        unittest.main()
