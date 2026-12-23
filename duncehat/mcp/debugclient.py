"""
debugclient.py - the client side of the app's debug server (app/debugserver.py), without any MCP code.

duncehat_mcp.py uses it to talk to the app, and app/test_debugserver.py uses it to test the protocol.
Only Python's own modules: no `pip install mcp` needed for this file.

The protocol is one JSON object per line, both ways:
    -> {"id": 7, "cmd": "state"}
    <- {"id": 7, "ok": true, "result": {...}}

Why the ids matter: when a call times out (a modal dialog held the app, a slow PEEK, ...), its answer can still
arrive later. Without ids that late line sat in the buffer and the NEXT call read it as its own answer, so every
answer after a timeout was one behind. Now:
    * every request gets a new id, the app echoes it in its answer,
    * an answer whose id isn't the one we wait for is a stale one: it is thrown away (counted in `stale`),
    * after a timeout the connection is marked dirty: before the next request, everything already waiting in the
      socket is read and thrown away, so the next call starts clean.
An old app that answers without an id is still understood: an answer with no id is taken as the answer.
"""
import json
import re
import socket
import time


class DebugClient:
    """One socket to the app's debug server. `call(cmd, **args)` sends one request and returns its result."""

    def __init__(self, port, host="127.0.0.1", timeout=30.0):
        self.host, self.port = host, port
        self.timeout = timeout                      # default seconds to wait for one answer
        self.sock = None
        self.buf = b""
        self.next_id = 0
        self.dirty = False                          # a call timed out: its answer may still come
        self.stale = 0                              # how many late / foreign answers were thrown away

    # ---------------------------------------------------------------- connection
    def connect(self, timeout=1.0):
        """Open the socket (raises OSError when nobody listens on the port)."""
        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.buf = b""
        self.dirty = False
        return self

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.buf = b""

    @property
    def connected(self):
        return self.sock is not None

    def _drain(self):
        """Throw away everything that is already waiting in the socket: after a timeout these are late answers to
        old requests. A half line at the end is kept (the rest of it comes later and is then thrown away by id)."""
        self.sock.settimeout(0.0)
        try:
            while True:
                chunk = self.sock.recv(1 << 20)
                if not chunk:
                    raise ConnectionError("the app closed the connection")
                self.buf += chunk
        except (BlockingIOError, socket.timeout, InterruptedError):
            pass                                    # nothing more waiting right now
        lines = self.buf.split(b"\n")
        self.stale += sum(1 for l in lines[:-1] if l.strip())
        self.buf = lines[-1]
        self.dirty = False

    # ---------------------------------------------------------------- one request
    def call(self, cmd, _timeout=None, **args):
        """Send one command and wait for ITS answer (matched by id). Raises TimeoutError when it doesn't come in
        `_timeout` seconds (then the connection is marked dirty), RuntimeError when the app answered with an error."""
        if not self.sock:
            raise ConnectionError("not connected to the app")
        if self.dirty:
            self._drain()
        self.next_id += 1
        rid = self.next_id
        self.sock.settimeout(self.timeout)          # (blocking again after _drain / connect)
        self.sock.sendall(json.dumps(dict(args, id=rid, cmd=cmd)).encode() + b"\n")
        res = self._wait(rid, self.timeout if _timeout is None else _timeout, cmd)
        if not res.get("ok"):
            raise RuntimeError(res.get("error"))
        return res.get("result")

    def _wait(self, rid, timeout, cmd):
        end = time.monotonic() + timeout
        while True:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    res = json.loads(line)
                except ValueError:                  # a broken line (e.g. the tail of something old)
                    self.stale += 1
                    continue
                if not isinstance(res, dict):
                    self.stale += 1
                    continue
                if res.get("id") == rid or "id" not in res:
                    return res                      # ours (or an old app that sends no ids)
                self.stale += 1                     # a late answer to an earlier request: not ours
            left = end - time.monotonic()
            if left <= 0:
                self.dirty = True                   # its answer may still come: drain before the next request
                raise TimeoutError(f"no answer to {cmd!r} in {timeout:g} s (a dialog or menu open? try `dialog`)")
            self.sock.settimeout(left)
            try:
                chunk = self.sock.recv(1 << 20)
            except socket.timeout:
                continue                            # loop once more: `left` is now <= 0 -> TimeoutError
            if not chunk:
                self.close()
                raise ConnectionError("the app closed the connection")
            self.buf += chunk


# ---------------------------------------------------------------- wait_for: poll the app until something is true
def _has(haystack, needle):
    """needle in haystack, any case. 're:...' = a regular expression instead."""
    haystack = haystack or ""
    if needle.startswith("re:"):
        return re.search(needle[3:], haystack, re.I) is not None
    return needle.lower() in haystack.lower()


def _field(st, path):
    """state()['sequence']['name'] for the path 'sequence.name' (None when it isn't there)."""
    for k in path.split("."):
        st = st.get(k) if isinstance(st, dict) else None
    return st


def wait_for(call, status=None, lcd=None, log=None, log_kinds=None, since=None, idle=None, dialog=None, mode=None,
             fields=None, timeout_s=10.0, poll_s=0.1):
    """Wait until ALL the given conditions hold, or timeout_s passes. `call` = a function like DebugClient.call.
        status = text in the status bar          lcd = text on the LCD (both lines, 32 characters)
        log    = text in a log line (log_kinds e.g. ['sent', 'status']) newer than `since` (log time in s, from
                 state()['t'] or a click's answer; default: from the moment wait_for starts)
        idle   = True: no MIDI request in flight, no sequence read, no write job (state()['busy'] all False)
        dialog = True: a dialog or menu is open / False: none is open
        mode   = the tab index (0 MPC MODE, 1 SEQ + TRACK, ...)
        fields = other state() values, e.g. {"sequence.name": "DemoSeq01", "playing": True, "sequence": True}:
                 True / False = there and not empty / empty or not there, a text = contains it, else equal
    Text: any case, part of the text is enough; 're:...' = a regular expression.
    Returns {"met": True/False, "after_s": ..., "state": last state, "log_hit": the matching log line or None}."""
    t_start = time.monotonic()
    st = call("state")
    if since is None:
        since = st.get("t", 0.0)
    hit = None
    while True:
        ok = True
        if status is not None and not _has(st.get("status"), status):
            ok = False
        if lcd is not None and not _has(st.get("lcd"), lcd):
            ok = False
        if mode is not None and st.get("mode") != mode:
            ok = False
        if idle is not None and bool(st.get("idle")) != bool(idle):
            ok = False
        if dialog is not None and bool(st.get("modal") or st.get("popup")) != bool(dialog):
            ok = False
        for path, want in (fields or {}).items():
            got = _field(st, path)
            if isinstance(want, bool):
                good = bool(got) == want
            elif isinstance(want, str):
                good = isinstance(got, str) and _has(got, want)
            else:
                good = got == want
            ok = ok and good
        if log is not None and ok:                  # only read the log when the rest already holds
            rows = call("log", since=since, kinds=log_kinds, limit=2000)
            hit = next((r for r in rows if _has(r[2], log)), None)
            ok = hit is not None
        waited = time.monotonic() - t_start
        if ok or waited >= timeout_s:
            return {"met": ok, "after_s": round(waited, 2), "state": st, "log_hit": hit}
        time.sleep(poll_s)
        st = call("state")
