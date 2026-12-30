"""Offline end-to-end and unit tests for the resumable upload subsystem."""
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
import uuid


ROOT = Path(__file__).resolve().parents[1]
MCP = ROOT / "mcp"


def _local_remote_cmd(remote_source, wrapper_code=""):
    script = remote_source if not wrapper_code else wrapper_code
    return lambda _server: [sys.executable, "-S", "-B", "-c", script]


class UploadModuleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="remote-ws-upload-tests-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home_dir = self.base / "home"
        self.home_dir.mkdir(mode=0o700)
        self.config_dir = self.base / "config"
        self.config_dir.mkdir(mode=0o700)
        self.state_dir = self.base / "state"
        self.remote_code = self.base / "remote_code"
        self.remote_data = self.base / "remote_data"
        self.remote_tmp = self.base / "remote_tmp"
        self.local_dir = self.base / "local_src"
        for directory in (self.remote_code, self.remote_data, self.remote_tmp, self.local_dir):
            directory.mkdir(mode=0o700)
        self.config_text = (
            "FORMAT_VERSION=2\nDEFAULT_SERVER=alpha\n"
            f"CODE_ROOT={self.remote_code}\nDATA_ROOT={self.remote_data}\n"
        )
        (self.config_dir / "remote-ws.conf").write_text(self.config_text, encoding="utf-8")
        (self.config_dir / "ssh_config").write_text(
            "Host srv-alpha\n  HostName alpha.invalid\n"
            "Host srv-beta\n  HostName beta.invalid\n",
            encoding="utf-8",
        )
        (self.config_dir / "servers.d").mkdir()
        (self.config_dir / "servers.d" / "beta.conf").write_text(
            f"CODE_ROOT={self.remote_code}\nDATA_ROOT={self.remote_data}\n",
            encoding="utf-8",
        )
        self.roots = [str(self.remote_code), str(self.remote_data), str(self.remote_tmp)]
        self.start_patch(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.home_dir),
                    "REMOTE_WS_CONFIG_DIR": str(self.config_dir),
                    "REMOTE_WS_STATE_DIR": str(self.state_dir),
                    "REMOTE_WS_DOWNLOAD_ROOT": str(self.base / "downloads"),
                    "REMOTE_WS_TASK": "upload-pool-a",
                    "REMOTE_WS_SERVER": "alpha",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                clear=True,
            )
        )
        self.start_patch(mock.patch.object(sys, "dont_write_bytecode", True))
        self.start_patch(mock.patch.object(sys, "path", [str(MCP), *sys.path]))
        self.start_patch(mock.patch.dict(sys.modules))
        for name in list(sys.modules):
            if (
                name in ("local_connection", "remote_common", "remote_ws", "upload_worker")
                or name.startswith("remote_ws.")
            ):
                del sys.modules[name]
        for target in ("socket.socket", "socket.create_connection", "socket.getaddrinfo", "os.system"):
            self.start_patch(
                mock.patch(target, side_effect=AssertionError("unexpected external access: " + target))
            )
        self.config = importlib.import_module("remote_ws.config")
        self.upload_state = importlib.import_module("remote_ws.upload_state")
        self.upload_stream = importlib.import_module("remote_ws.upload_stream")
        self.uploads = importlib.import_module("remote_ws.uploads")
        self.upload_source = importlib.import_module("remote_ws.sources.upload")

    def start_patch(self, patch):
        value = patch.start()
        self.addCleanup(patch.stop)
        return value

    def tearDown(self):
        self.assertEqual(list(self.base.rglob("__pycache__")), [])
        self.assertEqual(list(self.base.rglob("*.pyc")), [])
        self.assertEqual(
            (self.config_dir / "remote-ws.conf").read_text(encoding="utf-8"),
            self.config_text,
        )

    def make_binary(self, name, size):
        # Deterministic binary bytes containing nulls, non-UTF-8, newlines, and JSON-like tokens.
        pattern = b'\x00\xff\xfe\x80\n{"ok":false}\n' + bytes(range(256))
        repeats = (size // len(pattern)) + 1
        data = (pattern * repeats)[:size]
        path = self.local_dir / name
        path.write_bytes(data)
        return path, data, hashlib.sha256(data).hexdigest()

    def start_and_run_worker(self, args, *, command=None, login=None):
        cmd = _local_remote_cmd(self.upload_source.REMOTE_SOURCE) if command is None else command
        captured = {}

        def fake_launch(state, lock_fd):
            captured["task_id"] = state["task_id"]
            self.upload_state.atomic_state(state)
            dup_fd = os.dup(lock_fd)
            self.upload_stream.worker(state["task_id"], dup_fd, command=cmd)
            return self.upload_state.report(self.upload_state.load_state(state["task_id"]))

        raw = self.uploads.upload_control(
            {"action": "start", **args},
            login=(lambda _server: None) if login is None else login,
            launch_worker=fake_launch,
            resolve_roots=lambda context=None: self.roots,
        )
        return captured["task_id"], json.loads(raw)

    def resume_and_run_worker(self, task_id, *, command=None, login=None):
        cmd = _local_remote_cmd(self.upload_source.REMOTE_SOURCE) if command is None else command

        def fake_launch(state, lock_fd):
            self.upload_state.atomic_state(state)
            dup_fd = os.dup(lock_fd)
            self.upload_stream.worker(state["task_id"], dup_fd, command=cmd)
            return self.upload_state.report(self.upload_state.load_state(state["task_id"]))

        raw = self.uploads.upload_control(
            {"action": "resume", "task_id": task_id},
            login=(lambda _server: None) if login is None else login,
            launch_worker=fake_launch,
        )
        return json.loads(raw)

    def test_full_binary_upload_over_2mib(self):
        src, data, digest = self.make_binary("payload.bin", 2 * 1024 * 1024 + 1379)
        dst = self.remote_data / "payload.bin"
        task_id, result = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(dst)}
        )
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(result["uploaded_bytes"], len(data))
        self.assertEqual(result["total_size"], len(data))
        self.assertEqual(result["percent"], 100.0)
        self.assertEqual(result["create_parents"], False)
        self.assertEqual(result["executable"], False)
        self.assertNotIn("pid_token", result)
        self.assertNotIn("launcher_token", result)
        self.assertNotIn("roots", result)
        self.assertNotIn("part_name", result)
        self.assertTrue(dst.exists())
        self.assertEqual(dst.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o644)
        self.assertFalse((self.remote_data / f".remote-ws-upload-{task_id}.part").exists())

        verbose = json.loads(
            self.uploads.upload_query({"action": "status", "task_id": task_id, "verbose": True})
        )
        for key in ("created_at", "updated_at", "verified_bytes", "part_name", "roots"):
            self.assertIn(key, verbose)
        self.assertEqual(verbose["part_name"], f".remote-ws-upload-{task_id}.part")

    def test_empty_file_upload(self):
        src, data, digest = self.make_binary("empty.bin", 0)
        dst = self.remote_data / "empty.bin"
        task_id, result = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(dst)}
        )
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(result["percent"], 100.0)
        self.assertEqual(dst.read_bytes(), data)
        self.assertFalse((self.remote_data / f".remote-ws-upload-{task_id}.part").exists())

    def test_create_parents_and_executable_mode(self):
        src, data, digest = self.make_binary("run.sh", 1024)
        dst = self.remote_code / "nested" / "sub" / "run.sh"
        _, fail = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(dst), "create_parents": False}
        )
        self.assertEqual(fail["state"], "interrupted")
        self.assertFalse(dst.exists())

        _, ok = self.start_and_run_worker(
            {
                "local_path": str(src),
                "remote_path": str(dst),
                "create_parents": True,
                "executable": True,
            }
        )
        self.assertEqual(ok["state"], "completed", ok)
        self.assertEqual(ok["sha256"], digest)
        self.assertEqual(ok["create_parents"], True)
        self.assertEqual(ok["executable"], True)
        self.assertEqual(dst.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o755)

    def test_existing_remote_target_rejected_precheck_and_race(self):
        src, data, _ = self.make_binary("src.bin", 64 * 1024)
        dst = self.remote_data / "existing.bin"
        dst.write_bytes(b"KEEP_EXISTING")

        task_id, pre = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(dst)}
        )
        self.assertEqual(pre["state"], "interrupted")
        self.assertIn("已存在", pre["message"])
        self.assertEqual(dst.read_bytes(), b"KEEP_EXISTING")
        self.assertFalse((self.remote_data / f".remote-ws-upload-{task_id}.part").exists())

        # Race: create target right before os.link executes on remote side.
        race_dst = self.remote_data / "raced.bin"
        race_source = self.upload_source.REMOTE_SOURCE.replace(
            "os.link(part_name, target_name,",
            "open(target_path, 'wb').write(b'RACE_WINNER'); os.link(part_name, target_name,",
        )
        self.assertIn("RACE_WINNER", race_source)
        _, race_res = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(race_dst)},
            command=_local_remote_cmd(race_source),
        )
        self.assertEqual(race_res["state"], "interrupted")
        self.assertIn("已存在", race_res["message"])
        self.assertEqual(race_dst.read_bytes(), b"RACE_WINNER")
        self.assertNotEqual(race_dst.read_bytes(), data)

    def test_remote_authoritative_resume_from_partial(self):
        src, data, digest = self.make_binary("model.bin", 1536 * 1024)
        dst = self.remote_data / "model.bin"
        task_id = uuid.uuid4().hex
        part_name = f".remote-ws-upload-{task_id}.part"
        part = self.remote_data / part_name
        part.write_bytes(data[: 512 * 1024])
        _, ident = self.upload_state.safe_local_source(str(src))
        self.upload_state.atomic_state(
            dict(
                task_id=task_id,
                server="alpha",
                local_path=str(src),
                remote_path=str(dst),
                roots=self.roots,
                create_parents=False,
                executable=False,
                part_name=part_name,
                resume=False,
                identity=ident,
                state="interrupted",
                phase="transferring",
                uploaded_bytes=0,  # Intentionally stale: remote .part is authoritative.
                verified_bytes=0,
                total_size=len(data),
                created_at=1.0,
                updated_at=2.0,
            )
        )
        result = self.resume_and_run_worker(task_id)
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(result["uploaded_bytes"], len(data))
        self.assertEqual(dst.read_bytes(), data)
        self.assertFalse(part.exists())

    def test_resume_when_remote_part_missing_restarts_from_zero(self):
        src, data, digest = self.make_binary("reupload.bin", 512 * 1024)
        dst = self.remote_data / "reupload.bin"
        task_id = uuid.uuid4().hex
        _, ident = self.upload_state.safe_local_source(str(src))
        self.upload_state.atomic_state(
            dict(
                task_id=task_id,
                server="alpha",
                local_path=str(src),
                remote_path=str(dst),
                roots=self.roots,
                create_parents=False,
                executable=False,
                part_name=f".remote-ws-upload-{task_id}.part",
                resume=False,
                identity=ident,
                state="cancelled",
                phase="transferring",
                uploaded_bytes=200000,
                verified_bytes=0,
                total_size=len(data),
                created_at=1.0,
                updated_at=2.0,
            )
        )
        result = self.resume_and_run_worker(task_id)
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(dst.read_bytes(), data)

    def test_corrupt_remote_part_mismatch_rejected_without_corrupting_part(self):
        src, data, _ = self.make_binary("corrupt.bin", 1536 * 1024)
        dst = self.remote_data / "corrupt.bin"
        task_id = uuid.uuid4().hex
        part_name = f".remote-ws-upload-{task_id}.part"
        part = self.remote_data / part_name
        prefix = bytearray(data[: 512 * 1024])
        prefix[100] ^= 0xFF
        part.write_bytes(prefix)
        _, ident = self.upload_state.safe_local_source(str(src))
        self.upload_state.atomic_state(
            dict(
                task_id=task_id,
                server="alpha",
                local_path=str(src),
                remote_path=str(dst),
                roots=self.roots,
                create_parents=False,
                executable=False,
                part_name=part_name,
                resume=False,
                identity=ident,
                state="interrupted",
                phase="transferring",
                uploaded_bytes=len(prefix),
                verified_bytes=0,
                total_size=len(data),
                created_at=1.0,
                updated_at=2.0,
            )
        )
        result = self.resume_and_run_worker(task_id)
        self.assertEqual(result["state"], "interrupted", result)
        self.assertIn("不一致", result["message"])
        self.assertFalse(dst.exists())
        # Crucial check: no JSON abort bytes leaked into the raw partial file.
        self.assertEqual(part.read_bytes(), bytes(prefix))

        # Full-size corrupt .part (remaining == 0): sends {"abort": true} and does not publish.
        full_bad = bytearray(data)
        full_bad[-1] ^= 0x01
        part.write_bytes(full_bad)
        res_full = self.resume_and_run_worker(task_id)
        self.assertEqual(res_full["state"], "interrupted", res_full)
        self.assertIn("不一致", res_full["message"])
        self.assertFalse(dst.exists())
        self.assertEqual(part.read_bytes(), bytes(full_bad))

    def test_local_source_changed_before_resume_and_mid_transfer(self):
        src, data, _ = self.make_binary("mutate.bin", 512 * 1024)
        dst = self.remote_data / "mutate.bin"
        task_id = uuid.uuid4().hex
        _, ident = self.upload_state.safe_local_source(str(src))
        self.upload_state.atomic_state(
            dict(
                task_id=task_id,
                server="alpha",
                local_path=str(src),
                remote_path=str(dst),
                roots=self.roots,
                create_parents=False,
                executable=False,
                part_name=f".remote-ws-upload-{task_id}.part",
                resume=False,
                identity=ident,
                state="cancelled",
                phase="transferring",
                uploaded_bytes=0,
                verified_bytes=0,
                total_size=len(data),
                created_at=1.0,
                updated_at=2.0,
            )
        )
        # Modify before resume -> rejected BEFORE login/worker launch.
        src.write_bytes(data + b"!")
        login_mock = mock.Mock()
        launch_mock = mock.Mock()
        with self.assertRaisesRegex(Exception, "变化"):
            self.uploads.upload_control(
                {"action": "resume", "task_id": task_id},
                login=login_mock,
                launch_worker=launch_mock,
            )
        login_mock.assert_not_called()
        launch_mock.assert_not_called()

        # Modify mid-transfer -> remote gets stable=False and refuses to publish.
        src2, data2, _ = self.make_binary("mutate_mid.bin", 512 * 1024)
        dst2 = self.remote_data / "mutate_mid.bin"
        mutating_source = self.upload_source.REMOTE_SOURCE.replace(
            "os.lseek(part_fd, remote_offset, os.SEEK_SET)",
            f"open({str(src2)!r}, 'ab').write(b'X'); os.lseek(part_fd, remote_offset, os.SEEK_SET)",
        )
        self.assertIn("ab", mutating_source)
        _, mid_res = self.start_and_run_worker(
            {"local_path": str(src2), "remote_path": str(dst2)},
            command=_local_remote_cmd(mutating_source),
        )
        self.assertEqual(mid_res["state"], "interrupted", mid_res)
        self.assertIn("变化", mid_res["message"])
        self.assertFalse(dst2.exists())

    def test_real_pidfd_cancel_preserves_part_and_resumes(self):
        if not hasattr(os, "pidfd_open") or not hasattr(signal := __import__("signal"), "pidfd_send_signal"):
            self.skipTest("pidfd unavailable")
        src, data, digest = self.make_binary("slow.bin", 1024 * 1024)
        dst = self.remote_data / "slow.bin"
        # Throttle remote reads to 64 KiB + 0.15s delay so worker stays in transferring long enough.
        slow_source = self.upload_source.REMOTE_SOURCE.replace(
            "import re, shutil",
            "import re, shutil, time",
        ).replace(
            "chunk = sys.stdin.buffer.read(min(1024 * 1024, left))",
            "time.sleep(0.15); chunk = sys.stdin.buffer.read(min(64 * 1024, left))",
        )
        self.assertIn("time.sleep(0.15)", slow_source)

        helper = textwrap.dedent(
            """
            import sys
            sys.path.insert(0, sys.argv[1])
            from remote_ws import upload_stream
            task_id = sys.argv[2]
            lock_fd = int(sys.argv[3])
            slow_source = sys.argv[4]
            upload_stream.worker(
                task_id,
                lock_fd,
                command=lambda _server: [sys.executable, "-S", "-B", "-c", slow_source],
            )
            """
        )
        task_holder = {}

        def spawn_detached(state, lock_fd):
            self.upload_state.atomic_state(state)
            proc = subprocess.Popen(
                [sys.executable, "-B", "-c", helper, str(MCP), state["task_id"], str(lock_fd), slow_source],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                pass_fds=(lock_fd,),
            )
            task_holder["proc"] = proc
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                cur = self.upload_state.load_state(state["task_id"])
                if cur.get("pid") == proc.pid:
                    return self.upload_state.report(cur)
                time.sleep(0.02)
            return self.upload_state.report(state)

        start_res = json.loads(
            self.uploads.upload_control(
                {"action": "start", "local_path": str(src), "remote_path": str(dst)},
                login=lambda _server: None,
                launch_worker=spawn_detached,
                resolve_roots=lambda context=None: self.roots,
            )
        )
        task_id = start_res["task_id"]
        part = self.remote_data / f".remote-ws-upload-{task_id}.part"
        proc = task_holder["proc"]
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cur = self.upload_state.load_state(task_id)
            if cur.get("phase") == "transferring" and part.exists() and part.stat().st_size > 0:
                break
            time.sleep(0.05)
        self.assertTrue(part.exists() and 0 < part.stat().st_size < len(data))

        cancelled = json.loads(self.uploads.upload_control({"action": "cancel", "task_id": task_id}))
        self.assertEqual(cancelled["state"], "cancelled", cancelled)
        proc.wait(timeout=5)
        self.assertFalse(dst.exists())
        saved_partial_size = part.stat().st_size
        self.assertTrue(0 < saved_partial_size < len(data))

        resumed = self.resume_and_run_worker(task_id)
        self.assertEqual(resumed["state"], "completed", resumed)
        self.assertEqual(resumed["sha256"], digest)
        self.assertEqual(dst.read_bytes(), data)
        self.assertFalse(part.exists())

        # Verify cancel refuses when pidfd APIs are absent (never falls back to numeric kill).
        fake_state = self.upload_state.load_state(task_id)
        fake_state.update(state="running", pid=os.getpid(), pid_token=self.upload_state.pid_identity(os.getpid()))
        self.upload_state.atomic_state(fake_state)
        with mock.patch.object(os, "pidfd_open", create=True), mock.patch.object(
            self.uploads.os, "pidfd_open", None
        ), mock.patch("os.kill") as kill_mock:
            delattr(self.uploads.os, "pidfd_open")
            with self.assertRaisesRegex(Exception, "pidfd"):
                self.uploads.upload_control({"action": "cancel", "task_id": task_id})
            kill_mock.assert_not_called()

    def test_local_security_denylist(self):
        ssh_dir = self.home_dir / ".ssh"
        ssh_dir.mkdir(mode=0o700)
        key = ssh_dir / "id_ed25519"
        key.write_text("SECRET", encoding="utf-8")
        key_link = self.local_dir / "key_link"
        key_link.symlink_to(key)

        conf = self.config_dir / "remote-ws.conf"
        conf_link = self.local_dir / "conf_link"
        conf_link.symlink_to(conf)

        fifo = self.local_dir / "pipe.fifo"
        os.mkfifo(fifo)

        for bad in (
            None,
            "",
            123,
            "bad\x00path",
            str(key),
            str(key_link),
            "~/.ssh/id_ed25519",
            str(conf),
            str(conf_link),
            "/proc/self/environ",
            "/sys/kernel/notes",
            "/dev/null",
            str(self.local_dir),
            str(fifo),
            str(self.local_dir / "missing.bin"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception):
                    self.upload_state.safe_local_source(bad)

        # Exact /etc/shadow & /etc/gshadow blocked even if symlinked.
        real_realpath = os.path.realpath
        dummy = str(self.local_dir / "dummy")
        for shadow in ("/etc/shadow", "/etc/gshadow"):
            with mock.patch(
                "os.path.realpath",
                side_effect=lambda p, strict=False, s=shadow: s if p == dummy else real_realpath(p, strict=strict),
            ):
                with self.assertRaisesRegex(Exception, "敏感系统文件"):
                    self.upload_state.safe_local_source(dummy)

        # Windows drive path conversion uses wslpath -u.
        good, _, _ = self.make_binary("win.bin", 16)
        fake_proc = mock.Mock(stdout=str(good) + "\n")
        with mock.patch("subprocess.run", return_value=fake_proc) as run_mock:
            resolved, ident = self.upload_state.safe_local_source(r"C:\Users\wjh\win.bin")
        self.assertEqual(resolved, good.resolve())
        self.assertEqual(ident["size"], 16)
        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args[0][0], ["wslpath", "-u", r"C:\Users\wjh\win.bin"])

    def test_remote_security_checks(self):
        src, data, _ = self.make_binary("sec.bin", 4096)

        def raw_remote(header):
            proc = subprocess.run(
                [sys.executable, "-S", "-B", "-c", self.upload_source.REMOTE_SOURCE],
                input=json.dumps(header).encode("utf-8") + b"\n",
                capture_output=True,
                timeout=10,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            return json.loads(proc.stdout.decode("utf-8").splitlines()[-1])

        outside = self.base / "outside"
        outside.mkdir()
        link = self.remote_data / "escape_dir"
        link.symlink_to(outside)

        base_header = dict(
            operation="upload",
            protocol=1,
            roots=self.roots,
            create_parents=False,
            executable=False,
            part_name=f".remote-ws-upload-{'b' * 32}.part",
            total_size=len(data),
            resume=False,
        )
        # Out of roots
        self.assertFalse(raw_remote({**base_header, "path": str(outside / "x")})["ok"])
        # Symlink escape in parent
        self.assertFalse(raw_remote({**base_header, "path": str(link / "x")})["ok"])
        # Root dir target
        self.assertFalse(raw_remote({**base_header, "path": str(self.remote_data)})["ok"])
        # Invalid part_name
        self.assertFalse(raw_remote({**base_header, "path": str(self.remote_data / "a"), "part_name": "../bad"})["ok"])
        # Negative total_size
        self.assertFalse(raw_remote({**base_header, "path": str(self.remote_data / "a"), "total_size": -1})["ok"])

        # Oversized remote .part rejected on resume.
        oversized_id = "c" * 32
        oversized_part = self.remote_data / f".remote-ws-upload-{oversized_id}.part"
        oversized_part.write_bytes(b"0" * (len(data) + 1))
        res_over = raw_remote(
            {
                **base_header,
                "path": str(self.remote_data / "over.bin"),
                "part_name": oversized_part.name,
                "resume": True,
            }
        )
        self.assertIn("大于", res_over["error"])

        # Multi-hardlink remote .part rejected on resume.
        link_id = "d" * 32
        hl_part = self.remote_data / f".remote-ws-upload-{link_id}.part"
        hl_part.write_bytes(b"1234")
        hl_alias = self.remote_data / "alias.bin"
        os.link(hl_part, hl_alias)
        res_hl = raw_remote(
            {
                **base_header,
                "path": str(self.remote_data / "hl.bin"),
                "part_name": hl_part.name,
                "resume": True,
            }
        )
        self.assertIn("硬链接", res_hl["error"])

        # Local upload_control also rejects root dir target before login.
        login_mock = mock.Mock()
        with self.assertRaisesRegex(Exception, "根目录"):
            self.uploads.upload_control(
                {"action": "start", "local_path": str(src), "remote_path": str(self.remote_data)},
                login=login_mock,
                resolve_roots=lambda context=None: self.roots,
            )
        login_mock.assert_not_called()

    def test_strict_arg_validation_and_prefix_id_rejection(self):
        src, _, _ = self.make_binary("arg.bin", 8)
        dst = str(self.remote_data / "arg.bin")
        full_id = "a" * 32
        login_mock = mock.Mock()
        launch_mock = mock.Mock()

        bad_controls = [
            "not-a-dict",
            {},
            {"action": "delete", "task_id": full_id},
            {"action": "start"},
            {"action": "start", "local_path": str(src)},
            {"action": "start", "remote_path": dst},
            {"action": "start", "local_path": str(src), "remote_path": dst, "extra": 1},
            {"action": "start", "local_path": str(src), "remote_path": dst, "task_id": full_id},
            {"action": "start", "local_path": str(src), "remote_path": dst, "server": None},
            {"action": "start", "local_path": str(src), "remote_path": dst, "server": ""},
            {"action": "start", "local_path": str(src), "remote_path": dst, "server": False},
            {"action": "start", "local_path": str(src), "remote_path": dst, "create_parents": 1},
            {"action": "start", "local_path": str(src), "remote_path": dst, "executable": "yes"},
            {"action": "cancel"},
            {"action": "cancel", "task_id": "a" * 8},
            {"action": "cancel", "task_id": "A" * 32},
            {"action": "cancel", "task_id": full_id, "local_path": str(src)},
            {"action": "resume"},
            {"action": "resume", "task_id": "a" * 16},
            {"action": "resume", "task_id": full_id, "executable": True},
        ]
        for bad in bad_controls:
            with self.subTest(control=bad):
                with self.assertRaises(Exception):
                    self.uploads.upload_control(bad, login=login_mock, launch_worker=launch_mock)
        login_mock.assert_not_called()
        launch_mock.assert_not_called()

        bad_queries = [
            "not-a-dict",
            {},
            {"action": 1},
            {"action": "bogus"},
            {"action": "list", "server": "alpha"},
            {"action": "list", "task_id": full_id},
            {"action": "list", "limit": True},
            {"action": "list", "limit": 0},
            {"action": "list", "offset": -1},
            {"action": "list", "state": "unknown"},
            {"action": "list", "verbose": "true"},
            {"action": "status"},
            {"action": "status", "task_id": "a" * 8},
            {"action": "status", "task_id": full_id, "verify_local": True},
            {"action": "status", "task_id": full_id, "wait_sec": 11},
            {"action": "status", "task_id": full_id, "wait_sec": False},
        ]
        for bad in bad_queries:
            with self.subTest(query=bad):
                with self.assertRaises(Exception):
                    self.uploads.upload_query(bad)

    def test_task_pool_isolation_and_concurrent_uuid_locks(self):
        src, _, _ = self.make_binary("pool.bin", 32)
        dst = self.remote_data / "pool.bin"
        task_a, res_a = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(dst)}
        )
        self.assertEqual(res_a["state"], "completed")

        # Pool A sees task_a, and also reports unreadable corrupted JSON entries.
        bad_id = "f" * 32
        (self.upload_state.jobs_dir() / f"{bad_id}.json").write_text("{broken", encoding="utf-8")
        listing_a = json.loads(self.uploads.upload_query({"action": "list", "limit": 10}))
        self.assertEqual(listing_a["total"], 1)
        self.assertEqual(listing_a["tasks"][0]["task_id"], task_a)
        self.assertEqual(listing_a["unreadable_task_ids"], [bad_id])

        # Pool B is completely isolated from Pool A.
        with mock.patch.dict(os.environ, {"REMOTE_WS_TASK": "upload-pool-b"}):
            listing_b = json.loads(self.uploads.upload_query({"action": "list"}))
            self.assertEqual(listing_b["total"], 0)
            self.assertEqual(listing_b["tasks"], [])
            with self.assertRaisesRegex(Exception, "找不到上传任务"):
                self.uploads.upload_query({"action": "status", "task_id": task_a})
            with self.assertRaisesRegex(Exception, "找不到上传任务"):
                self.uploads.upload_control({"action": "cancel", "task_id": task_a})

        # Concurrent UUID locks are independent; same UUID lock is exclusive.
        id1, id2 = "1" * 32, "2" * 32
        fd1 = self.upload_state.active_lock(id1)
        fd2 = self.upload_state.active_lock(id2)
        try:
            self.assertIsNotNone(fd1)
            self.assertIsNotNone(fd2)
            self.assertIsNone(self.upload_state.active_lock(id1))
        finally:
            os.close(fd1)
            os.close(fd2)

    def test_post_trailer_uncertainty_and_timeout_honesty(self):
        src, data, _ = self.make_binary("uncertain.bin", 32 * 1024)

        # 1. Remote returns ok=False with uncertain=True after trailer.
        uncertain_src = self.upload_source.REMOTE_SOURCE.replace(
            "os.fsync(parent_fd)",
            "os.fsync(parent_fd); raise ValueError('fsync after link failed')",
        )
        self.assertIn("fsync after link failed", uncertain_src)
        _, res_uncertain = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(self.remote_data / "unc1.bin")},
            command=_local_remote_cmd(uncertain_src),
        )
        self.assertEqual(res_uncertain["state"], "interrupted", res_uncertain)
        self.assertIn("fsync after link failed", res_uncertain["message"])
        self.assertIn("可能已发布", res_uncertain["message"])
        self.assertIn('file_query(action="list")', res_uncertain["message"])

        # 2. Remote drops stdout (EOF) right after receiving trailer.
        eof_after_trailer_src = self.upload_source.REMOTE_SOURCE.replace(
            "os.link(part_name, target_name,",
            "sys.exit(0); os.link(part_name, target_name,",
        )
        self.assertIn("sys.exit(0); os.link", eof_after_trailer_src)
        _, res_eof = self.start_and_run_worker(
            {"local_path": str(src), "remote_path": str(self.remote_data / "unc2.bin")},
            command=_local_remote_cmd(eof_after_trailer_src),
        )
        self.assertEqual(res_eof["state"], "interrupted", res_eof)
        self.assertIn("目标可能已发布", res_eof["message"])
        self.assertIn('file_query(action="list")', res_eof["message"])
        self.assertNotIn("可手动续传", res_eof["message"])

        # 3. Remote reports published=True, then child.wait raises TimeoutExpired.
        real_popen = subprocess.Popen

        class SlowExitPopen:
            def __init__(self, *args, **kwargs):
                self._proc = real_popen(*args, **kwargs)
                self.stdin = self._proc.stdin
                self.stdout = self._proc.stdout
                self.stderr = self._proc.stderr

            def wait(self, timeout=None):
                if timeout == 15:
                    raise subprocess.TimeoutExpired(self._proc.args, timeout)
                return self._proc.wait(timeout=timeout)

            def poll(self):
                return self._proc.poll()

            def terminate(self):
                return self._proc.terminate()

            def kill(self):
                return self._proc.kill()

        with mock.patch.object(self.upload_stream.subprocess, "Popen", SlowExitPopen):
            _, res_timeout = self.start_and_run_worker(
                {"local_path": str(src), "remote_path": str(self.remote_data / "unc3.bin")},
            )
        self.assertEqual(res_timeout["state"], "interrupted", res_timeout)
        self.assertIn("远端已报告发布成功", res_timeout["message"])
        self.assertIn('file_query(action="list")', res_timeout["message"])
        self.assertTrue((self.remote_data / "unc3.bin").exists())
        self.assertEqual((self.remote_data / "unc3.bin").read_bytes(), data)

    def test_resume_missing_part_failure_does_not_leave_empty_part(self):
        # Missing .part on resume + immediate EOF (0 bytes written) -> clean up empty .part.
        part_id = "e" * 32
        part_name = f".remote-ws-upload-{part_id}.part"
        part = self.remote_data / part_name
        header = dict(
            operation="upload",
            protocol=1,
            path=str(self.remote_data / "missing_part.bin"),
            roots=self.roots,
            create_parents=False,
            executable=False,
            part_name=part_name,
            total_size=1024,
            resume=True,
        )
        proc = subprocess.run(
            [sys.executable, "-S", "-B", "-c", self.upload_source.REMOTE_SOURCE],
            input=json.dumps(header).encode("utf-8") + b"\n",
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(part.exists(), "stray empty .part should be unlinked on 0-byte failure")

        # Existing non-empty .part on resume + immediate EOF -> preserve .part intact.
        part.write_bytes(b"KEEP")
        proc2 = subprocess.run(
            [sys.executable, "-S", "-B", "-c", self.upload_source.REMOTE_SOURCE],
            input=json.dumps(header).encode("utf-8") + b"\n",
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(proc2.returncode, 0)
        self.assertTrue(part.exists())
        self.assertEqual(part.read_bytes(), b"KEEP")

        # Existing 0-byte .part on resume + immediate EOF -> preserve existing .part too.
        part.write_bytes(b"")
        proc3 = subprocess.run(
            [sys.executable, "-S", "-B", "-c", self.upload_source.REMOTE_SOURCE],
            input=json.dumps(header).encode("utf-8") + b"\n",
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(proc3.returncode, 0)
        self.assertTrue(part.exists())

    def test_upload_worker_entry_module(self):
        with mock.patch.object(sys, "argv", ["upload_worker.py", "a" * 32, "99"]), mock.patch.object(
            self.upload_stream, "worker"
        ) as worker_mock:
            runpy.run_path(str(MCP / "upload_worker.py"), run_name="__main__")
        worker_mock.assert_called_once_with("a" * 32, 99)

    def test_user_visible_contract_for_new_modules(self):
        contract = importlib.import_module("tests.test_user_visible_contract")
        import ast

        targets = [
            MCP / "upload_worker.py",
            MCP / "remote_ws" / "upload_state.py",
            MCP / "remote_ws" / "upload_stream.py",
            MCP / "remote_ws" / "uploads.py",
            MCP / "remote_ws" / "sources" / "upload.py",
        ]
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(
                        contract.REMOVED_HINT.search(node.value),
                        f"{path}:{node.lineno}: {node.value}",
                    )


if __name__ == "__main__":
    unittest.main()
