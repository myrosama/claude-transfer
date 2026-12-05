#!/usr/bin/env python3
"""claude-transfer: continue any Claude Code project on any computer.

Every project's Claude Code state (chats, subagent runs, memory, prompt history, local
MCP servers and permissions) and its working files are kept in a PRIVATE git "vault"
repo that is separate from the project's own repo. `sync` merges in both directions,
so every machine that syncs ends up with the same chats, memory and files.

Where Claude Code keeps a project's state (all outside the project folder):
  ~/.claude/projects/<encoded-path>/<session>.jsonl   transcripts
  ~/.claude/projects/<encoded-path>/<session>/        subagent transcripts, tool results
  ~/.claude/projects/<encoded-path>/memory/           auto-memory
  ~/.claude/history.jsonl                             prompt history (up-arrow)
  ~/.claude.json  projects[<path>]                    local MCP servers, allowed tools
<encoded-path> is the absolute path with each non-alphanumeric character turned into "-".

Standard library only. Python 3.8+.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

TOOL_VERSION = "2.1.5"
FORMAT = 2
PART_LIMIT = int(os.environ.get("CLAUDE_TRANSFER_PART_LIMIT") or 45 * 1024 * 1024)  # under GitHub's 50 MB warning
MAX_FILE = 45 * 1024 * 1024
MAX_ENCODED_LEN = 200           # Claude Code truncates longer encoded paths and appends a hash
REDACTED = "<REDACTED-BY-CLAUDE-TRANSFER>"
MARKETPLACE = "claude-transfer"
PLUGIN = "transfer"

# Machine-specific paths are stored in the vault as tokens, so the same chat synced
# from two machines produces identical lines (small git history, no false conflicts).
T_CFGPROJ, T_PROJ, T_TPROJ, T_CFG, T_HOME, T_ENC = (
    "⟦ct:cfgproj⟧", "⟦ct:proj⟧", "⟦ct:~proj⟧",
    "⟦ct:cfg⟧", "⟦ct:home⟧", "⟦ct:enc⟧")
TOKEN_MARK = "⟦ct:"

EXIT_ERROR, EXIT_SECRETS, EXIT_PUBLIC, EXIT_NOTHING, EXIT_NO_VAULT, EXIT_AUTH = 1, 4, 5, 6, 7, 8

# Transcript entry types whose body is conversation content. Other entry types (internal
# caches, telemetry) are carried byte for byte, except for a top-level "cwd".
DEEP_REWRITE_TYPES = {"user", "assistant", "attachment", "system", "summary", "progress",
                      "file-history-snapshot", "queue-operation", "last-prompt"}
PROJECT_LOCAL_FILES = [".claude/settings.local.json", "CLAUDE.local.md"]
PORTABLE_PROJECT_KEYS = ["allowedTools", "mcpServers", "enabledMcpjsonServers",
                         "disabledMcpjsonServers", "mcpContextUris"]
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
             ".ruff_cache", ".tox", ".gradle", "DerivedData", ".build", "Pods", ".next", ".nuxt",
             ".turbo", ".parcel-cache"}
SKIP_FILES = {".DS_Store", "Thumbs.db"}

SECRET_PATTERNS = [(n, re.compile(p)) for n, p in [
    ("Anthropic API key", r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("OpenAI API key", r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{32,}"),
    ("GitHub token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b"),
    ("GitHub fine-grained token", r"\bgithub_pat_[A-Za-z0-9_]{50,}\b"),
    ("AWS access key id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Google API key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("Slack token", r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b"),
    ("Stripe live key", r"\b(?:sk|rk)_live_[0-9A-Za-z]{20,}\b"),
    ("Hugging Face token", r"\bhf_[A-Za-z0-9]{30,}\b"),
    ("npm token", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("Private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]]
PEM_BLOCK = re.compile(r"-----BEGIN ([A-Z ]*)PRIVATE KEY-----.*?-----END \1PRIVATE KEY-----", re.S)

VERBOSE = True


class TransferError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


def say(msg: str = "") -> None:
    if VERBOSE:
        print(msg, flush=True)


# =========================================================================== locations

def config_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".claude"


def global_config_file() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return (Path(env).expanduser() if env else Path.home()) / ".claude.json"


def tool_home() -> Path:
    env = os.environ.get("CLAUDE_TRANSFER_HOME", "").strip()
    return Path(env).expanduser() if env else Path.home() / ".claude-transfer"


def vault_dir() -> Path:
    return tool_home() / "vault"


def _utf16_units(s: str) -> List[int]:
    b = s.encode("utf-16-le", "surrogatepass")
    return [b[i] | (b[i + 1] << 8) for i in range(0, len(b), 2)]


def _js_string_hash(s: str) -> int:
    """Java-style 32-bit string hash over UTF-16 code units, as Claude Code computes it."""
    h = 0
    for unit in _utf16_units(s):
        h = (h * 31 + unit) & 0xFFFFFFFF
    return h - (1 << 32) if h & 0x80000000 else h


def _base36(n: int) -> str:
    digits, out = "0123456789abcdefghijklmnopqrstuvwxyz", ""
    while True:
        n, r = divmod(n, 36)
        out = digits[r] + out
        if n == 0:
            return out


def encode_project_dir(path: str) -> str:
    """Name of the folder under ~/.claude/projects/ that Claude Code uses for `path`."""
    s = "".join(chr(u) if (48 <= u <= 57 or 65 <= u <= 90 or 97 <= u <= 122) else "-"
                for u in _utf16_units(path))
    if len(s) <= MAX_ENCODED_LEN:
        return s
    return f"{s[:MAX_ENCODED_LEN]}-{_base36(abs(_js_string_hash(path)))}"


def sessions_dir_for(project: Path) -> Path:
    return config_dir() / "projects" / encode_project_dir(str(project))


def aliases(folder: Path) -> List[Path]:
    out = [folder]
    pwd = os.environ.get("PWD")
    if pwd:
        try:
            if Path(pwd).resolve() == folder and pwd != str(folder):
                out.insert(0, Path(pwd))
        except OSError:
            pass
    return out


def locate_project(arg: Optional[str]) -> Path:
    """The folder Claude Code was started in: the given/current folder, or the nearest
    parent (below $HOME) that has Claude data."""
    start = Path(arg or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).expanduser().resolve()
    if sessions_dir_for(start).is_dir() or arg:
        return start
    home = Path.home().resolve()
    for p in start.parents:
        if p == home or p == Path(p.anchor):
            break
        if sessions_dir_for(p).is_dir():
            return p
    return start


# =========================================================================== small utils

def now_iso() -> str:
    t = dt.datetime.now(dt.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def parse_ts(ts) -> Optional[float]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts.replace("Z", "+00:00")
        if "." in s:
            head, rest = s.split(".", 1)
            m = re.match(r"(\d+)(.*)", rest)
            if m:
                s = f"{head}.{(m.group(1) + '000000')[:6]}{m.group(2)}"
        return dt.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    with open(tmp, "wb") as f:
        f.write(data)
    if mode is not None:
        os.chmod(tmp, mode)
    elif path.exists():
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str, mode: Optional[int] = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8", "surrogateescape"), mode)


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "surrogateescape")


def split_lines(text: str) -> List[str]:
    return [ln for ln in text.split("\n") if ln.strip()]


def read_jsonl_lines(path: Path, drop_partial_tail: bool = True) -> List[str]:
    lines = split_lines(read_text(path))
    if drop_partial_tail and lines:
        try:
            json.loads(lines[-1])
        except ValueError:
            lines.pop()  # file was mid-write when we read it
    return lines


def jsonl_text(lines: List[str]) -> str:
    return "\n".join(lines) + ("\n" if lines else "")


def dumps_compact(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def is_signed_block(o: dict) -> bool:
    """Thinking blocks and server-side encrypted blocks carry signatures over their exact
    content. Changing one character makes the API reject the whole conversation."""
    return (o.get("type") in ("thinking", "redacted_thinking")
            or "signature" in o or "encrypted_content" in o)


def is_tty() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def use_real_terminal() -> None:
    """`curl … | sh` gives us the keyboard as /dev/tty. Claude Code (Bun) can't watch /dev/tty
    with macOS kqueue and crashes with "EINVAL: invalid argument, kqueue", so switch stdin to
    the terminal's own device (e.g. /dev/ttys002) before anything interactive runs."""
    try:
        if os.isatty(0) and os.isatty(1) and os.ttyname(0) != os.ttyname(1):
            fd = os.open(os.ttyname(1), os.O_RDWR)
            os.dup2(fd, 0)
            os.close(fd)
    except OSError:
        pass


def ask(question: str, default_yes: bool = True) -> bool:
    try:
        ans = input(question).strip().lower()
    except EOFError:
        return False
    return ans in (("", "y", "yes") if default_yes else ("y", "yes"))


def chat_is_open(sid: str) -> bool:
    """True if a running Claude Code process has this chat open (two writers would garble it)."""
    for f in (config_dir() / "sessions").glob("*.json"):
        d = load_json(f, {})
        if d.get("sessionId") == sid and isinstance(d.get("pid"), int):
            try:
                os.kill(d["pid"], 0)
                return True
            except (ProcessLookupError, PermissionError):
                continue
    return False


def tool_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = str(tool_home() / "bin") + os.pathsep + env.get("PATH", "")
    if not is_tty():
        env["GIT_TERMINAL_PROMPT"] = "0"  # never hang waiting for a password inside Claude
    return env


def run(cmd: List[str], cwd: Optional[Path] = None, check: bool = True, binary: bool = False,
        inherit: bool = False) -> subprocess.CompletedProcess:
    if inherit:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=tool_env())
    else:
        p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=tool_env(), stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=not binary)
    if check and p.returncode != 0:
        err = p.stderr if not binary else (p.stderr or b"").decode("utf-8", "replace")
        out = p.stdout if not binary else ""
        raise TransferError(f"`{' '.join(cmd[:4])}…` failed:\n{(err or out or '').strip()}")
    return p


def git(cwd: Path, *args: str, check: bool = True, binary: bool = False) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd, check=check, binary=binary)


def git_out(cwd: Path, *args: str) -> Optional[str]:
    p = git(cwd, *args, check=False)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


# =========================================================================== path rewriting

class StringMapper:
    """Applies a str->str function to every JSON string in transcript lines, never touching
    signed blocks. Lines without any needle are passed through untouched."""

    def __init__(self, fn: Callable[[str], str], needles: Iterable[str] = ()):
        self.fn = fn
        base = [n for n in needles if n]
        self.needles = base + [json.dumps(n)[1:-1] for n in base if json.dumps(n)[1:-1] != n]
        self.changed = False

    def _s(self, s: str) -> str:
        out = self.fn(s)
        if out != s:
            self.changed = True
        return out

    def deep(self, o):
        if isinstance(o, str):
            return self._s(o)
        if isinstance(o, list):
            return [self.deep(x) for x in o]
        if isinstance(o, dict):
            if is_signed_block(o):
                return o
            return {self._s(k): self.deep(v) for k, v in o.items()}
        return o

    def entry(self, d: dict) -> dict:
        if d.get("type") in DEEP_REWRITE_TYPES:
            return self.deep(d)
        if isinstance(d.get("cwd"), str):
            d = dict(d)
            d["cwd"] = self._s(d["cwd"])
        return d

    def line(self, line: str) -> str:
        if self.needles and not any(n in line for n in self.needles):
            return line
        try:
            d = json.loads(line)
        except ValueError:
            return line
        if not isinstance(d, dict):
            return line
        self.changed = False
        nd = self.entry(d)
        if not self.changed:
            return line
        try:
            out = dumps_compact(nd)
            out.encode("utf-8")
            return out
        except (UnicodeEncodeError, ValueError, TypeError):
            return line


class PathRewriter:
    """Replaces whole paths only: "/proj" never matches inside "/proj2" or "/x/proj"."""

    _BEFORE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.~\\")

    def __init__(self, pairs: List[Tuple[str, str]]):
        self.map: Dict[str, str] = {}
        for old, new in sorted(pairs, key=lambda p: -len(p[0])):
            if old and old != new and old not in self.map:
                self.map[old] = new
        self.rx = None
        if self.map:
            alt = "|".join(re.escape(o) for o in self.map)
            self.rx = re.compile(f"(?:{alt})(?![A-Za-z0-9_\\-~+@%]|\\.[A-Za-z0-9_])")

    def text(self, s: str) -> str:
        if not self.rx or not s or not any(o in s for o in self.map):
            return s

        def repl(m):
            st = m.start()
            if st > 0:
                prev = s[st - 1]
                if prev in self._BEFORE or (prev == "/" and not s[:st].endswith("://")):
                    return m.group(0)
            return self.map[m.group(0)]

        return self.rx.sub(repl, s)

    def mapper(self) -> StringMapper:
        return StringMapper(self.text, self.map.keys())


class Localizer:
    """Converts between this machine's paths for one project and the vault's tokens."""

    def __init__(self, project: Path):
        self.proj = str(project)
        self.cfg = str(config_dir())
        self.home = str(Path.home())
        self.enc = encode_project_dir(self.proj)
        self.cfgproj = os.path.join(self.cfg, "projects", self.enc)
        self.tproj = ("~" + self.proj[len(self.home):]) if self.proj.startswith(self.home + os.sep) else None
        pairs = [(self.cfgproj, T_CFGPROJ), (self.proj, T_PROJ), (self.cfg, T_CFG), (self.enc, T_ENC)]
        pairs += [(str(a), T_PROJ) for a in aliases(project) if str(a) != self.proj]
        if self.tproj:
            pairs.append((self.tproj, T_TPROJ))
        if len(self.home.strip("/\\")) > 3:
            pairs.append((self.home, T_HOME))
        self.rw = PathRewriter(pairs)
        values = {T_CFGPROJ: self.cfgproj, T_PROJ: self.proj, T_TPROJ: self.tproj or self.proj,
                  T_CFG: self.cfg, T_HOME: self.home, T_ENC: self.enc}
        self.text_map = values
        self.json_map = {k: json.dumps(v, ensure_ascii=False)[1:-1] for k, v in values.items()}

    def tok_lines(self, lines: List[str]) -> List[str]:
        m = self.rw.mapper()
        return [m.line(ln) for ln in lines]

    def tok_text(self, s: str) -> str:
        return self.rw.text(s)

    @staticmethod
    def _detok(s: str, mp: Dict[str, str]) -> str:
        if TOKEN_MARK not in s:
            return s
        for k, v in mp.items():
            s = s.replace(k, v)
        return s

    def detok_lines(self, lines: List[str]) -> List[str]:
        return [self._detok(ln, self.json_map) for ln in lines]

    def detok_text(self, s: str) -> str:
        return self._detok(s, self.text_map)


# =========================================================================== secrets

def scan_text_for_secrets(text: str) -> List[Tuple[str, str]]:
    hits = []
    for name, rx in SECRET_PATTERNS:
        for m in rx.finditer(text):
            v = m.group(0)
            hits.append((name, v[:8] + "…"))
    return hits


def redact_secrets_text(s: str) -> str:
    if "PRIVATE KEY-----" in s:
        s = PEM_BLOCK.sub(lambda m: f"-----BEGIN {m.group(1)}PRIVATE KEY-----{REDACTED}-----END {m.group(1)}PRIVATE KEY-----", s)
    for name, rx in SECRET_PATTERNS:
        if name != "Private key":
            s = rx.sub(REDACTED, s)
    return s


class SecretReport:
    def __init__(self):
        self.hits: Dict[str, Dict[str, int]] = {}
        self.samples: Dict[str, str] = {}
        self.notes: List[str] = []

    def add(self, where: str, hits: List[Tuple[str, str]]) -> None:
        for name, sample in hits:
            self.hits.setdefault(where, {}).setdefault(name, 0)
            self.hits[where][name] += 1
            self.samples.setdefault(f"{where}:{name}", sample)

    @property
    def total(self) -> int:
        return sum(sum(v.values()) for v in self.hits.values())

    def render(self, limit: int = 20) -> str:
        rows = [f"    {w}: {n}× {k} (e.g. {self.samples.get(w + ':' + k, '…')})"
                for w, kinds in sorted(self.hits.items()) for k, n in sorted(kinds.items())]
        more = f"\n    … and {len(rows) - limit} more" if len(rows) > limit else ""
        return "\n".join(rows[:limit]) + more


def redact_transcript(lines: List[str], rep: SecretReport, where: str) -> List[str]:
    """Mask secrets. Signed thinking blocks cannot be edited: a line made only of such blocks
    that quotes a secret is dropped and its child re-linked to its parent."""
    mapper = StringMapper(redact_secrets_text)
    out: List[str] = []
    drop: Dict[str, Optional[str]] = {}
    for ln in lines:
        if not scan_text_for_secrets(ln):
            out.append(ln)
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            out.append(redact_secrets_text(ln))
            continue
        if not isinstance(d, dict):
            out.append(ln)
            continue
        mapper.changed = False
        nd = mapper.deep(d)
        if scan_text_for_secrets(dumps_compact(nd)):
            content = (nd.get("message") or {}).get("content")
            if (nd.get("type") == "assistant" and isinstance(content, list) and content and nd.get("uuid")
                    and all(isinstance(b, dict) and is_signed_block(b) for b in content)):
                drop[nd["uuid"]] = nd.get("parentUuid")
                rep.notes.append(f"{where}: dropped a thinking block that quoted a secret")
                continue
            rep.notes.append(f"{where}: a secret inside a signed block could not be masked")
        out.append(dumps_compact(nd) if mapper.changed else ln)
    if drop:
        def resolve(u):
            while u in drop:
                u = drop[u]
            return u
        fixed = []
        for ln in out:
            if '"parentUuid"' in ln:
                try:
                    d = json.loads(ln)
                    if isinstance(d, dict) and d.get("parentUuid") in drop:
                        d["parentUuid"] = resolve(d["parentUuid"])
                        ln = dumps_compact(d)
                except ValueError:
                    pass
            fixed.append(ln)
        out = fixed
    return out


def redact_mcp(servers: dict) -> dict:
    out = {}
    for name, cfg in (servers or {}).items():
        cfg = json.loads(json.dumps(cfg))
        if isinstance(cfg, dict):
            for key in ("env", "headers"):
                if isinstance(cfg.get(key), dict) and cfg[key]:
                    cfg[key] = {k: REDACTED for k in cfg[key]}
            if isinstance(cfg.get("args"), list):
                cfg["args"] = [redact_secrets_text(a) if isinstance(a, str) else a for a in cfg["args"]]
            if isinstance(cfg.get("url"), str):
                cfg["url"] = redact_secrets_text(cfg["url"])
        out[name] = cfg
    return out


# =========================================================================== transcripts

def parse_entries(lines: List[str]) -> List[Optional[dict]]:
    out: List[Optional[dict]] = []
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            d = None
        out.append(d if isinstance(d, dict) else None)
    return out


def conv_uuids(entries: List[Optional[dict]]) -> Set[str]:
    return {d["uuid"] for d in entries if d and isinstance(d.get("uuid"), str)
            and not d.get("claudeTransferSynthetic")}


def last_conv_uuid(entries: List[Optional[dict]]) -> str:
    for d in reversed(entries):
        if d and isinstance(d.get("uuid"), str) and not d.get("claudeTransferSynthetic"):
            return d["uuid"]
    return "none"


def is_human_prompt(d: Optional[dict]) -> bool:
    """Something the person typed (not a tool result, system note, or a /transfer run)."""
    if not d or d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain") or d.get("claudeTransferSynthetic"):
        return False
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        text = c
    elif isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return False
        text = " ".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")
        if not text.strip() and any(isinstance(b, dict) and b.get("type") == "image" for b in c):
            return True
    else:
        return False
    if not text.strip():
        return False
    if re.search(r"<command-name>/transfer(:transfer)?</command-name>", text):
        return False
    if "<local-command-stdout>" in text or "<local-command-caveat>" in text:
        return False
    return True


def covers(have: Set[str], entries: List[Optional[dict]]) -> bool:
    """True if every human prompt in `entries` is in `have`: whatever `have` lacks is only
    the tail of a tool run or of a /transfer run, not something the person said."""
    return not any(is_human_prompt(d) for d in entries if d and d.get("uuid") not in have)


def session_meta(lines: List[str]) -> dict:
    first = last = title = last_prompt = version = None
    n = 0
    for d in parse_entries(lines):
        if not d:
            continue
        t = d.get("type")
        ts = None if d.get("claudeTransferSynthetic") else d.get("timestamp")
        if isinstance(ts, str) and parse_ts(ts) is not None:
            first = ts if first is None or ts < first else first
            last = ts if last is None or ts > last else last
        if t == "ai-title" and d.get("aiTitle"):
            title = d["aiTitle"]
        elif t == "custom-title" and d.get("customTitle"):
            title = d["customTitle"]
        elif t == "summary" and d.get("summary") and not title:
            title = d["summary"]
        elif t == "last-prompt" and d.get("lastPrompt"):
            last_prompt = d["lastPrompt"]
        if t in ("user", "assistant") and not d.get("isSidechain"):
            n += 1
            version = d.get("version") or version
    return {"first_ts": first, "last_ts": last, "title": title, "last_prompt": (last_prompt or "")[:200],
            "messages": n, "claude_version": version}


def last_timestamp(path: Path, tail_bytes: int = 256 * 1024) -> Optional[str]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return None
    lines = chunk.split("\n")[1:] if size > tail_bytes else chunk.split("\n")
    best = None
    for ln in lines:
        if '"timestamp"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        ts = d.get("timestamp") if isinstance(d, dict) and not d.get("claudeTransferSynthetic") else None
        if isinstance(ts, str) and parse_ts(ts) is not None and (best is None or ts > best):
            best = ts
    return best


SYNTHETIC_RESULT = ("[claude-transfer] This chat was synced to the vault while this tool call was "
                    "still running, so its output is not part of this copy. Re-run it if the result matters.")


def close_dangling_tool_calls(lines: List[str]) -> Tuple[List[str], int]:
    """A chat synced from inside itself ends with the sync's own tool call, which has no
    result yet. Append one so the copy is a well-formed conversation when resumed elsewhere.
    Deterministic, and marked so it never counts when comparing copies."""
    tail: List[dict] = []
    msg_id = None
    for ln in reversed(lines):
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") not in ("user", "assistant") or d.get("isSidechain"):
            continue
        if d["type"] == "user":
            break
        mid = (d.get("message") or {}).get("id")
        if msg_id is None:
            msg_id = mid
        elif mid != msg_id:
            break
        tail.append(d)
    if not tail:
        return lines, 0
    ids = []
    for d in reversed(tail):
        content = (d.get("message") or {}).get("content")
        if isinstance(content, list):
            ids += [b.get("id") for b in content if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")]
    if not ids:
        return lines, 0
    last = tail[0]
    synthetic = {
        "parentUuid": last.get("uuid"), "isSidechain": False, "userType": last.get("userType", "external"),
        "cwd": last.get("cwd"), "sessionId": last.get("sessionId"), "version": last.get("version"),
        "gitBranch": last.get("gitBranch", ""), "type": "user",
        "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": SYNTHETIC_RESULT, "is_error": False} for tid in ids]},
        "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, f"claude-transfer:{last.get('uuid')}")),
        "timestamp": last.get("timestamp") or now_iso(),
        "toolUseResult": SYNTHETIC_RESULT, "sourceToolAssistantUUID": last.get("uuid"),
        "claudeTransferSynthetic": True,
    }
    if last.get("entrypoint"):
        synthetic["entrypoint"] = last["entrypoint"]
    return lines + [dumps_compact(synthetic)], len(ids)


def retarget_session_lines(lines: List[str], new_sid: str) -> List[str]:
    out = []
    for ln in lines:
        if '"sessionId"' in ln or '"session_id"' in ln:
            try:
                d = json.loads(ln)
                if isinstance(d, dict):
                    for k in ("sessionId", "session_id"):
                        if k in d:
                            d[k] = new_sid
                    ln = dumps_compact(d)
            except ValueError:
                pass
        out.append(ln)
    return out


# =========================================================================== vault session files

_PART = re.compile(r"^(.+)\.jsonl(?:\.(\d{3}))?$")


def vault_session_ids(vs: Path) -> Set[str]:
    ids = set()
    if vs.is_dir():
        for p in vs.iterdir():
            m = _PART.match(p.name)
            if p.is_file() and m:
                ids.add(m.group(1))
    return ids


def _vault_session_files(vs: Path, sid: str) -> List[Path]:
    single = vs / f"{sid}.jsonl"
    return [single] if single.is_file() else sorted(vs.glob(f"{sid}.jsonl.[0-9][0-9][0-9]"))


def read_vault_session_text(vs: Path, sid: str) -> str:
    return "".join(read_text(p) for p in _vault_session_files(vs, sid))


def write_vault_session(vs: Path, sid: str, lines: List[str]) -> bool:
    """Store a transcript, split at line boundaries into parts under PART_LIMIT. Prefix parts
    of an append-only chat stay byte-identical, so git stores only what changed."""
    vs.mkdir(parents=True, exist_ok=True)
    chunks: List[bytes] = []
    cur: List[bytes] = []
    size = 0
    for ln in lines:
        b = (ln + "\n").encode("utf-8", "surrogateescape")
        if cur and size + len(b) > PART_LIMIT:
            chunks.append(b"".join(cur))
            cur, size = [], 0
        cur.append(b)
        size += len(b)
    chunks.append(b"".join(cur))
    targets = {vs / f"{sid}.jsonl": chunks[0]} if len(chunks) == 1 else \
        {vs / f"{sid}.jsonl.{i:03d}": c for i, c in enumerate(chunks)}
    changed = False
    for p, c in targets.items():
        if not p.is_file() or p.read_bytes() != c:
            atomic_write_bytes(p, c, 0o644)
            changed = True
    for p in set(_vault_session_files(vs, sid)) | set(vs.glob(f"{sid}.jsonl.[0-9][0-9][0-9]")):
        if p not in targets:
            p.unlink()
            changed = True
    return changed


def copy_tree_mapped(src: Path, dst: Path, line_fn: Callable[[List[str]], List[str]]) -> None:
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        target = dst / p.relative_to(src)
        if p.suffix == ".jsonl":
            data = jsonl_text(line_fn(read_jsonl_lines(p, drop_partial_tail=False)))
            if not target.is_file() or read_text(target) != data:
                atomic_write_text(target, data, 0o644)
        elif not target.is_file() or target.read_bytes() != p.read_bytes():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)


# =========================================================================== config, state

def get_config() -> dict:
    path = tool_home() / "config.json"
    cfg = load_json(path, {})
    changed = False
    for k, v in (("machine_id", None), ("auto_sync", False), ("secrets", "allow"), ("branch", "main")):
        if k not in cfg:
            cfg[k] = str(uuid.uuid4()) if k == "machine_id" else v
            changed = True
    if changed:
        save_json(path, cfg)
    return cfg


def save_config(cfg: dict) -> None:
    save_json(tool_home() / "config.json", cfg)


def load_state() -> dict:
    st = load_json(tool_home() / "state.json", {})
    st.setdefault("paths", {})
    st.setdefault("projects", {})
    return st


def save_state(st: dict) -> None:
    save_json(tool_home() / "state.json", st)


class Lock:
    def __init__(self):
        self.path = tool_home() / "sync.lock"

    def __enter__(self):
        tool_home().mkdir(parents=True, exist_ok=True)
        for _ in range(60):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 900:
                        self.path.unlink()
                        continue
                except OSError:
                    continue
                time.sleep(1)
        raise TransferError("Another sync is running (remove ~/.claude-transfer/sync.lock if it is stuck).")

    def __exit__(self, *exc):
        try:
            self.path.unlink()
        except OSError:
            pass


# =========================================================================== GitHub / vault repo

def expand_repo(spec: str) -> str:
    """'owner/repo' -> https URL; URLs and local paths pass through."""
    spec = spec.strip()
    if re.match(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$", spec) and not Path(spec).exists():
        return f"https://github.com/{spec}.git"
    return spec


def github_slug(url: str) -> Optional[str]:
    m = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$", url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def normalize_remote(url: str) -> str:
    u = url.strip()
    m = re.match(r"^(?:ssh://)?[^@/]+@([^:/]+)[:/](.+?)(?:\.git)?/?$", u) or \
        re.match(r"^[a-z+]+://(?:[^@/]+@)?([^/]+)/(.+?)(?:\.git)?/?$", u)
    return f"{m.group(1).lower()}/{m.group(2).lower()}" if m else u.lower()


def find_gh() -> Optional[str]:
    local = tool_home() / "bin" / ("gh.exe" if os.name == "nt" else "gh")
    return str(local) if local.is_file() else shutil.which("gh")


def install_gh() -> str:
    """Download the official GitHub CLI into ~/.claude-transfer/bin."""
    gh = find_gh()
    if gh:
        return gh
    system = platform.system()
    arch = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}.get(platform.machine().lower())
    osname = {"Darwin": "macOS", "Linux": "linux"}.get(system)
    if not arch or not osname:
        raise TransferError("Install the GitHub CLI from https://cli.github.com, then try again.")
    say("Downloading the GitHub CLI (gh)…")
    req = urllib.request.Request("https://api.github.com/repos/cli/cli/releases/latest",
                                 headers={"User-Agent": "claude-transfer", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        assets = json.loads(r.read().decode())["assets"]
    want = re.compile(rf"gh_[\d.]+_{osname}_{arch}\.(zip|tar\.gz)$")
    asset = next((a for a in assets if want.search(a["name"])), None)
    if not asset:
        raise TransferError("No GitHub CLI build found for this computer; install it from https://cli.github.com.")
    bindir = tool_home() / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        arc = Path(td) / asset["name"]
        with urllib.request.urlopen(asset["browser_download_url"], timeout=300) as r, open(arc, "wb") as f:
            shutil.copyfileobj(r, f)
        if asset["name"].endswith(".zip"):
            with zipfile.ZipFile(arc) as z:
                member = next(n for n in z.namelist() if n.endswith("/bin/gh"))
                data = z.read(member)
        else:
            with tarfile.open(arc) as t:
                member = next(m for m in t.getmembers() if m.name.endswith("/bin/gh"))
                data = t.extractfile(member).read()
    target = bindir / "gh"
    target.write_bytes(data)
    target.chmod(0o755)
    return str(target)


def gh_logged_in(gh: Optional[str]) -> bool:
    return bool(gh) and run([gh, "auth", "status", "-h", "github.com"], check=False).returncode == 0


def can_access(url: str) -> bool:
    return run(["git", "ls-remote", "--heads", url], check=False).returncode == 0


def github_visibility(slug: str) -> str:
    """'private', 'public' or 'unknown'. An anonymous request sees only public repos."""
    gh = find_gh()
    if gh_logged_in(gh):
        p = run([gh, "repo", "view", slug, "--json", "visibility", "-q", ".visibility"], check=False)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip().lower()
    req = urllib.request.Request(f"https://api.github.com/repos/{slug}",
                                 headers={"User-Agent": "claude-transfer", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return "private" if json.loads(r.read().decode()).get("private") else "public"
    except urllib.error.HTTPError as e:
        return "private" if e.code == 404 else "unknown"
    except (urllib.error.URLError, OSError, ValueError):
        return "unknown"


def auth_help(url: str) -> str:
    return (f"Can't reach the vault {url} with your git login.\n"
            "Sign in to GitHub once on this computer:\n"
            f"  python3 {tool_home() / 'transfer.py'} login\n"
            "(downloads the GitHub CLI if needed and opens a browser sign-in), then try again.")


def vault_git_setup(vd: Path) -> None:
    """Stored project files must keep their exact bytes: no line-ending or filter conversion,
    whatever .gitattributes a project carries. info/attributes outranks every in-tree file."""
    attrs = vd / ".git" / "info" / "attributes"
    rule = "* -text !eol !filter -ident !working-tree-encoding\n"
    if not attrs.is_file() or attrs.read_text() != rule:
        attrs.parent.mkdir(parents=True, exist_ok=True)
        attrs.write_text(rule)


def clone_vault(url: str, vd: Path) -> subprocess.CompletedProcess:
    """Clone without checking out, so the attribute rules apply to the first checkout too."""
    vd.parent.mkdir(parents=True, exist_ok=True)
    p = run(["git", "clone", "-q", "--no-checkout", url, str(vd)], check=False)
    if p.returncode == 0:
        vault_git_setup(vd)
    return p


def vault_update(vd: Path, branch: str) -> None:
    """Make the local vault clone match the remote. The clone is a managed cache: every sync
    rebuilds its content from ~/.claude, so resetting it never loses anything."""
    vault_git_setup(vd)
    p = git(vd, "fetch", "-q", "origin", check=False)
    if p.returncode != 0:
        raise TransferError(auth_help(git_out(vd, "remote", "get-url", "origin") or "vault") + f"\n\n{p.stderr.strip()}", EXIT_AUTH)
    if git(vd, "rev-parse", "-q", "--verify", f"origin/{branch}", check=False).returncode == 0:
        git(vd, "checkout", "-q", "-B", branch, f"origin/{branch}")
        git(vd, "reset", "-q", "--hard", f"origin/{branch}")
        git(vd, "clean", "-q", "-fdx")
    else:
        git(vd, "checkout", "-q", "-B", branch, check=False)


def open_vault(cfg: dict) -> Path:
    url = cfg.get("vault_url")
    if not url:
        raise TransferError(
            "No vault yet. Create an EMPTY PRIVATE GitHub repo (e.g. 'claude-vault') and run:\n"
            "  transfer.py init <owner>/claude-vault\n"
            "or let the tool create it with the GitHub CLI:  transfer.py init --create claude-vault",
            EXIT_NO_VAULT)
    vd = vault_dir()
    if not (vd / ".git").is_dir():
        p = clone_vault(url, vd)
        if p.returncode != 0:
            raise TransferError(auth_help(url) + f"\n\n{p.stderr.strip()}", EXIT_AUTH)
    vault_update(vd, cfg.get("branch", "main"))
    return vd


def commit_identity(vd: Path) -> List[str]:
    if git_out(vd, "config", "user.email"):
        return []
    return ["-c", f"user.name=claude-transfer ({socket.gethostname().split('.')[0]})",
            "-c", "user.email=claude-transfer@users.noreply.github.com"]


def vault_commit_push(vd: Path, branch: str, message: str, url: str, allow_public: bool = False) -> str:
    # A folder once stored with a .git inside (before 2.1.4) sits in the index as a nested-repo
    # link, which hides its files from `git add`. The vault never holds real ones: drop them.
    links = [ln.split("\t", 1)[1] for ln in git(vd, "ls-files", "-s", "-z").stdout.split("\0") if ln.startswith("160000 ")]
    if links:
        git(vd, "rm", "-q", "--cached", "--", *links)
    git(vd, "add", "-A", "--force")  # ignore rules of this computer or of stored projects never apply
    if git(vd, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return "unchanged"
    slug = github_slug(url)
    if slug and not allow_public and github_visibility(slug) == "public":
        raise TransferError(f"{slug} is PUBLIC. The vault holds your full chat history, so nothing was pushed.\n"
                            "Make it private on GitHub (Settings → General → Change visibility) and run again.", EXIT_PUBLIC)
    git(vd, *commit_identity(vd), "commit", "-q", "-m", message)
    p = git(vd, "push", "-q", "-u", "origin", f"HEAD:{branch}", check=False)
    if p.returncode == 0:
        return "pushed"
    err = p.stderr.strip()
    if "rejected" in err or "fetch first" in err or "non-fast-forward" in err:
        return "rejected"
    if "Authentication" in err or "could not read Username" in err or "403" in err or "denied" in err.lower():
        raise TransferError(auth_help(url) + f"\n\n{err}", EXIT_AUTH)
    raise TransferError(f"Pushing the vault failed:\n{err}")


VAULT_README = """# Claude vault

Private storage for [claude-transfer](https://github.com/{plugin_repo}): Claude Code chats, memory
and working files, so any computer can continue exactly where another left off.
**Keep this repository private.** This page is rewritten on every `/transfer`.

**{count}**, last updated {updated}.

## Set up a new computer with everything

```
{one_liner}
```

It asks which projects you want when there is more than one. In any project afterwards, `/transfer` keeps
computers in sync.

{sections}
---
Without the installer: `git clone {vault_url} ~/.claude-transfer/vault && python3 ~/.claude-transfer/vault/tool/transfer.py setup {vault_spec}`.
List what's here from a terminal: `python3 ~/.claude-transfer/transfer.py list`.
"""


def one_liner(cfg: dict, only: Optional[str] = None) -> str:
    vault = github_slug(cfg.get("vault_url", "")) or cfg.get("vault_url", "<vault>")
    repo = cfg.get("plugin_repo") or "<owner>/claude-transfer"
    return (f"curl -fsSL https://raw.githubusercontent.com/{repo}/main/install.sh | sh -s -- {vault}"
            + (f" --only {only}" if only else ""))


def project_section(cfg: dict, pid: str, pj: dict, vd: Path) -> str:
    sessions = pj.get("sessions") or {}
    ordered = sorted(sessions.values(), key=lambda m: m.get("last_ts") or "", reverse=True)
    when = (pj.get("updated_at") or "")[:16].replace("T", " ")
    lines = [f"### {pj.get('name') or pid}", "",
             "| | |", "|---|---|",
             f"| Last synced | {when} UTC from **{pj.get('updated_by', '?')}** |",
             f"| Chats | {len(sessions)} |",
             f"| Files | {describe_files(pj.get('files')).replace('|', '/')} |",
             f"| Lives at | `~/{pj['home_relative']}` |" if pj.get("home_relative") else f"| Vault id | `{pid}` |"]
    if ordered:
        lines.append("")
        lines.append("Recent chats:")
        for m in ordered[:5]:
            title = (m.get("title") or m.get("last_prompt") or "untitled").replace("\n", " ")[:80]
            lines.append(f"- {(m.get('last_ts') or '')[:10]}: {title}" + (f" _(from {m['from_host']})_" if m.get("from_host") else ""))
    if (vd / "projects" / pid / "HANDOFF.md").is_file():
        lines.append(f"- Handoff note: [HANDOFF.md](projects/{pid}/HANDOFF.md)")
    lines += ["", "Restore only this project on a new computer:", "```", one_liner(cfg, pid), "```",
              "On a computer that's already set up:", "```",
              f"python3 ~/.claude-transfer/transfer.py setup --only {pid}", "```", ""]
    return "\n".join(lines)


def write_vault_meta(vd: Path, cfg: dict) -> None:
    (vd / "tool").mkdir(exist_ok=True)
    me = Path(__file__).resolve()
    if not (vd / "tool" / "transfer.py").is_file() or (vd / "tool" / "transfer.py").read_bytes() != me.read_bytes():
        shutil.copy2(me, vd / "tool" / "transfer.py")
    meta = load_json(vd / "vault.json", {})
    meta.update({"format": FORMAT, "tool_version": TOOL_VERSION})
    if cfg.get("plugin_repo"):
        meta["plugin_repo"] = cfg["plugin_repo"]
    save_json(vd / "vault.json", meta)
    cfg = dict(cfg, plugin_repo=cfg.get("plugin_repo") or meta.get("plugin_repo"))
    projects = vault_projects(vd)
    updated = max(((pj.get("updated_at") or "") for _, pj in projects), default="")[:16].replace("T", " ")
    text = VAULT_README.format(
        plugin_repo=cfg.get("plugin_repo") or "", one_liner=one_liner(cfg), vault_url=cfg.get("vault_url", ""),
        vault_spec=github_slug(cfg.get("vault_url", "")) or cfg.get("vault_url", ""),
        count=f"{len(projects)} project{'s' if len(projects) != 1 else ''}"
              + (": " + ", ".join(pj.get("name") or pid for pid, pj in projects) if projects else ""),
        updated=f"{updated} UTC" if updated else "never",
        sections="## Projects\n\n" + "\n".join(project_section(cfg, pid, pj, vd) for pid, pj in projects) if projects else "")
    if not (vd / "README.md").is_file() or read_text(vd / "README.md") != text:
        atomic_write_text(vd / "README.md", text, 0o644)


# =========================================================================== project identity

def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "project"


def git_toplevel(path: Path) -> Optional[Path]:
    out = git_out(path, "rev-parse", "--show-toplevel") if shutil.which("git") and path.is_dir() else None
    return Path(out).resolve() if out else None


def project_identity(project: Path) -> dict:
    remote = None
    if git_toplevel(project) == project:
        remote = git_out(project, "remote", "get-url", "origin")
    return {"name": project.name, "remote": normalize_remote(remote) if remote else None}


def find_pid(vd: Path, st: dict, project: Path, ident: dict) -> str:
    if str(project) in st["paths"]:
        return st["paths"][str(project)]
    for pj in sorted((vd / "projects").glob("*/project.json")):
        d = load_json(pj, {})
        other = d.get("identity") or {}
        if ident["remote"] and other.get("remote") == ident["remote"]:
            return pj.parent.name
        if not ident["remote"] and not other.get("remote") and d.get("name") == ident["name"]:
            return pj.parent.name
    key = ident["remote"] or f"local:{ident['name']}"
    base = re.sub(r"\.git$", "", ident["remote"].rsplit("/", 1)[-1]) if ident["remote"] else ident["name"]
    return f"{slug(base)}-{hashlib.sha256(key.encode()).hexdigest()[:6]}"


# =========================================================================== project files

# Rebuilt by package managers, often gigabytes, full of machine-specific binaries. Left out
# unless a project is synced 1:1 (`/transfer everything`).
DEFAULT_SKIP_DIRS = ["node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                     ".tox", ".gradle", "DerivedData", ".build", "Pods", ".next", ".nuxt", ".turbo", ".parcel-cache"]
DEFAULT_SKIP_FILES = [".DS_Store", "Thumbs.db"]
EVERYTHING = {"skip_dirs": [], "skip_files": []}


def default_rules(cfg: dict) -> dict:
    if cfg.get("files") == "everything":
        return dict(EVERYTHING)
    return {"skip_dirs": list(DEFAULT_SKIP_DIRS if cfg.get("skip_dirs") is None else cfg["skip_dirs"]),
            "skip_files": list(DEFAULT_SKIP_FILES)}


class HashCache:
    """sha256 of files, remembered by size and mtime, so re-syncing a big folder is quick."""

    def __init__(self):
        self.path = tool_home() / "hash-cache.json"
        self.data = load_json(self.path, {})
        self.dirty = False

    def sha(self, p: Path) -> str:
        st_ = p.stat()
        hit = self.data.get(str(p))
        if hit and hit[0] == st_.st_size and hit[1] == st_.st_mtime_ns:
            return hit[2]
        h = sha256_file(p)
        self.data[str(p)] = [st_.st_size, st_.st_mtime_ns, h]
        self.dirty = True
        return h

    def save(self) -> None:
        if self.dirty:
            tool_home().mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, json.dumps(self.data, separators=(",", ":")))
            self.dirty = False


_HASHES: Optional[HashCache] = None


def hashes() -> HashCache:
    global _HASHES
    if _HASHES is None:
        _HASHES = HashCache()
    return _HASHES


def walk_project(root: Path, skip_dirs: Set[str], skip_files: Set[str]) -> Tuple[List[str], List[List[str]], List[str]]:
    """Files, symlinks and empty folders under root. `.git` folders are never walked: git
    projects travel through their own repo plus a patch and bundles instead."""
    files: List[str] = []
    links: List[List[str]] = []
    empties: List[str] = []
    for dirpath, dirs, names in os.walk(root):
        here = Path(dirpath)
        rel_dir = here.relative_to(root)
        kept, content = [], 0
        for d in sorted(dirs):
            if d == ".git" or d in skip_dirs:
                continue
            if (here / d).is_symlink():
                links.append([(rel_dir / d).as_posix(), os.readlink(here / d)])
                content += 1
            else:
                kept.append(d)
        dirs[:] = kept
        for name in sorted(names):
            if name in skip_files or name == ".git":  # a worktree's .git file: git can't store it
                continue
            full, rel = here / name, (rel_dir / name).as_posix()
            if full.is_symlink():
                links.append([rel, os.readlink(full)])
            elif full.is_file():
                files.append(rel)
            else:
                continue
            content += 1
        if rel_dir != Path(".") and not kept and not content:
            empties.append(rel_dir.as_posix())
    return files, links, empties


def store_file(src: Path, dst: Path) -> int:
    """Copy into the vault, split into parts under PART_LIMIT (GitHub rejects files over 100 MB)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.stat().st_size <= PART_LIMIT:
        shutil.copy2(src, dst)
        return 0
    n = 0
    with open(src, "rb") as f:
        for chunk in iter(lambda: f.read(PART_LIMIT), b""):
            (dst.parent / f"{dst.name}.ctpart{n:03d}").write_bytes(chunk)
            n += 1
    return n


def store_bytes(data: bytes, dst: Path) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if len(data) <= PART_LIMIT:
        dst.write_bytes(data)
        return 0
    for n, i in enumerate(range(0, len(data), PART_LIMIT)):
        (dst.parent / f"{dst.name}.ctpart{n:03d}").write_bytes(data[i:i + PART_LIMIT])
    return (len(data) + PART_LIMIT - 1) // PART_LIMIT


def materialize(src: Path, parts: int, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() or dst.exists():
        dst.unlink()
    if not parts:
        shutil.copyfile(src, dst)
        return
    tmp = dst.with_name(f".{dst.name}.ct-tmp")
    with open(tmp, "wb") as out:
        for i in range(parts):
            out.write((src.parent / f"{src.name}.ctpart{i:03d}").read_bytes())
    os.replace(tmp, dst)


class FilesSnapshot:
    """A project's working files right now. Git projects: commit, branch, uncommitted changes
    (patch), every other file not in git (untracked AND ignored, e.g. .env), symlinks, empty
    folders. Plain folders: everything. Minus the project's skip rules."""

    def __init__(self, project: Path, rules: dict):
        self.project = project
        self.rules = rules
        skip_d, skip_f = set(rules.get("skip_dirs", [])), set(rules.get("skip_files", []))
        self.patch = b""
        m = {"kind": "tree", "remote": None, "head": None, "branch": None, "unpushed": 0, "changed_files": 0}
        files, links, empties = walk_project(project, skip_d, skip_f) if project.is_dir() else ([], [], [])
        if (project / ".git").exists() and git_toplevel(project) == project:
            pr = project
            m["remote"] = git_out(pr, "remote", "get-url", "origin")
            m["head"] = git_out(pr, "rev-parse", "-q", "--verify", "HEAD")
            m["branch"] = git_out(pr, "symbolic-ref", "-q", "--short", "HEAD") or "HEAD"
            m["kind"] = "git" if m["remote"] else "git-local"
            if m["head"]:
                self.patch = git(pr, "-c", "core.quotepath=true", "-c", "diff.noprefix=false", "-c",
                                 "diff.mnemonicprefix=false", "diff", "--binary", "--full-index", "--no-color",
                                 "--no-ext-diff", "HEAD", binary=True).stdout
                m["changed_files"] = len(re.findall(rb"^diff --git ", self.patch, re.M))
            tracked = set(git(pr, "ls-files", "-z").stdout.split("\0"))
            files = [f for f in files if f not in tracked]
            links = [ln for ln in links if ln[0] not in tracked]
            if m["remote"] and m["head"]:
                m["unpushed"] = int(git_out(pr, "rev-list", "--count", "HEAD", "--not", "--remotes=origin") or 0)
        entries = []
        for rel in files:
            pth = project / rel
            st_ = pth.stat()
            entries.append({"path": rel, "sha": hashes().sha(pth), "exec": bool(st_.st_mode & stat.S_IXUSR),
                            "size": st_.st_size, "mtime": st_.st_mtime})
        h = hashlib.sha256(f"{m['kind']}\n{m['head']}\n{m['branch']}\n".encode())
        h.update(self.patch)
        for e in entries:
            h.update(f"F{e['path']}\0{e['sha']}\0{e['exec']}\n".encode())
        for rel, target in links:
            h.update(f"L{rel}\0{target}\n".encode())
        for d in empties:
            h.update(f"D{d}\n".encode())
        m.update(files=entries, links=links, dirs=empties, digest=h.hexdigest(),
                 skip_dirs=sorted(skip_d), skip_files=sorted(skip_f))
        self.meta = m

    @property
    def digest(self) -> str:
        return self.meta["digest"]

    @property
    def clean(self) -> bool:
        return self.meta["kind"] != "tree" and not self.patch and not self.meta["files"] and not self.meta["links"]

    def summary(self) -> dict:
        m = self.meta
        out = {k: m[k] for k in ("kind", "remote", "head", "branch", "digest", "changed_files", "unpushed")}
        out.update(n_files=len(m["files"]), n_bytes=sum(e["size"] for e in m["files"]),
                   one_to_one=not m["skip_dirs"] and not m["skip_files"])
        return out

    def describe(self) -> str:
        return describe_files(self.summary())

    def write_to(self, vf: Path) -> List[str]:
        warnings = []
        shutil.rmtree(vf, ignore_errors=True)
        vf.mkdir(parents=True)
        m = json.loads(json.dumps(self.meta))
        for e in m["files"]:
            n = store_file(self.project / e["path"], vf / "files" / e["path"])
            if n:
                e["parts"] = n
        if self.patch:
            m["patch_parts"] = store_bytes(self.patch, vf / "worktree.patch")
        if m["head"] and (m["kind"] == "git-local" or m["unpushed"]):
            name = "repo.bundle" if m["kind"] == "git-local" else "unpushed.bundle"
            ref = m["branch"] if m["branch"] != "HEAD" else "HEAD"
            args = ["--all"] if m["kind"] == "git-local" else [ref, "--not", "--remotes=origin"]
            tmp = vf / f".{name}.tmp"
            git(self.project, "bundle", "create", str(tmp), *args, check=False)
            if tmp.is_file():
                m["bundle"] = name
                m["bundle_parts"] = store_file(tmp, vf / name)
                tmp.unlink()
            else:
                warnings.append(f"couldn't bundle unpushed commits ({name})")
        total = sum(e["size"] for e in m["files"])
        if total > 1024 ** 3:
            warnings.append(f"{human(total)} of files in this project's snapshot; the vault repo grows by changed files on each sync")
        save_json(vf / "files.json", m)
        return warnings


def describe_files(summary: Optional[dict]) -> str:
    if not summary:
        return "not synced"
    n = summary.get("n_files", 0)
    size = f", {human(summary['n_bytes'])}" if summary.get("n_bytes") else ""
    mode = " (1:1, everything)" if summary.get("one_to_one") else ""
    if summary.get("kind") == "tree":
        return f"plain folder, {n} file{'s' if n != 1 else ''}{size}{mode}"
    remote = summary.get("remote")
    where = (github_slug(remote) or remote) if remote else "local git repo (history in the vault)"
    bits = [f"{where} @ {summary.get('branch')} {(summary.get('head') or 'empty')[:7]}"]
    if summary.get("changed_files"):
        bits.append(f"{summary['changed_files']} uncommitted change(s)")
    if n:
        bits.append(f"{n} file(s) outside git, like .env{size}")
    if summary.get("unpushed"):
        bits.append(f"{summary['unpushed']} unpushed commit(s)")
    return ", ".join(bits) + mode


def _has_commit(repo: Path, sha: str) -> bool:
    return git(repo, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def _fetch_bundle(repo: Path, bundle: Path) -> None:
    heads = git(repo, "bundle", "list-heads", str(bundle), check=False).stdout.split()
    for ref in heads[1::2]:
        git(repo, "fetch", "-q", str(bundle), ref, check=False)


def missing_in_vault(vf: Path, meta: dict) -> List[str]:
    """Listed files the vault doesn't actually hold (e.g. skipped by git ignore rules before 2.1.4)."""
    return [e["path"] for e in meta.get("files", [])
            if not (vf / "files" / (e["path"] + ".ctpart000" if e.get("parts") else e["path"])).is_file()]


def apply_files(project: Path, vf: Path, force: bool = False, backup: Optional[Path] = None) -> None:
    """Make `project` identical to the vault's snapshot: same files, names, contents, modes,
    times, symlinks, empty folders. Without `force`, callers make sure nothing is lost; with
    `force`, whatever differed here is kept in `backup` (plus a git stash and branch)."""
    meta = load_json(vf / "files.json", {})
    kind = meta["kind"]
    missing = missing_in_vault(vf, meta)
    if missing:  # checked before touching anything, so the folder is never left half-done
        raise TransferError(f"{len(missing)} of this project's files are missing from the vault (e.g. {missing[0]}). "
                            "Run /transfer again on the computer that last synced it, then restore again.")
    skip_d, skip_f = set(meta.get("skip_dirs", [])), set(meta.get("skip_files", []))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    def keep(rel: str) -> None:
        if not backup:
            return
        src, dst = project / rel, backup / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            return
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
        elif src.is_file():
            shutil.copy2(src, dst)

    with tempfile.TemporaryDirectory() as td:
        tracked: Set[str] = set()
        if kind != "tree":
            if not (project / ".git").exists():
                if project.exists() and any(project.iterdir()):
                    if not (force and backup):
                        raise TransferError(f"{project} exists and is not a git checkout; left it alone.")
                    backup.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(project), str(backup / "previous-folder"))
                project.parent.mkdir(parents=True, exist_ok=True)
                if project.exists():
                    project.rmdir()
                if kind == "git":
                    p = run(["git", "clone", "-q", meta["remote"], str(project)], check=False)
                    if p.returncode != 0:
                        raise TransferError(f"Couldn't clone the project repo {meta['remote']}:\n{p.stderr.strip()}")
                else:
                    bundle = Path(td) / "repo.bundle"
                    materialize(vf / "repo.bundle", meta.get("bundle_parts", 0), bundle)
                    git(project.parent, "clone", "-q", str(bundle), str(project))
                    git(project, "remote", "remove", "origin", check=False)
            elif force:
                if git_out(project, "rev-parse", "-q", "--verify", "HEAD"):
                    git(project, "branch", "-f", f"claude-transfer-backup-{stamp}", "HEAD", check=False)
                if git(project, "status", "--porcelain", check=False).stdout.strip():
                    git(project, "stash", "push", "--include-untracked", "-q", "-m", f"claude-transfer backup {stamp}", check=False)
            elif git_out(project, "rev-parse", "-q", "--verify", "HEAD"):
                git(project, "reset", "-q", "--hard")
            head = meta.get("head")
            if head:
                if not _has_commit(project, head) and kind == "git":
                    git(project, "fetch", "-q", "origin", check=False)
                if not _has_commit(project, head) and meta.get("bundle"):
                    bundle = Path(td) / meta["bundle"]
                    materialize(vf / meta["bundle"], meta.get("bundle_parts", 0), bundle)
                    _fetch_bundle(project, bundle)
                if not _has_commit(project, head):
                    raise TransferError(f"Commit {head[:10]} isn't available (not pushed to the project's remote?).")
                if meta.get("branch") and meta["branch"] != "HEAD":
                    git(project, "checkout", "-q", "-f", "-B", meta["branch"], head)
                else:
                    git(project, "checkout", "-q", "-f", "--detach", head)
            if "patch_parts" in meta:
                patch = Path(td) / "worktree.patch"
                materialize(vf / "worktree.patch", meta["patch_parts"], patch)
                git(project, "apply", "--binary", "--whitespace=nowarn", str(patch))
            tracked = set(git(project, "ls-files", "-z").stdout.split("\0"))
        else:
            project.mkdir(parents=True, exist_ok=True)

        local_files, local_links, _ = walk_project(project, skip_d, skip_f)
        incoming = {e["path"]: e for e in meta.get("files", [])}
        inc_links = {rel: target for rel, target in meta.get("links", [])}
        for rel in sorted(set(local_files) - tracked - set(incoming) - set(inc_links)):
            keep(rel)
            (project / rel).unlink()
        for rel, _t in local_links:
            if rel not in tracked and rel not in inc_links:
                (project / rel).unlink()
        for rel, e in incoming.items():
            dst = project / rel
            if dst.is_dir() and not dst.is_symlink():
                keep(rel)
                shutil.rmtree(dst)
            if dst.is_symlink() or not dst.is_file() or hashes().sha(dst) != e["sha"]:
                if dst.is_file() and not dst.is_symlink():
                    keep(rel)
                materialize(vf / "files" / rel, e.get("parts", 0), dst)
            mode = dst.stat().st_mode
            xbits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
            dst.chmod(mode | xbits if e["exec"] else mode & ~xbits)
            os.utime(dst, (e["mtime"], e["mtime"]))
        for rel, target in inc_links.items():
            dst = project / rel
            if dst.is_symlink() and os.readlink(dst) == target:
                continue
            if dst.is_symlink() or dst.is_file():
                dst.unlink()
            elif dst.is_dir():
                keep(rel)
                shutil.rmtree(dst)
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(target, dst)
            except OSError:
                pass
        for d in meta.get("dirs", []):
            (project / d).mkdir(parents=True, exist_ok=True)


# =========================================================================== global Claude setup

USER_TOP_FILES = ["CLAUDE.md", "settings.json", "keybindings.json"]
USER_DIRS = ["agents", "commands", "skills", "output-styles", "hooks", "scripts", "rules"]
USER_SKIP_PREFIXES = ("skills/synced/",)  # claude.ai skills sync themselves


_MISSING = object()


def merge3(L: dict, R: dict, B: Optional[dict], prefer_local: bool) -> dict:
    """Three-way merge of two JSON objects. B is the version both sides last agreed on
    (None: never synced, so nothing either side has is dropped). Keys added on either side
    are kept, keys deleted on one side and untouched on the other go, objects merge key by
    key, lists merge item by item; a value changed on both sides goes to prefer_local's side."""
    B = B if isinstance(B, dict) else {}
    out = {}
    for k in list(L) + [k for k in R if k not in L]:
        l, r, b = L.get(k, _MISSING), R.get(k, _MISSING), B.get(k, _MISSING)
        if l == r:
            v = l
        elif l == b:
            v = r
        elif r == b:
            v = l
        elif isinstance(l, dict) and isinstance(r, dict):
            v = merge3(l, r, b if isinstance(b, dict) else None, prefer_local)
        elif isinstance(l, list) and isinstance(r, list):
            bl = b if isinstance(b, list) else []
            v = [x for x in l if not (x in bl and x not in r)] + [x for x in r if x not in l and x not in bl]
        elif l is _MISSING or r is _MISSING:
            v = r if l is _MISSING else l  # deleted on one side, changed on the other: keep the change
        else:
            v = l if prefer_local else r
        if v is not _MISSING:
            out[k] = v
    return out


class UserConfigSync:
    """Your global Claude Code setup: CLAUDE.md, settings, agents, commands, skills, output
    styles, hook scripts, user-level MCP servers and installed plugins. Two-way. JSON settings
    merge key by key (a computer's own settings are never dropped); the global CLAUDE.md merges
    by line on a computer's first sync; other files go to the newer edit."""

    def __init__(self, vd: Path, st: dict):
        self.base = vd / "user"
        self.cfg = config_dir()
        self.home = str(Path.home())
        self.rw = PathRewriter([(str(self.cfg), T_CFG), (self.home, T_HOME)])
        self.values = {T_CFG: str(self.cfg), T_HOME: self.home}
        self.first = not st.get("user_synced")
        self.backups = tool_home() / "backups" / dt.datetime.now().strftime("%Y%m%d-%H%M%S") / "user-config"
        self.got = self.sent = 0
        self.notes: List[str] = []
        self.pending_bases: Dict[Path, dict] = {}

    def _local_files(self) -> Dict[str, Path]:
        out: Dict[str, Path] = {}
        if not self.cfg.is_dir():
            return out
        for name in USER_TOP_FILES:
            if (self.cfg / name).is_file():
                out[name] = self.cfg / name
        for p in self.cfg.iterdir():
            if p.is_file() and p.suffix in (".sh", ".py", ".js", ".mjs", ".ts", ".md") and p.name not in out:
                out[p.name] = p
        for d in USER_DIRS:
            if (self.cfg / d).is_dir():
                for p in (self.cfg / d).rglob("*"):
                    rel = p.relative_to(self.cfg).as_posix()
                    if p.is_file() and not p.is_symlink() and not rel.startswith(USER_SKIP_PREFIXES):
                        out[rel] = p
        return out

    def _tok(self, b: bytes) -> bytes:
        try:
            return self.rw.text(b.decode("utf-8")).encode("utf-8")
        except UnicodeDecodeError:
            return b

    def _detok(self, b: bytes, as_json: bool) -> bytes:
        try:
            s = b.decode("utf-8")
        except UnicodeDecodeError:
            return b
        if TOKEN_MARK not in s:
            return b
        for k, v in self.values.items():
            s = s.replace(k, json.dumps(v)[1:-1] if as_json else v)
        return s.encode("utf-8")

    def run(self) -> None:
        index_path = self.base / "index.json"
        index = load_json(index_path, {})
        local = self._local_files()
        files = self.base / "files"
        remote = {p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()} if files.is_dir() else set()
        for rel in sorted(set(local) | remote):
            l, v = self.cfg / rel, files / rel
            lb = l.read_bytes() if rel in local else None
            vb = self._detok(v.read_bytes(), rel.endswith(".json")) if rel in remote else None
            rec = index.get(rel, {})
            if rel.endswith(".json") and self._merge_json(rel, l, v, lb, vb, rec, index):
                continue
            if lb == vb:
                continue
            if lb is not None and vb is not None and self.first and rel == "CLAUDE.md":
                self._merge_lines(rel, l, v, lb, vb, index)
                continue
            if lb is None or (vb is not None and rec.get("mtime", 0) > l.stat().st_mtime):
                if lb is not None:
                    self._backup(l, rel)
                atomic_write_bytes(l, vb, 0o755 if rec.get("exec") else 0o644)
                if rec.get("mtime"):
                    os.utime(l, (rec["mtime"], rec["mtime"]))
                self.got += 1
            else:
                v.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(v, self._tok(lb), 0o644)
                index[rel] = {"mtime": l.stat().st_mtime, "exec": bool(l.stat().st_mode & stat.S_IXUSR)}
                self.sent += 1
        if self.got or self.sent or not index_path.exists():
            save_json(index_path, index)
        for rel in sorted(r for r in set(local) | remote if r.endswith(".json")):  # agreed versions
            l, v = self.cfg / rel, files / rel
            if l.is_file() and v.is_file():
                try:
                    lj, vj = json.loads(l.read_bytes()), json.loads(self._detok(v.read_bytes(), True))
                except ValueError:
                    continue
                if isinstance(lj, dict) and lj == vj:
                    self.pending_bases[tool_home() / "user-base" / rel] = lj
        self._mcp()
        self._plugins_record()
        if self.got:
            self.notes.append(f"global Claude setup: {self.got} file(s) received" + (f" (previous ones in {self.backups})" if self.backups.exists() else ""))

    def commit_bases(self) -> None:
        """Call only after the vault holds this run's result (pushed, or nothing to push)."""
        for path, data in self.pending_bases.items():
            save_json(path, data)

    def _backup(self, l: Path, rel: str) -> None:
        dst = self.backups / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(l, dst)

    def _send(self, rel: str, l: Path, v: Path, data: bytes, index: dict) -> None:
        v.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(v, self._tok(data), 0o644)
        index[rel] = {"mtime": l.stat().st_mtime, "exec": bool(l.stat().st_mode & stat.S_IXUSR)}
        self.sent += 1

    def _merge_json(self, rel: str, l: Path, v: Path, lb: Optional[bytes], vb: Optional[bytes],
                    rec: dict, index: dict) -> bool:
        """Settings files on both sides: merge key by key against the last agreed version."""
        if lb is None or vb is None:
            return False
        try:
            L, R = json.loads(lb.decode("utf-8")), json.loads(vb.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        if not isinstance(L, dict) or not isinstance(R, dict):
            return False
        base_path = tool_home() / "user-base" / rel
        B = load_json(base_path, None)
        M = merge3(L, R, B, prefer_local=B is None or l.stat().st_mtime >= rec.get("mtime", 0))
        if M != L:
            self._backup(l, rel)
            atomic_write_text(l, json.dumps(M, indent=2, ensure_ascii=False) + "\n")
            self.got += 1
        if M != R:
            self._send(rel, l, v, json.dumps(M, indent=2, ensure_ascii=False).encode("utf-8") + b"\n", index)
        self.pending_bases[base_path] = M  # becomes the agreed version once the vault has it
        return True

    def _merge_lines(self, rel: str, l: Path, v: Path, lb: bytes, vb: bytes, index: dict) -> None:
        """First sync on this computer, both have their own CLAUDE.md: keep every line of both."""
        mine = lb.decode("utf-8", "surrogateescape").rstrip("\n").split("\n")
        seen = {x.strip() for x in mine if x.strip()}
        extra = [x for x in vb.decode("utf-8", "surrogateescape").split("\n") if x.strip() and x.strip() not in seen]
        if extra:
            self._backup(l, rel)
            atomic_write_text(l, "\n".join(mine + [""] + extra) + "\n")
            self.got += 1
        self._send(rel, l, v, l.read_bytes(), index)
    def _mcp(self) -> None:
        """User-level MCP servers (top of ~/.claude.json), merged by name, keys included."""
        gc = global_config_file()
        g = load_json(gc, None)
        vf = self.base / "mcp.json"
        vault = json.loads(self._detok(vf.read_bytes(), True)) if vf.is_file() else {}
        local = (g or {}).get("mcpServers") or {}
        merged = dict(vault)
        merged.update({n: c for n, c in local.items() if n not in vault})
        if merged != vault:
            atomic_write_bytes(vf, self._tok(json.dumps(merged, indent=2, sort_keys=True).encode()), 0o644)
        add = {n: c for n, c in vault.items() if n not in local}
        if g is not None and add:
            g.setdefault("mcpServers", {}).update(add)
            atomic_write_text(gc, json.dumps(g, indent=2, ensure_ascii=False) + "\n", 0o600)
            self.notes.append(f"MCP servers received: {', '.join(sorted(add))} (restart Claude to load them)")

    def _plugins_record(self) -> None:
        known = load_json(self.cfg / "plugins" / "known_marketplaces.json", {})
        installed = load_json(self.cfg / "plugins" / "installed_plugins.json", {}).get("plugins", {})
        vf = self.base / "plugins.json"
        vault = load_json(vf, {"marketplaces": {}, "plugins": []})
        mk = dict(vault.get("marketplaces", {}))
        for name, d in known.items():
            if isinstance(d, dict) and isinstance(d.get("source"), dict) and d["source"].get("source") in ("github", "git", "url"):
                mk.setdefault(name, d["source"])
        plugins = sorted(set(vault.get("plugins", [])) | set(installed))
        new = {"marketplaces": mk, "plugins": plugins}
        if new != vault:
            save_json(vf, new)

    def install_missing_plugins(self, claude: Optional[str]) -> None:
        if not claude:
            return
        vault = load_json(self.base / "plugins.json", {})
        known = load_json(self.cfg / "plugins" / "known_marketplaces.json", {})
        installed = set(load_json(self.cfg / "plugins" / "installed_plugins.json", {}).get("plugins", {}))
        for name, src in (vault.get("marketplaces") or {}).items():
            if name not in known:
                spec = src.get("repo") or src.get("url")
                if spec:
                    run([claude, "plugin", "marketplace", "add", spec], check=False)
        added = []
        for key in vault.get("plugins") or []:
            if key not in installed and run([claude, "plugin", "install", key], check=False).returncode == 0:
                added.append(key)
        if added:
            self.notes.append(f"plugins installed: {', '.join(added)}")


# =========================================================================== one project

def rules_for(vp: Path, pj: dict, cfg: dict, mode: Optional[str] = None) -> dict:
    """Which files a project's snapshot leaves out. Stored per project in the vault, so every
    computer uses the same rules: `--files everything` (1:1) or `--files default`."""
    if mode == "everything":
        pj["file_rules"] = dict(EVERYTHING)
    elif mode == "default":
        pj["file_rules"] = default_rules(cfg)
    if pj.get("file_rules"):
        return pj["file_rules"]
    fj = load_json(vp / "files" / "files.json", None)
    if fj and "skip_dirs" in fj:  # snapshots from before 2.1 recorded no rules: use the defaults
        return {"skip_dirs": fj["skip_dirs"], "skip_files": fj.get("skip_files", [])}
    return default_rules(cfg)


class ProjectSync:
    def __init__(self, project: Path, pid: str, vd: Path, cfg: dict, st: dict, args):
        self.project = project
        self.pid = pid
        self.vd = vd
        self.vp = vd / "projects" / pid
        self.vs = self.vp / "sessions"
        self.cfg = cfg
        self.args = args
        self.loc = Localizer(project)
        self.sdir = sessions_dir_for(project)
        self.pj = load_json(self.vp / "project.json", {})
        self.st = st["projects"].setdefault(pid, {})
        self.st.setdefault("sessions", {})
        self.host = socket.gethostname().split(".")[0]
        self.backups = tool_home() / "backups" / dt.datetime.now().strftime("%Y%m%d-%H%M%S") / pid
        self.secrets = SecretReport()
        self.notes: List[str] = []
        self.c = {"received": 0, "updated": 0, "sent": 0, "forked": 0, "kept": 0}
        self.files_status = ""
        self.new_forks: Dict[str, dict] = {}
        self._snap: Optional[FilesSnapshot] = None
        self.policy = "allow" if getattr(args, "allow_secrets", False) else \
            "redact" if getattr(args, "redact_secrets", False) else cfg.get("secrets", "allow")
        self.rules = rules_for(self.vp, self.pj, cfg, getattr(args, "files", None))

    # ------------------------------------------------------------------ helpers
    def backup(self, path: Path) -> None:
        if not path.exists():
            return
        try:
            rel = path.relative_to(config_dir())
        except ValueError:
            rel = Path("outside-claude-dir") / path.name
        dst = self.backups / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if path.is_dir():
            shutil.copytree(path, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(path, dst)

    def snap(self) -> FilesSnapshot:
        if self._snap is None:
            self._snap = FilesSnapshot(self.project, self.rules)
        return self._snap

    def vault_sessions_meta(self) -> dict:
        return self.pj.setdefault("sessions", {})

    def _write_local_session(self, sid: str, lines: List[str], src_sid: Optional[str] = None) -> None:
        target = self.sdir / f"{sid}.jsonl"
        if target.exists():
            self.backup(target)
            self.backup(self.sdir / sid)
        atomic_write_text(target, jsonl_text(lines), 0o600)
        sub = self.vs / (src_sid or sid)
        if sub.is_dir():
            if src_sid:
                copy_tree_mapped(sub, self.sdir / sid, lambda ls: retarget_session_lines(self.loc.detok_lines(ls), sid))
            else:
                copy_tree_mapped(sub, self.sdir / sid, self.loc.detok_lines)
        # keep recency order, inside Claude Code's cleanupPeriodDays window
        ts = parse_ts(session_meta(lines[-50:]).get("last_ts")) or time.time()
        mt = min(max(ts, time.time() - 86400), time.time())
        os.utime(target, (mt, mt))

    # ------------------------------------------------------------------ chats: vault -> here
    def merge_in_sessions(self) -> None:
        self.sdir.mkdir(parents=True, exist_ok=True)
        meta = self.vault_sessions_meta()
        for sid in sorted(vault_session_ids(self.vs)):
            text = read_vault_session_text(self.vs, sid)
            vsha = sha256_bytes(text.encode("utf-8", "surrogateescape"))
            if self.st["sessions"].get(sid, {}).get("vault_sha") == vsha:
                continue  # nothing new in the vault since this machine last synced it
            incoming = self.loc.detok_lines(split_lines(text))
            local_path = self.sdir / f"{sid}.jsonl"
            if not local_path.exists():
                self._write_local_session(sid, incoming)
                self.c["received"] += 1
                continue
            I, L = parse_entries(incoming), parse_entries(read_jsonl_lines(local_path))
            iu, lu = conv_uuids(I), conv_uuids(L)
            if iu == lu or (lu >= iu):
                continue  # same chat, or this machine is ahead
            if iu >= lu or covers(iu, L) or self._preserved_in_fork(sid, L):
                self._write_local_session(sid, incoming)
                self.c["updated"] += 1
                continue
            # Both machines continued this chat: keep yours, add theirs as its own chat.
            fsid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"claude-transfer-fork:{sid}:{last_conv_uuid(I)}"))
            if (self.sdir / f"{fsid}.jsonl").exists():
                continue
            m = meta.get(sid, {})
            title = f"{m.get('title') or 'Chat'} (from {m.get('from_host') or 'another computer'})"
            lines = retarget_session_lines(incoming, fsid) + [dumps_compact({"type": "ai-title", "aiTitle": title, "sessionId": fsid})]
            self._write_local_session(fsid, lines, src_sid=sid)
            self.new_forks[fsid] = {"forked_from": sid, "title": title}
            self.c["forked"] += 1
            self.notes.append(f'chat "{m.get("title") or sid}" was continued on two computers: '
                              f'both versions kept (theirs is "{title}")')

    def _preserved_in_fork(self, sid: str, local_entries: List[Optional[dict]]) -> bool:
        """This machine's version of `sid` already lives in the vault as a fork (made on the
        other machine), so taking the vault's `sid` loses nothing."""
        for fsid, m in self.vault_sessions_meta().items():
            if m.get("forked_from") == sid and vault_session_ids(self.vs) & {fsid}:
                fu = conv_uuids(parse_entries(self.loc.detok_lines(split_lines(read_vault_session_text(self.vs, fsid)))))
                if covers(fu, local_entries):
                    return True
        return False

    # ------------------------------------------------------------------ chats: here -> vault
    def pack_sessions(self) -> None:
        meta = self.vault_sessions_meta()
        if not self.sdir.is_dir():
            return
        for f in sorted(self.sdir.glob("*.jsonl")):
            sid = f.stem
            stt = f.stat()
            sst = self.st["sessions"].get(sid, {})
            have = vault_session_ids(self.vs)
            if (sid in have and sst.get("local_size") == stt.st_size and sst.get("local_mtime_ns") == stt.st_mtime_ns
                    and sst.get("vault_sha") == sha256_bytes(read_vault_session_text(self.vs, sid).encode("utf-8", "surrogateescape"))):
                continue
            lines, _ = close_dangling_tool_calls(read_jsonl_lines(f))
            if self.policy == "redact":
                lines = redact_transcript(lines, self.secrets, f.name)
            tok = self.loc.tok_lines(lines)
            if self.policy == "ask":
                old = set(split_lines(read_vault_session_text(self.vs, sid))) if sid in have else set()
                hits = scan_text_for_secrets("\n".join(ln for ln in tok if ln not in old))
                if hits:
                    self.secrets.add(f"chat {sid[:8]}", hits)
            if write_vault_session(self.vs, sid, tok):
                self.c["sent"] += 1
            sub = self.sdir / sid
            if sub.is_dir():
                fn = self.loc.tok_lines if self.policy != "redact" else \
                    (lambda ls: self.loc.tok_lines(redact_transcript(ls, self.secrets, sid)))
                copy_tree_mapped(sub, self.vs / sid, fn)
            info = session_meta(lines)
            prev = meta.get(sid, {})
            entry = dict(prev)
            entry.update({k: info[k] for k in ("title", "first_ts", "last_ts", "messages", "claude_version", "last_prompt")})
            entry["title"] = info["title"] or prev.get("title")
            if info.get("last_ts") != prev.get("last_ts") or "from_host" not in prev:
                entry["from_host"] = self.host
            if sid in self.new_forks:
                entry.update(self.new_forks[sid])
            meta[sid] = entry
        dated = [(m.get("last_ts") or "", s) for s, m in meta.items()]
        self.pj["latest_session"] = max(dated)[1] if dated else None

    # ------------------------------------------------------------------ memory, history, settings
    def sync_memory(self) -> None:
        vm, lm = self.vp / "memory", self.sdir / "memory"
        rec = self.pj.setdefault("memory", {})
        names: Set[str] = set()
        for base in (vm, lm):
            if base.is_dir():
                names |= {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}
        got = sent = 0
        for rel in sorted(names):
            v, l = vm / rel, lm / rel
            vtext = self.loc.detok_text(read_text(v)) if v.is_file() else None
            ltext = read_text(l) if l.is_file() else None
            if vtext == ltext:
                continue
            if ltext is None:
                atomic_write_text(l, vtext, 0o644)
                m = rec.get(rel, {}).get("mtime")
                if m:
                    os.utime(l, (m, m))
                got += 1
            elif vtext is None or (rel != "MEMORY.md" and l.stat().st_mtime >= rec.get(rel, {}).get("mtime", 0)):
                atomic_write_text(v, self.loc.tok_text(ltext), 0o644)
                rec[rel] = {"mtime": l.stat().st_mtime}
                sent += 1
            elif rel == "MEMORY.md":
                seen = {x.strip() for x in ltext.splitlines() if x.strip()}
                extra = [x for x in vtext.splitlines() if x.strip() and x.strip() not in seen]
                merged = ltext.rstrip("\n").split("\n") + extra
                text = "\n".join(merged) + "\n"
                if extra:
                    self.backup(l)
                    atomic_write_text(l, text)
                    got += 1
                atomic_write_text(v, self.loc.tok_text(text), 0o644)
                rec[rel] = {"mtime": l.stat().st_mtime}
            else:
                self.backup(l)
                atomic_write_text(l, vtext)
                m = rec[rel]["mtime"]
                os.utime(l, (m, m))
                got += 1
        if got or sent:
            self.notes.append(f"memory: {got} received, {sent} sent")

    def sync_history(self) -> None:
        vh, lh = self.vp / "history.jsonl", config_dir() / "history.jsonl"
        projects = {str(a) for a in aliases(self.project)}

        def key(d):
            return (d.get("timestamp"), d.get("sessionId"), str(d.get("display"))[:500])
        vault = [d for d in parse_entries(read_jsonl_lines(vh)) if d] if vh.is_file() else []
        local_lines = read_jsonl_lines(lh) if lh.is_file() else []
        local = parse_entries(local_lines)
        lkeys = {key(d) for d in local if d}
        mine = [d for d in local if d and d.get("project") in projects]
        vkeys = {key(d) for d in vault}
        to_vault = [{k: v for k, v in d.items() if k != "project"} for d in mine if key(d) not in vkeys]
        to_local = [dict(d, project=str(self.project)) for d in vault if key(d) not in lkeys]
        if to_vault:
            allv = sorted(vault + to_vault, key=lambda d: float(d.get("timestamp") or 0))
            atomic_write_text(vh, jsonl_text([dumps_compact(d) for d in allv]), 0o644)
        if to_local:
            rows = [(float(d.get("timestamp") or 0) if d else 0.0, i, ln) for i, (d, ln) in enumerate(zip(local, local_lines))]
            rows += [(float(d.get("timestamp") or 0), len(rows) + i, dumps_compact(d)) for i, d in enumerate(to_local)]
            rows.sort(key=lambda r: (r[0], r[1]))
            atomic_write_text(lh, jsonl_text([r[2] for r in rows]), 0o600)

    def sync_claude_json(self) -> None:
        vf = self.vp / "claude-json.json"
        vault = json.loads(self.loc.detok_text(read_text(vf))) if vf.is_file() else {}
        gc = global_config_file()
        g = load_json(gc, None)
        entry = (g or {}).get("projects", {}).get(str(self.project)) if g else None
        new_vault = json.loads(json.dumps(vault))
        if entry:
            for k in ("allowedTools", "enabledMcpjsonServers", "disabledMcpjsonServers", "mcpContextUris"):
                cur = new_vault.get(k) or []
                new_vault[k] = cur + [x for x in (entry.get(k) or []) if x not in cur]
            servers = entry.get("mcpServers") or {}
            shared = servers if self.policy == "allow" else redact_mcp(servers)
            new_vault.setdefault("mcpServers", {}).update({n: c for n, c in shared.items() if n not in new_vault.get("mcpServers", {})})
        new_vault = {k: v for k, v in new_vault.items() if v}
        if new_vault != vault:
            atomic_write_text(vf, self.loc.tok_text(json.dumps(new_vault, indent=2, ensure_ascii=False, sort_keys=True)) + "\n", 0o644)
        if g is None:
            return
        proj = g.setdefault("projects", {}).setdefault(str(self.project), {})
        changed = []
        for k in ("allowedTools", "enabledMcpjsonServers", "disabledMcpjsonServers", "mcpContextUris"):
            add = [x for x in (vault.get(k) or []) if x not in (proj.get(k) or [])]
            if add:
                proj[k] = (proj.get(k) or []) + add
                changed.append(k)
        servers = proj.setdefault("mcpServers", {})
        for name, conf in (vault.get("mcpServers") or {}).items():
            if name not in servers:
                if REDACTED in json.dumps(conf):
                    self.notes.append(f"MCP server '{name}' needs its secrets re-entered here (claude mcp add …)")
                    continue
                servers[name] = conf
                changed.append(f"mcp:{name}")
        if changed:
            self.backup(gc)
            atomic_write_text(gc, json.dumps(g, indent=2, ensure_ascii=False) + "\n", 0o600)
            self.notes.append(f"settings received: {', '.join(changed)} (restart Claude to load MCP servers)")

    def sync_project_local(self) -> None:
        rec = self.pj.setdefault("project_local", {})
        for rel in PROJECT_LOCAL_FILES:
            l, v = self.project / rel, self.vp / "project-local" / rel
            lt = read_text(l) if l.is_file() else None
            vt = self.loc.detok_text(read_text(v)) if v.is_file() else None
            if lt == vt:
                continue
            if lt is not None and (vt is None or l.stat().st_mtime >= rec.get(rel, 0)):
                atomic_write_text(v, self.loc.tok_text(lt), 0o644)
                rec[rel] = l.stat().st_mtime
            elif self.project.is_dir():
                if l.exists():
                    self.backup(l)
                atomic_write_text(l, vt, 0o644)
                os.utime(l, (rec.get(rel, time.time()),) * 2)

    def sync_extras(self) -> None:
        cfg = config_dir()
        sids = {p.stem for p in self.sdir.glob("*.jsonl")} if self.sdir.is_dir() else set()
        for kind in ("file-history", "tasks"):
            for sid in sids:
                for src, dst in ((cfg / kind / sid, self.vp / "extras" / kind / sid), (self.vp / "extras" / kind / sid, cfg / kind / sid)):
                    if src.is_dir():
                        for p in src.rglob("*"):
                            t = dst / p.relative_to(src)
                            if p.is_file() and not t.exists():
                                t.parent.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(p, t)
        for src, dst in ((cfg / "todos", self.vp / "extras" / "todos"), (self.vp / "extras" / "todos", cfg / "todos")):
            if src.is_dir():
                for p in src.iterdir():
                    if p.is_file() and any(p.name.startswith(s) for s in sids) and not (dst / p.name).exists():
                        dst.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, dst / p.name)

    # ------------------------------------------------------------------ files
    def files_in(self, force: bool = False) -> None:
        """Bring the vault's files here when that loses nothing: the folder is missing, it is
        exactly what this computer last synced, or (git) it is clean and behind. With `force`
        (first restore on a computer) make it identical anyway, keeping what was here."""
        summary = self.pj.get("files")
        vf = self.vp / "files"
        if not summary or not (vf / "files.json").is_file():
            return
        src = self.pj.get("files_from", "the vault")
        if not self.project.exists():
            apply_files(self.project, vf)
            self._snap = None
            self.files_status = f"received from {src}: {self.snap().describe()}"
            return
        snap = self.snap()
        if snap.digest == summary["digest"]:
            return
        meta = load_json(vf / "files.json", {})
        same = meta.get("kind") == snap.meta["kind"] and (
            meta.get("kind") != "git" or normalize_remote(meta.get("remote") or "") == normalize_remote(snap.meta.get("remote") or ""))
        behind = same and snap.clean and (
            not snap.meta["head"] or not meta.get("head") or snap.meta["head"] == meta["head"] or
            git(self.project, "merge-base", "--is-ancestor", snap.meta["head"], meta["head"], check=False).returncode == 0)
        if same and (snap.digest == self.st.get("files_digest") or behind):
            apply_files(self.project, vf)
            self._snap = None
            self.files_status = f"received from {src}: {self.snap().describe()}"
        elif force:
            backup = self.backups / "files"
            apply_files(self.project, vf, force=True, backup=backup)
            self._snap = None
            self.files_status = f"made identical to {src}'s copy: {self.snap().describe()}"
            extra = " and in git (stash + branch claude-transfer-backup-*)" if meta.get("kind") != "tree" else ""
            self.notes.append(f"what was in this folder before is kept in {backup}{extra}")

    def files_out(self) -> None:
        if not self.project.is_dir():
            return
        snap = self.snap()
        summary = self.pj.get("files")
        last = self.st.get("files_digest")
        vf = self.vp / "files"
        if summary and snap.digest == summary.get("digest") and not missing_in_vault(vf, load_json(vf / "files.json", {})):
            self.files_status = self.files_status or f"in sync: {snap.describe()}"
            return
        if summary and summary.get("digest") != last and (self.vp / "files" / "files.json").is_file():
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            keep = self.vp / "conflicts" / f"{stamp}-{self.pj.get('files_from', 'other')}"
            shutil.copytree(self.vp / "files", keep)
            self.notes.append(f"files changed on both computers: kept this computer's, the other version is saved "
                              f"in the vault at projects/{self.pid}/conflicts/{keep.name}")
        if self.policy == "ask":
            texts = [("worktree.patch", snap.patch.decode("utf-8", "replace"))]
            for e in snap.meta["files"]:
                if e["size"] < 2 * 1024 * 1024:
                    try:
                        texts.append((e["path"], (self.project / e["path"]).read_text(encoding="utf-8")))
                    except (UnicodeDecodeError, OSError):
                        pass
            for where, t in texts:
                hits = scan_text_for_secrets(t)
                if hits:
                    self.secrets.add(f"file {where}", hits)
        for w in snap.write_to(self.vp / "files"):
            self.notes.append(w)
        self.pj["files"] = snap.summary()
        self.pj["files_from"] = self.host
        self.files_status = f"sent: {snap.describe()}"

    # ------------------------------------------------------------------ phases
    def merge_in(self, files: bool = True, force_files: bool = False) -> None:
        if files:
            try:
                self.files_in(force_files)
            except TransferError as e:
                self.notes.append(f"files not updated: {e}")
                self.project.mkdir(parents=True, exist_ok=True)
        self.merge_in_sessions()
        self.sync_memory()
        self.sync_history()
        self.sync_claude_json()
        self.sync_project_local()
        self.sync_extras()

    def pack_out(self, handoff: Optional[str], files: bool = True) -> None:
        self.pack_sessions()
        self.sync_extras()
        if files:
            self.files_out()
        if handoff and handoff.strip():
            atomic_write_text(self.vp / "HANDOFF.md",
                              f"_Written {now_iso()[:16].replace('T', ' ')} UTC on {self.host}_\n\n{handoff.strip()}\n", 0o644)
        machine = self.cfg["machine_id"]
        self.pj.update({"format": FORMAT, "id": self.pid, "name": self.project.name,
                        "identity": project_identity(self.project)})
        home = str(Path.home())
        if str(self.project).startswith(home + os.sep):
            self.pj["home_relative"] = str(self.project)[len(home) + 1:].replace(os.sep, "/")
        self.pj.setdefault("locations", {})[machine] = {"host": self.host, "path": str(self.project)}
        old = load_json(self.vp / "project.json", {})
        bare = lambda d: {k: v for k, v in d.items() if k not in ("updated_at", "updated_by")}  # noqa: E731
        vault_changed = git(self.vd, "status", "--porcelain", "--", f"projects/{self.pid}", check=False).stdout.strip()
        if bare(old) != bare(self.pj) or vault_changed or not old:
            self.pj.update(updated_at=now_iso(), updated_by=self.host)
        save_json(self.vp / "project.json", self.pj)

    def record_state(self, st: dict) -> None:
        for sid in vault_session_ids(self.vs):
            f = self.sdir / f"{sid}.jsonl"
            vsha = sha256_bytes(read_vault_session_text(self.vs, sid).encode("utf-8", "surrogateescape"))
            entry = {"vault_sha": vsha}
            if f.is_file():
                s = f.stat()
                entry.update(local_size=s.st_size, local_mtime_ns=s.st_mtime_ns)
            self.st["sessions"][sid] = entry
        if self.project.is_dir() and self.pj.get("files"):
            self._snap = None
            d = self.snap().digest
            if d == self.pj["files"].get("digest"):
                self.st["files_digest"] = d
        self.st["path"] = str(self.project)
        st["paths"][str(self.project)] = self.pid

    def local_chat_count(self) -> int:
        return len(list(self.sdir.glob("*.jsonl"))) if self.sdir.is_dir() else 0


# =========================================================================== commands

def cmd_init(args) -> int:
    cfg = get_config()
    if args.plugin_repo:
        cfg["plugin_repo"] = args.plugin_repo
    if args.create:
        gh = install_gh()
        if not gh_logged_in(gh):
            raise TransferError("Sign in to GitHub first:  transfer.py login", EXIT_AUTH)
        p = run([gh, "repo", "create", args.create, "--private", "--description",
                 "Claude Code context vault (claude-transfer). Keep private."], check=False)
        if p.returncode != 0 and "already exists" not in (p.stderr + p.stdout):
            raise TransferError(f"Couldn't create the repo:\n{p.stderr.strip()}")
        url = run([gh, "repo", "view", args.create, "--json", "url", "-q", ".url"]).stdout.strip() + ".git"
    elif args.vault:
        url = expand_repo(args.vault)
    else:
        raise TransferError("Give the vault repo (owner/name or URL), or --create NAME.")
    slug_ = github_slug(url)
    if slug_ and github_visibility(slug_) == "public":
        raise TransferError(f"{slug_} is public. Use a PRIVATE repository for the vault.", EXIT_PUBLIC)
    vd = vault_dir()
    if vd.exists():
        old = vd.with_name(f"vault.old-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}")
        vd.rename(old)
        say(f"(previous vault clone moved to {old})")
    p = clone_vault(url, vd)
    if p.returncode != 0:
        raise TransferError(auth_help(url) + f"\n\n{p.stderr.strip()}", EXIT_AUTH)
    cfg["vault_url"] = url
    save_config(cfg)
    branch = cfg.get("branch", "main")
    git(vd, "checkout", "-q", "-B", branch, check=False)
    if git(vd, "rev-parse", "-q", "--verify", f"origin/{branch}", check=False).returncode == 0:
        git(vd, "reset", "-q", "--hard", f"origin/{branch}")
    write_vault_meta(vd, cfg)
    vault_commit_push(vd, branch, "Set up claude-transfer vault", url)
    install_self()
    say(f"Vault ready: {url}")
    say(f"Set up another computer with:\n  {one_liner(cfg)}")
    return 0


def install_self() -> Path:
    """Keep a copy of this script at ~/.claude-transfer/transfer.py for terminal use."""
    me = Path(__file__).resolve()
    dst = tool_home() / "transfer.py"
    if not dst.exists() or (dst.resolve() != me and dst.read_bytes() != me.read_bytes()):
        tool_home().mkdir(parents=True, exist_ok=True)
        shutil.copy2(me, dst)
    return dst


def cmd_sync(args) -> int:
    global VERBOSE
    if args.quiet:
        VERBOSE = False
    cfg = get_config()
    project = locate_project(args.project)
    handoff = sys.stdin.read() if args.handoff == "-" else (Path(args.handoff).read_text() if args.handoff else None)
    with Lock():
        vd = open_vault(cfg)
        branch = cfg.get("branch", "main")
        for attempt in range(4):
            if attempt:
                vault_update(vd, branch)
            st = load_state()
            us = None
            if not args.no_global:
                us = UserConfigSync(vd, st)
                us.run()
                us.install_missing_plugins(find_claude())
            pid = find_pid(vd, st, project, project_identity(project))
            ps = ProjectSync(project, pid, vd, cfg, st, args)
            ps.merge_in(files=not args.no_files)
            ps.pack_out(handoff, files=not args.no_files)
            if us:
                ps.notes = us.notes + ps.notes
            if ps.secrets.total and ps.policy == "ask":
                raise TransferError(
                    f"Possible secrets in what would be synced (nothing was pushed):\n{ps.secrets.render()}\n"
                    "Choose once how to handle them:\n"
                    "  transfer.py config secrets redact   mask them in chats (recommended)\n"
                    "  transfer.py config secrets allow    sync as-is (the vault is private)\n"
                    "or pass --redact-secrets / --allow-secrets for this run.", EXIT_SECRETS)
            write_vault_meta(vd, cfg)
            n = ps.c
            msg = (f"{project.name}: sync from {ps.host} ({n['sent']} chat(s) sent"
                   + (f", {n['received'] + n['updated']} received" if n["received"] + n["updated"] else "") + ")")
            res = vault_commit_push(vd, branch, msg, cfg["vault_url"], getattr(args, "allow_public", False))
            if res == "rejected":
                say("Vault changed meanwhile; merging again…")
                continue
            ps.record_state(st)
            if us:
                us.commit_bases()
                st["user_synced"] = True
            save_state(st)
            install_self()
            report_sync(ps, cfg, res)
            return 0
    raise TransferError("The vault kept changing during sync; run it again.")


def report_sync(ps: ProjectSync, cfg: dict, res: str) -> None:
    c = ps.c
    vault = github_slug(cfg["vault_url"]) or cfg["vault_url"]
    say(f'Synced "{ps.project.name}" with vault {vault}' + (" (nothing new)" if res == "unchanged" else ""))
    chats = [f"{ps.local_chat_count()} on this computer"]
    if c["sent"]:
        chats.append(f"{c['sent']} sent")
    if c["received"] or c["updated"]:
        chats.append(f"{c['received'] + c['updated']} received")
    if c["forked"]:
        chats.append(f"{c['forked']} added as separate chat(s)")
    say(f"  chats: {', '.join(chats)}")
    if ps.files_status:
        say(f"  files: {ps.files_status}")
    for n in ps.notes:
        say(f"  · {n}")
    latest = ps.pj.get("latest_session")
    if latest:
        title = (ps.pj.get("sessions", {}).get(latest) or {}).get("title")
        say(f'  latest chat: "{title or latest}"  →  claude --resume {latest}')
    say(f"\nContinue on any computer:\n  {one_liner(cfg)}")
    say("(Already set up there? Open the project and run /transfer.)")


def cmd_pull(args) -> int:
    """Bring the vault's chats and files for this project here, without pushing."""
    global VERBOSE
    if args.quiet:
        VERBOSE = False
    cfg = get_config()
    project = locate_project(args.project)
    with Lock():
        vd = open_vault(cfg)
        st = load_state()
        pid = find_pid(vd, st, project, project_identity(project))
        if not (vd / "projects" / pid).is_dir():
            say(f"The vault has nothing for {project.name} yet. Run /transfer to add it.")
            return 0
        if not args.no_global:
            us = UserConfigSync(vd, st)
            us.run()
            us.install_missing_plugins(find_claude())
            st["user_synced"] = True
        ps = ProjectSync(project, pid, vd, cfg, st, args)
        ps.merge_in(files=not args.no_files)
        ps.record_state(st)
        save_state(st)
    say(f'Pulled "{project.name}": {ps.c["received"] + ps.c["updated"]} chat(s) received, {ps.c["forked"]} kept as separate chats')
    if ps.files_status:
        say(f"  files: {ps.files_status}")
    for n in ps.notes:
        say(f"  · {n}")
    return 0


def find_claude() -> Optional[str]:
    local = Path.home() / ".local" / "bin" / "claude"
    return shutil.which("claude") or (str(local) if local.exists() else None)


def ensure_claude_cli(interactive: bool) -> Optional[str]:
    claude = find_claude()
    if claude:
        return claude
    say("Claude Code is not installed on this computer.")
    if interactive and ask("Install it now (official installer from claude.ai)? [Y/n] "):
        subprocess.run("curl -fsSL https://claude.ai/install.sh | bash", shell=True)
        return shutil.which("claude") or (str(Path.home() / ".local/bin/claude") if (Path.home() / ".local/bin/claude").exists() else None)
    say("  Install it with:  curl -fsSL https://claude.ai/install.sh | bash")
    return None


def ensure_vault_access(url: str, interactive: bool) -> None:
    if can_access(url):
        return
    if not github_slug(url):
        raise TransferError(f"Can't reach {url}.", EXIT_AUTH)
    if not interactive:
        raise TransferError(auth_help(url), EXIT_AUTH)
    say("Sign in to GitHub so this computer can reach your private vault.")
    cmd_login(None)
    if not can_access(url):
        raise TransferError(auth_help(url), EXIT_AUTH)


def choose_location(pj: dict, st: dict, pid: str, root: Optional[str]) -> Path:
    for path, p in st["paths"].items():
        if p == pid:
            return Path(path)
    name = pj.get("name") or pid
    if root:
        return Path(root).expanduser().resolve() / name
    if pj.get("home_relative"):
        cand = Path.home() / pj["home_relative"]
    else:
        cand = Path.home() / "Projects" / name
    ident = pj.get("identity") or {}
    if cand.exists() and ident.get("remote") and (cand / ".git").exists():
        here = project_identity(cand.resolve()).get("remote")
        if here and here != ident["remote"]:
            cand = Path.home() / "Projects" / name
    return cand.resolve() if cand.exists() else cand


def vault_projects(vd: Path) -> List[Tuple[str, dict]]:
    out = [(f.parent.name, load_json(f, {})) for f in (vd / "projects").glob("*/project.json")]
    return sorted(out, key=lambda x: x[1].get("updated_at") or "", reverse=True)


def pick_projects(projects: List[Tuple[str, dict]], only: Optional[str], interactive: bool) -> List[Tuple[str, dict]]:
    """--only takes names, parts of names or vault ids, comma-separated, any case."""
    if only:
        wanted = [w.strip().lower() for w in only.split(",") if w.strip()]
        chosen = [(pid, pj) for pid, pj in projects
                  if any(w == pid or w in (pj.get("name") or "").lower() for w in wanted)]
        if not chosen:
            names = "\n  ".join(pj.get("name") or pid for pid, pj in projects) or "(none)"
            raise TransferError(f"No project in the vault matches '{only}'. The vault has:\n  {names}")
        return chosen
    if interactive and len(projects) > 1:
        say("Your vault has these projects:")
        for i, (pid, pj) in enumerate(projects, 1):
            say(f"  {i}. {pj.get('name') or pid}   (last synced {(pj.get('updated_at') or '')[:10]} from {pj.get('updated_by', '?')})")
        try:
            ans = input("Set up which? [Enter = all, or numbers like 1,3] ").strip()
        except EOFError:
            ans = ""
        if ans:
            idx = {int(x) for x in re.findall(r"\d+", ans)}
            return [p for i, p in enumerate(projects, 1) if i in idx]
    return projects


def cmd_list(_args) -> int:
    cfg = get_config()
    with Lock():
        vd = open_vault(cfg)
    st = load_state()
    here = {pid: path for path, pid in st["paths"].items()}
    projects = vault_projects(vd)
    say(f"Vault {github_slug(cfg['vault_url']) or cfg['vault_url']}: {len(projects)} project(s)")
    for pid, pj in projects:
        latest = (pj.get("sessions") or {}).get(pj.get("latest_session") or "", {})
        say(f"\n  {pj.get('name') or pid}   [{pid}]")
        say(f"    {len(pj.get('sessions') or {})} chat(s), last synced {(pj.get('updated_at') or '')[:16].replace('T', ' ')} from {pj.get('updated_by', '?')}")
        if latest.get("title"):
            say(f'    latest chat: "{latest["title"]}"')
        say(f"    on this computer: {here.get(pid, 'not set up')}")
    say("\nSet up one:  transfer.py setup --only <part of its name>")
    return 0


def cmd_setup(args) -> int:
    """New computer: sign in, clone the vault, put every project and chat in place."""
    use_real_terminal()
    cfg = get_config()
    interactive = is_tty() and not args.yes
    if args.plugin_repo:
        cfg["plugin_repo"] = args.plugin_repo
    url = expand_repo(args.vault) if args.vault else cfg.get("vault_url")
    if not url:
        raise TransferError("Which vault? e.g.  transfer.py setup <owner>/claude-vault", EXIT_NO_VAULT)
    claude = None if args.no_claude else ensure_claude_cli(interactive)
    ensure_vault_access(url, interactive)
    vd = vault_dir()
    if (vd / ".git").is_dir() and normalize_remote(git_out(vd, "remote", "get-url", "origin") or "") != normalize_remote(url):
        vd.rename(vd.with_name(f"vault.old-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"))
    cfg["vault_url"] = url
    save_config(cfg)
    install_self()
    results = []
    with Lock():
        vd = open_vault(cfg)
        if not cfg.get("plugin_repo"):
            cfg["plugin_repo"] = load_json(vd / "vault.json", {}).get("plugin_repo")
            save_config(cfg)
        if claude and cfg.get("plugin_repo") and not args.no_plugin:
            say("Installing the /transfer plugin into Claude Code…")
            run([claude, "plugin", "marketplace", "add", cfg["plugin_repo"]], check=False)
            p = run([claude, "plugin", "install", f"{PLUGIN}@{MARKETPLACE}"], check=False)
            if p.returncode != 0 and "already" not in (p.stdout + p.stderr).lower():
                say(f"  (plugin install: {(p.stderr or p.stdout).strip()[:200]})")
        st = load_state()
        if not args.no_global:
            us = UserConfigSync(vd, st)
            us.run()
            if not args.no_plugin:
                us.install_missing_plugins(claude)
            st["user_synced"] = True
            for n in us.notes:
                say(f"  · {n}")
        for pid, pj in pick_projects(vault_projects(vd), args.only, interactive):
            path = choose_location(pj, st, pid, args.root)
            ps = ProjectSync(path, pid, vd, cfg, st, args)
            ps.merge_in(files=not args.no_files, force_files=not ps.st.get("files_digest") and not args.keep_local)
            ps.record_state(st)
            save_state(st)
            results.append(ps)
    save_config(cfg)
    if not results:
        say("The vault has no projects yet. Open a project in Claude Code and run /transfer.")
        return 0
    say(f"\nReady. {len(results)} project(s) from {github_slug(url) or url}:")
    best = None
    for ps in results:
        latest = ps.pj.get("latest_session")
        m = (ps.pj.get("sessions") or {}).get(latest or "", {})
        say(f"  {ps.project}\n    chats: {ps.local_chat_count()}   files: {ps.files_status or 'unchanged'}"
            + (f'\n    latest: "{m.get("title") or latest}"' if latest else ""))
        for n in ps.notes:
            say(f"    · {n}")
        if latest and (best is None or (m.get("last_ts") or "") > best[2]):
            best = (ps.project, latest, m.get("last_ts") or "", m.get("title") or latest)
    if best:
        cmd = f'cd "{best[0]}" && claude --resume {best[1]}'
        say(f"\nContinue where you left off:\n  {cmd}")
        if chat_is_open(best[1]):
            say(f'("{best[3]}" is open in another Claude window right now; continue it there, '
                "or close it first: two windows writing one chat would garble it.)")
        elif interactive and claude and not args.no_resume and best[0].is_dir():
            if ask(f'\nOpen "{best[3]}" now? [Y/n] '):
                os.chdir(best[0])
                os.execv(claude, [claude, "--resume", best[1]])
    return 0


def cmd_login(_args) -> int:
    use_real_terminal()
    gh = install_gh()
    if gh_logged_in(gh):
        say("Already signed in to GitHub.")
    else:
        say("Opening GitHub sign-in (copy the one-time code it shows into the browser page)…")
        p = run([gh, "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web",
                 "--skip-ssh-key", "--scopes", "repo"], check=False, inherit=True)
        if p.returncode != 0:
            raise TransferError("GitHub sign-in did not finish.", EXIT_AUTH)
    run([gh, "auth", "setup-git", "--hostname", "github.com"], check=False)
    say("GitHub sign-in is set up for git on this computer.")
    return 0


def cmd_status(args) -> int:
    cfg = get_config()
    project = locate_project(args.project)
    st = load_state()
    say(f"This computer: {socket.gethostname().split('.')[0]}")
    say(f"Vault: {cfg.get('vault_url') or '(none: run init)'}   auto-sync: {'on' if cfg.get('auto_sync') else 'off'}   secrets: {cfg.get('secrets')}")
    vd = vault_dir()
    if not cfg.get("vault_url") or not (vd / ".git").is_dir():
        return 0
    pid = find_pid(vd, st, project, project_identity(project))
    vp = vd / "projects" / pid
    pj = load_json(vp / "project.json", {})
    sdir = sessions_dir_for(project)
    local = {p.stem for p in sdir.glob("*.jsonl")} if sdir.is_dir() else set()
    remote = vault_session_ids(vp / "sessions")
    say(f"Project: {project}  (vault id {pid}{'' if vp.is_dir() else ', not in the vault yet'})")
    say(f"  chats: {len(local)} here, {len(remote)} in the vault copy, {len(remote - local)} not here yet, {len(local - remote)} not synced yet")
    for sid in sorted(remote | local, key=lambda s: (pj.get("sessions", {}).get(s, {}).get("last_ts") or ""))[-10:]:
        m = pj.get("sessions", {}).get(sid, {})
        where = "both" if sid in local and sid in remote else ("vault" if sid in remote else "here")
        say(f"    {sid[:8]}  {where:5}  {(m.get('last_ts') or '')[:16]}  {(m.get('title') or '')[:60]}")
    if project.is_dir():
        snap = FilesSnapshot(project, rules_for(vp, pj, cfg))
        vdig = (pj.get("files") or {}).get("digest")
        state = "in sync" if snap.digest == vdig else ("not synced yet" if snap.digest != st["projects"].get(pid, {}).get("files_digest") else "vault has newer files")
        say(f"  files: {snap.describe()}  [{state}]")
    say("(Vault copy as of the last sync on this computer; /transfer fetches the latest.)")
    return 0


def cmd_config(args) -> int:
    cfg = get_config()
    if args.key == "auto-sync":
        cfg["auto_sync"] = args.value in ("on", "true", "1", "yes")
    elif args.key == "secrets":
        if args.value not in ("ask", "redact", "allow"):
            raise TransferError("secrets must be ask, redact or allow")
        cfg["secrets"] = args.value
    elif args.key == "plugin-repo":
        cfg["plugin_repo"] = args.value
    elif args.key == "files":
        if args.value not in ("everything", "default"):
            raise TransferError("files must be everything (1:1, caches and all) or default")
        cfg["files"] = args.value
        say("(default for projects synced for the first time; for an existing project use `sync --files everything`)")
    elif args.key == "skip-dirs":
        cfg["skip_dirs"] = [] if args.value in ("none", "") else [d.strip() for d in (args.value or "").split(",") if d.strip()]
    elif args.key:
        raise TransferError("keys: auto-sync on|off, secrets allow|ask|redact, files everything|default, "
                            "skip-dirs a,b,c|none, plugin-repo OWNER/REPO")
    save_config(cfg)
    for k in ("vault_url", "plugin_repo", "auto_sync", "secrets", "files", "skip_dirs", "machine_id"):
        say(f"{k}: {cfg.get(k)}")
    return 0


def _spawn_background(argv: List[str]) -> None:
    logs = tool_home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / "auto-sync.log", "a") as log:
        log.write(f"\n--- {now_iso()} {' '.join(argv)}\n")
        log.flush()
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *argv], stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, start_new_session=True, env=tool_env())


def cmd_hook_session_start(_args) -> int:
    """Tell the person (and Claude) when the vault has chats for this project that aren't
    here. Local check only, so it never slows startup; auto-sync also pulls in the background."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cfg = load_json(tool_home() / "config.json", {})
        if not cfg.get("vault_url"):
            return 0
        project = Path(payload.get("cwd") or os.getcwd()).resolve()
        if cfg.get("auto_sync"):
            _spawn_background(["pull", "--quiet", "--project", str(project)])
        vd = vault_dir()
        st = load_state()
        pid = st["paths"].get(str(project))
        if not pid or not (vd / "projects" / pid).is_dir():
            return 0
        vp = vd / "projects" / pid
        pj = load_json(vp / "project.json", {})
        sdir = sessions_dir_for(project)
        missing = [s for s in vault_session_ids(vp / "sessions") if not (sdir / f"{s}.jsonl").exists()]
        if missing:
            hosts = sorted({(pj.get("sessions", {}).get(s) or {}).get("from_host", "another computer") for s in missing})
            msg = f"{len(missing)} chat(s) from {', '.join(hosts)} for this project are in your vault but not here. Run /transfer to bring them in."
            ctx = f"[claude-transfer] {msg} Mention this to the user at the start of your reply."
            hand = vp / "HANDOFF.md"
            if hand.is_file():
                ctx += f"\nLatest handoff note:\n{read_text(hand)[:4000]}"
            print(json.dumps({"systemMessage": msg, "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": ctx}}))
    except Exception:  # noqa: BLE001 - a hook must never break session start
        pass
    return 0


def cmd_hook_session_end(_args) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cfg = load_json(tool_home() / "config.json", {})
        if cfg.get("vault_url") and cfg.get("auto_sync"):
            _spawn_background(["sync", "--quiet", "--project", str(Path(payload.get("cwd") or os.getcwd()).resolve())])
    except Exception:  # noqa: BLE001
        pass
    return 0


# =========================================================================== CLI

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="transfer.py", description="Continue any Claude Code project on any computer.")
    ap.add_argument("--version", action="version", version=f"claude-transfer {TOOL_VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("sync", help="merge this project's chats, memory and files with the vault, both ways")
    p.add_argument("--project")
    p.add_argument("--handoff", help="handoff note file, or - for stdin")
    p.add_argument("--no-files", action="store_true", help="sync Claude state only, not project files")
    p.add_argument("--files", choices=["everything", "default"],
                   help="everything: sync this project's files 1:1 from now on (caches, node_modules, all); default: skip rebuildable folders")
    p.add_argument("--no-global", action="store_true", help="don't sync the global Claude setup (CLAUDE.md, settings, agents…)")
    p.add_argument("--redact-secrets", action="store_true")
    p.add_argument("--allow-secrets", action="store_true")
    p.add_argument("--allow-public", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("pull", help="bring this project's chats and files from the vault, without pushing")
    p.add_argument("--project")
    p.add_argument("--no-files", action="store_true")
    p.add_argument("--no-global", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_pull)

    p = sub.add_parser("setup", help="set up this computer from a vault: projects, chats, plugin")
    p.add_argument("vault", nargs="?", help="owner/repo or git URL of the private vault")
    p.add_argument("--plugin-repo", help="owner/repo of the claude-transfer plugin")
    p.add_argument("--root", help="put projects under this folder instead of their original locations")
    p.add_argument("--only", help="only these projects: names or parts of names, comma-separated")
    p.add_argument("--no-files", action="store_true")
    p.add_argument("--no-global", action="store_true", help="don't sync the global Claude setup")
    p.add_argument("--keep-local", action="store_true", help="never replace files already in a project folder here")
    p.add_argument("--no-plugin", action="store_true")
    p.add_argument("--no-claude", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--no-resume", action="store_true")
    p.add_argument("--yes", "-y", action="store_true", help="no questions")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("init", help="connect this computer to a new or existing private vault repo")
    p.add_argument("vault", nargs="?", help="owner/repo or git URL")
    p.add_argument("--create", metavar="NAME", help="create a private GitHub repo NAME with the GitHub CLI")
    p.add_argument("--plugin-repo")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("login", help="sign in to GitHub (installs the GitHub CLI if needed)")
    p.set_defaults(fn=cmd_login)

    p = sub.add_parser("list", help="list the projects in the vault")
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("status", help="what is here, what is in the vault")
    p.add_argument("--project")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("config", help="auto-sync on|off, secrets ask|redact|allow")
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.set_defaults(fn=cmd_config)

    p = sub.add_parser("encode", help="print the ~/.claude/projects folder name for a path")
    p.add_argument("path")
    p.set_defaults(fn=lambda a: print(encode_project_dir(a.path)) or 0)

    for name, fn in (("hook-session-start", cmd_hook_session_start), ("hook-session-end", cmd_hook_session_end)):
        p = sub.add_parser(name, help=argparse.SUPPRESS)
        p.set_defaults(fn=fn)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = args.fn(args)
        if _HASHES is not None:
            _HASHES.save()
        return rc if isinstance(rc, int) else 0
    except TransferError as e:
        print(f"\nerror: {e}", file=sys.stderr, flush=True)
        return e.code
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
