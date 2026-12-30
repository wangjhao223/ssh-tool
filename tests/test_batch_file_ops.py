import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'


class BatchFileOpsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-batch-ops-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.config_dir = self.base / 'config'
        self.config_dir.mkdir(mode=0o700)
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.code.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700)
        conf = self.config_dir / 'remote-ws.conf'
        conf.write_text('FORMAT_VERSION=3\nDEFAULT_SERVER=alpha\n', encoding='utf-8')
        conf.chmod(0o600)
        ssh_conf = self.config_dir / 'ssh_config'
        ssh_conf.write_text('Host srv-alpha\n HostName alpha.invalid\n', encoding='utf-8')
        ssh_conf.chmod(0o600)
        servers_dir = self.config_dir / 'servers.d'
        servers_dir.mkdir(mode=0o700)
        alpha_conf = servers_dir / 'alpha.conf'
        alpha_conf.write_text(
            f'CODE_ROOT={self.code}\nDATA_ROOT={self.data}\n'
            f'CONDA_ROOT={self.base}/conda\nCONDA_INIT=\n',
            encoding='utf-8',
        )
        alpha_conf.chmod(0o600)
        self.env = {
            'HOME': str(self.base / 'home'),
            'PATH': os.defpath,
            'REMOTE_WS_CONFIG_DIR': str(self.config_dir),
            'REMOTE_WS_STATE_DIR': str(self.base / 'state'),
            'REMOTE_WS_DOWNLOAD_ROOT': str(self.base / 'downloads'),
            'REMOTE_WS_TASK': 'batch-file-ops',
            'REMOTE_WS_SERVER': '',
            'REMOTE_WS_PROJECT': 'proj',
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.patch(mock.patch.dict(os.environ, self.env, clear=True))
        self.patch(mock.patch.object(sys, 'dont_write_bytecode', True))
        self.patch(mock.patch.object(sys, 'path', [str(MCP), *sys.path]))
        self.patch(mock.patch.dict(sys.modules))
        names = {
            'local_connection', 'file_tools', 'job_tools', 'project_tools',
            'text_tools', 'guide_tools', 'remote_common', 'remote_ws_mcp', 'remote_ws',
        }
        for name in list(sys.modules):
            if name in names or name.startswith('remote_ws.'):
                del sys.modules[name]
        self.real_run = subprocess.run
        self.real_popen = subprocess.Popen
        for target in (
            'subprocess.run', 'subprocess.Popen', 'subprocess.call',
            'subprocess.check_call', 'subprocess.check_output',
            'socket.socket', 'socket.create_connection', 'socket.getaddrinfo', 'os.system',
        ):
            self.patch(mock.patch(target, side_effect=AssertionError('unexpected external access: ' + target)))
        self.entry = importlib.import_module('remote_ws_mcp')
        self.files = self.entry.file_tools
        self.text = importlib.import_module('text_tools')
        self.projects = importlib.import_module('project_tools')
        self.transport = importlib.import_module('remote_ws.transport')

    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertFalse((self.base / 'home').exists())
        self.assertFalse((self.base / 'state').exists())

    def rpc(self, tool_name, **arguments):
        return self.entry.handle(dict(method='tools/call', params=dict(name=tool_name, arguments=arguments)))

    def call_ok(self, tool_name, **arguments):
        res = self.rpc(tool_name, **arguments)
        self.assertFalse(res['isError'], res)
        return json.loads(res['content'][0]['text'])

    def exec_source(self, source, payload):
        output = io.BytesIO()
        namespace = {'__name__': '__main__'}
        with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, 'stdout', mock.Mock(buffer=output)):
            try:
                exec(compile(source, '<remote-batch-test>', 'exec'), namespace)
            except SystemExit:
                pass
        return json.loads(output.getvalue().decode('utf-8'))

    def fake_remote(self, server, payload, timeout=120, source=None):
        self.assertEqual(server, 'alpha')
        self.assertGreater(timeout, 0)
        value = self.exec_source(source or self.files.REMOTE_SOURCE, payload)
        if not value.get('ok'):
            raise self.files.FileToolError(value.get('error', 'remote error'))
        value.pop('ok', None)
        return value

    # ------------------------------------------------------------------
    # 1. Schema compactness & wire-byte checks
    # ------------------------------------------------------------------
    def test_tools_list_schema_compactness_and_wire_bytes(self):
        result = self.entry.handle({'method': 'tools/list'})
        tools = result['tools']
        self.assertEqual(len(tools), 14)
        by_name = {tool['name']: tool for tool in tools}

        # workspace_write stays minimal (no batch_edit)
        ww_actions = by_name['workspace_write']['inputSchema']['properties']['action']['enum']
        self.assertEqual(ww_actions, ['edit', 'create', 'init'])
        self.assertNotIn('batch_edit', ww_actions)

        # file_query schema covers all 5 actions and flat closed structure
        fq = by_name['file_query']
        for word in ('list', 'read', 'search', 'project', 'outline'):
            self.assertIn(word, fq['description'])
        fq_schema = fq['inputSchema']
        self.assertEqual(fq_schema['required'], ['action', 'path'])
        self.assertEqual(fq_schema['properties']['action']['enum'],
                         ['list', 'read', 'search', 'project', 'outline'])
        self.assertEqual(fq_schema['properties']['queries'],
                         {'type': 'array', 'items': {'type': 'string'}})
        expected_ranges = {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {
                    'start_line': {'type': 'integer'},
                    'max_lines': {'type': 'integer'},
                },
                'required': ['start_line', 'max_lines'],
                'additionalProperties': False,
            },
        }
        self.assertEqual(fq_schema['properties']['ranges'], expected_ranges)
        self.assertEqual(fq_schema['properties']['files']['items']['properties']['ranges'], expected_ranges)
        for reused in ('compact', 'max_chars', 'include_sha256'):
            self.assertIn(reused, fq_schema['properties'])

        forbidden = {'oneOf', 'anyOf', 'allOf', 'default', 'description',
                     'minimum', 'maximum', 'minItems', 'maxItems'}

        def check_flat_closed(node):
            self.assertFalse(forbidden & set(node), node)
            self.assertIn('type', node)
            if node['type'] == 'object':
                self.assertIs(node['additionalProperties'], False)
                self.assertTrue(set(node.get('required', [])) <= set(node['properties']))
                for child in node['properties'].values():
                    check_flat_closed(child)
            elif node['type'] == 'array':
                check_flat_closed(node['items'])

        for tool in tools:
            check_flat_closed(tool['inputSchema'])

        result_bytes = len(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        schema_bytes = len(json.dumps([t['inputSchema'] for t in tools],
                                      ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        self.assertLessEqual(result_bytes, 12259)
        self.assertLessEqual(schema_bytes, 9174)
        self.assertLessEqual(result_bytes, 9600)
        self.assertLessEqual(schema_bytes, 6600)

    # ------------------------------------------------------------------
    # 2. Search multi-query (`queries`) execution & validation
    # ------------------------------------------------------------------
    def test_search_multi_query_merges_overlaps_and_reports_sorted_matched_queries(self):
        proj = self.code / 'proj'
        proj.mkdir()
        f1 = proj / 'alpha.py'
        f1.write_text(
            'line1 header\n'
            'line2 foo here\n'
            'line3 middle\n'
            'line4 bar and foo together\n'
            'line5 trailer\n'
            'line6 unrelated\n'
            'line7 baz far away\n'
            'line8 end\n',
            encoding='utf-8',
        )
        f2 = proj / 'beta.py'
        f2.write_text('only bar once\nno others\n', encoding='utf-8')
        (proj / 'gamma.py').write_text('nothing matches here\n', encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok(
                'file_query', action='search', path='proj',
                queries=['zeta_miss', 'foo', 'bar', 'baz'],
                context_lines=1, limit=20, max_chars=8000, include_sha256=True,
            )

        self.assertEqual(res['matches'], 4)  # lines 2, 4, 7 in alpha.py + line 1 in beta.py
        by_path = {Path(item['path']).name: item for item in res['files']}
        self.assertEqual(set(by_path), {'alpha.py', 'beta.py'})

        alpha = by_path['alpha.py']
        self.assertEqual(alpha['match_lines'], [2, 4, 7])
        self.assertEqual(alpha['matched_queries'], ['bar', 'baz', 'foo'])
        self.assertEqual(alpha['sha256'], hashlib.sha256(f1.read_bytes()).hexdigest())
        # Lines 1..5 must be merged into ONE block with zero duplication; lines 6..8 merged adjacent -> ONE block 1..8!
        # Wait: line 2 ctx=1 -> [1,3], line 4 ctx=1 -> [3,5] -> [1,5]; line 7 ctx=1 -> [6,8], and 6 <= 5+1 -> [1,8]!
        self.assertEqual(len(alpha['blocks']), 1)
        self.assertEqual(alpha['blocks'][0]['start_line'], 1)
        self.assertEqual(alpha['blocks'][0]['text'], f1.read_text(encoding='utf-8'))

        beta = by_path['beta.py']
        self.assertEqual(beta['match_lines'], [1])
        self.assertEqual(beta['matched_queries'], ['bar'])

    def test_search_multi_query_disjoint_blocks_and_same_line_dedup(self):
        proj = self.code / 'proj'
        proj.mkdir()
        src = proj / 'disjoint.py'
        lines = [f'filler {i}\n' for i in range(1, 21)]
        lines[1] = 'both ALPHA and BETA on line 2\n'
        lines[2] = 'line 3 has ALPHA too\n'
        lines[14] = 'line 15 has GAMMA\n'
        src.write_text(''.join(lines), encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok(
                'file_query', action='search', path='proj/disjoint.py',
                queries=['GAMMA', 'BETA', 'ALPHA', 'ALPHA'],  # duplicate query deduped
                context_lines=1, limit=20, max_chars=8000,
            )

        self.assertEqual(res['matches'], 3)  # lines 2, 3, 15 (line 2 counted ONCE)
        hit = res['files'][0]
        self.assertEqual(hit['match_lines'], [2, 3, 15])
        self.assertEqual(hit['matched_queries'], ['ALPHA', 'BETA', 'GAMMA'])
        self.assertEqual(len(hit['blocks']), 2)
        self.assertEqual(hit['blocks'][0], {'start_line': 1, 'text': ''.join(lines[0:4])})
        self.assertEqual(hit['blocks'][1], {'start_line': 14, 'text': ''.join(lines[13:16])})

    def test_search_multi_query_files_only_and_case_insensitive(self):
        proj = self.code / 'proj'
        proj.mkdir()
        f1 = proj / 'mixed.py'
        f1.write_text('Hello World\nTrainLoop\n', encoding='utf-8')
        f2 = proj / 'other.txt'
        f2.write_text('hello only\n', encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok(
                'file_query', action='search', path='proj',
                queries=['trainloop', 'HELLO'],
                case_sensitive=False, files_only=True, file_glob='*.py', include_sha256=True,
            )

        self.assertEqual(res['matches'], 2)
        self.assertEqual(len(res['files']), 1)
        hit = res['files'][0]
        self.assertEqual(Path(hit['path']).name, 'mixed.py')
        self.assertEqual(hit['match_lines'], [1, 2])
        self.assertEqual(hit['matched_queries'], ['HELLO', 'trainloop'])
        self.assertEqual(hit['sha256'], hashlib.sha256(f1.read_bytes()).hexdigest())
        self.assertNotIn('blocks', hit)

    def test_search_legacy_single_query_omits_matched_queries(self):
        proj = self.code / 'proj'
        proj.mkdir()
        (proj / 'legacy.py').write_text('needle line\n', encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            normal = self.call_ok('file_query', action='search', path='proj', query='needle')
            files_only = self.call_ok('file_query', action='search', path='proj', query='needle', files_only=True)

        self.assertEqual(normal['matches'], 1)
        self.assertNotIn('matched_queries', normal['files'][0])
        self.assertIn('blocks', normal['files'][0])
        self.assertEqual(files_only['matches'], 1)
        self.assertNotIn('matched_queries', files_only['files'][0])
        self.assertNotIn('blocks', files_only['files'][0])

    def test_search_multi_query_match_limit_only_counts_matched_lines(self):
        proj = self.code / 'proj'
        proj.mkdir()
        (proj / 'cap.py').write_text('q1 line\nq2 line\nq3 line\n', encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok(
                'file_query', action='search', path='proj/cap.py',
                queries=['q1', 'q2', 'q3'], limit=2,
            )

        self.assertTrue(res['incomplete'])
        self.assertEqual(res['reason'], 'match_limit')
        self.assertEqual(res['matches'], 2)
        self.assertEqual(res['files'][0]['match_lines'], [1, 2])
        self.assertEqual(res['files'][0]['matched_queries'], ['q1', 'q2'])

    def test_search_six_queries_boundary_and_output_limit(self):
        proj = self.code / 'proj'
        proj.mkdir()
        (proj / 'six.py').write_text(
            '\n'.join(f'token_{i} ' + ('x' * 60) for i in range(1, 7)) + '\n',
            encoding='utf-8',
        )
        queries = [f'token_{i}' for i in range(1, 7)]
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            full = self.call_ok('file_query', action='search', path='proj/six.py',
                                queries=queries, limit=20, max_chars=4000)
            capped = self.call_ok('file_query', action='search', path='proj/six.py',
                                  queries=queries, limit=20, max_chars=256)
        self.assertEqual(full['matches'], 6)
        self.assertEqual(full['files'][0]['matched_queries'], queries)
        self.assertTrue(capped['incomplete'])
        self.assertEqual(capped['reason'], 'output_limit')

    def test_search_query_queries_validation_rejects_before_remote(self):
        invalid_cases = [
            dict(),  # neither
            dict(query='a', queries=['b']),  # both
            dict(queries=[]),  # empty
            dict(queries=['a', 'b', 'c', 'd', 'e', 'f', 'g']),  # over 6
            dict(queries=['a'] * 7),  # over 6 even with duplicates
            dict(queries=['']),  # empty string item
            dict(queries=['line1\nline2']),  # newline
            dict(queries=['bad\x00null']),  # null byte
            dict(queries=['x' * 257]),  # >256 chars
            dict(queries=[123]),  # non-str
            dict(queries=[True]),  # bool
            dict(queries=[None]),  # None
            dict(queries='not-a-list'),  # wrong type
            dict(query=''),  # empty single query
            dict(query='a\nb'),  # newline single query
        ]
        with mock.patch.object(self.transport, 'remote_json') as remote:
            for extra in invalid_cases:
                with self.subTest(extra=extra):
                    res = self.rpc('file_query', action='search', path='proj', **extra)
                    self.assertTrue(res['isError'], res)
            # Also verify direct text_tools.search_text validation
            for bad in (
                {'path': 'proj'},
                {'path': 'proj', 'query': 'a', 'queries': ['b']},
                {'path': 'proj', 'queries': []},
                {'path': 'proj', 'queries': ['a'] * 7},
                {'path': 'proj', 'queries': ['bad\nline']},
            ):
                with self.subTest(direct=bad), self.assertRaises(self.files.FileToolError):
                    self.text.search_text(bad)
        remote.assert_not_called()

    # ------------------------------------------------------------------
    # 3. Project batch multi-`ranges` execution, pagination & security
    # ------------------------------------------------------------------
    def test_project_batch_multi_ranges_and_mixed_legacy_items(self):
        proj = self.code / 'proj'
        proj.mkdir()
        a_lines = [f'a-line-{i:03d}\n' for i in range(1, 121)]
        b_lines = [f'b-line-{i:03d}\n' for i in range(1, 41)]
        (proj / 'a.py').write_text(''.join(a_lines), encoding='utf-8')
        (proj / 'b.py').write_text(''.join(b_lines), encoding='utf-8')

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok(
                'file_query', action='project', path='proj',
                files=[
                    {
                        'path': 'a.py',
                        'ranges': [
                            {'start_line': 2, 'max_lines': 3},
                            {'start_line': 50, 'max_lines': 2},
                            {'start_line': 119, 'max_lines': 5},  # extends past EOF (120)
                        ],
                    },
                    {'path': 'b.py', 'start_line': 10, 'max_lines': 5},
                ],
                max_chars=8000,
            )

        # b.py has 40 lines and requested legacy start_line=10, max_lines=5 -> pending resumes b.py at line 15
        # a.py used multi-range -> completely delivered, NOT in pending even though file has lines after 120
        self.assertFalse(res['complete'])
        self.assertEqual(res['pending'], [{'path': 'b.py', 'start_line': 15, 'max_lines': 5}])
        by_path = {item['path']: item for item in res['files']}
        self.assertEqual(by_path['a.py']['sha256'], hashlib.sha256((proj / 'a.py').read_bytes()).hexdigest())
        self.assertEqual(by_path['a.py']['blocks'], [
            {'start_line': 2, 'text': ''.join(a_lines[1:4])},
            {'start_line': 50, 'text': ''.join(a_lines[49:51])},
            {'start_line': 119, 'text': ''.join(a_lines[118:120])},
        ])
        self.assertNotIn('next_line', by_path['a.py'])
        self.assertEqual(by_path['b.py']['blocks'], [{'start_line': 10, 'text': ''.join(b_lines[9:14])}])
        self.assertEqual(by_path['b.py']['next_line'], 15)

    def test_project_batch_multi_ranges_truncation_and_pending_replay(self):
        proj = self.code / 'proj'
        proj.mkdir()
        a_lines = [f'alpha line {i:03d} payload-data\n' for i in range(1, 81)]
        b_lines = [f'beta line {i:03d} payload-data\n' for i in range(1, 61)]
        (proj / 'a.py').write_text(''.join(a_lines), encoding='utf-8')
        (proj / 'b.py').write_text(''.join(b_lines), encoding='utf-8')

        request_files = [
            {
                'path': 'a.py',
                'ranges': [
                    {'start_line': 1, 'max_lines': 12},
                    {'start_line': 40, 'max_lines': 10},
                ],
            },
            {
                'path': 'b.py',
                'ranges': [
                    {'start_line': 5, 'max_lines': 8},
                    {'start_line': 30, 'max_lines': 6},
                ],
            },
        ]

        pages = []
        pending = request_files
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            for _ in range(30):
                page = self.call_ok('file_query', action='project', path='proj',
                                    files=pending, max_chars=700)
                raw_len = len(json.dumps(page, ensure_ascii=False, separators=(',', ':')))
                self.assertLessEqual(raw_len, 700)
                self.assertTrue(page['files'], f'expected forward progress on page {len(pages)}: {page}')
                pages.append(page)
                if page['complete']:
                    self.assertEqual(page['pending'], [])
                    break
                # Every pending item for a multi-range file must keep valid ranges format
                for entry in page['pending']:
                    self.assertIn('ranges', entry)
                    self.assertNotIn('start_line', entry)
                    self.assertNotIn('max_lines', entry)
                    self.assertTrue(1 <= len(entry['ranges']) <= 4)
                    for seg in entry['ranges']:
                        self.assertEqual(set(seg), {'start_line', 'max_lines'})
                        self.assertGreaterEqual(seg['start_line'], 1)
                        self.assertGreaterEqual(seg['max_lines'], 1)
                pending = page['pending']

        self.assertGreater(len(pages), 1, 'expected multi-page pagination under tight max_chars')
        self.assertTrue(pages[-1]['complete'])

        collected = {'a.py': [], 'b.py': []}
        for page in pages:
            for item in page['files']:
                for block in item['blocks']:
                    if block['text']:
                        collected[item['path']].append((block['start_line'], block['text']))

        def reconstruct(chunks):
            lines_by_no = {}
            for start, text in chunks:
                for offset, line in enumerate(text.splitlines(keepends=True)):
                    line_no = start + offset
                    self.assertNotIn(line_no, lines_by_no, f'duplicate line {line_no}')
                    lines_by_no[line_no] = line
            return lines_by_no

        a_got = reconstruct(collected['a.py'])
        b_got = reconstruct(collected['b.py'])
        a_expected = {i: a_lines[i - 1] for i in (*range(1, 13), *range(40, 50))}
        b_expected = {i: b_lines[i - 1] for i in (*range(5, 13), *range(30, 36))}
        self.assertEqual(a_got, a_expected)
        self.assertEqual(b_got, b_expected)

    def test_project_batch_four_adjacent_ranges_2000_lines_boundary(self):
        proj = self.code / 'proj'
        proj.mkdir()
        (proj / 'big.py').write_text('x\n' * 10, encoding='utf-8')
        ranges = [
            {'start_line': 1, 'max_lines': 500},
            {'start_line': 501, 'max_lines': 500},
            {'start_line': 1001, 'max_lines': 500},
            {'start_line': 1501, 'max_lines': 500},
        ]
        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            res = self.call_ok('file_query', action='project', path='proj',
                               files=[{'path': 'big.py', 'ranges': ranges}], max_chars=4000)
        self.assertTrue(res['complete'])
        self.assertEqual(res['pending'], [])
        self.assertEqual(len(res['files'][0]['blocks']), 4)
        self.assertEqual(res['files'][0]['blocks'][0]['text'], 'x\n' * 10)
        self.assertEqual(res['files'][0]['blocks'][1]['text'], '')

    def test_project_batch_multi_ranges_validation_rejects_before_remote(self):
        invalid_files_cases = [
            [],  # empty files
            [{'path': f'f{i}.py'} for i in range(9)],  # >8 files
            [{'path': 'a.py', 'start_line': 1, 'ranges': [{'start_line': 1, 'max_lines': 5}]}],  # mix start_line
            [{'path': 'a.py', 'max_lines': 5, 'ranges': [{'start_line': 1, 'max_lines': 5}]}],  # mix max_lines
            [{'path': 'a.py', 'start_line': 1, 'max_lines': 5, 'ranges': [{'start_line': 1, 'max_lines': 5}]}],
            [{'path': 'a.py', 'ranges': []}],  # empty ranges
            [{'path': 'a.py', 'ranges': [{'start_line': i * 10 + 1, 'max_lines': 2} for i in range(5)]}],  # >4 ranges
            [{'path': 'a.py', 'ranges': [{'start_line': 1}]}],  # missing max_lines
            [{'path': 'a.py', 'ranges': [{'max_lines': 5}]}],  # missing start_line
            [{'path': 'a.py', 'ranges': [{'start_line': 1, 'max_lines': 5, 'extra': 1}]}],  # unknown key
            [{'path': 'a.py', 'ranges': [{'start_line': True, 'max_lines': 5}]}],  # bool
            [{'path': 'a.py', 'ranges': [{'start_line': 0, 'max_lines': 5}]}],  # <=0 start_line
            [{'path': 'a.py', 'ranges': [{'start_line': 1, 'max_lines': 0}]}],  # <=0 max_lines
            [{'path': 'a.py', 'ranges': [{'start_line': 1, 'max_lines': 5}, {'start_line': 5, 'max_lines': 5}]}],  # overlap
            [{'path': 'a.py', 'ranges': [{'start_line': 10, 'max_lines': 2}, {'start_line': 1, 'max_lines': 2}]}],  # descending
            [{'path': 'a.py', 'ranges': [{'start_line': 1, 'max_lines': 1000}, {'start_line': 1001, 'max_lines': 1001}]}],  # >2000 total
            [{'path': '../secret.py', 'ranges': [{'start_line': 1, 'max_lines': 5}]}],  # path traversal
            [{'path': '/etc/passwd', 'ranges': [{'start_line': 1, 'max_lines': 5}]}],  # absolute path
        ]
        with mock.patch.object(self.transport, 'remote_json') as remote:
            for files_arg in invalid_files_cases:
                with self.subTest(files=files_arg):
                    res = self.rpc('file_query', action='project', path='proj', files=files_arg)
                    self.assertTrue(res['isError'], res)
            # Also verify mixing files with depth/offset/limit
            for extra in ({'depth': 1}, {'offset': 0}, {'limit': 10}):
                res = self.rpc('file_query', action='project', path='proj',
                               files=[{'path': 'a.py', 'ranges': [{'start_line': 1, 'max_lines': 5}]}],
                               **extra)
                self.assertTrue(res['isError'], res)
            # Direct read_project rejects invalid ranges too
            with self.assertRaises(self.files.FileToolError):
                self.projects.read_project({
                    'path': 'proj',
                    'files': [{'path': 'a.py', 'start_line': 1, 'ranges': [{'start_line': 1, 'max_lines': 2}]}],
                })
        remote.assert_not_called()

    def test_project_batch_multi_ranges_blocks_symlink_escapes(self):
        proj = self.code / 'proj'
        sibling = self.code / 'other-proj'
        outside = self.base / 'outside-secret.txt'
        proj.mkdir()
        sibling.mkdir()
        (sibling / 'secret.py').write_text('sibling secret\n', encoding='utf-8')
        outside.write_text('outside secret\n', encoding='utf-8')
        (proj / 'link_sibling.py').symlink_to(sibling / 'secret.py')
        (proj / 'link_outside.py').symlink_to(outside)

        with mock.patch.object(self.transport, 'remote_json', side_effect=self.fake_remote):
            for name in ('link_sibling.py', 'link_outside.py'):
                with self.subTest(name=name):
                    res = self.rpc(
                        'file_query', action='project', path='proj',
                        files=[{'path': name, 'ranges': [{'start_line': 1, 'max_lines': 5}]}],
                    )
                    self.assertTrue(res['isError'], res)
                    self.assertNotIn('secret', res['content'][0]['text'])

    # ------------------------------------------------------------------
    # 4. `file_query` wiring for `list(compact=...)` & `outline`
    # ------------------------------------------------------------------
    def test_list_compact_default_and_explicit_reach_payload(self):
        with mock.patch.object(self.transport, 'remote_json', return_value={'path': str(self.code), 'index': ''}) as remote:
            self.call_ok('file_query', action='list', path='.')
            self.assertIs(remote.call_args.args[1]['compact'], True)

            self.call_ok('file_query', action='list', path='.', compact=False, offset=5, limit=10)
            payload = remote.call_args.args[1]
            self.assertIs(payload['compact'], False)
            self.assertEqual(payload['offset'], 5)
            self.assertEqual(payload['limit'], 10)

            self.call_ok('file_query', action='list', path='.', compact=True)
            self.assertIs(remote.call_args.args[1]['compact'], True)

        with mock.patch.object(self.transport, 'remote_json') as remote:
            for bad in ({'compact': 'true'}, {'compact': 1}, {'compact': None}, {'queries': ['x']}, {'max_chars': 500}):
                with self.subTest(bad=bad):
                    res = self.rpc('file_query', action='list', path='.', **bad)
                    self.assertTrue(res['isError'], res)
        remote.assert_not_called()

    def test_outline_dispatch_lazy_import_payload_and_validation(self):
        # Verify outline module is not imported eagerly on handshake / tools/list / other actions
        self.assertNotIn('remote_ws.sources.outline', sys.modules)
        self.entry.handle({'method': 'initialize', 'params': {}})
        self.entry.handle({'method': 'tools/list'})
        self.assertNotIn('remote_ws.sources.outline', sys.modules)

        # Validation failures happen BEFORE importing remote_ws.sources.outline or calling remote_json
        with mock.patch.object(self.transport, 'remote_json') as remote:
            for bad in (
                {'action': 'outline'},  # missing path
                {'action': 'outline', 'path': 'proj/a.py', 'max_chars': 255},
                {'action': 'outline', 'path': 'proj/a.py', 'max_chars': 20001},
                {'action': 'outline', 'path': 'proj/a.py', 'max_chars': True},
                {'action': 'outline', 'path': 'proj/a.py', 'include_sha256': 'yes'},
                {'action': 'outline', 'path': 'proj/a.py', 'compact': True},
                {'action': 'outline', 'path': 'proj/a.py', 'query': 'foo'},
                {'action': 'outline', 'path': 'proj/a.py', 'queries': ['foo']},
                {'action': 'outline', 'path': 'proj/a.py', 'ranges': [{'start_line': 1, 'max_lines': 2}]},
                {'action': 'outline', 'path': 'proj/a.py', 'files': [{'path': 'a.py'}]},
                {'action': 'outline', 'path': 'proj/a.py', 'offset': 0},
                {'action': 'outline', 'path': 'proj/a.py', 'limit': 10},
            ):
                with self.subTest(bad=bad):
                    res = self.rpc('file_query', **bad)
                    self.assertTrue(res['isError'], res)
        remote.assert_not_called()
        self.assertNotIn('remote_ws.sources.outline', sys.modules)

        # Inject mock remote_ws.sources.outline (sources/outline.py lives on outline-dev branch until merge)
        fake_outline = types.ModuleType('remote_ws.sources.outline')
        fake_outline.REMOTE_SOURCE = '<fake-outline-source>'
        fake_resp = {
            'ok': True,
            'path': str(self.code / 'proj' / 'app.py'),
            'language': 'python',
            'total_lines': 42,
            'outline': 'L1-20 class App\n  L2-10 def run(self)\n',
            'symbols': 2,
            'editable': True,
        }
        with mock.patch.dict(sys.modules, {'remote_ws.sources.outline': fake_outline}), \
                mock.patch.object(self.transport, 'remote_json', return_value=fake_resp) as remote:
            default_out = self.call_ok('file_query', action='outline', path='proj/app.py')
            self.assertNotIn('ok', default_out)
            self.assertEqual(default_out['symbols'], 2)
            self.assertEqual(remote.call_args.args[0], 'alpha')
            self.assertEqual(remote.call_args.kwargs, {'source': '<fake-outline-source>'})
            payload = remote.call_args.args[1]
            self.assertEqual(payload['operation'], 'outline')
            self.assertEqual(payload['path'], str(self.code / 'proj' / 'app.py'))
            self.assertEqual(payload['max_chars'], 2500)
            self.assertIs(payload['include_sha256'], False)
            self.assertEqual(payload['roots'][:2], [str(self.code), str(self.data)])

            self.call_ok('file_query', action='outline', path='proj/app.py',
                         max_chars=8000, include_sha256=True)
            payload2 = remote.call_args.args[1]
            self.assertEqual(payload2['max_chars'], 8000)
            self.assertIs(payload2['include_sha256'], True)

    # ------------------------------------------------------------------
    # 5. Subprocess `-S -B -u` compatibility of updated REMOTE_SOURCEs
    # ------------------------------------------------------------------
    def test_remote_sources_execute_cleanly_under_python_S_B_u(self):
        proj = self.code / 'proj'
        proj.mkdir()
        (proj / 'sample.py').write_text(
            'def alpha():\n    return 1\n\ndef beta():\n    return 2\n',
            encoding='utf-8',
        )
        roots = [str(self.code), str(self.data), '/tmp', '/var/tmp', '/dev/shm']

        search_payload = dict(
            operation='search', roots=roots, path=str(proj),
            queries=['alpha', 'beta'], file_glob='*.py', case_sensitive=True,
            include_sha256=False, files_only=False, context_lines=0, limit=10, max_chars=2000,
        )
        project_payload = dict(
            operation='project', roots=roots, path=str(proj), max_chars=2000,
            files=[{'path': 'sample.py', 'ranges': [
                {'start_line': 1, 'max_lines': 2},
                {'start_line': 4, 'max_lines': 2},
            ]}],
        )
        with mock.patch.object(subprocess, 'Popen', self.real_popen):
            for label, source, payload in (
                ('text_tools', self.text.REMOTE_SOURCE, search_payload),
                ('project_tools', self.projects.REMOTE_SOURCE, project_payload),
            ):
                with self.subTest(label=label):
                    proc = self.real_run(
                        [sys.executable, '-S', '-B', '-u', '-c', source],
                        input=json.dumps(payload).encode('utf-8'),
                        capture_output=True, timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
                    data = json.loads(proc.stdout.decode('utf-8'))
                    self.assertTrue(data['ok'], data)
                    if label == 'text_tools':
                        self.assertEqual(data['files'][0]['matched_queries'], ['alpha', 'beta'])
                    else:
                        self.assertTrue(data['complete'])
                        self.assertEqual(len(data['files'][0]['blocks']), 2)


if __name__ == '__main__':
    unittest.main()
