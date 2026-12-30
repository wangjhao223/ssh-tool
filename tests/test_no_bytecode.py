import ast
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = {'keepalive.sh': 5, 'scripts/connect.sh': 5, 'scripts/connect.ps1': 1, 'scripts/init-config.sh': 1}


class NoBytecodeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='remote-ws-no-bytecode-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.tool = self.base / 'tool'
        for script in SCRIPTS:
            target = self.tool / script
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / script, target)
        mcp = self.tool / 'mcp'
        mcp.mkdir()
        (mcp / 'bytecode_probe.py').write_text('VALUE = 1\n', encoding='utf-8')
        (mcp / 'local_connection.py').write_text(
            'import json, os, sys\n'
            'import bytecode_probe\n'
            'assert sys.dont_write_bytecode, "missing -B"\n'
            'action = sys.argv[1] if len(sys.argv) > 1 else "runtime"\n'
            'with open(os.environ["CALL_LOG"], "a") as log:\n'
            '    log.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            'paths = {"runtime": "runtime", "state-dir": "state",\n'
            '         "ssh-config": "ssh_config", "known-hosts": "known_hosts"}\n'
            'if action in paths:\n'
            '    print(os.path.join(os.environ["FIXTURE_ROOT"], paths[action]))\n'
            'elif action == "resolve-server":\n'
            '    print("fixture")\n'
            'elif action != "preflight":\n'
            '    raise SystemExit("unexpected action: " + action)\n', encoding='utf-8')
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.write_executable('python3', '#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
        self.write_executable(
            'ssh', '#!/bin/sh\nprintf "%s\\n" "$*" >> "$SSH_LOG"\nexit 0\n')
        for directory in ('runtime', 'state', 'home'):
            (self.base / directory).mkdir()
        self.calls = self.base / 'calls.jsonl'
        self.ssh_log = self.base / 'ssh.log'
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(('REMOTE_WS_', 'PYTHON', 'XDG_', 'SSH'))
        }
        self.env.update(
            HOME=str(self.base / 'home'),
            PATH=str(self.bin) + os.pathsep + os.environ.get('PATH', os.defpath),
            FIXTURE_ROOT=str(self.base), CALL_LOG=str(self.calls),
            SSH_LOG=str(self.ssh_log), DIR=str(self.tool),
        )

    def write_executable(self, name, content):
        path = self.bin / name
        path.write_text(content, encoding='utf-8')
        path.chmod(0o700)

    def tearDown(self):
        self.assertEqual(list(self.base.rglob('__pycache__')), [])
        self.assertEqual(list(self.base.rglob('*.pyc')), [])

    def run_bash(self, *arguments):
        result = subprocess.run(
            ['bash', *arguments], cwd=self.base, env=self.env,
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        return [json.loads(line) for line in self.calls.read_text(encoding='utf-8').splitlines()]

    def test_all_local_connection_calls_disable_bytecode(self):
        for script, count in SCRIPTS.items():
            with self.subTest(script=script):
                calls = [line for line in (ROOT / script).read_text(encoding='utf-8').splitlines()
                         if 'local_connection.py' in line and not line.lstrip().startswith('#')]
                self.assertEqual(len(calls), count)
                for line in calls:
                    self.assertRegex(line, r'\bpython3\s+-B\s+"[^"\n]*/mcp/local_connection\.py"')
                if script.endswith('.ps1'):
                    self.assertRegex(calls[0], r'--exec python3 -B .* resolve-server\)')

    def test_keepalive_entry_does_not_create_bytecode(self):
        calls = self.run_bash(str(self.tool / 'keepalive.sh'), '--quiet')
        self.assertEqual(calls, [['ssh-config'], ['known-hosts'], [], ['state-dir'], ['resolve-server']])
        ssh_calls = self.ssh_log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(ssh_calls), 1)
        self.assertIn('BatchMode=yes', ssh_calls[0])
        self.assertTrue(ssh_calls[0].endswith('srv-fixture true'))

    def test_connected_entry_does_not_create_bytecode(self):
        calls = self.run_bash(str(self.tool / 'scripts' / 'connect.sh'))
        self.assertEqual(calls, [['resolve-server', ''], ['ssh-config'], ['known-hosts'], []])
        ssh_calls = self.ssh_log.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(ssh_calls), 2)
        self.assertIn('-O check', ssh_calls[0])
        self.assertIn('BatchMode=yes', ssh_calls[1])
        self.assertFalse(any('-O exit' in line or '-fN' in line for line in ssh_calls))

    def test_preflight_call_does_not_create_bytecode(self):
        script = (ROOT / 'scripts' / 'connect.sh').read_text(encoding='utf-8')
        calls = re.findall(r'^python3[^\n]*local_connection\.py[^\n]*preflight[^\n]*$', script, re.MULTILINE)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.run_bash('-c', 'SERVER=fixture\n' + calls[0]), [['preflight', 'fixture']])
        self.assertFalse(self.ssh_log.exists())

    def test_upload_worker_launch_uses_dash_b(self):
        tree = ast.parse((ROOT / 'mcp' / 'remote_ws' / 'uploads.py').read_text(encoding='utf-8'))
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'start_worker':
                for call in ast.walk(node):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and call.func.attr == 'Popen' and call.args
                            and isinstance(call.args[0], ast.List)):
                        items = call.args[0].elts
                        self.assertGreaterEqual(len(items), 3)
                        self.assertIsInstance(items[1], ast.Constant)
                        self.assertEqual(items[1].value, '-B')
                        self.assertIn('upload_worker.py', ast.unparse(items[2]))
                        found = True
        self.assertTrue(found, 'start_worker Popen call for upload_worker.py not found')


if __name__ == '__main__':
    unittest.main()
