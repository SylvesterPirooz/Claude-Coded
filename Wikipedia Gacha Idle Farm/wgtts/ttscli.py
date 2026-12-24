"""Thin wrapper around the Tabletop Simulator 2.0 `tts` command-line tool.

Every call runs `tts --json --timeout N ...` and parses the operation envelope
{instanceId, operationId, command, state, result, error}.  Expected failures raise
TTSError subclasses with a message that tells the user what to do.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from . import WGTTSError, platform_paths

# Compatibility aliases (the real search, incl. Windows tts.exe paths and extra Steam
# libraries, is platform_paths.find_tts_cli()).
CANDIDATES = tuple(Path(c) for c in platform_paths.tts_cli_candidates())
STEAM_TTS = CANDIDATES[1] if len(CANDIDATES) > 1 else CANDIDATES[0]
LUA_MAX = 262144


class TTSError(WGTTSError):
    def __init__(self, message: str, code: str = "", envelope: dict | None = None):
        super().__init__(message)
        self.code = code
        self.envelope = envelope or {}


class TTSNotFound(TTSError):
    pass


class TTSNotRunning(TTSError):
    pass


class TTSNotReady(TTSError):
    pass


class TTSNotHost(TTSError):
    pass


class LuaError(TTSError):
    pass


_NOT_RUNNING_HINT = ("Start Tabletop Simulator with AI Assistant Access enabled "
                     "(Settings > Other), then try again.")


def find_tts() -> Path:
    try:
        return platform_paths.find_tts_cli()
    except FileNotFoundError:
        raise TTSNotFound("Could not find the TTS command-line tool (looked in "
                          f"{platform_paths.tts_cli_help()}). Is Tabletop Simulator 2.0 installed?") from None


def _classify(code: str, message: str, env: dict | None) -> TTSError:
    low = (code + " " + message).lower()
    if code == "lua_error":
        return LuaError(message.strip(), code, env)
    if code == "not_ready":         # also "Wait for a connected session and local player."
        return TTSNotReady(f"Tabletop Simulator has no table loaded ({message.strip() or code}). "
                           "Load or host a game first.", code, env)
    if "config" in code or "connect" in low or "refused" in low or "not running" in low \
            or "no instance" in low or "unreachable" in low:
        return TTSNotRunning(f"Tabletop Simulator is not reachable ({message.strip() or code}). "
                             + _NOT_RUNNING_HINT, code, env)
    if "host" in low and ("require" in low or "only" in low or "not" in low or "authority" in low):
        return TTSNotHost("This needs you to be the host of the current table "
                          f"({message.strip() or code}).", code, env)
    if "not_ready" in low or "not ready" in low or "main_menu" in low or "loading" in low:
        return TTSNotReady(f"Tabletop Simulator has no table loaded ({message.strip() or code}). "
                           "Load or host a game first.", code, env)
    return TTSError(f"TTS {code or 'error'}: {message.strip()}", code, env)


def _child_env() -> dict:
    """Environment for the tts CLI, without the backup passphrase."""
    env = dict(os.environ)
    env.pop("WIKIGACHA_PASSPHRASE", None)
    return env


class TTS:
    def __init__(self, binary: Path | None = None, default_timeout: int = 30):
        self.binary = Path(binary) if binary else find_tts()
        self.default_timeout = default_timeout

    # -- low level
    LOADING_WAIT = 60.0     # seconds to wait while the table is briefly "loading" (e.g. after a respawn)

    def run(self, args: list[str], timeout: int | None = None, stdin: str | None = None,
            poll_until: float | None = None) -> dict:
        """Run one tts command and return `result` (dict/None). If the CLI timed out while
        the operation still runs, keep polling (never resubmitting) until poll_until secs.
        A command rejected because the table is still loading (it never ran) is retried for
        up to LOADING_WAIT seconds: TTS reports that state for a moment after objects respawn."""
        deadline = time.monotonic() + self.LOADING_WAIT
        while True:
            try:
                return self._run_once(args, timeout, stdin, poll_until)
            except TTSNotReady as e:
                msg = str(e).lower()
                if e.code == "not_ready" and time.monotonic() < deadline and (
                        "loading" in msg or "connected session" in msg and self._between_tables()):
                    time.sleep(1.0)
                    continue
                raise

    def _between_tables(self) -> bool:
        """A table is up or coming up, so "wait for a connected session" will pass by itself."""
        try:
            return (self._run_once(["status"], 10, None, None) or {}).get("phase") in ("connecting", "loading", "ready")
        except TTSError:
            return False

    def _run_once(self, args: list[str], timeout: int | None, stdin: str | None,
                  poll_until: float | None) -> dict:
        t = int(timeout or self.default_timeout)
        cmd = [str(self.binary), "--json", "--timeout", str(t), *args]
        try:
            p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=t + 30, env=_child_env())
        except FileNotFoundError:
            raise TTSNotFound(f"TTS tool not found at {self.binary}") from None
        except subprocess.TimeoutExpired:
            raise TTSError(f"`tts {' '.join(args[:2])}` did not answer within {t + 30}s.") from None
        env = self._parse(p.stdout, p.stderr, p.returncode)
        state = env.get("state")
        if state in ("queued", "running") and env.get("operationId") and env.get("instanceId"):
            deadline = time.monotonic() + (poll_until if poll_until is not None else 0)
            while time.monotonic() < deadline:
                time.sleep(2)
                env = self.poll(env["operationId"], env["instanceId"])
                if env.get("state") not in ("queued", "running"):
                    break
            state = env.get("state")
        if state == "succeeded":
            return env.get("result")
        err = env.get("error") or {}
        if state in ("queued", "running"):
            raise TTSError(f"`tts {args[0]}` is still running (operation {env.get('operationId')}). "
                           "It was not resubmitted; check again later.", "still_running", env)
        if state == "cancelled":
            raise TTSError("The TTS operation was cancelled.", "cancelled", env)
        raise _classify(str(err.get("code") or ""), str(err.get("message") or p.stderr or "unknown error"), env)

    def poll(self, operation_id: str, instance_id: str) -> dict:
        cmd = [str(self.binary), "--json", "--timeout", "20", "poll", operation_id, "--instance", instance_id]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=60, env=_child_env())
        except subprocess.TimeoutExpired:
            return {"state": "running", "operationId": operation_id, "instanceId": instance_id}
        return self._parse(p.stdout, p.stderr, p.returncode)

    @staticmethod
    def _parse(stdout: str, stderr: str, rc: int) -> dict:
        text = (stdout or "").strip()
        env = None
        if text:
            try:
                env = json.loads(text)
            except json.JSONDecodeError:
                # last JSON line wins (some builds may print progress lines)
                for line in reversed(text.splitlines()):
                    try:
                        env = json.loads(line)
                        break
                    except json.JSONDecodeError:
                        continue
        if not isinstance(env, dict):
            msg = (stderr or stdout or "").strip() or f"exit code {rc}"
            raise _classify("", msg[:500], None)
        if "state" not in env:  # bare {"error": {...}} (e.g. config_error before connecting)
            err = env.get("error") or {}
            raise _classify(str(err.get("code") or ""), str(err.get("message") or "unknown error"), env)
        return env

    def call(self, name: str, args: dict | None = None, timeout: int | None = None,
             poll_until: float | None = None):
        return self.run(["call", name, "--args", json.dumps(args or {})], timeout, poll_until=poll_until)

    # -- helpers
    def status(self) -> dict:
        return self.run(["status"], 15) or {}

    def require_ready(self, host: bool = False) -> dict:
        st = self.status()
        deadline = time.monotonic() + self.LOADING_WAIT
        # right after objects respawn (e.g. a previous skin) TTS is "loading" for a moment: wait
        while (st.get("loading") or st.get("phase") == "loading" or
               (st.get("phase") == "ready" and not st.get("ready", True))) and time.monotonic() < deadline:
            time.sleep(1.0)
            st = self.status()
        phase = st.get("phase")
        if phase != "ready" or not st.get("ready", True):
            raise TTSNotReady(f"Tabletop Simulator is at '{phase}', not at a table. "
                              "Host or load a game first.", "not_ready")
        if host and not st.get("creatorAvailable", False) and "host" not in str(st.get("authority", "")):
            raise TTSNotHost("You need to be the host of this table for this "
                             f"(authority: {st.get('authority')}).", "not_host")
        return st

    def player_state(self) -> dict:
        return self.run(["player", "state"], 15) or {}

    def lua_run(self, source: str, timeout: int = 60, guid: str | None = None):
        if len(source) > LUA_MAX:
            raise TTSError(f"Lua script too large ({len(source)} > {LUA_MAX} chars).")
        args = ["lua", "run", "--stdin"]
        if guid:
            args += ["--guid", guid]
        res = self.run(args, timeout, stdin=source)
        return decode_lua((res or {}).get("value"))

    def ensure_cloud_folder(self, name: str) -> None:
        name = name.strip("/")
        if not name:
            return
        # TTS 2.0 answers cloud.list on a missing folder with invalid_arguments ("Invalid
        # logical cloud folder path"), not folder_not_found, so look the folder up in its
        # parent's folder list instead.
        parent = ""
        for part in name.split("/"):
            path = f"{parent}/{part}" if parent else part
            res = self.call("cloud.list", {"folder": parent, "limit": 1}, 30) or {}
            if not self._has_folder(res.get("folders"), part, path):
                try:
                    self.call("cloud.folder-create", {"parent": parent, "name": part}, 30)
                except TTSError as e:
                    if "exist" in str(e).lower():
                        pass
                    elif e.code == "invalid_arguments":
                        raise TTSError(f"TTS refused the cloud folder name {part!r} ({e}). Use letters and "
                                       "digits only, e.g. WikiGacha (a '-' is rejected).", e.code) from None
                    else:
                        raise
            parent = path

    @staticmethod
    def _has_folder(folders, name: str, path: str) -> bool:
        for f in folders or []:
            if isinstance(f, str):
                cands = {f, f.strip("/")}
            elif isinstance(f, dict):
                cands = {str(f.get(k) or "").strip("/") for k in ("name", "path", "folder")}
            else:
                continue
            if name in cands or path in cands:
                return True
        return False

    def cloud_find(self, folder: str, name: str) -> dict | None:
        """Look for an already uploaded file by name (to recover after an interrupted upload)."""
        offset = 0
        while offset is not None:
            res = self.call("cloud.list", {"folder": folder, "offset": offset, "limit": 200}, 30) or {}
            for f in res.get("files") or []:
                if isinstance(f, dict) and f.get("name") == name:
                    return f
            offset = res.get("nextOffset")
        return None

    def cloud_upload(self, path: Path, folder: str, timeout: int = 180) -> str:
        p = Path(path).resolve()
        if not p.is_file():
            raise TTSError(f"Upload source missing: {p}")
        res = self.call("cloud.upload", {"path": str(p), "folder": folder}, timeout, poll_until=600) or {}
        url = res.get("url")
        if not isinstance(url, str) or not url.startswith("http"):
            raise TTSError(f"cloud.upload returned no URL for {p.name}: {json.dumps(res)[:300]}")
        return url


def decode_lua(v):
    """Convert TTS's {"luaType":"table","entries":[{key,value}]} format to Python.
    Tables with keys 1..n become lists; others dicts (float keys that are integral become int)."""
    if isinstance(v, list):
        return [decode_lua(x) for x in v]
    if isinstance(v, float) and v.is_integer() and abs(v) < 2 ** 53:
        return int(v)
    if not isinstance(v, dict):
        return v
    if v.get("luaType") == "table" and isinstance(v.get("entries"), list):
        items = []
        for e in v["entries"]:
            k = e.get("key")
            if isinstance(k, float) and k.is_integer():
                k = int(k)
            items.append((k, decode_lua(e.get("value"))))
        keys = [k for k, _ in items]
        if items and all(isinstance(k, int) for k in keys) and sorted(keys) == list(range(1, len(keys) + 1)):
            return [val for _, val in sorted(items, key=lambda kv: kv[0])]
        if not items:
            return {}
        return {k: val for k, val in items}
    return {k: decode_lua(x) for k, x in v.items()}


def lua_long_string(s: str) -> str:
    """Quote s as a Lua long-bracket string literal that round-trips exactly."""
    level = 0
    while True:
        close = f"]{'=' * level}]"
        if (s + close).find(close) == len(s):
            break
        level += 1
    eq = "=" * level
    # a newline right after the opening bracket is dropped by Lua, so add one
    return f"[{eq}[\n{s}]{eq}]"
