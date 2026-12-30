import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / 'mcp'
sys.path.insert(0, str(MCP))

from remote_ws.sources import files as files_source
from remote_ws.sources import outline as outline_source


def run_remote_source(source, payload, *, flags=('-B',)):
    result = subprocess.run(
        [sys.executable, *flags, '-c', source],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
    )
    return result.returncode, result.stdout, result.stderr


def exec_remote_source(source, payload):
    buf = io.BytesIO()
    exit_code = 0
    with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))), \
            mock.patch.object(sys, 'stdout', mock.Mock(buffer=buf)):
        try:
            exec(compile(source, '<test-remote-source>', 'exec'), {'__name__': '__main__'})
        except SystemExit as exc:
            exit_code = exc.code if isinstance(exc.code, int) else 1
    return exit_code, json.loads(buf.getvalue().decode('utf-8'))


class OutlineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-outline-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.tmp = self.base / 'tmp'
        self.outside = self.base / 'outside'
        for directory in (self.code, self.data, self.tmp, self.outside):
            directory.mkdir()
        self.roots = [str(self.code), str(self.data), str(self.tmp)]

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertEqual(list(self.base.rglob('*.pyc')), [])

    def outline(self, path, *, max_chars=2500, include_sha256=False, expect_ok=True, flags=('-B',)):
        payload = {
            'operation': 'outline',
            'roots': self.roots,
            'path': path,
            'max_chars': max_chars,
            'include_sha256': include_sha256,
        }
        rc, out, err = run_remote_source(outline_source.REMOTE_SOURCE, payload, flags=flags)
        self.assertEqual(err, '', err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 1, out)
        value = json.loads(lines[0])
        if expect_ok:
            self.assertEqual(rc, 0, value)
            self.assertTrue(value['ok'], value)
        else:
            self.assertEqual(rc, 1, value)
            self.assertFalse(value['ok'], value)
            self.assertIs(value['uncertain'], False)
        return value

    def test_sources_compile_and_run_under_isolated_minus_S(self):
        compile(outline_source.OUTLINE_OPERATION_SOURCE, '<outline-op>', 'exec')
        compile(outline_source.REMOTE_SOURCE, '<outline-remote>', 'exec')
        compile(files_source.REMOTE_SOURCE, '<files-remote>', 'exec')
        target = self.code / 'sample.py'
        target.write_text('def hello(name: str) -> str:\n    return name\n', encoding='utf-8')
        res = self.outline('sample.py', flags=('-S', '-B', '-u'))
        self.assertEqual(res['language'], 'python')
        self.assertEqual(res['symbols'], 1)
        self.assertIn('L1-2 def hello(name: str) -> str', res['outline'])

    def test_python_ast_classes_methods_async_decorators_and_line_cap(self):
        src = (
            'from dataclasses import dataclass\n'
            '\n'
            '@dataclass\n'
            'class Trainer(Base, Mixin):\n'
            '    @staticmethod\n'
            '    def build(cfg: dict, epochs: int = 10) -> "Trainer":\n'
            '        return Trainer()\n'
            '\n'
            '    @dec1\n'
            '    @dec2(flag=True)\n'
            '    @dec3\n'
            '    async def step(self, batch, /, lr=0.01, *args, clip: float = 1.0, **kw) -> dict:\n'
            '        def inner_helper(x):\n'
            '            return x + 1\n'
            '        return {}\n'
            '\n'
            'if True:\n'
            '    def guarded_fn(' + ', '.join(f'param_{i}: int = {i}' for i in range(25)) + ') -> None:\n'
            '        pass\n'
        )
        target = self.code / 'trainer.py'
        target.write_text(src, encoding='utf-8')
        res = self.outline('trainer.py')
        self.assertEqual(res['path'], str(target))
        self.assertEqual(res['language'], 'python')
        self.assertEqual(res['total_lines'], 19)
        self.assertEqual(res['symbols'], 5)
        self.assertTrue(res['editable'])
        self.assertNotIn('truncated', res)
        self.assertNotIn('total_symbols', res)
        self.assertNotIn('sha256', res)
        lines = res['outline'].splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(lines[0], 'L3-15 [@dataclass] class Trainer(Base, Mixin)')
        self.assertEqual(lines[1], "  L5-7 [@staticmethod] def build(cfg: dict, epochs: int = 10) -> 'Trainer'")
        self.assertIn('  L9-15 [@dec1 @dec2(...) +1] async def step(self, batch, /, lr=0.01, *args, clip: float = 1.0, **kw) -> dict', lines[2])
        self.assertEqual(lines[3], '    L13-14 def inner_helper(x)')
        self.assertTrue(lines[4].startswith('L18-19 def guarded_fn('))
        self.assertTrue(lines[4].endswith('...'))
        self.assertLessEqual(len(lines[4]), 160)

    def test_python_syntax_error_falls_back_to_regex(self):
        broken = (
            'class Broken:\n'
            '    def good(self, x):\n'
            '        return x\n'
            '    async def half_typed(self, y:\n'
            '        return y\n'
            'def top_level(a, b):\n'
            '    return (\n'
        )
        (self.code / 'broken.py').write_text(broken, encoding='utf-8')
        res = self.outline('broken.py')
        self.assertEqual(res['language'], 'python')
        self.assertEqual(res['symbols'], 4)
        self.assertEqual(res['total_lines'], 7)
        self.assertEqual(
            res['outline'].splitlines(),
            [
                'L1 class Broken',
                '  L2 def good(self, x)',
                '  L4 async def half_typed(self, y',
                'L6 def top_level(a, b)',
            ],
        )

    def test_python_bom_crlf_and_empty_file(self):
        bom_file = self.code / 'bom.py'
        bom_file.write_bytes('\ufeffdef first():\r\n    return 1\r\n\r\ndef second():\r\n    return 2\r\n'.encode('utf-8'))
        res = self.outline('bom.py', include_sha256=True)
        self.assertEqual(res['total_lines'], 5)
        self.assertEqual(res['symbols'], 2)
        self.assertEqual(res['outline'].splitlines(), ['L1-2 def first()', 'L4-5 def second()'])
        self.assertEqual(res['sha256'], hashlib.sha256(bom_file.read_bytes()).hexdigest())

        empty = self.code / 'empty.py'
        empty.write_text('', encoding='utf-8')
        empty_res = self.outline('empty.py')
        self.assertEqual(empty_res['total_lines'], 0)
        self.assertEqual(empty_res['symbols'], 0)
        self.assertEqual(empty_res['outline'], '')

    def test_shebang_detection_without_extension(self):
        py_script = self.code / 'run_tool'
        py_script.write_text('#!/usr/bin/env python3\ndef main():\n    pass\n', encoding='utf-8')
        res_py = self.outline('run_tool')
        self.assertEqual(res_py['language'], 'python')
        self.assertEqual(res_py['outline'], 'L2-3 def main()\n')

        sh_script = self.code / 'deploy_script'
        sh_script.write_text('#!/usr/bin/env bash\nsetup_env() {\n  echo ok\n}\n', encoding='utf-8')
        res_sh = self.outline('deploy_script')
        self.assertEqual(res_sh['language'], 'shell')
        self.assertEqual(res_sh['outline'], 'L2 function setup_env()\n')

    def test_markdown_shell_yaml_toml_json_outlines(self):
        md = (
            '# Title\n'
            'Intro text\n'
            '```bash\n'
            '# not a heading\n'
            '```\n'
            '## Setup ##\n'
            '### C#\n'
            '#### Subdetail\n'
            '##### Ignored Level 5\n'
        )
        (self.code / 'README.md').write_text(md, encoding='utf-8')
        res_md = self.outline('README.md')
        self.assertEqual(res_md['language'], 'markdown')
        self.assertEqual(
            res_md['outline'].splitlines(),
            ['L1 # Title', 'L6 ## Setup', 'L7 ### C#', 'L8 #### Subdetail'],
        )

        sh = (
            '#!/bin/bash\n'
            '# comment_fn() {\n'
            'init_all() {\n'
            '  echo init\n'
            '}\n'
            'function cleanup {\n'
            '  rm -f /tmp/x\n'
            '}\n'
            'function deploy-app() {\n'
            '  init_all\n'
            '}\n'
        )
        (self.code / 'build.sh').write_text(sh, encoding='utf-8')
        res_sh = self.outline('build.sh')
        self.assertEqual(res_sh['language'], 'shell')
        self.assertEqual(
            res_sh['outline'].splitlines(),
            ['L3 function init_all()', 'L6 function cleanup()', 'L9 function deploy-app()'],
        )

        yml = (
            '---\n'
            'model:\n'
            '  name: resnet\n'
            '  deep:\n'
            '    ignored: true\n'
            '  script: |\n'
            '    fake_key: not_a_yaml_key\n'
            'training:\n'
            '  lr: 0.001\n'
            '  epochs: 20\n'
        )
        (self.code / 'cfg.yaml').write_text(yml, encoding='utf-8')
        res_yml = self.outline('cfg.yaml')
        self.assertEqual(res_yml['language'], 'yaml')
        self.assertEqual(
            res_yml['outline'].splitlines(),
            ['L2 model:', '  L3 name:', '  L4 deep:', '  L6 script:', 'L8 training:', '  L9 lr:', '  L10 epochs:'],
        )

        toml = (
            'root_key = "v1"\n'
            'desc = """\n'
            '[not_a_section]\n'
            'fake = 1\n'
            '"""\n'
            '[project]\n'
            'name = "demo"\n'
            'version = "0.1.0"\n'
            '[[tool.targets]]\n'
            'path = "src"\n'
        )
        (self.code / 'pyproject.toml').write_text(toml, encoding='utf-8')
        res_toml = self.outline('pyproject.toml')
        self.assertEqual(res_toml['language'], 'toml')
        self.assertEqual(
            res_toml['outline'].splitlines(),
            ['L1 root_key', 'L2 desc', 'L6 [project]', '  L7 name', '  L8 version', 'L9 [[tool.targets]]', '  L10 path'],
        )

        jsn = (
            '{\n'
            '  "name": "pkg",\n'
            '  "nested": {\n'
            '    "inner": "{not_top}"\n'
            '  },\n'
            '  "items": [1, 2, 3],\n'
            '  "version": "2.0"\n'
            '}\n'
        )
        (self.code / 'package.json').write_text(jsn, encoding='utf-8')
        res_json = self.outline('package.json')
        self.assertEqual(res_json['language'], 'json')
        self.assertEqual(
            res_json['outline'].splitlines(),
            ['L2 "name"', 'L3 "nested"', 'L6 "items"', 'L7 "version"'],
        )

        (self.code / 'array.json').write_text('[{"a": 1}, {"b": 2}]\n', encoding='utf-8')
        self.assertEqual(self.outline('array.json')['symbols'], 0)

        (self.code / 'minified.json').write_text('{"alpha":"a\\"b","beta":{"nested":1},"gamma":[1,2]}\n', encoding='utf-8')
        res_min = self.outline('minified.json')
        self.assertEqual(res_min['outline'].splitlines(), ['L1 "alpha"', 'L1 "beta"', 'L1 "gamma"'])

    def test_ts_c_cpp_go_rust_java_and_generic_outlines(self):
        ts = (
            '/*\n'
            'export function commentedOut() {}\n'
            '*/\n'
            'export interface User {\n'
            '  id: string;\n'
            '}\n'
            'export type Role = "admin" | "user";\n'
            'export class Service {\n'
            '  constructor(private db: DB) {\n'
            '    if (db) {\n'
            '      return;\n'
            '    }\n'
            '  }\n'
            '  async loadUser(id: string): Promise<User> {\n'
            '    for (let i = 0; i < 1; i++) {\n'
            '    }\n'
            '  }\n'
            '}\n'
            'export async function fetchAll(limit: number): Promise<User[]> {\n'
            '  return [];\n'
            '}\n'
            'export const formatUser = (u: User) => u.id;\n'
        )
        (self.code / 'service.ts').write_text(ts, encoding='utf-8')
        res_ts = self.outline('service.ts')
        self.assertEqual(res_ts['language'], 'typescript')
        ts_lines = res_ts['outline'].splitlines()
        self.assertEqual(
            ts_lines,
            [
                'L4 export interface User',
                'L7 export type Role = "admin" | "user"',
                'L8 export class Service',
                '  L9 constructor(private db: DB)',
                '  L14 async loadUser(id: string): Promise<User>',
                'L19 export async function fetchAll(limit: number): Promise<User[]>',
                'L22 export const formatUser = (u: User) =>',
            ],
        )

        c_src = (
            '#include <stdio.h>\n'
            'struct Node {\n'
            '    int value;\n'
            '};\n'
            'static int add(int a, int b) {\n'
            '    if (a < 0) {\n'
            '        return b;\n'
            '    }\n'
            '    return a + b;\n'
            '}\n'
        )
        (self.code / 'util.c').write_text(c_src, encoding='utf-8')
        res_c = self.outline('util.c')
        self.assertEqual(res_c['language'], 'c')
        self.assertEqual(res_c['outline'].splitlines(), ['L2 struct Node', 'L5 static int add(int a, int b)'])

        cpp = (
            '#include <vector>\n'
            'namespace engine {\n'
            'struct Config {\n'
            '    int threads;\n'
            '};\n'
            'class Runner {\n'
            'public:\n'
            '    Runner(int n) : n_(n) {\n'
            '        if (n > 0) {\n'
            '            return;\n'
            '        }\n'
            '    }\n'
            '    ~Runner() {\n'
            '    }\n'
            '    int run(int x) const {\n'
            '        return x + 1;\n'
            '    }\n'
            '};\n'
            'int helper(int a, int b)\n'
            '{\n'
            '    return a + b;\n'
            '}\n'
            'int declared_proto(int x);\n'
            '}\n'
        )
        (self.code / 'runner.cpp').write_text(cpp, encoding='utf-8')
        res_cpp = self.outline('runner.cpp')
        self.assertEqual(res_cpp['language'], 'cpp')
        cpp_lines = res_cpp['outline'].splitlines()
        self.assertIn('L2 namespace engine', cpp_lines)
        self.assertIn('L3 struct Config', cpp_lines)
        self.assertIn('L6 class Runner', cpp_lines)
        self.assertIn('  L13 ~Runner()', cpp_lines)
        self.assertIn('  L15 int run(int x) const', cpp_lines)
        self.assertIn('L19 int helper(int a, int b)', cpp_lines)
        self.assertIn('L23 int declared_proto(int x)', cpp_lines)
        self.assertFalse(any('if (' in line or 'return' in line for line in cpp_lines))

        go_src = (
            'package main\n'
            'type Server struct {\n'
            '    Port int\n'
            '}\n'
            'func (s *Server) Start() error {\n'
            '    return nil\n'
            '}\n'
            'func main() {\n'
            '}\n'
        )
        (self.code / 'main.go').write_text(go_src, encoding='utf-8')
        res_go = self.outline('main.go')
        self.assertEqual(res_go['language'], 'go')
        self.assertEqual(
            res_go['outline'].splitlines(),
            ['L2 type Server struct', 'L5 func (s *Server) Start() error', 'L8 func main()'],
        )

        rs_src = (
            'pub struct Engine {\n'
            '    id: u32,\n'
            '}\n'
            'impl Engine {\n'
            '    pub async fn run(&self) -> Result<(), Error> {\n'
            '        Ok(())\n'
            '    }\n'
            '}\n'
        )
        (self.code / 'lib.rs').write_text(rs_src, encoding='utf-8')
        res_rs = self.outline('lib.rs')
        self.assertEqual(res_rs['language'], 'rust')
        self.assertEqual(
            res_rs['outline'].splitlines(),
            ['L1 pub struct Engine', 'L4 impl Engine', '  L5 pub async fn run(&self) -> Result<(), Error>'],
        )

        java_src = (
            'public class Worker {\n'
            '    public void execute(int n) {\n'
            '        if (n > 0) {\n'
            '            return;\n'
            '        }\n'
            '    }\n'
            '}\n'
        )
        (self.code / 'Worker.java').write_text(java_src, encoding='utf-8')
        res_java = self.outline('Worker.java')
        self.assertEqual(res_java['language'], 'java')
        self.assertEqual(
            res_java['outline'].splitlines(),
            ['L1 public class Worker', '  L2 public void execute(int n)'],
        )

        (self.code / 'plain.txt').write_text('just plain notes\nwithout headers\n', encoding='utf-8')
        res_gen = self.outline('plain.txt')
        self.assertEqual(res_gen['language'], 'generic')
        self.assertEqual(res_gen['symbols'], 0)
        self.assertEqual(res_gen['outline'], '')

        (self.code / 'settings.ini').write_text('[database]\nhost = localhost\n[cache]\n', encoding='utf-8')
        res_ini = self.outline('settings.ini')
        self.assertEqual(res_ini['language'], 'generic')
        self.assertEqual(res_ini['outline'].splitlines(), ['L1 [database]', 'L3 [cache]'])

    def test_max_chars_truncation_and_include_sha256(self):
        lines = []
        for idx in range(60):
            lines.append(f'def function_number_{idx:02d}(alpha, beta, gamma):\n    return {idx}\n')
        target = self.code / 'many.py'
        content = ''.join(lines)
        target.write_text(content, encoding='utf-8')

        full = self.outline('many.py', max_chars=20000, include_sha256=False)
        self.assertEqual(full['symbols'], 60)
        self.assertNotIn('truncated', full)
        self.assertNotIn('total_symbols', full)
        self.assertNotIn('sha256', full)

        budget = 300
        trunc = self.outline('many.py', max_chars=budget, include_sha256=True)
        self.assertTrue(trunc['truncated'])
        self.assertEqual(trunc['total_symbols'], 60)
        self.assertLess(trunc['symbols'], 60)
        self.assertGreater(trunc['symbols'], 0)
        self.assertLessEqual(len(json.dumps(trunc['outline'], ensure_ascii=False)), budget)
        self.assertEqual(trunc['sha256'], hashlib.sha256(content.encode('utf-8')).hexdigest())

    def test_security_rejections_and_hardlink_editable_flag(self):
        bin_file = self.code / 'blob.bin'
        bin_file.write_bytes(b'hello\x00world')
        res_bin = self.outline('blob.bin', expect_ok=False)
        self.assertIn('二进制', res_bin['error'])

        bad_utf8 = self.code / 'bad.txt'
        bad_utf8.write_bytes(b'\xff\xfe\xfd')
        res_utf8 = self.outline('bad.txt', expect_ok=False)
        self.assertIn('UTF-8', res_utf8['error'])

        big_file = self.code / 'huge.py'
        with big_file.open('wb') as stream:
            stream.truncate(4 * 1024 * 1024 + 1)
        res_big = self.outline('huge.py', expect_ok=False)
        self.assertIn('4 MiB', res_big['error'])

        secret = self.outside / 'secret.py'
        secret.write_text('def secret(): pass\n', encoding='utf-8')
        escape = self.code / 'escape.py'
        escape.symlink_to(secret)
        res_sym = self.outline('escape.py', expect_ok=False)
        self.assertIn('越界', res_sym['error'])

        res_trav = self.outline('../outside/secret.py', expect_ok=False)
        self.assertIn('越界', res_trav['error'])

        subdir = self.code / 'subdir'
        subdir.mkdir()
        res_dir = self.outline('subdir', expect_ok=False)
        self.assertIn('普通文件', res_dir['error'])

        orig = self.code / 'orig.py'
        orig.write_text('def f(): pass\n', encoding='utf-8')
        os.link(orig, self.code / 'hardlink.py')
        res_hl = self.outline('orig.py')
        self.assertFalse(res_hl['editable'])

    def test_tmp_non_owner_and_toctou_rejected(self):
        tmp_file = self.tmp / 'foreign.py'
        tmp_file.write_text('def x(): pass\n', encoding='utf-8')
        real_stat = os.stat
        foreign_uid = os.getuid() + 1000

        def fake_stat(path, *args, **kwargs):
            st = real_stat(path, *args, **kwargs)
            if str(path) == str(tmp_file):
                vals = list(st)
                vals[stat.ST_UID] = foreign_uid
                return os.stat_result(vals)
            return st

        payload = {'operation': 'outline', 'roots': self.roots, 'path': str(tmp_file), 'max_chars': 2500, 'include_sha256': False}
        with mock.patch('os.stat', side_effect=fake_stat):
            rc, val = exec_remote_source(outline_source.REMOTE_SOURCE, payload)
        self.assertEqual(rc, 1)
        self.assertFalse(val['ok'])
        self.assertFalse(val['uncertain'])
        self.assertIn('不属于当前服务器用户', val['error'])

        mut_file = self.code / 'mutating.py'
        mut_file.write_text('def before(): pass\n', encoding='utf-8')
        real_fstat = os.fstat
        calls = {'n': 0}

        def shifting_fstat(fd):
            st = real_fstat(fd)
            calls['n'] += 1
            if calls['n'] >= 3:
                vals = list(st)
                vals[stat.ST_SIZE] = st.st_size + 1
                return os.stat_result(vals)
            return st

        payload_mut = {'operation': 'outline', 'roots': self.roots, 'path': 'mutating.py', 'max_chars': 2500, 'include_sha256': False}
        with mock.patch('os.fstat', side_effect=shifting_fstat):
            rc, val = exec_remote_source(outline_source.REMOTE_SOURCE, payload_mut)
        self.assertEqual(rc, 1)
        self.assertFalse(val['ok'])
        self.assertFalse(val['uncertain'])
        self.assertIn('发生变化', val['error'])

    def test_regex_extractors_stay_linear_on_adversarial_inputs(self):
        adversarial = {
            'md_redos.md': '# ' + ' ' * 20000 + '#' * 20000 + 'x\n',
            'yaml_redos.yaml': 'k' + ' ' * 50000 + 'x\n',
            'json_comment_redos.json': '/* ' * 15000 + '\n',
            'json_quote_redos.json': '\\"' * 10000 + '\n',
            'cpp_parens_redos.cpp': ('  ' + 'a(' * 600 + ')' * 600 + '!\n') * 5,
            'cpp_calls_redos.cpp': ('  ' + 'f() ' * 450 + 'x!\n') * 5,
            'cpp_brace_redos.cpp': ('  ' + 'a(' * 200 + ')' * 200 + ' {\n') * 20,
            'java_redos.java': ('  ' + 'public ' * 30 + 'a ' * 30 + 'foo() !\n') * 20,
            'ts_redos.ts': ('  ' + 'public ' * 100 + 'foo(a, b) {\n') * 20,
        }
        for name, content in adversarial.items():
            target = self.code / name
            target.write_text(content, encoding='utf-8')
            payload = {
                'operation': 'outline',
                'roots': self.roots,
                'path': name,
                'max_chars': 2500,
                'include_sha256': False,
            }
            with self.subTest(name=name):
                start = time.monotonic()
                rc, val = exec_remote_source(outline_source.REMOTE_SOURCE, payload)
                elapsed = time.monotonic() - start
                self.assertEqual(rc, 0, val)
                self.assertTrue(val['ok'], val)
                self.assertLess(elapsed, 0.5, f'{name} took {elapsed:.3f}s')


class CompactListTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-compact-list-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.code = self.base / 'code'
        self.data = self.base / 'data'
        self.tmp = self.base / 'tmp'
        for directory in (self.code, self.data, self.tmp):
            directory.mkdir()
        self.roots = [str(self.code), str(self.data), str(self.tmp)]

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertEqual(list(self.base.rglob('*.pyc')), [])

    def list_dir(self, path, *, offset=0, limit=25, compact='OMIT', flags=('-B',)):
        payload = {
            'operation': 'list',
            'roots': self.roots,
            'path': path,
            'offset': offset,
            'limit': limit,
        }
        if compact != 'OMIT':
            payload['compact'] = compact
        rc, out, err = run_remote_source(files_source.REMOTE_SOURCE, payload, flags=flags)
        self.assertEqual(err, '', err)
        self.assertEqual(rc, 0, out)
        value = json.loads(out)
        self.assertTrue(value['ok'], value)
        return value

    def test_compact_default_line_formats_and_legacy_false_parity(self):
        folder = self.code / 'proj'
        folder.mkdir()
        (folder / 'alpha.py').write_text('print(1)\n', encoding='utf-8')
        (folder / 'dir with "quotes"').mkdir()
        (folder / 'notes 中文.md').write_text('hi', encoding='utf-8')
        (folder / 'sym').symlink_to(folder / 'alpha.py')
        os.mkfifo(folder / 'pipe')

        default = self.list_dir('proj', limit=50)
        explicit_true = self.list_dir('proj', limit=50, compact=True, flags=('-S', '-B', '-u'))
        self.assertEqual(default, explicit_true)
        self.assertIn('index', default)
        self.assertNotIn('entries', default)
        self.assertEqual(default['total'], 5)
        self.assertIsNone(default['next_offset'])
        expected_lines = [
            'file "alpha.py" 9',
            'dir "dir with \\"quotes\\""',
            'file "notes 中文.md" 2',
            'other "pipe"',
            'link "sym"',
        ]
        self.assertEqual(default['index'].splitlines(), expected_lines)

        legacy = self.list_dir('proj', limit=50, compact=False)
        self.assertIn('entries', legacy)
        self.assertNotIn('index', legacy)
        self.assertEqual(legacy['total'], 5)
        self.assertIsNone(legacy['next_offset'])
        by_name = {item['name']: item for item in legacy['entries']}
        self.assertEqual(set(by_name), {'alpha.py', 'dir with "quotes"', 'notes 中文.md', 'pipe', 'sym'})
        self.assertEqual(by_name['alpha.py']['type'], 'file')
        self.assertEqual(by_name['alpha.py']['size'], 9)
        self.assertIn('modified_time', by_name['alpha.py'])
        self.assertEqual(by_name['dir with "quotes"']['type'], 'directory')
        self.assertNotIn('size', by_name['dir with "quotes"'])
        self.assertEqual(by_name['sym']['type'], 'symlink')
        self.assertEqual(by_name['pipe']['type'], 'other')

    def test_compact_byte_savings_and_pagination(self):
        folder = self.code / 'many'
        folder.mkdir()
        for idx in range(50):
            if idx % 5 == 0:
                (folder / f'module_{idx:02d}_dir').mkdir()
            else:
                (folder / f'source_file_{idx:02d}.py').write_bytes(b'x' * (idx * 17))

        compact = self.list_dir('many', limit=100, compact=True)
        legacy = self.list_dir('many', limit=100, compact=False)
        compact_bytes = len(json.dumps(compact, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        legacy_bytes = len(json.dumps(legacy, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        self.assertLess(compact_bytes, legacy_bytes * 0.5)

        collected_compact = []
        offset = 0
        while True:
            page = self.list_dir('many', offset=offset, limit=13, compact=True)
            collected_compact.extend(page['index'].splitlines())
            if page['next_offset'] is None:
                break
            offset = page['next_offset']
        self.assertEqual(collected_compact, compact['index'].splitlines())

        collected_legacy = []
        offset = 0
        while True:
            page = self.list_dir('many', offset=offset, limit=13, compact=False)
            collected_legacy.extend(page['entries'])
            if page['next_offset'] is None:
                break
            offset = page['next_offset']
        self.assertEqual(collected_legacy, legacy['entries'])

        past_end = self.list_dir('many', offset=999, limit=10, compact=True)
        self.assertEqual(past_end['index'], '')
        self.assertIsNone(past_end['next_offset'])
        self.assertEqual(past_end['total'], 50)

    def test_compact_respects_cap_budget_and_continues_cleanly(self):
        folder = self.code / 'wide'
        folder.mkdir()
        for idx in range(250):
            (folder / f'entry_{idx:03d}_{"a" * 110}.txt').write_text('ok', encoding='utf-8')
        page1 = self.list_dir('wide', offset=0, limit=250, compact=True)
        self.assertLessEqual(len(json.dumps(page1, ensure_ascii=False)), 24000)
        self.assertIsNotNone(page1['next_offset'])
        self.assertLess(page1['next_offset'], 250)
        page2 = self.list_dir('wide', offset=page1['next_offset'], limit=250, compact=True)
        self.assertIsNone(page2['next_offset'])
        self.assertEqual(len(page1['index'].splitlines()) + len(page2['index'].splitlines()), 250)

    def test_restricted_tmp_entries_in_compact_and_legacy(self):
        (self.tmp / 'mine.txt').write_text('hello', encoding='utf-8')
        (self.tmp / 'other_user.txt').write_text('secret', encoding='utf-8')
        real_stat = os.stat
        foreign_uid = os.getuid() + 1000

        def fake_stat(name, *args, **kwargs):
            st = real_stat(name, *args, **kwargs)
            if name == 'other_user.txt':
                vals = list(st)
                vals[stat.ST_UID] = foreign_uid
                return os.stat_result(vals)
            return st

        for compact_flag in (True, False):
            payload = {
                'operation': 'list',
                'roots': self.roots,
                'path': str(self.tmp),
                'offset': 0,
                'limit': 25,
                'compact': compact_flag,
            }
            with mock.patch('os.stat', side_effect=fake_stat):
                rc, val = exec_remote_source(files_source.REMOTE_SOURCE, payload)
            self.assertEqual(rc, 0, val)
            self.assertTrue(val['ok'], val)
            if compact_flag:
                self.assertEqual(val['index'].splitlines(), ['file "mine.txt" 5', 'restricted "other_user.txt"'])
            else:
                self.assertEqual(
                    [(e['name'], e['type']) for e in val['entries']],
                    [('mine.txt', 'file'), ('other_user.txt', 'restricted')],
                )
                self.assertEqual(val['entries'][1], {'name': 'other_user.txt', 'type': 'restricted'})

    def test_read_create_edit_unchanged_in_files_source(self):
        created = run_remote_source(
            files_source.REMOTE_SOURCE,
            {'operation': 'create', 'roots': self.roots, 'path': 'demo.py', 'content': 'a = 1\nb = 2\n', 'create_parents': False, 'executable': False},
        )
        self.assertEqual(created[0], 0, created[1] + created[2])
        created_val = json.loads(created[1])
        self.assertTrue(created_val['ok'])

        read = run_remote_source(
            files_source.REMOTE_SOURCE,
            {'operation': 'read', 'roots': self.roots, 'path': 'demo.py', 'ranges': [{'start_line': 1, 'max_lines': 10}], 'compact': True, 'multi_range': False, 'max_chars': 3000},
        )
        self.assertEqual(read[0], 0, read[1] + read[2])
        read_val = json.loads(read[1])
        self.assertEqual(read_val['sha256'], created_val['sha256'])
        self.assertEqual(read_val['blocks'][0]['text'], 'a = 1\nb = 2\n')

        edited = run_remote_source(
            files_source.REMOTE_SOURCE,
            {'operation': 'edit', 'roots': self.roots, 'path': 'demo.py', 'expected_sha256': created_val['sha256'], 'edits': [{'old_text': 'a = 1', 'new_text': 'a = 42'}], 'include_diff': False, 'max_chars': 1000},
        )
        self.assertEqual(edited[0], 0, edited[1] + edited[2])
        self.assertTrue(json.loads(edited[1])['ok'])
        self.assertEqual((self.code / 'demo.py').read_text(encoding='utf-8'), 'a = 42\nb = 2\n')


if __name__ == '__main__':
    unittest.main()
