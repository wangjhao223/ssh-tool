import json
from pathlib import Path
import shlex
import sys
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp"
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

import local_connection  # noqa: E402
import shell_tools  # noqa: E402
from remote_ws import config, transport  # noqa: E402
from remote_ws.validation import FileToolError, LoginError, ToolError  # noqa: E402


ALPHA_CTX = {
    "SERVER": "alpha",
    "PROJECT": None,
    "SERVER_SOURCE": "explicit",
    "PROJECT_SOURCE": None,
    "CODE_ROOT": "/home/wjh",
    "DATA_ROOT": "/data/wjh",
    "CONDA_ROOT": "/home/wjh/miniconda3",
    "CONDA_INIT": "",
}
VALID_SID = "sh_0123abcd"


class FakeSessionsModule(types.ModuleType):
    def __init__(self, meta=None):
        super().__init__("remote_ws.shell_sessions")
        self.calls = []
        self.meta = meta or {
            "session_id": VALID_SID,
            "server": "alpha",
            "cwd": "/home/wjh",
            "conda_env": None,
            "context": ALPHA_CTX,
            "password_prompt": False,
            "state": "running",
        }
        self.open_result = {
            "session_id": VALID_SID,
            "server": "alpha",
            "state": "running",
            "output": "ready$",
            "cursor": 6,
        }
        self.write_result = {
            "session_id": VALID_SID,
            "state": "running",
            "output": "ok\n",
            "cursor": 9,
        }
        self.read_result = {
            "session_id": VALID_SID,
            "state": "running",
            "output": "hello",
            "cursor": 11,
        }
        self.resize_result = {"session_id": VALID_SID, "cols": 120, "rows": 40}
        self.close_result = {"session_id": VALID_SID, "state": "closed"}
        self.list_result = [{"session_id": VALID_SID, "server": "alpha", "state": "running"}]

    def open_session(self, server, cmd, **kwargs):
        self.calls.append(("open_session", server, cmd, kwargs))
        return self.open_result

    def write_session(self, session_id, **kwargs):
        self.calls.append(("write_session", session_id, kwargs))
        return self.write_result

    def read_session(self, session_id, **kwargs):
        self.calls.append(("read_session", session_id, kwargs))
        return self.read_result

    def resize_session(self, session_id, cols, rows):
        self.calls.append(("resize_session", session_id, cols, rows))
        return self.resize_result

    def close_session(self, session_id):
        self.calls.append(("close_session", session_id))
        return self.close_result

    def list_sessions(self, server=None):
        self.calls.append(("list_sessions", server))
        return self.list_result

    def get_session_meta(self, session_id):
        self.calls.append(("get_session_meta", session_id))
        return self.meta


class ShellToolsTestCase(unittest.TestCase):
    def setUp(self):
        self.fake_sessions = FakeSessionsModule()
        self.patches = [
            mock.patch.object(shell_tools, "_sessions", return_value=self.fake_sessions),
            mock.patch.object(local_connection, "ssh_args", return_value=[
                "ssh",
                "-F", "/cfg/ssh_config",
                "-o", "ControlPath=/tmp/remote-ws-test/cm-%C",
                "-o", "UserKnownHostsFile=/cfg/known_hosts",
            ]),
            mock.patch.object(local_connection, "resolve_server", side_effect=self._resolve_server),
            mock.patch.object(config, "resolve_context", side_effect=self._resolve_context),
            mock.patch.object(transport, "ensure_login", return_value=None),
            mock.patch.object(local_connection, "close_master", side_effect=AssertionError("must never close ControlMaster")),
        ]
        self.mocks = [p.start() for p in self.patches]
        self.ensure_login_mock = self.mocks[4]
        self.close_master_mock = self.mocks[5]

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    @staticmethod
    def _resolve_server(server=None):
        if server in (None, "alpha", "srv-alpha"):
            return "alpha"
        if server in ("beta", "srv-beta"):
            return "beta"
        raise LoginError(f"未知服务器 '{server}'")

    @staticmethod
    def _resolve_context(server=None):
        if server in (None, "alpha", "srv-alpha"):
            return dict(ALPHA_CTX)
        raise LoginError(f"未知服务器 '{server}'")


class ShellValidationTests(ShellToolsTestCase):
    def test_top_level_and_action_validation(self):
        for fn in (shell_tools.shell_query, shell_tools.shell_control):
            for bad in (None, [], "list", {}, {"action": 1}, {"action": "bogus"}):
                with self.subTest(fn=fn.__name__, bad=bad):
                    with self.assertRaises(ToolError):
                        fn(bad)
        self.assertEqual(self.fake_sessions.calls, [])

    def test_strict_cross_branch_and_null_or_false_rejection(self):
        invalid_queries = [
            {"action": "list", "session_id": VALID_SID},
            {"action": "list", "tail": False},
            {"action": "list", "cursor": None},
            {"action": "list", "unknown": 1},
            {"action": "list", "server": ""},
            {"action": "list", "server": "   "},
            {"action": "read"},
            {"action": "read", "session_id": VALID_SID, "server": "alpha"},
            {"action": "read", "session_id": VALID_SID, "confirmed": False},
            {"action": "read", "session_id": VALID_SID, "cursor": None},
            {"action": "read", "session_id": VALID_SID, "cursor": -1},
            {"action": "read", "session_id": VALID_SID, "cursor": True},
            {"action": "read", "session_id": VALID_SID, "cursor": 0, "tail": True},
            {"action": "read", "session_id": "bad"},
            {"action": "read", "session_id": "sh_0123ABCD"},
            {"action": "read", "session_id": VALID_SID, "max_chars": 255},
            {"action": "read", "session_id": VALID_SID, "max_chars": 20001},
            {"action": "read", "session_id": VALID_SID, "wait_ms": 30001},
            {"action": "read", "session_id": VALID_SID, "idle_ms": 5001},
            {"action": "read", "session_id": VALID_SID, "expect": ""},
            {"action": "read", "session_id": VALID_SID, "expect": "a" * 257},
            {"action": "read", "session_id": VALID_SID, "expect": "a\x00b"},
        ]
        for args in invalid_queries:
            with self.subTest(query=args):
                with self.assertRaises(ToolError):
                    shell_tools.shell_query(args)

        invalid_controls = [
            {"action": "open", "session_id": VALID_SID},
            {"action": "open", "raw": False},
            {"action": "open", "tail": False},
            {"action": "open", "server": " "},
            {"action": "open", "command": ""},
            {"action": "open", "command": "   "},
            {"action": "open", "command": "ls\x00/tmp"},
            {"action": "open", "cols": 19},
            {"action": "open", "cols": 501},
            {"action": "open", "rows": 4},
            {"action": "open", "rows": 201},
            {"action": "open", "confirmed": None},
            {"action": "open", "wait_ms": -1},
            {"action": "open", "idle_ms": 5001},
            {"action": "open", "max_chars": 100},
            {"action": "open", "expect": ""},
            {"action": "write"},
            {"action": "write", "session_id": VALID_SID},
            {"action": "write", "session_id": "invalid", "text": "ls"},
            {"action": "write", "session_id": VALID_SID, "text": "ls", "server": "alpha"},
            {"action": "write", "session_id": VALID_SID, "text": "ls", "cwd": None},
            {"action": "write", "session_id": VALID_SID, "text": "a\x00b"},
            {"action": "write", "session_id": VALID_SID, "text": "x" * 65537},
            {"action": "write", "session_id": VALID_SID, "keys": []},
            {"action": "write", "session_id": VALID_SID, "keys": ["ctrl-c"] * 33},
            {"action": "write", "session_id": VALID_SID, "keys": [""]},
            {"action": "write", "session_id": VALID_SID, "keys": [1]},
            {"action": "write", "session_id": VALID_SID, "keys": ["a\x00b"]},
            {"action": "write", "session_id": VALID_SID, "keys": ["ctrl-c"], "tail": False},
            {"action": "resize", "session_id": VALID_SID, "cols": 80},
            {"action": "resize", "session_id": VALID_SID, "cols": 80, "rows": 24, "raw": False},
            {"action": "resize", "session_id": VALID_SID, "cols": 19, "rows": 24},
            {"action": "resize", "session_id": VALID_SID, "cols": 80, "rows": 201},
            {"action": "resize", "session_id": VALID_SID, "cols": True, "rows": 24},
            {"action": "close"},
            {"action": "close", "session_id": "bad"},
            {"action": "close", "session_id": VALID_SID, "confirmed": False},
        ]
        for args in invalid_controls:
            with self.subTest(control=args):
                with self.assertRaises(ToolError):
                    shell_tools.shell_control(args)

        self.assertEqual(self.fake_sessions.calls, [])
        self.ensure_login_mock.assert_not_called()


class ShellOpenTests(ShellToolsTestCase):
    def test_open_interactive_shell_builds_ssh_pty_cmd_and_ensures_login(self):
        order = []
        self.ensure_login_mock.side_effect = lambda srv: order.append(("ensure_login", srv))
        orig_open = self.fake_sessions.open_session

        def tracked_open(server, cmd, **kwargs):
            order.append(("open_session", server))
            return orig_open(server, cmd, **kwargs)

        self.fake_sessions.open_session = tracked_open
        raw = shell_tools.shell_control({
            "action": "open",
            "server": "alpha",
            "cwd": "proj",
            "conda_env": "ml",
            "gpus": "0,1",
        })
        data = json.loads(raw)
        self.assertEqual(data["session_id"], VALID_SID)
        self.assertNotIn("confirmed_warning", data)
        self.assertEqual(order, [("ensure_login", "alpha"), ("open_session", "alpha")])

        _, server, ssh_cmd, kwargs = self.fake_sessions.calls[0]
        self.assertEqual(server, "alpha")
        self.assertIn("-tt", ssh_cmd)
        self.assertIn("BatchMode=yes", ssh_cmd)
        self.assertIn("ControlPath=/tmp/remote-ws-test/cm-%C", ssh_cmd)
        self.assertIn("UserKnownHostsFile=/cfg/known_hosts", ssh_cmd)
        self.assertIn("srv-alpha", ssh_cmd)
        self.assertNotIn("-O", ssh_cmd)
        self.assertTrue(ssh_cmd[-1].startswith("bash -c "))
        startup = shlex.split(ssh_cmd[-1])[2]
        self.assertIn("export TERM=xterm-256color", startup)
        self.assertIn("cd /home/wjh/proj", startup)
        self.assertIn("source /home/wjh/miniconda3/bin/activate ml", startup)
        self.assertIn("export CUDA_VISIBLE_DEVICES=0,1", startup)
        self.assertIn('exec "${SHELL:-/bin/bash}" --norc -i', startup)
        self.assertEqual(kwargs["cols"], 160)
        self.assertEqual(kwargs["rows"], 48)
        self.assertEqual(kwargs["cwd"], "/home/wjh/proj")
        self.assertEqual(kwargs["conda_env"], "ml")
        self.assertEqual(kwargs["context"]["SERVER"], "alpha")
        self.assertEqual(kwargs["wait_ms"], 1500)
        self.assertEqual(kwargs["idle_ms"], 250)
        self.assertEqual(kwargs["max_chars"], 4000)
        self.close_master_mock.assert_not_called()

    def test_open_command_runs_exec_bash_c_and_write_guard(self):
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({
                "action": "open",
                "server": "alpha",
                "command": "touch /etc/forbidden-file",
            })
        self.assertIn("越界写", str(ctx.exception))
        self.assertIn("confirmed=true", str(ctx.exception))
        self.ensure_login_mock.assert_not_called()
        self.assertEqual(self.fake_sessions.calls, [])

        raw = shell_tools.shell_control({
            "action": "open",
            "server": "alpha",
            "command": "touch /etc/forbidden-file",
            "confirmed": True,
        })
        data = json.loads(raw)
        self.assertIn("confirmed_warning", data)
        self.assertIn("用户已确认越界写操作", data["confirmed_warning"])
        _, _, ssh_cmd, _ = self.fake_sessions.calls[0]
        startup = shlex.split(ssh_cmd[-1])[2]
        self.assertIn("exec bash -c 'touch /etc/forbidden-file'", startup)
        self.close_master_mock.assert_not_called()

    def test_open_converts_login_failure_to_tool_error(self):
        self.ensure_login_mock.side_effect = FileToolError("尚未连接")
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({"action": "open", "server": "alpha"})
        self.assertIn("尚未连接", str(ctx.exception))
        self.assertEqual(self.fake_sessions.calls, [])

    def test_open_validates_conda_env_and_gpus_before_login(self):
        with self.assertRaises(ToolError):
            shell_tools.shell_control({"action": "open", "conda_env": "bad env!"})
        with self.assertRaises(ToolError):
            shell_tools.shell_control({"action": "open", "gpus": "0;rm -rf /"})
        self.ensure_login_mock.assert_not_called()

    def test_open_quotes_single_quote_in_cwd(self):
        shell_tools.shell_control({"action": "open", "server": "alpha", "cwd": "/home/wjh/a'b"})
        _, _, ssh_cmd, kwargs = self.fake_sessions.calls[0]
        self.assertEqual(kwargs["cwd"], "/home/wjh/a'b")
        startup = shlex.split(ssh_cmd[-1])[2]
        self.assertIn("cd '/home/wjh/a'\"'\"'b'", startup)
        self.assertIn("remote-ws: 目录不存在: /home/wjh/a'\"'\"'b", startup)

    def test_build_ssh_pty_command_helper(self):
        cmd = shell_tools.build_ssh_pty_command("alpha", "echo hi")
        self.assertEqual(
            cmd,
            [
                "ssh",
                "-F", "/cfg/ssh_config",
                "-o", "ControlPath=/tmp/remote-ws-test/cm-%C",
                "-o", "UserKnownHostsFile=/cfg/known_hosts",
                "-tt",
                "-o", "BatchMode=yes",
                "-o", "ConnectTimeout=10",
                "srv-alpha",
                "bash -c 'echo hi'",
            ],
        )


class ShellWriteTests(ShellToolsTestCase):
    def test_write_guard_blocks_out_of_roots_unless_confirmed(self):
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({
                "action": "write",
                "session_id": VALID_SID,
                "text": "rm /etc/important",
            })
        self.assertIn("越界写", str(ctx.exception))
        self.assertEqual([c[0] for c in self.fake_sessions.calls], ["get_session_meta"])

        raw = shell_tools.shell_control({
            "action": "write",
            "session_id": VALID_SID,
            "text": "rm /etc/important",
            "confirmed": True,
        })
        data = json.loads(raw)
        self.assertIn("confirmed_warning", data)
        self.assertNotIn("rm /etc/important", data.get("output", ""))
        self.assertEqual(self.fake_sessions.calls[-1][0], "write_session")

    def test_write_skips_guard_for_raw_true_and_keys_only(self):
        shell_tools.shell_control({
            "action": "write",
            "session_id": VALID_SID,
            "text": "rm /etc/important",
            "raw": True,
        })
        shell_tools.shell_control({
            "action": "write",
            "session_id": VALID_SID,
            "keys": ["ctrl-c", "enter"],
        })
        write_calls = [c for c in self.fake_sessions.calls if c[0] == "write_session"]
        self.assertEqual(len(write_calls), 2)
        self.assertTrue(write_calls[0][2]["raw"])
        self.assertIsNone(write_calls[1][2]["text"])
        self.assertEqual(write_calls[1][2]["keys"], ["ctrl-c", "enter"])

    def test_write_password_prompt_blocks_text_never_echoes_and_allows_ctrl_c(self):
        secret = "SuperSecret!Pass123"
        self.fake_sessions.meta["password_prompt"] = True
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({
                "action": "write",
                "session_id": VALID_SID,
                "text": secret,
            })
        self.assertIn("密码", str(ctx.exception))
        self.assertIn("ctrl-c", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))
        self.assertEqual([c[0] for c in self.fake_sessions.calls], ["get_session_meta"])

        # Even if raw=True, password prompt must refuse non-empty text without echoing it
        with self.assertRaises(ToolError) as ctx_raw:
            shell_tools.shell_control({
                "action": "write",
                "session_id": VALID_SID,
                "text": secret,
                "raw": True,
            })
        self.assertNotIn(secret, str(ctx_raw.exception))

        # Control keys like ctrl-c are still allowed to cancel the prompt
        raw = shell_tools.shell_control({
            "action": "write",
            "session_id": VALID_SID,
            "keys": ["ctrl-c"],
        })
        self.assertEqual(json.loads(raw)["state"], "running")
        self.assertEqual(self.fake_sessions.calls[-1][0], "write_session")

    def test_write_validation_error_does_not_echo_text(self):
        secret = "DontEchoThisSecretValue"
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({
                "action": "write",
                "session_id": VALID_SID,
                "text": secret + "\x00tail",
            })
        self.assertNotIn(secret, str(ctx.exception))

    def test_write_response_never_echoes_text(self):
        secret = "MyPrivateCommandToken42"
        raw = shell_tools.shell_control({
            "action": "write",
            "session_id": VALID_SID,
            "text": f"echo {secret}",
        })
        self.assertNotIn(secret, raw)


class ShellQueryResizeCloseTests(ShellToolsTestCase):
    def test_list_all_and_filtered_by_server(self):
        all_raw = shell_tools.shell_query({"action": "list"})
        self.assertEqual(json.loads(all_raw), {"sessions": self.fake_sessions.list_result})
        self.assertEqual(self.fake_sessions.calls[-1], ("list_sessions", None))

        srv_raw = shell_tools.shell_query({"action": "list", "server": "srv-beta"})
        self.assertEqual(json.loads(srv_raw), {"sessions": self.fake_sessions.list_result})
        self.assertEqual(self.fake_sessions.calls[-1], ("list_sessions", "beta"))

        with self.assertRaises(ToolError):
            shell_tools.shell_query({"action": "list", "server": "unknown"})

    def test_read_dispatch_and_defaults(self):
        raw = shell_tools.shell_query({"action": "read", "session_id": VALID_SID})
        self.assertEqual(json.loads(raw), self.fake_sessions.read_result)
        self.assertEqual(
            self.fake_sessions.calls[-1],
            (
                "read_session",
                VALID_SID,
                {
                    "cursor": None,
                    "max_chars": 4000,
                    "tail": False,
                    "raw": False,
                    "wait_ms": 0,
                    "idle_ms": 250,
                    "expect": None,
                },
            ),
        )

        shell_tools.shell_query({
            "action": "read",
            "session_id": VALID_SID,
            "cursor": 0,
            "max_chars": 256,
            "raw": True,
            "wait_ms": 5000,
            "idle_ms": 100,
            "expect": r"ready\$",
        })
        self.assertEqual(
            self.fake_sessions.calls[-1],
            (
                "read_session",
                VALID_SID,
                {
                    "cursor": 0,
                    "max_chars": 256,
                    "tail": False,
                    "raw": True,
                    "wait_ms": 5000,
                    "idle_ms": 100,
                    "expect": r"ready\$",
                },
            ),
        )

        shell_tools.shell_query({"action": "read", "session_id": VALID_SID, "tail": True})
        self.assertTrue(self.fake_sessions.calls[-1][2]["tail"])
        self.assertIsNone(self.fake_sessions.calls[-1][2]["cursor"])

    def test_resize_and_close_never_close_master(self):
        r_raw = shell_tools.shell_control({
            "action": "resize",
            "session_id": VALID_SID,
            "cols": 120,
            "rows": 40,
        })
        self.assertEqual(json.loads(r_raw), self.fake_sessions.resize_result)
        self.assertEqual(self.fake_sessions.calls[-1], ("resize_session", VALID_SID, 120, 40))

        c_raw = shell_tools.shell_control({"action": "close", "session_id": VALID_SID})
        self.assertEqual(json.loads(c_raw), self.fake_sessions.close_result)
        self.assertEqual(self.fake_sessions.calls[-1], ("close_session", VALID_SID))
        self.close_master_mock.assert_not_called()

    def test_missing_session_errors_converted_to_tool_error(self):
        self.fake_sessions.close_session = mock.Mock(side_effect=KeyError(VALID_SID))
        with self.assertRaises(ToolError) as ctx:
            shell_tools.shell_control({"action": "close", "session_id": VALID_SID})
        self.assertIn(VALID_SID, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
