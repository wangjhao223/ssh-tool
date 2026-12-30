import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "mcp"
if str(MCP) not in sys.path:
    sys.path.insert(0, str(MCP))

from remote_ws import shell_sessions
from remote_ws.validation import ToolError


class ShellSessionsEngineTests(unittest.TestCase):
    def setUp(self):
        shell_sessions.shutdown_all()
        self.addCleanup(shell_sessions.shutdown_all)

    def _open_sh(self, server="local", **kwargs):
        kwargs.setdefault("wait_ms", 1500)
        kwargs.setdefault("idle_ms", 200)
        return shell_sessions.open_session(server, ["/bin/sh"], **kwargs)

    def _open_ctty_sh(self, server="local", **kwargs):
        kwargs.setdefault("wait_ms", 1500)
        kwargs.setdefault("idle_ms", 200)
        cmd = [
            sys.executable, "-B", "-c",
            "import fcntl, os, termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); os.execv('/bin/sh', ['/bin/sh'])",
        ]
        return shell_sessions.open_session(server, cmd, **kwargs)

    def test_zero_import_time_threads_and_fds(self):
        script = (
            "import os, sys, threading\n"
            f"sys.path.insert(0, {str(MCP)!r})\n"
            "fds_before = len(os.listdir('/proc/self/fd'))\n"
            "threads_before = threading.active_count()\n"
            "from remote_ws import shell_sessions\n"
            "assert threading.active_count() == threads_before, threading.enumerate()\n"
            "assert len(os.listdir('/proc/self/fd')) == fds_before\n"
            "assert shell_sessions._REAPER_THREAD is None\n"
            "print('OK')\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", script],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "OK")

    def test_sh_state_retention_and_non_echo_result(self):
        with tempfile.TemporaryDirectory(prefix="pty-state-") as tmp:
            opened = self._open_sh(cwd=tmp, conda_env="base", context={"code_root": tmp})
            sid = opened["session_id"]
            self.assertRegex(sid, shell_sessions.SESSION_ID_RE)
            self.assertEqual(opened["state"], "running")
            self.assertEqual(opened["cols"], 160)
            self.assertEqual(opened["rows"], 48)

            res = shell_sessions.write_session(
                sid, text=f"cd {tmp} && export PTY_KEEP=ok_42", wait_ms=2000, idle_ms=150,
            )
            self.assertNotIn("text", res)
            res2 = shell_sessions.write_session(
                sid, text='echo "$PWD|$PTY_KEEP"', wait_ms=2000, idle_ms=150,
            )
            self.assertIn(f"{tmp}|ok_42", res2["output"])

            meta = shell_sessions.get_session_meta(sid)
            self.assertEqual(
                set(meta.keys()),
                {
                    "session_id", "server", "cwd", "conda_env", "context",
                    "password_prompt", "state", "cols", "rows",
                    "created_at", "last_activity_at", "exit_code",
                },
            )
            self.assertEqual(meta["cwd"], tmp)
            self.assertEqual(meta["conda_env"], "base")
            self.assertEqual(meta["context"], {"code_root": tmp})

            listed = shell_sessions.list_sessions("local")
            self.assertEqual(len(listed), 1)
            self.assertNotIn("context", listed[0])
            self.assertEqual(shell_sessions.list_sessions("other"), [])

    def test_python_repl_interaction_and_expect(self):
        opened = shell_sessions.open_session(
            "py",
            [sys.executable, "-B", "-u", "-i"],
            wait_ms=4000,
            idle_ms=200,
            expect=r">>> ",
        )
        self.assertTrue(opened["matched"], opened["output"])
        sid = opened["session_id"]

        r1 = shell_sessions.write_session(
            sid, text="val = 19 + 23", wait_ms=3000, idle_ms=150, expect=r">>> ",
        )
        self.assertTrue(r1["matched"])
        r2 = shell_sessions.write_session(
            sid, text="print(f'ANS={val}')", wait_ms=3000, idle_ms=150, expect=r"ANS=\d+",
        )
        self.assertTrue(r2["matched"])
        self.assertIn("ANS=42", r2["output"])

        # Reading with expect and wait_ms=0 checks the slice directly.
        r_tail = shell_sessions.read_session(sid, tail=True, max_chars=200, wait_ms=0, expect=r"ANS=42")
        self.assertTrue(r_tail["matched"])
        r_miss = shell_sessions.read_session(sid, tail=True, max_chars=200, wait_ms=0, expect=r"NO_SUCH_TOKEN")
        self.assertFalse(r_miss["matched"])

        # Quit cleanly and verify state transitions to exited and rejects writes.
        r_exit = shell_sessions.write_session(sid, text="raise SystemExit(7)", wait_ms=3000, idle_ms=150)
        self.assertEqual(r_exit["state"], "exited")
        self.assertEqual(r_exit["exit_code"], 7)
        with self.assertRaises(ToolError):
            shell_sessions.write_session(sid, text="print(1)")

    def test_idle_ms_single_call_settle_and_expect_timeout(self):
        opened = self._open_sh()
        sid = opened["session_id"]

        t0 = time.monotonic()
        res = shell_sessions.write_session(
            sid, text="echo FAST_SETTLE", wait_ms=5000, idle_ms=150,
        )
        elapsed = time.monotonic() - t0
        self.assertIn("FAST_SETTLE", res["output"])
        self.assertLess(elapsed, 2.0)

        t1 = time.monotonic()
        miss = shell_sessions.write_session(
            sid, text="echo NOPE", wait_ms=300, idle_ms=100, expect=r"WILL_NEVER_MATCH",
        )
        elapsed_miss = time.monotonic() - t1
        self.assertFalse(miss["matched"])
        self.assertGreaterEqual(elapsed_miss, 0.25)

    def test_expect_redos_and_validation(self):
        bad_patterns = [
            "",
            "x" * 257,
            "[unclosed",
            "(a+)+",
            "(.*)*",
            "(.+)+",
            "(?:a+)+",
            "([a-z]+)+",
            "((a)+)+",
            "(a{1,5})+",
            "(a{2,})+",
            "(a*b)+",
            r"(\d+)+",
            "(a|aa)+",
            "(a|a)+",
            "(.*|x)+",
            "(a|)+",
            "(a?){25}a{25}",
            "(?:a?){20}a{20}",
            "(a{0,1}){20}a{20}",
            "((a?)+)b",
            "(?:a|b?)+",
            "((a|b)?){20}a{20}",
            r"(?P<g>a+)(?P=g){10}",
            r"(?P<g>a+)(?:(?P=g)|b)+",
            r"(a+)\1{10}",
        ]
        for pat in bad_patterns:
            with self.subTest(pattern=pat):
                with self.assertRaises(ToolError):
                    shell_sessions._compile_expect(pat)

        for good in (
            r"(?:foo|bar)+",
            r"ready\s*>",
            r"(?#comment [a+]+)ok",
            r"\[sudo\] password:",
            r"([0-9]+\.[0-9]+)",
            r"(?i)done",
            r"a{1,5}",
            r"(foo)?",
            r"READY\s*$",
        ):
            with self.subTest(good=good):
                self.assertIsNotNone(shell_sessions._compile_expect(good))

        with self.assertRaises(ToolError):
            shell_sessions._compile_expect(123)

    def test_encode_keys_table_and_validation(self):
        self.assertEqual(shell_sessions.encode_keys(["enter", "CR", "Tab", "esc", "space"]), b"\r\r\t\x1b ")
        self.assertEqual(shell_sessions.encode_keys(["backspace", "bs", "delete", "del"]), b"\x7f\x7f\x1b[3~\x1b[3~")
        self.assertEqual(shell_sessions.encode_keys(["up", "down", "right", "left"]), b"\x1b[A\x1b[B\x1b[C\x1b[D")
        self.assertEqual(shell_sessions.encode_keys(["home", "end", "pgup", "pgdn"]), b"\x1b[H\x1b[F\x1b[5~\x1b[6~")
        self.assertEqual(
            shell_sessions.encode_keys([f"f{i}" for i in range(1, 13)]),
            b"\x1bOP\x1bOQ\x1bOR\x1bOS\x1b[15~\x1b[17~\x1b[18~\x1b[19~\x1b[20~\x1b[21~\x1b[23~\x1b[24~",
        )
        for idx in range(26):
            ch = chr(ord("a") + idx)
            expected = bytes([idx + 1])
            self.assertEqual(shell_sessions.encode_keys([f"ctrl-{ch}"]), expected)
            self.assertEqual(shell_sessions.encode_keys([f"C-{ch.upper()}"]), expected)

        for bad in ([], "ctrl-c", ["unknown_key"], ["ctrl-c", "bogus"], [""], [1], ["enter"] * 33):
            with self.subTest(keys=bad):
                with self.assertRaises(ToolError):
                    shell_sessions.encode_keys(bad)

    def test_ctrl_c_and_invalid_key_rejected_before_write(self):
        opened = self._open_ctty_sh()
        sid = opened["session_id"]

        # Invalid key must raise BEFORE sending text.
        with self.assertRaises(ToolError):
            shell_sessions.write_session(sid, text="echo SHOULD_NOT_RUN", keys=["no-such-key"])
        after = shell_sessions.read_session(sid, wait_ms=200, idle_ms=100)
        self.assertNotIn("SHOULD_NOT_RUN", after["output"])

        # Interrupt sleep with Ctrl-C.
        shell_sessions.write_session(sid, text="sleep 30", wait_ms=300, idle_ms=100)
        shell_sessions.write_session(sid, keys=["ctrl-c"], wait_ms=1500, idle_ms=150)
        alive = shell_sessions.write_session(sid, text="echo BACK'_'ALIVE", wait_ms=2000, idle_ms=150)
        self.assertIn("BACK_ALIVE", alive["output"])

        # raw=True does not append \r automatically.
        shell_sessions.write_session(sid, text="echo RAW'_'", raw=True, wait_ms=300, idle_ms=100)
        done = shell_sessions.write_session(sid, text="MODE", raw=False, wait_ms=2000, idle_ms=150)
        self.assertIn("RAW_MODE", done["output"])

        # Empty text + raw=True + no keys rejected.
        with self.assertRaises(ToolError):
            shell_sessions.write_session(sid, text="", raw=True)

    def test_resize_updates_pty_winsize(self):
        opened = self._open_sh(cols=100, rows=30)
        sid = opened["session_id"]
        before = shell_sessions.write_session(sid, text="stty size", wait_ms=2000, idle_ms=150)
        self.assertIn("30 100", before["output"])

        resized = shell_sessions.resize_session(sid, 132, 44)
        self.assertEqual(resized["cols"], 132)
        self.assertEqual(resized["rows"], 44)
        after = shell_sessions.write_session(sid, text="stty size", wait_ms=2000, idle_ms=150)
        self.assertIn("44 132", after["output"])

        for cols, rows in ((19, 30), (501, 30), (80, 4), (80, 201), (True, 30), (80, False)):
            with self.subTest(cols=cols, rows=rows):
                with self.assertRaises(ToolError):
                    shell_sessions.resize_session(sid, cols, rows)

    def test_ansi_cleaner_split_utf8_controls_and_alt_screen(self):
        cleaner = shell_sessions._AnsiStreamCleaner()
        # Split CSI, OSC (BEL and ST), DCS, PM, APC, SOS, Fe, charset, and alt_screen.
        chunks = [
            "a\x1b[3",
            "1mb\x1b]0;title",
            "\x07c\x1b]2;st",
            "\x1b\\d\x1bPdcs",
            "\x1b\\e\x1b^pm\x1b\\f\x1b_apc\x1b\\g\x1bXsos\x1b\\h",
            "\x1bM\x1b(Bi\x1b[?104",
            "9;2004h",
        ]
        cleaned = "".join(cleaner.feed(c) for c in chunks)
        self.assertEqual(cleaned, "abcdefghi")
        self.assertTrue(cleaner.alt_screen)

        self.assertEqual(cleaner.feed("\x1b[?1049l"), "")
        self.assertFalse(cleaner.alt_screen)
        self.assertEqual(cleaner.feed("\x1b[?47h"), "")
        self.assertTrue(cleaner.alt_screen)
        self.assertEqual(cleaner.feed("\x1b[?47l"), "")
        self.assertFalse(cleaner.alt_screen)

        # Unterminated CSI and OSC > 256 B never stall output.
        res_csi = cleaner.feed("\x1b[" + "1" * 300 + "TAIL_CSI")
        self.assertIn("TAIL_CSI", res_csi)
        self.assertLessEqual(len(cleaner._esc_buf), shell_sessions.MAX_ESC_CARRY)

        res_osc = cleaner.feed("\x1b]0;" + "x" * 300 + "TAIL_OSC")
        self.assertIn("TAIL_OSC", res_osc)
        self.assertLessEqual(len(cleaner._esc_buf), shell_sessions.MAX_ESC_CARRY)

        # Backspace and bare-CR folding while preserving CRLF.
        self.assertEqual(
            shell_sessions._clean_controls("prog 10%\rprog 50%\rprog 100%\r\nab\x08 \x08c\r\n"),
            "prog 100%\r\nac\r\n",
        )

        # Real PTY with split UTF-8 bytes and ANSI escape sequence.
        py_cmd = [
            sys.executable, "-B", "-u", "-c",
            "import sys, time\n"
            "data = '\\x1b[32m你好世界🚀\\x1b[0m\\x1b[?1049hALT\\x1b[?1049l\\n10%\\r99%\\n'.encode('utf-8')\n"
            "for b in data:\n"
            "    sys.stdout.buffer.write(bytes([b])); sys.stdout.buffer.flush(); time.sleep(0.002)\n"
            "time.sleep(0.1)\n",
        ]
        opened = shell_sessions.open_session("utf8", py_cmd, wait_ms=4000, idle_ms=250)
        self.assertIn("你好世界🚀", opened["output"])
        self.assertIn("ALT", opened["output"])
        self.assertIn("99%", opened["output"])
        self.assertNotIn("10%", opened["output"])
        self.assertNotIn("\x1b[32m", opened["output"])
        self.assertFalse(opened["alt_screen"])

        raw_read = shell_sessions.read_session(opened["session_id"], cursor=0, raw=True, max_chars=2000)
        self.assertIn("\x1b[32m", raw_read["output"])

    def test_ring_buffer_wrap_dropped_chars_and_pagination(self):
        ring = shell_sessions._ChunkRing(max_chars=1024 * 1024)
        chunk = "A" * 65536
        # Write 18 * 64 KiB = 1,179,648 chars (> 1 MiB by 131,072 chars).
        for i in range(18):
            ring.append(chunk[:-1] + str(i % 10))
        total = 18 * 65536
        expected_dropped = total - 1024 * 1024
        self.assertEqual(ring.dropped_chars, expected_dropped)
        self.assertEqual(ring.start_cursor, expected_dropped)
        self.assertEqual(ring.end_cursor, total)

        text, nxt, has_more, buf_start, dropped = ring.slice(0, 100)
        self.assertEqual(len(text), 100)
        self.assertEqual(buf_start, expected_dropped)
        self.assertEqual(nxt, expected_dropped + 100)
        self.assertTrue(has_more)
        self.assertEqual(dropped, expected_dropped)

        tail_text, t_start, t_end, t_more, _, _ = ring.tail(50)
        self.assertEqual(len(tail_text), 50)
        self.assertEqual(t_start, total - 50)
        self.assertEqual(t_end, total)
        self.assertFalse(t_more)
        self.assertTrue(tail_text.endswith("7"))

        # Verify through live session API including cursor vs tail exclusivity and idempotency.
        opened = self._open_sh()
        sid = opened["session_id"]
        with self.assertRaises(ToolError):
            shell_sessions.read_session(sid, cursor=0, tail=True)
        with self.assertRaises(ToolError):
            shell_sessions.read_session(sid, cursor=-1)
        with self.assertRaises(ToolError):
            shell_sessions.read_session(sid, cursor=True)

        shell_sessions.write_session(sid, text="echo PAGE_1234567890", wait_ms=2000, idle_ms=150)
        first = shell_sessions.read_session(sid, cursor=0, max_chars=5)
        second = shell_sessions.read_session(sid, cursor=0, max_chars=5)
        self.assertEqual(first["output"], second["output"])
        self.assertEqual(first["next_cursor"], second["next_cursor"])
        self.assertTrue(first["has_more"])
        # Incremental read without cursor returns empty since write_session already delivered up to end.
        inc = shell_sessions.read_session(sid, wait_ms=0)
        self.assertEqual(inc["output"], "")

        # Raw read has independent cursor and wait_ms handles raw coordinates safely.
        raw_r = shell_sessions.read_session(sid, cursor=0, raw=True, max_chars=200, wait_ms=200, idle_ms=50)
        self.assertIn("PAGE_1234567890", raw_r["output"])

        # Drive real session ring wrap > 1 MiB.
        sess = shell_sessions._SESSIONS[sid]
        sess._ingest_bytes(("Z" * 1024).encode() * 1100)
        wrapped = shell_sessions.read_session(sid, cursor=0, max_chars=100)
        self.assertGreater(wrapped["dropped_chars"], 0)
        self.assertEqual(wrapped["buffer_start_cursor"], wrapped["dropped_chars"])
        self.assertEqual(wrapped["cursor"], wrapped["buffer_start_cursor"])

    def test_password_prompt_detection_and_clearing(self):
        opened = self._open_sh()
        sid = opened["session_id"]
        prompts = [
            "Password: ",
            "[sudo] password for alice: ",
            "Enter passphrase for key '/tmp/k': ",
            "Enter PIN: ",
            "Verification code: ",
            "wjh@10.0.0.1's password: ",
            "root@gpu01's password: ",
        ]
        sess = shell_sessions._SESSIONS[sid]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                sess._ingest_bytes(("\r\n" + prompt).encode("utf-8"))
                res = shell_sessions.read_session(sid, tail=True, max_chars=200)
                self.assertTrue(res["password_prompt"])
                self.assertIn("warning", res)
                self.assertTrue(shell_sessions.get_session_meta(sid)["password_prompt"])

        # Non-prompt output after Ctrl-C clears the flag.
        sess._ingest_bytes(b"^C\r\n$ ")
        cleared = shell_sessions.read_session(sid, tail=True, max_chars=200)
        self.assertFalse(cleared["password_prompt"])
        self.assertNotIn("warning", cleared)

    def test_caps_discard_server_close_and_shutdown(self):
        sids = [self._open_sh(server="alpha")["session_id"] for _ in range(4)]
        with self.assertRaises(ToolError):
            self._open_sh(server="alpha")

        with mock.patch.dict(os.environ, {"REMOTE_WS_SHELL_MAX_SESSIONS": "5"}):
            beta_sid = self._open_sh(server="beta")["session_id"]
            with self.assertRaises(ToolError):
                self._open_sh(server="gamma")

        self.assertEqual(len(shell_sessions.list_sessions()), 5)
        shell_sessions.discard_server("alpha")
        self.assertEqual([s["session_id"] for s in shell_sessions.list_sessions()], [beta_sid])
        with self.assertRaises(ToolError):
            shell_sessions.get_session_meta(sids[0])

        closed = shell_sessions.close_session(beta_sid)
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(shell_sessions.list_sessions(), [])
        with self.assertRaises(ToolError):
            shell_sessions.close_session(beta_sid)
        with self.assertRaises(ToolError):
            shell_sessions.close_session("bad_id")

        # Wait briefly for lazy reaper to exit when registry becomes empty.
        deadline = time.monotonic() + 1.0
        while shell_sessions._REAPER_THREAD is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIsNone(shell_sessions._REAPER_THREAD)

    def test_idle_reaper_and_env_clamping(self):
        with mock.patch.dict(os.environ, {"REMOTE_WS_SHELL_IDLE_SEC": "1"}):
            self.assertEqual(shell_sessions._idle_timeout_sec(), 60.0)
        with mock.patch.dict(os.environ, {"REMOTE_WS_SHELL_IDLE_SEC": "99999"}):
            self.assertEqual(shell_sessions._idle_timeout_sec(), 3600.0)
        with mock.patch.dict(os.environ, {"REMOTE_WS_SHELL_MAX_SESSIONS": "0"}):
            self.assertEqual(shell_sessions._max_sessions_limit(), 1)
        with mock.patch.dict(os.environ, {"REMOTE_WS_SHELL_MAX_SESSIONS": "999"}):
            self.assertEqual(shell_sessions._max_sessions_limit(), 32)

        with mock.patch.object(shell_sessions, "_idle_timeout_sec", return_value=0.15):
            opened = self._open_sh(server="reap")
            sid = opened["session_id"]
            self.assertIsNotNone(shell_sessions._REAPER_THREAD)
            deadline = time.monotonic() + 1.5
            while sid in shell_sessions._SESSIONS and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertNotIn(sid, shell_sessions._SESSIONS)
            with self.assertRaises(ToolError):
                shell_sessions.get_session_meta(sid)

    def test_spawn_factory_error_leaks_no_fds(self):
        fds_before = set(os.listdir("/proc/self/fd"))

        def boom(cmd, slave_fd):
            raise RuntimeError("spawn failed")

        with self.assertRaises(RuntimeError):
            shell_sessions.open_session("fail", ["/bin/sh"], spawn_factory=boom)

        fds_after = set(os.listdir("/proc/self/fd"))
        self.assertEqual(fds_before, fds_after)
        self.assertEqual(shell_sessions.list_sessions(), [])


if __name__ == "__main__":
    unittest.main()
