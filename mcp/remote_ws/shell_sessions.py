"""Pure-stdlib persistent local PTY session engine for remote interactive shells.

Zero threads, file descriptors, or processes are created at import time. A
single daemon reaper thread starts lazily when the first session opens and
exits once all sessions are closed or reaped.
"""
import atexit
import codecs
import collections
import errno
import fcntl
import os
import pty
import re
import secrets
import select
import selectors
import signal
import struct
import subprocess
import termios
import threading
import time

from remote_ws.validation import ToolError

SESSION_ID_RE = re.compile(r"^sh_[0-9a-f]{8}$")

MAX_SESSIONS = 8
MAX_PER_SERVER = 4
IDLE_TIMEOUT_SEC = 600.0

_MIN_MAX_SESSIONS = 1
_MAX_MAX_SESSIONS = 32
_MIN_IDLE_TIMEOUT_SEC = 60.0
_MAX_IDLE_TIMEOUT_SEC = 3600.0

MAX_KEYS_PER_CALL = 32
MAX_EXPECT_LEN = 256
MAX_BUFFER_CHARS = 1024 * 1024
MAX_ESC_CARRY = 256
MAX_EXPECT_WINDOW = 65536
_READ_CHUNK_BYTES = 16384
_PROMPT_TAIL_CHARS = 512

MIN_COLS, MAX_COLS = 20, 500
MIN_ROWS, MAX_ROWS = 5, 200
DEFAULT_COLS, DEFAULT_ROWS = 160, 48
MIN_WAIT_MS, MAX_WAIT_MS = 0, 30000
MIN_IDLE_MS, MAX_IDLE_MS = 0, 5000
DEFAULT_MAX_CHARS = 4000
MIN_MAX_CHARS, MAX_MAX_CHARS = 1, 20000

_PASSWORD_PROMPT_RE = re.compile(
    r"(?i)(?:^|[\r\n])\s*(?:\[sudo\]\s*)?(?:[^\s:]{1,64}'s\s+)?"
    r"(?:(?:enter\s+)?(?:password|passphrase|pin)|verification\s+code)"
    r"(?:\s+for\s+[^\r\n:]{1,64})?\s*:\s*$"
)
_PASSWORD_WARNING = (
    "检测到密码/验证提示：请勿索要或输入密码；用 keys:[\"ctrl-c\"] 取消，或由用户在独立终端执行。"
)

_KEY_TABLE = {
    "enter": b"\r",
    "cr": b"\r",
    "tab": b"\t",
    "esc": b"\x1b",
    "backspace": b"\x7f",
    "bs": b"\x7f",
    "delete": b"\x1b[3~",
    "del": b"\x1b[3~",
    "up": b"\x1b[A",
    "down": b"\x1b[B",
    "right": b"\x1b[C",
    "left": b"\x1b[D",
    "home": b"\x1b[H",
    "end": b"\x1b[F",
    "pgup": b"\x1b[5~",
    "pgdn": b"\x1b[6~",
    "space": b" ",
    "f1": b"\x1bOP",
    "f2": b"\x1bOQ",
    "f3": b"\x1bOR",
    "f4": b"\x1bOS",
    "f5": b"\x1b[15~",
    "f6": b"\x1b[17~",
    "f7": b"\x1b[18~",
    "f8": b"\x1b[19~",
    "f9": b"\x1b[20~",
    "f10": b"\x1b[21~",
    "f11": b"\x1b[23~",
    "f12": b"\x1b[24~",
}
for _idx in range(26):
    _ch = chr(ord("a") + _idx)
    _ctrl_byte = bytes([_idx + 1])
    _KEY_TABLE[f"ctrl-{_ch}"] = _ctrl_byte
    _KEY_TABLE[f"c-{_ch}"] = _ctrl_byte

_REGISTRY_LOCK = threading.Lock()
_SESSIONS = {}
_REAPER_THREAD = None
_REAPER_STOP = None
_ATEXIT_REGISTERED = False


def _max_sessions_limit():
    raw = os.environ.get("REMOTE_WS_SHELL_MAX_SESSIONS", "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = MAX_SESSIONS
    else:
        value = MAX_SESSIONS
    return max(_MIN_MAX_SESSIONS, min(_MAX_MAX_SESSIONS, value))


def _idle_timeout_sec():
    raw = os.environ.get("REMOTE_WS_SHELL_IDLE_SEC", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = IDLE_TIMEOUT_SEC
        if not (value > 0.0) or value == float("inf"):
            value = IDLE_TIMEOUT_SEC
    else:
        value = IDLE_TIMEOUT_SEC
    return max(_MIN_IDLE_TIMEOUT_SEC, min(_MAX_IDLE_TIMEOUT_SEC, value))


def _validate_int(name, value, low, high):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} 必须是整数")
    if value < low or value > high:
        raise ToolError(f"{name} 必须在 {low}..{high} 范围内，收到 {value}")
    return value


def _validate_session_id(session_id):
    if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
        raise ToolError(f"无效的 session_id: {session_id!r}（格式应为 sh_ 加 8 位小写十六进制）")
    return session_id


def _parse_brace_quantifier(pattern, pos):
    """Parse {m}, {m,}, or {m,n} at pos. Returns (end_pos, is_repeating, is_optional) or None."""
    n = len(pattern)
    j = pos + 1
    if j >= n or not pattern[j].isdigit():
        return None
    while j < n and pattern[j].isdigit():
        j += 1
    min_val = int(pattern[pos + 1:j])
    if j < n and pattern[j] == "}":
        return j + 1, min_val > 1, min_val == 0
    if j < n and pattern[j] == ",":
        k = j + 1
        while k < n and pattern[k].isdigit():
            k += 1
        if k < n and pattern[k] == "}":
            max_str = pattern[j + 1:k]
            if not max_str:
                return k + 1, True, min_val == 0
            return k + 1, int(max_str) > 1, min_val == 0
    return None


def _has_redos_risk(pattern):
    """Reject nested repeating/optional quantifiers, repeated backrefs, and ambiguous alternations."""
    # Each frame tracks one open group: inner repeating quantifier, inner optional/nullable
    # quantifier (for attacks like (a?){25}a{25}), top-level alternation, and literal branches.
    frames = [{"has_quant": False, "has_opt": False, "has_alt": False, "has_wild": False, "branches": [], "cur": []}]
    i = 0
    n = len(pattern)
    in_class = False
    class_start = False

    def _consume_quantifier(idx):
        if idx >= n:
            return idx, False, False
        ch = pattern[idx]
        if ch == "+":
            idx += 1
            if idx < n and pattern[idx] in "?+":
                idx += 1
            return idx, True, False
        if ch == "*":
            idx += 1
            if idx < n and pattern[idx] in "?+":
                idx += 1
            return idx, True, True
        if ch == "?":
            idx += 1
            if idx < n and pattern[idx] in "?+":
                idx += 1
            return idx, False, True
        if ch == "{":
            parsed = _parse_brace_quantifier(pattern, idx)
            if parsed is not None:
                end_idx, repeating, optional = parsed
                if end_idx < n and pattern[end_idx] in "?+":
                    end_idx += 1
                return end_idx, repeating, optional
        return idx, False, False

    def _ambiguous_alt(branches, has_wild):
        if has_wild:
            return True
        if len(branches) < 2:
            return False
        for a_idx in range(len(branches)):
            ba = branches[a_idx]
            if ba == "":
                return True
            for b_idx in range(a_idx + 1, len(branches)):
                bb = branches[b_idx]
                if bb == "" or ba.startswith(bb) or bb.startswith(ba):
                    return True
        return False

    while i < n:
        ch = pattern[i]
        if in_class:
            if ch == "\\":
                i += 2
                continue
            if ch == "]" and not class_start:
                in_class = False
                end_i, repeating, optional = _consume_quantifier(i + 1)
                if repeating:
                    frames[-1]["has_quant"] = True
                if optional:
                    frames[-1]["has_opt"] = True
                frames[-1]["has_wild"] = True
                i = end_i
                continue
            class_start = False
            i += 1
            continue

        if ch == "\\":
            is_backref = False
            if i + 1 < n and pattern[i + 1] in "dDsSwW":
                frames[-1]["has_wild"] = True
            elif i + 1 < n and pattern[i + 1].isdigit():
                is_backref = True
                frames[-1]["has_wild"] = True
                frames[-1]["has_quant"] = True
            elif i + 1 < n:
                frames[-1]["cur"].append(pattern[i + 1])
            i += 2
            end_i, repeating, optional = _consume_quantifier(i)
            if is_backref and repeating:
                return True
            if repeating:
                frames[-1]["has_quant"] = True
            if optional:
                frames[-1]["has_opt"] = True
            i = end_i
            continue

        if ch == "[":
            in_class = True
            class_start = True
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            continue

        if ch == "(":
            frames.append({"has_quant": False, "has_opt": False, "has_alt": False, "has_wild": False, "branches": [], "cur": []})
            i += 1
            if i < n and pattern[i] == "?":
                if pattern[i:i + 3] in ("?<=", "?<!"):
                    i += 3
                elif i + 1 < n and pattern[i + 1] == "P" and i + 2 < n and pattern[i + 2] == "<":
                    close = pattern.find(">", i + 3)
                    i = close + 1 if close != -1 else n
                elif i + 1 < n and pattern[i + 1] == "P" and i + 2 < n and pattern[i + 2] == "=":
                    close = pattern.find(")", i + 3)
                    frames.pop()
                    if close == -1:
                        i = n
                        continue
                    end_i, repeating, optional = _consume_quantifier(close + 1)
                    if repeating:
                        return True
                    frames[-1]["has_wild"] = True
                    frames[-1]["has_quant"] = True
                    if optional:
                        frames[-1]["has_opt"] = True
                    i = end_i
                elif i + 1 < n and pattern[i + 1] == "#":
                    close = pattern.find(")", i + 2)
                    frames.pop()
                    i = close + 1 if close != -1 else n
                elif i + 1 < n and pattern[i + 1] in ":!=":
                    i += 2
                else:
                    # Inline flags like (?i) or (?ms): skip until ')' or ':'.
                    j = i + 1
                    while j < n and pattern[j] not in "):":
                        j += 1
                    if j < n and pattern[j] == ":":
                        i = j + 1
                    elif j < n and pattern[j] == ")":
                        frames.pop()
                        i = j + 1
            continue

        if ch == "|":
            top = frames[-1]
            top["has_alt"] = True
            top["branches"].append("".join(top["cur"]))
            top["cur"] = []
            i += 1
            continue

        if ch == ")":
            if len(frames) == 1:
                i += 1
                continue
            closed = frames.pop()
            closed["branches"].append("".join(closed["cur"]))
            end_i, repeating, optional = _consume_quantifier(i + 1)
            if repeating and (
                closed["has_quant"]
                or closed["has_opt"]
                or (closed["has_alt"] and _ambiguous_alt(closed["branches"], closed["has_wild"]))
            ):
                return True
            parent = frames[-1]
            if repeating or closed["has_quant"]:
                parent["has_quant"] = True
            if optional or closed["has_opt"]:
                parent["has_opt"] = True
            if closed["has_wild"] or closed["has_alt"]:
                parent["has_wild"] = True
            i = end_i
            continue

        if ch == ".":
            frames[-1]["has_wild"] = True
            end_i, repeating, optional = _consume_quantifier(i + 1)
            if repeating:
                frames[-1]["has_quant"] = True
            if optional:
                frames[-1]["has_opt"] = True
            i = end_i
            continue

        if ch in "+*{?":
            end_i, repeating, optional = _consume_quantifier(i)
            if repeating:
                frames[-1]["has_quant"] = True
            if optional:
                frames[-1]["has_opt"] = True
            if end_i == i:
                i += 1
            else:
                i = end_i
            continue

        frames[-1]["cur"].append(ch)
        i += 1

    return False


def _compile_expect(expect):
    if expect is None:
        return None
    if not isinstance(expect, str):
        raise ToolError("expect 必须是字符串")
    if not expect:
        raise ToolError("expect 不能为空字符串")
    if len(expect) > MAX_EXPECT_LEN:
        raise ToolError(f"expect 长度不能超过 {MAX_EXPECT_LEN} 字符")
    if _has_redos_risk(expect):
        raise ToolError("expect 正则存在嵌套量词或高回溯风险，请简化表达式")
    try:
        return re.compile(expect)
    except re.error as error:
        raise ToolError(f"expect 正则无效: {error}") from error


def encode_keys(keys):
    """Encode named interactive keys into raw terminal byte sequences."""
    if not isinstance(keys, list) or not keys:
        raise ToolError("keys 必须是非空字符串列表")
    if len(keys) > MAX_KEYS_PER_CALL:
        raise ToolError(f"单次 keys 数量不能超过 {MAX_KEYS_PER_CALL}")
    out = bytearray()
    for item in keys:
        if not isinstance(item, str) or not item:
            raise ToolError(f"无效的按键项: {item!r}")
        seq = _KEY_TABLE.get(item.lower())
        if seq is None:
            raise ToolError(f"不支持的按键: {item!r}")
        out.extend(seq)
    return bytes(out)


def _fold_carriage_returns(text):
    """Collapse progress-bar overwrites separated by bare CR while preserving CRLF."""
    if "\r" not in text:
        return text
    lines = text.split("\n")
    folded = []
    last = len(lines) - 1
    for idx, line in enumerate(lines):
        cr_eol = idx < last and line.endswith("\r")
        body = line[:-1] if cr_eol else line
        if "\r" in body:
            parts = [part for part in body.split("\r") if part]
            body = parts[-1] if parts else ""
        folded.append(body + ("\r" if cr_eol else ""))
    return "\n".join(folded)


def _clean_controls(text):
    """Apply backspace collapse and bare-CR progress-bar folding in linear time."""
    if "\x08" in text:
        buf = []
        for ch in text:
            if ch == "\x08":
                if buf and buf[-1] not in ("\n", "\r"):
                    buf.pop()
            else:
                buf.append(ch)
        text = "".join(buf)
    if "\r" in text:
        text = _fold_carriage_returns(text)
    return text


class _AnsiStreamCleaner:
    """Linear-time streaming ANSI/OSC/DCS/PM/APC/SOS stripper with bounded carry."""

    _GROUND = 0
    _ESC = 1
    _CSI = 2
    _STR_BEL = 3   # OSC: ends with BEL (\x07) or ST (\x1b\\)
    _STR_ST = 4    # DCS/PM/APC/SOS: ends with ST (\x1b\\)
    _STR_ESC = 5   # Saw ESC inside OSC/DCS/PM/APC/SOS
    _CHARSET = 6   # ESC ( / ) / * / + <final>

    def __init__(self, max_carry=MAX_ESC_CARRY):
        self._max_carry = max_carry
        self._state = self._GROUND
        self._esc_buf = []
        self._prev_str_state = self._STR_BEL
        self.alt_screen = False

    def _reset(self):
        self._state = self._GROUND
        self._esc_buf.clear()

    def _append_carry(self, ch):
        self._esc_buf.append(ch)
        if len(self._esc_buf) >= self._max_carry:
            self._reset()
            return False
        return True

    def _handle_csi_final(self, final):
        if final in ("h", "l"):
            seq = "".join(self._esc_buf)
            # CSI carry holds "\x1b[" + params/intermediates.
            if seq.startswith("\x1b[?"):
                params = seq[3:].split(";")
                if any(p in ("1049", "1047", "47") for p in params):
                    self.alt_screen = final == "h"
        self._reset()

    def _handle_esc_byte(self, ch):
        if ch == "[":
            self._state = self._CSI
            self._append_carry(ch)
        elif ch == "]":
            self._state = self._STR_BEL
            self._append_carry(ch)
        elif ch in "P^_X":
            self._state = self._STR_ST
            self._append_carry(ch)
        elif ch in "()*+":
            self._state = self._CHARSET
            self._append_carry(ch)
        elif 0x40 <= ord(ch) <= 0x5F:
            # 2-char Fe escape sequence.
            self._reset()
        else:
            # Unknown/malformed ESC sequence; drop ESC and stop stalling.
            self._reset()

    def feed(self, text):
        if not text:
            return ""
        if self._state == self._GROUND and "\x1b" not in text and "\x07" not in text and "\x00" not in text:
            return text
        out = []
        i = 0
        n = len(text)
        while i < n:
            state = self._state
            if state == self._GROUND:
                esc = text.find("\x1b", i)
                if esc == -1:
                    chunk = text[i:]
                    if "\x07" in chunk or "\x00" in chunk:
                        chunk = chunk.replace("\x07", "").replace("\x00", "")
                    out.append(chunk)
                    break
                if esc > i:
                    chunk = text[i:esc]
                    if "\x07" in chunk or "\x00" in chunk:
                        chunk = chunk.replace("\x07", "").replace("\x00", "")
                    out.append(chunk)
                self._state = self._ESC
                self._esc_buf.clear()
                self._esc_buf.append("\x1b")
                i = esc + 1
                continue

            ch = text[i]
            if state == self._ESC:
                self._handle_esc_byte(ch)
                i += 1
            elif state == self._CSI:
                code = ord(ch)
                if 0x40 <= code <= 0x7E:
                    self._handle_csi_final(ch)
                    i += 1
                elif 0x20 <= code <= 0x3F:
                    self._append_carry(ch)
                    i += 1
                else:
                    # Aborted CSI: reset and re-process current char in GROUND.
                    self._reset()
            elif state == self._STR_BEL:
                bel = text.find("\x07", i)
                esc = text.find("\x1b", i)
                stop = n
                hit = None
                if bel != -1 and (esc == -1 or bel < esc):
                    stop = bel
                    hit = "bel"
                elif esc != -1:
                    stop = esc
                    hit = "esc"
                span = stop - i
                if len(self._esc_buf) + span >= self._max_carry:
                    # Cap carry buffer so unterminated OSC never stalls output.
                    advance = max(1, self._max_carry - len(self._esc_buf))
                    self._reset()
                    i += advance
                    continue
                if hit == "bel":
                    self._reset()
                    i = stop + 1
                elif hit == "esc":
                    self._esc_buf.extend(text[i:stop + 1])
                    self._prev_str_state = self._STR_BEL
                    self._state = self._STR_ESC
                    i = stop + 1
                else:
                    self._esc_buf.extend(text[i:])
                    i = n
            elif state == self._STR_ST:
                esc = text.find("\x1b", i)
                stop = esc if esc != -1 else n
                span = stop - i
                if len(self._esc_buf) + span >= self._max_carry:
                    advance = max(1, self._max_carry - len(self._esc_buf))
                    self._reset()
                    i += advance
                    continue
                if esc != -1:
                    self._esc_buf.extend(text[i:esc + 1])
                    self._prev_str_state = self._STR_ST
                    self._state = self._STR_ESC
                    i = esc + 1
                else:
                    self._esc_buf.extend(text[i:])
                    i = n
            elif state == self._STR_ESC:
                if ch == "\\":
                    self._reset()
                    i += 1
                elif ch == "\x1b":
                    if not self._append_carry(ch):
                        pass
                    i += 1
                else:
                    # Previous ESC aborted the string and began a new escape sequence.
                    self._esc_buf.clear()
                    self._esc_buf.append("\x1b")
                    self._state = self._ESC
                    self._handle_esc_byte(ch)
                    i += 1
            elif state == self._CHARSET:
                self._reset()
                i += 1
        return "".join(out)


class _ChunkRing:
    """Monotonic character-offset ring buffer storing (start, end, text) chunks."""

    def __init__(self, max_chars=MAX_BUFFER_CHARS):
        self._max_chars = max_chars
        self._chunks = collections.deque()
        self._start_cursor = 0
        self._end_cursor = 0
        self._dropped_chars = 0
        self._total_chars = 0

    @property
    def start_cursor(self):
        return self._start_cursor

    @property
    def end_cursor(self):
        return self._end_cursor

    @property
    def dropped_chars(self):
        return self._dropped_chars

    def append(self, text):
        if not text:
            return
        n = len(text)
        start = self._end_cursor
        end = start + n
        self._chunks.append((start, end, text))
        self._end_cursor = end
        self._total_chars += n
        if self._total_chars > self._max_chars:
            excess = self._total_chars - self._max_chars
            while excess > 0 and self._chunks:
                cs, ce, ct = self._chunks[0]
                clen = ce - cs
                if clen <= excess:
                    self._chunks.popleft()
                    excess -= clen
                    self._total_chars -= clen
                    self._start_cursor = ce
                    self._dropped_chars += clen
                else:
                    self._chunks[0] = (cs + excess, ce, ct[excess:])
                    self._total_chars -= excess
                    self._start_cursor = cs + excess
                    self._dropped_chars += excess
                    excess = 0

    def slice(self, start, max_chars):
        eff_start = max(start, self._start_cursor)
        if eff_start >= self._end_cursor:
            return "", self._end_cursor, False, self._start_cursor, self._dropped_chars
        target_end = min(self._end_cursor, eff_start + max_chars)
        parts = []
        for cs, ce, ct in self._chunks:
            if ce <= eff_start:
                continue
            if cs >= target_end:
                break
            lo = max(0, eff_start - cs)
            hi = min(ce - cs, target_end - cs)
            parts.append(ct[lo:hi])
        has_more = target_end < self._end_cursor
        return "".join(parts), target_end, has_more, self._start_cursor, self._dropped_chars

    def tail(self, max_chars):
        start = max(self._start_cursor, self._end_cursor - max_chars)
        text, next_cursor, has_more, buf_start, dropped = self.slice(start, max_chars)
        return text, start, next_cursor, has_more, buf_start, dropped

    def range_text(self, start, end):
        eff_start = max(start, self._start_cursor)
        eff_end = min(end, self._end_cursor)
        if eff_start >= eff_end:
            return ""
        parts = []
        for cs, ce, ct in self._chunks:
            if ce <= eff_start:
                continue
            if cs >= eff_end:
                break
            lo = max(0, eff_start - cs)
            hi = min(ce - cs, eff_end - cs)
            parts.append(ct[lo:hi])
        return "".join(parts)


class _Session:
    def __init__(self, session_id, server, proc, master_fd, *, cols, rows, cwd, conda_env, context):
        now_wall = time.time()
        now_mono = time.monotonic()
        self.session_id = session_id
        self.server = server
        self.proc = proc
        self.master_fd = master_fd
        self.cols = cols
        self.rows = rows
        self.cwd = cwd
        self.conda_env = conda_env
        self.context = dict(context) if isinstance(context, dict) else context
        self.created_at = round(now_wall, 3)
        self.last_activity_at = round(now_wall, 3)
        self.last_activity_mono = now_mono
        self.last_output_mono = now_mono

        self.io_lock = threading.Lock()
        self.cond = threading.Condition(threading.Lock())
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.cleaner = _AnsiStreamCleaner()
        self.raw_ring = _ChunkRing(MAX_BUFFER_CHARS)
        self.clean_ring = _ChunkRing(MAX_BUFFER_CHARS)
        self.last_delivered_clean = 0
        self.last_delivered_raw = 0
        self.password_prompt = False
        self.state = "running"
        self.exit_code = None
        self.closing = False
        self.reader = None

    def start_reader(self):
        thread = threading.Thread(
            target=self._reader_loop,
            name=f"remote-ws-pty-{self.session_id}",
            daemon=True,
        )
        self.reader = thread
        thread.start()

    def _touch_locked(self):
        self.last_activity_mono = time.monotonic()
        self.last_activity_at = round(time.time(), 3)

    def _ingest_bytes(self, data, final=False):
        decoded = self.decoder.decode(data, final=final)
        if not decoded:
            return
        with self.cond:
            self.raw_ring.append(decoded)
            cleaned = self.cleaner.feed(decoded)
            if cleaned:
                self.clean_ring.append(cleaned)
                self.last_output_mono = time.monotonic()
                tail_start = max(self.clean_ring.start_cursor, self.clean_ring.end_cursor - _PROMPT_TAIL_CHARS)
                tail_text = _clean_controls(self.clean_ring.range_text(tail_start, self.clean_ring.end_cursor))
                self.password_prompt = bool(_PASSWORD_PROMPT_RE.search(tail_text))
            self._touch_locked()
            self.cond.notify_all()

    def _close_master_fd(self):
        with self.io_lock:
            fd = self.master_fd
            self.master_fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _reader_loop(self):
        with self.io_lock:
            fd = self.master_fd
        if fd is not None:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(fd, selectors.EVENT_READ)
                    while not self.closing:
                        events = selector.select(timeout=0.1)
                        if not events:
                            continue
                        eof = False
                        while not self.closing:
                            try:
                                chunk = os.read(fd, _READ_CHUNK_BYTES)
                            except BlockingIOError:
                                break
                            except OSError as error:
                                if error.errno in (errno.EIO, errno.EBADF):
                                    eof = True
                                    break
                                if error.errno == errno.EINTR:
                                    continue
                                eof = True
                                break
                            if not chunk:
                                eof = True
                                break
                            self._ingest_bytes(chunk, final=False)
                        if eof:
                            break
            except (OSError, ValueError):
                pass
        try:
            self._ingest_bytes(b"", final=True)
        except Exception:  # noqa: BLE001
            pass
        if not self.closing:
            self._close_master_fd()
            try:
                rc = self.proc.wait()
            except Exception:  # noqa: BLE001
                rc = self.proc.poll()
            with self.cond:
                self.exit_code = rc
                if self.state == "running":
                    self.state = "exited"
                self.cond.notify_all()

    def meta(self, *, include_context=False):
        with self.cond:
            data = {
                "session_id": self.session_id,
                "server": self.server,
                "cwd": self.cwd,
                "conda_env": self.conda_env,
                "password_prompt": self.password_prompt,
                "state": self.state,
                "cols": self.cols,
                "rows": self.rows,
                "created_at": self.created_at,
                "last_activity_at": self.last_activity_at,
                "exit_code": self.exit_code,
            }
            if include_context:
                data["context"] = dict(self.context) if isinstance(self.context, dict) else self.context
            else:
                data["alt_screen"] = self.cleaner.alt_screen
                data["buffer_start_cursor"] = self.clean_ring.start_cursor
                data["next_cursor"] = self.clean_ring.end_cursor
                data["dropped_chars"] = self.clean_ring.dropped_chars
            return data

    def write_bytes(self, payload, timeout_sec):
        deadline = time.monotonic() + max(2.0, timeout_sec)
        view = memoryview(payload)
        sent = 0
        while sent < len(view):
            if self.closing:
                raise ToolError(f"会话 {self.session_id} 正在关闭，无法写入")
            with self.io_lock:
                fd = self.master_fd
                if fd is None:
                    raise ToolError(f"会话 {self.session_id} 已退出或关闭，无法写入")
                try:
                    written = os.write(fd, view[sent:])
                except BlockingIOError:
                    written = 0
                except OSError as error:
                    if error.errno == errno.EINTR:
                        continue
                    raise ToolError(f"写入会话 {self.session_id} 失败: {error}") from error
            if written > 0:
                sent += written
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ToolError(f"写入会话 {self.session_id} 超时")
            try:
                _, writable, _ = select.select([], [fd], [], min(0.1, remaining))
            except (OSError, ValueError) as error:
                raise ToolError(f"会话 {self.session_id} 已不可写") from error
            if not writable:
                continue

    def _check_expect_locked(self, expect_re, start_cursor):
        win_start = max(start_cursor, self.clean_ring.start_cursor,
                        self.clean_ring.end_cursor - MAX_EXPECT_WINDOW)
        delta = self.clean_ring.range_text(win_start, self.clean_ring.end_cursor)
        if not delta:
            return False
        return expect_re.search(_clean_controls(delta)) is not None

    def wait_and_read(self, *, wait_start_cursor, expect_start_cursor, read_start, max_chars,
                      tail, raw, wait_ms, idle_ms, expect_re, update_delivered,
                      include_dims=False):
        matched = False if expect_re is not None else None
        with self.cond:
            self._touch_locked()
            wait_ring = self.raw_ring if raw else self.clean_ring
            if wait_ms > 0:
                deadline = time.monotonic() + (wait_ms / 1000.0)
                last_checked_end = -1
                while True:
                    cur_clean_end = self.clean_ring.end_cursor
                    if expect_re is not None and cur_clean_end != last_checked_end:
                        last_checked_end = cur_clean_end
                        if self._check_expect_locked(expect_re, expect_start_cursor):
                            matched = True
                            break
                    if self.state != "running":
                        break
                    now = time.monotonic()
                    if now >= deadline:
                        break
                    timeout = deadline - now
                    has_new_data = wait_ring.end_cursor > wait_start_cursor
                    if expect_re is None and idle_ms > 0 and has_new_data:
                        idle_deadline = self.last_output_mono + (idle_ms / 1000.0)
                        if now >= idle_deadline:
                            break
                        timeout = min(timeout, idle_deadline - now)
                    self.cond.wait(timeout=max(0.0, timeout))
                if expect_re is not None and not matched:
                    matched = self._check_expect_locked(expect_re, expect_start_cursor)
            elif expect_re is not None:
                if tail:
                    clean_tail, *_ = self.clean_ring.tail(max_chars)
                    matched = expect_re.search(_clean_controls(clean_tail)) is not None
                else:
                    matched = self._check_expect_locked(expect_re, expect_start_cursor)

            ring = self.raw_ring if raw else self.clean_ring
            if tail:
                text, actual_cursor, next_cursor, has_more, buf_start, dropped = ring.tail(max_chars)
            else:
                actual_cursor = max(read_start, ring.start_cursor)
                text, next_cursor, has_more, buf_start, dropped = ring.slice(actual_cursor, max_chars)
            if update_delivered:
                if raw:
                    self.last_delivered_raw = max(self.last_delivered_raw, next_cursor)
                else:
                    self.last_delivered_clean = max(self.last_delivered_clean, next_cursor)

            output = text if raw else _clean_controls(text)
            result = {
                "session_id": self.session_id,
                "server": self.server,
                "state": self.state,
                "exit_code": self.exit_code,
                "output": output,
                "cursor": actual_cursor,
                "next_cursor": next_cursor,
                "has_more": has_more,
                "buffer_start_cursor": buf_start,
                "dropped_chars": dropped,
                "alt_screen": self.cleaner.alt_screen,
                "password_prompt": self.password_prompt,
            }
            if expect_re is not None:
                result["matched"] = bool(matched)
            if include_dims:
                result["cols"] = self.cols
                result["rows"] = self.rows
            if self.password_prompt:
                result["warning"] = _PASSWORD_WARNING
            return result

    def resize(self, cols, rows):
        with self.cond:
            if self.state != "running" or self.closing:
                raise ToolError(f"会话 {self.session_id} 已退出或关闭，无法调整尺寸")
        with self.io_lock:
            fd = self.master_fd
            if fd is None:
                raise ToolError(f"会话 {self.session_id} 已退出或关闭，无法调整尺寸")
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
            except OSError as error:
                raise ToolError(f"调整会话 {self.session_id} 尺寸失败: {error}") from error
            try:
                os.kill(self.proc.pid, signal.SIGWINCH)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        with self.cond:
            self.cols = cols
            self.rows = rows
            self._touch_locked()
            return {
                "session_id": self.session_id,
                "server": self.server,
                "state": self.state,
                "exit_code": self.exit_code,
                "cols": self.cols,
                "rows": self.rows,
            }

    def close(self):
        self.closing = True
        with self.cond:
            self.cond.notify_all()
        self._close_master_fd()
        if self.proc.poll() is None:
            pid = getattr(self.proc, "pid", None)
            if isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        self.proc.terminate()
                    except OSError:
                        pass
            else:
                try:
                    self.proc.terminate()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                if isinstance(pid, int) and pid > 0:
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        try:
                            self.proc.kill()
                        except OSError:
                            pass
                else:
                    try:
                        self.proc.kill()
                    except OSError:
                        pass
                try:
                    self.proc.wait(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                pass
        reader = self.reader
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        with self.cond:
            self.exit_code = self.proc.poll()
            self.state = "closed"
            self.cond.notify_all()
            return {
                "session_id": self.session_id,
                "server": self.server,
                "state": self.state,
                "exit_code": self.exit_code,
            }


def _reaper_loop(stop_event):
    global _REAPER_THREAD, _REAPER_STOP
    while True:
        interval = max(0.05, min(30.0, _idle_timeout_sec() / 4.0))
        if stop_event.wait(interval):
            with _REGISTRY_LOCK:
                if _REAPER_STOP is stop_event:
                    _REAPER_THREAD = None
                    _REAPER_STOP = None
            break
        _reap_idle()
        with _REGISTRY_LOCK:
            if not _SESSIONS:
                if _REAPER_STOP is stop_event:
                    _REAPER_THREAD = None
                    _REAPER_STOP = None
                break


def _ensure_reaper_locked():
    global _REAPER_THREAD, _REAPER_STOP, _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(shutdown_all)
        _ATEXIT_REGISTERED = True
    if _REAPER_THREAD is None or not _REAPER_THREAD.is_alive():
        stop_event = threading.Event()
        thread = threading.Thread(
            target=_reaper_loop,
            args=(stop_event,),
            name="remote-ws-pty-reaper",
            daemon=True,
        )
        _REAPER_STOP = stop_event
        _REAPER_THREAD = thread
        thread.start()


def _reap_idle():
    now_mono = time.monotonic()
    idle_limit = _idle_timeout_sec()
    expired = []
    with _REGISTRY_LOCK:
        for sid, session in list(_SESSIONS.items()):
            with session.cond:
                last_mono = session.last_activity_mono
            if now_mono - last_mono >= idle_limit:
                expired.append(_SESSIONS.pop(sid))
        if not _SESSIONS and _REAPER_STOP is not None:
            _REAPER_STOP.set()
    for session in expired:
        session.close()


def _get_session(session_id):
    _validate_session_id(session_id)
    _reap_idle()
    with _REGISTRY_LOCK:
        session = _SESSIONS.get(session_id)
    if session is None:
        raise ToolError(f"会话不存在或已关闭: {session_id}")
    return session


def _new_session_id_locked():
    for _ in range(16):
        sid = "sh_" + secrets.token_hex(4)
        if sid not in _SESSIONS:
            return sid
    raise ToolError("无法分配唯一 session_id")


def open_session(server, cmd, *, cols=DEFAULT_COLS, rows=DEFAULT_ROWS, cwd=None,
                 conda_env=None, context=None, wait_ms=1500, idle_ms=250,
                 expect=None, max_chars=DEFAULT_MAX_CHARS, spawn_factory=None):
    """Spawn a local PTY running cmd and return initial bounded output."""
    if not isinstance(server, str) or not server.strip():
        raise ToolError("server 必须是非空字符串")
    if not isinstance(cmd, (list, tuple)) or not cmd or not all(isinstance(part, str) and part for part in cmd):
        raise ToolError("cmd 必须是非空字符串参数列表")
    cols = _validate_int("cols", cols, MIN_COLS, MAX_COLS)
    rows = _validate_int("rows", rows, MIN_ROWS, MAX_ROWS)
    wait_ms = _validate_int("wait_ms", wait_ms, MIN_WAIT_MS, MAX_WAIT_MS)
    idle_ms = _validate_int("idle_ms", idle_ms, MIN_IDLE_MS, MAX_IDLE_MS)
    max_chars = _validate_int("max_chars", max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS)
    expect_re = _compile_expect(expect)

    _reap_idle()
    max_total = _max_sessions_limit()
    with _REGISTRY_LOCK:
        if len(_SESSIONS) >= max_total:
            raise ToolError(f"已达全局会话上限 ({max_total})，请先关闭不再使用的会话")
        per_server = sum(1 for item in _SESSIONS.values() if item.server == server)
        if per_server >= MAX_PER_SERVER:
            raise ToolError(f"服务器 {server} 已达会话上限 ({MAX_PER_SERVER})，请先关闭不再使用的会话")

    master_fd, slave_fd = pty.openpty()
    proc = None
    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        cmd_list = list(cmd)
        if spawn_factory is not None:
            proc = spawn_factory(cmd_list, slave_fd)
        else:
            proc = subprocess.Popen(
                cmd_list,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
    except Exception:
        if slave_fd is not None:
            try:
                os.close(slave_fd)
            except OSError:
                pass
            slave_fd = None
        try:
            os.close(master_fd)
        except OSError:
            pass
        raise
    finally:
        if slave_fd is not None:
            try:
                os.close(slave_fd)
            except OSError:
                pass

    try:
        os.set_blocking(master_fd, False)
    except OSError:
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:  # noqa: BLE001
            pass
        raise

    with _REGISTRY_LOCK:
        # Re-check caps atomically after spawn in case concurrent opens raced.
        max_total = _max_sessions_limit()
        per_server = sum(1 for item in _SESSIONS.values() if item.server == server)
        if len(_SESSIONS) >= max_total or per_server >= MAX_PER_SERVER:
            session_overflow = _Session(
                "sh_00000000", server, proc, master_fd,
                cols=cols, rows=rows, cwd=cwd, conda_env=conda_env, context=context,
            )
            limit_msg = (
                f"已达全局会话上限 ({max_total})，请先关闭不再使用的会话"
                if len(_SESSIONS) >= max_total
                else f"服务器 {server} 已达会话上限 ({MAX_PER_SERVER})，请先关闭不再使用的会话"
            )
        else:
            session_overflow = None
            sid = _new_session_id_locked()
            session = _Session(
                sid, server, proc, master_fd,
                cols=cols, rows=rows, cwd=cwd, conda_env=conda_env, context=context,
            )
            _SESSIONS[sid] = session
            _ensure_reaper_locked()

    if session_overflow is not None:
        session_overflow.close()
        raise ToolError(limit_msg)

    session.start_reader()
    return session.wait_and_read(
        wait_start_cursor=0,
        expect_start_cursor=0,
        read_start=0,
        max_chars=max_chars,
        tail=False,
        raw=False,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect_re=expect_re,
        update_delivered=True,
        include_dims=True,
    )


def write_session(session_id, *, text=None, keys=None, raw=False,
                  wait_ms=2000, idle_ms=250, expect=None, max_chars=DEFAULT_MAX_CHARS):
    """Send text and/or named keys to a running session and wait for output."""
    wait_ms = _validate_int("wait_ms", wait_ms, MIN_WAIT_MS, MAX_WAIT_MS)
    idle_ms = _validate_int("idle_ms", idle_ms, MIN_IDLE_MS, MAX_IDLE_MS)
    max_chars = _validate_int("max_chars", max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS)
    expect_re = _compile_expect(expect)

    if text is None and keys is None:
        raise ToolError("text 与 keys 至少须提供一项")
    if text is not None and not isinstance(text, str):
        raise ToolError("text 必须是字符串")
    if text == "" and keys is None and raw:
        raise ToolError("raw=true 且无 keys 时 text 不能为空")

    payload = bytearray()
    if text is not None:
        send_text = text
        if not raw and not send_text.endswith(("\r", "\n")):
            send_text += "\r"
        payload.extend(send_text.encode("utf-8"))
    if keys is not None:
        payload.extend(encode_keys(keys))
    if not payload:
        raise ToolError("没有可写入的内容")

    session = _get_session(session_id)
    with session.cond:
        if session.state != "running" or session.closing:
            raise ToolError(f"会话 {session_id} 已退出或关闭，无法写入")
        start_cursor = session.clean_ring.end_cursor
        session._touch_locked()

    session.write_bytes(bytes(payload), wait_ms / 1000.0)
    return session.wait_and_read(
        wait_start_cursor=start_cursor,
        expect_start_cursor=start_cursor,
        read_start=start_cursor,
        max_chars=max_chars,
        tail=False,
        raw=False,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect_re=expect_re,
        update_delivered=True,
        include_dims=False,
    )


def read_session(session_id, *, cursor=None, max_chars=DEFAULT_MAX_CHARS, tail=False,
                 raw=False, wait_ms=0, idle_ms=250, expect=None):
    """Read bounded output from a session incrementally, by cursor, or by tail."""
    if tail and cursor is not None:
        raise ToolError("tail=true 与显式 cursor 互斥")
    if cursor is not None:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ToolError("cursor 必须是非负整数")
    max_chars = _validate_int("max_chars", max_chars, MIN_MAX_CHARS, MAX_MAX_CHARS)
    wait_ms = _validate_int("wait_ms", wait_ms, MIN_WAIT_MS, MAX_WAIT_MS)
    idle_ms = _validate_int("idle_ms", idle_ms, MIN_IDLE_MS, MAX_IDLE_MS)
    expect_re = _compile_expect(expect)

    session = _get_session(session_id)
    with session.cond:
        ring = session.raw_ring if raw else session.clean_ring
        if tail:
            wait_start_cursor = ring.end_cursor
            expect_start_cursor = session.clean_ring.end_cursor
            read_start = ring.end_cursor
            update_delivered = True
        elif cursor is not None:
            read_start = max(cursor, ring.start_cursor)
            wait_start_cursor = read_start
            expect_start_cursor = session.clean_ring.start_cursor if raw else read_start
            update_delivered = False
        else:
            last_deliv = session.last_delivered_raw if raw else session.last_delivered_clean
            read_start = max(last_deliv, ring.start_cursor)
            wait_start_cursor = read_start
            expect_start_cursor = max(session.last_delivered_clean, session.clean_ring.start_cursor) if raw else read_start
            update_delivered = True

    return session.wait_and_read(
        wait_start_cursor=wait_start_cursor,
        expect_start_cursor=expect_start_cursor,
        read_start=read_start,
        max_chars=max_chars,
        tail=tail,
        raw=raw,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect_re=expect_re,
        update_delivered=update_delivered,
        include_dims=False,
    )


def resize_session(session_id, cols, rows):
    """Resize a running session PTY and notify its foreground process."""
    cols = _validate_int("cols", cols, MIN_COLS, MAX_COLS)
    rows = _validate_int("rows", rows, MIN_ROWS, MAX_ROWS)
    session = _get_session(session_id)
    return session.resize(cols, rows)


def close_session(session_id):
    """Close and remove a single PTY session."""
    _validate_session_id(session_id)
    with _REGISTRY_LOCK:
        session = _SESSIONS.pop(session_id, None)
        if not _SESSIONS and _REAPER_STOP is not None:
            _REAPER_STOP.set()
    if session is None:
        raise ToolError(f"会话不存在或已关闭: {session_id}")
    return session.close()


def list_sessions(server=None):
    """List active PTY sessions, optionally filtered by server name."""
    if server is not None and not isinstance(server, str):
        raise ToolError("server 必须是字符串")
    _reap_idle()
    with _REGISTRY_LOCK:
        items = list(_SESSIONS.values())
    if server is not None:
        items = [item for item in items if item.server == server]
    return [item.meta(include_context=False) for item in items]


def get_session_meta(session_id):
    """Return session metadata including context for write_guard checks."""
    session = _get_session(session_id)
    return session.meta(include_context=True)


def discard_server(server):
    """Close and remove all sessions belonging to server."""
    with _REGISTRY_LOCK:
        to_close = [
            _SESSIONS.pop(sid)
            for sid, item in list(_SESSIONS.items())
            if item.server == server
        ]
        if not _SESSIONS and _REAPER_STOP is not None:
            _REAPER_STOP.set()
    for session in to_close:
        session.close()


def shutdown_all():
    """Close all sessions and stop the lazy reaper thread."""
    global _REAPER_THREAD, _REAPER_STOP
    with _REGISTRY_LOCK:
        to_close = list(_SESSIONS.values())
        _SESSIONS.clear()
        stop_event = _REAPER_STOP
        reaper = _REAPER_THREAD
        _REAPER_THREAD = None
        _REAPER_STOP = None
        if stop_event is not None:
            stop_event.set()
    for session in to_close:
        session.close()
    if reaper is not None and reaper is not threading.current_thread():
        reaper.join(timeout=2.0)
