"""End-to-end tests for claude-transfer. Each "computer" is a fake $HOME, the vault and the
project's own repo are local bare git repos, so nothing touches the real ~/.claude or GitHub.

    python3 -m unittest discover -s tests -v
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "plugins" / "transfer" / "scripts" / "transfer.py"
spec = importlib.util.spec_from_file_location("transfer", SCRIPT)
T = importlib.util.module_from_spec(spec)
spec.loader.exec_module(T)

FAKE_KEY = "sk-ant-" + "api03-" + "Q" * 40  # built at runtime so this file never trips a scanner
SIG = "EqQBCkYIBxgCKkB" + "x" * 80
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def entry(kind, uid, parent, cwd, content, sid="s1", ts="2026-12-01T10:00:00.000Z", msg_id=None):
    msg = {"role": kind, "content": content}
    if kind == "assistant":
        msg["id"] = msg_id or f"msg_{uid}"
    return json.dumps({"parentUuid": parent, "isSidechain": False, "type": kind, "uuid": uid, "cwd": cwd,
                       "sessionId": sid, "version": "2.1.336", "timestamp": ts, "message": msg})


def sh(*cmd, cwd=None):
    env = dict(os.environ, **GIT_ENV)
    return subprocess.run(cmd, cwd=cwd, env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).stdout


class Computer:
    def __init__(self, root: Path, user: str):
        self.home = root / user
        (self.home / ".claude" / "projects").mkdir(parents=True)
        (self.home / ".claude.json").write_text('{"projects": {}}')

    def run(self, *args, cwd=None, check=True, stdin=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "GIT_"))}
        env.update(GIT_ENV, HOME=str(self.home), PWD=str(cwd or self.home), CLAUDE_TRANSFER_PART_LIMIT="4096")
        p = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=cwd or self.home, env=env, input=stdin,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if check and p.returncode != 0:
            raise AssertionError(f"{args} exited {p.returncode}:\n{p.stdout}")
        return p

    def chats(self, project: Path) -> Path:
        return self.home / ".claude" / "projects" / T.encode_project_dir(str(project))

    def add(self, project: Path, sid: str, *lines: str):
        d = self.chats(project)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / f"{sid}.jsonl", "a") as f:
            for ln in lines:
                f.write(ln + "\n")

    def rows(self, project: Path, sid: str):
        return [json.loads(l) for l in (self.chats(project) / f"{sid}.jsonl").read_text().splitlines()]

    def uuids(self, project: Path):
        out = {}
        for f in self.chats(project).glob("*.jsonl"):
            out[f.stem] = {r["uuid"] for r in map(json.loads, f.read_text().splitlines())
                           if r.get("uuid") and not r.get("claudeTransferSynthetic")}
        return out


def tree(root: Path, skip=("node_modules",)):
    out = {}
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git" and d not in skip and not os.path.islink(os.path.join(dirpath, d))]
        files = [f for f in files if f != ".git"]  # a worktree's .git pointer is never carried
        rel_dir = Path(dirpath).relative_to(root)
        if not files and not dirs and rel_dir != Path("."):
            out[rel_dir.as_posix() + "/"] = "dir"
        for f in files:
            pth = Path(dirpath) / f
            rel = (rel_dir / f).as_posix()
            out[rel] = ("link", os.readlink(pth)) if pth.is_symlink() else (pth.read_bytes(), bool(pth.stat().st_mode & 0o100))
    return out


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.vault = self.tmp / "vault.git"
        self.code = self.tmp / "code.git"   # the project's own (e.g. open source) repo
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.vault))
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.code))
        self.A = Computer(self.tmp, "alice")
        self.B = Computer(self.tmp, "bob")
        self.pA = self.A.home / "Desktop" / "My App"
        self.pA.mkdir(parents=True)
        sh("git", "init", "-q", "-b", "main", cwd=self.pA)
        (self.pA / "main.py").write_text("print('v1')\n")
        (self.pA / ".gitignore").write_text(".env\nbuild/\nnode_modules/\nassets/\n")
        sh("git", "add", "-A", cwd=self.pA)
        sh("git", "commit", "-qm", "v1", cwd=self.pA)
        sh("git", "remote", "add", "origin", str(self.code), cwd=self.pA)
        sh("git", "push", "-q", "-u", "origin", "main", cwd=self.pA)
        (self.pA / "util.py").write_text("X = 1\n")                 # unpushed commit
        sh("git", "add", "util.py", cwd=self.pA)
        sh("git", "commit", "-qm", "util", cwd=self.pA)
        (self.pA / "main.py").write_text("print('v2 wip')\n")       # uncommitted change
        (self.pA / "notes.txt").write_text("todo\n")                # untracked file
        (self.pA / ".env").write_text(f"API_KEY={FAKE_KEY}\n")       # ignored by git, still travels
        (self.pA / "build").mkdir()
        (self.pA / "build" / "out.bin").write_bytes(bytes(range(256)) * 4)
        (self.pA / "assets").mkdir()
        (self.pA / "assets" / "big.bin").write_bytes(os.urandom(10000))   # > part limit: split in the vault
        (self.pA / "run.sh").write_text("#!/bin/sh\necho hi\n")
        (self.pA / "run.sh").chmod(0o755)
        os.symlink("main.py", self.pA / "entry.py")
        (self.pA / "logs").mkdir()                                        # empty folder
        (self.pA / "node_modules" / "pkg").mkdir(parents=True)
        (self.pA / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1\n")
        p = str(self.pA)
        self.A.add(self.pA, "s1",
                   entry("user", "u1", None, p, f"fix {p}/main.py"),
                   entry("assistant", "a1", "u1", p, [{"type": "thinking", "thinking": f"look at {p}/main.py", "signature": SIG}], msg_id="m1"),
                   entry("assistant", "a2", "a1", p, [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": f"{p}/main.py"}}], msg_id="m1"),
                   entry("user", "u2", "a2", p, [{"type": "tool_result", "tool_use_id": "t1", "content": "print"}]),
                   entry("assistant", "a3", "u2", p, [{"type": "text", "text": "Done."}], msg_id="m2"),
                   json.dumps({"type": "ai-title", "aiTitle": "Fix main", "sessionId": "s1"}))
        # the chat that is running /transfer right now: ends in a tool call without result
        self.A.add(self.pA, "live",
                   entry("user", "v1", None, p, "/transfer", sid="live", ts="2026-12-02T10:00:00.000Z"),
                   entry("assistant", "w1", "v1", p, [{"type": "tool_use", "id": "t9", "name": "Bash", "input": {"command": "sync"}}],
                         sid="live", ts="2026-12-02T10:00:01.000Z", msg_id="m9"))
        mem = self.A.chats(self.pA) / "memory"
        mem.mkdir()
        (mem / "MEMORY.md").write_text("- [Build](build.md) — how to build\n")
        (mem / "build.md").write_text(f"Run `python3 {p}/main.py`.\n")
        (self.A.home / ".claude" / "history.jsonl").write_text(
            json.dumps({"display": "fix it", "timestamp": 1, "project": p, "sessionId": "s1"}) + "\n")
        (self.A.home / ".claude.json").write_text(json.dumps({"projects": {p: {"allowedTools": ["Bash(ls:*)"]}}}))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def first_sync_and_setup_B(self):
        self.A.run("init", str(self.vault))
        self.A.run("sync", cwd=self.pA)
        out = self.B.run("setup", str(self.vault), "--no-plugin", "--no-resume", "--yes").stdout
        return self.B.home / "Desktop" / "My App", out

    # ------------------------------------------------------------------
    def test_encoding_matches_claude_code(self):
        self.assertEqual(T.encode_project_dir("/Users/alex/Desktop/Transfer Claude chat project"),
                         "-Users-alex-Desktop-Transfer-Claude-chat-project")
        long = "/Users/someone/" + "very-long-folder-name-" * 12 + "proj ü 😀"
        self.assertTrue(T.encode_project_dir(long).endswith("-very-long-c92iit"))

    def test_rewriter_boundaries(self):
        rw = T.PathRewriter([("/Users/a/proj", "/home/b/p2"), ("/Users/a", "/home/b")])
        self.assertEqual(rw.text("cd /Users/a/proj && ls"), "cd /home/b/p2 && ls")
        self.assertEqual(rw.text("/Users/a/proj2/x"), "/home/b/proj2/x")
        self.assertEqual(rw.text("see /Users/a/proj."), "see /home/b/p2.")
        self.assertEqual(rw.text("file:///Users/a/proj/x"), "file:///home/b/p2/x")
        self.assertEqual(rw.text("/private/Users/a/proj"), "/private/Users/a/proj")

    def test_vault_is_separate_from_the_project_repo(self):
        before = sh("git", "ls-remote", str(self.code))
        status = sh("git", "status", "--porcelain", cwd=self.pA)
        self.first_sync_and_setup_B()
        self.assertEqual(sh("git", "ls-remote", str(self.code)), before)          # project remote untouched
        self.assertEqual(sh("git", "status", "--porcelain", cwd=self.pA), status)  # no files added to the project
        vault_files = sh("git", "ls-tree", "-r", "--name-only", "main", cwd=self.vault).split()
        self.assertTrue(any(f.endswith("/sessions/s1.jsonl") for f in vault_files))
        blob = sh("git", "show", f"main:{next(f for f in vault_files if f.endswith('/sessions/s1.jsonl'))}", cwd=self.vault)
        self.assertNotIn(str(self.pA), blob.replace(f"look at {self.pA}/main.py", ""))  # paths tokenized…
        self.assertIn(f"look at {self.pA}/main.py", blob)                              # …except signed blocks

    def test_new_computer_gets_everything_where_it_was(self):
        pB, out = self.first_sync_and_setup_B()
        self.assertIn("claude --resume", out)
        # files: own repo cloned, unpushed commit, uncommitted change and untracked file carried over
        self.assertEqual((pB / "main.py").read_text(), "print('v2 wip')\n")
        self.assertEqual((pB / "util.py").read_text(), "X = 1\n")
        self.assertEqual((pB / "notes.txt").read_text(), "todo\n")
        self.assertEqual(sh("git", "remote", "get-url", "origin", cwd=pB).strip(), str(self.code))
        self.assertEqual(tree(pB), tree(self.pA))          # 1:1: .env, build output, big file, symlink, empty dir, exec bit
        self.assertFalse((pB / "node_modules").exists())   # rebuildable dependency folder skipped by default
        self.assertEqual(int((pB / ".env").stat().st_mtime), int((self.pA / ".env").stat().st_mtime))
        # chats, rewritten for bob's paths; signed thinking untouched
        rows = self.B.rows(pB, "s1")
        self.assertTrue(all(r["cwd"] == str(pB) for r in rows if "cwd" in r))
        self.assertEqual(rows[2]["message"]["content"][0]["input"]["file_path"], f"{pB}/main.py")
        self.assertEqual(rows[1]["message"]["content"][0], {"type": "thinking", "thinking": f"look at {self.pA}/main.py", "signature": SIG})
        live = self.B.rows(pB, "live")
        self.assertEqual(live[-1]["message"]["content"][0]["tool_use_id"], "t9")
        self.assertIn(f"{pB}/main.py", (self.B.chats(pB) / "memory" / "build.md").read_text())
        hist = [json.loads(l) for l in (self.B.home / ".claude" / "history.jsonl").read_text().splitlines()]
        self.assertEqual(hist[0]["project"], str(pB))
        cj = json.loads((self.B.home / ".claude.json").read_text())["projects"][str(pB)]
        self.assertEqual(cj["allowedTools"], ["Bash(ls:*)"])

    def test_two_way_sync_keeps_both_computers_identical(self):
        pB, _ = self.first_sync_and_setup_B()
        # alice's live chat got its real tool result + a closing reply after the sync (epilogue)
        self.A.add(self.pA, "live",
                   entry("user", "w2", "w1", str(self.pA), [{"type": "tool_result", "tool_use_id": "t9", "content": "ok"}], sid="live", ts="2026-12-02T10:00:05.000Z"),
                   entry("assistant", "w3", "w2", str(self.pA), [{"type": "text", "text": "Synced."}], sid="live", ts="2026-12-02T10:00:06.000Z", msg_id="m10"))
        # bob continues both chats and edits a file
        synthetic = self.B.rows(pB, "live")[-1]["uuid"]
        self.B.add(pB, "live", entry("user", "b1", synthetic, str(pB), "continue on bob's laptop", sid="live", ts="2026-12-03T09:00:00.000Z"))
        self.B.add(pB, "s1", entry("user", "b2", "a3", str(pB), "one more thing", ts="2026-12-03T09:01:00.000Z"))
        (pB / "main.py").write_text("print('v3 from bob')\n")
        self.B.run("sync", cwd=pB)
        out = self.A.run("sync", cwd=self.pA).stdout
        self.assertNotIn("separate", out)                       # epilogue is not a conflict
        self.assertIn("b1", {r.get("uuid") for r in self.A.rows(self.pA, "live")})
        self.assertIn("b2", {r.get("uuid") for r in self.A.rows(self.pA, "s1")})
        self.assertEqual((self.pA / "main.py").read_text(), "print('v3 from bob')\n")
        self.assertEqual([r for r in self.A.rows(self.pA, "s1") if r.get("uuid") == "b2"][0]["cwd"], str(self.pA))
        self.B.run("sync", cwd=pB)
        self.assertEqual(self.A.uuids(self.pA), self.B.uuids(pB))

    def test_chat_continued_on_both_computers_keeps_both_versions(self):
        pB, _ = self.first_sync_and_setup_B()
        self.A.add(self.pA, "s1", entry("user", "ax", "a3", str(self.pA), "alice's idea", ts="2026-12-03T08:00:00.000Z"))
        self.B.add(pB, "s1", entry("user", "bx", "a3", str(pB), "bob's idea", ts="2026-12-03T09:00:00.000Z"))
        self.B.run("sync", cwd=pB)
        out = self.A.run("sync", cwd=self.pA).stdout
        self.assertIn("separate", out)
        ua = self.A.uuids(self.pA)
        self.assertIn("ax", ua["s1"])                                   # alice keeps hers…
        self.assertTrue(any("bx" in u for s, u in ua.items() if s not in ("s1", "live")))  # …and gets bob's as its own chat
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=self.pA)
        self.assertEqual(self.A.uuids(self.pA), self.B.uuids(pB))        # converged, no duplicates
        self.assertEqual(len(self.A.uuids(self.pA)), 3)

    def test_chat_started_on_new_computer_and_restored_chats_all_listed(self):
        pB, _ = self.first_sync_and_setup_B()
        self.B.add(pB, "bobchat", entry("user", "n1", None, str(pB), "/transfer", sid="bobchat", ts="2026-12-04T00:00:00.000Z"))
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=self.pA)
        for comp, proj in ((self.A, self.pA), (self.B, pB)):
            self.assertEqual(set(comp.uuids(proj)), {"s1", "live", "bobchat"})

    def test_plain_folder_project_files_sync_and_conflicts_are_kept(self):
        plain = self.A.home / "Notes"
        plain.mkdir()
        (plain / "a.md").write_text("one\n")
        self.A.add(plain, "n1", entry("user", "q1", None, str(plain), "hi", sid="n1"))
        self.A.run("init", str(self.vault))
        self.A.run("sync", cwd=plain)
        self.B.run("setup", str(self.vault), "--no-plugin", "--no-resume", "--yes", "--only", "notes")
        pB = self.B.home / "Notes"
        self.assertEqual((pB / "a.md").read_text(), "one\n")
        (pB / "a.md").write_text("two\n")
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=plain)
        self.assertEqual((plain / "a.md").read_text(), "two\n")
        (plain / "a.md").write_text("alice\n")
        (pB / "a.md").write_text("bob\n")
        self.B.run("sync", cwd=pB)
        out = self.A.run("sync", cwd=plain).stdout
        self.assertIn("conflicts", out)
        self.assertEqual((plain / "a.md").read_text(), "alice\n")      # nothing overwritten

    def test_setup_only_the_projects_you_name(self):
        self.A.run("init", str(self.vault))
        self.A.run("sync", cwd=self.pA)
        for name in ("Notes", "Photos App"):
            d = self.A.home / name
            d.mkdir()
            (d / "x.txt").write_text(name)
            self.A.add(d, f"c{name[:3]}", entry("user", f"z{name[:3]}", None, str(d), "hi", sid=f"c{name[:3]}"))
            self.A.run("sync", cwd=d)
        listing = self.A.run("list").stdout
        self.assertIn("3 project(s)", listing)
        self.assertIn("Photos App", listing)
        args = ("--no-plugin", "--no-resume", "--yes")
        self.B.run("setup", str(self.vault), "--only", "photos", *args)       # part of a name, any case
        self.assertTrue((self.B.home / "Photos App" / "x.txt").is_file())
        self.assertFalse((self.B.home / "Notes").exists())
        self.assertFalse((self.B.home / "Desktop" / "My App").exists())
        self.B.run("setup", "--only", "notes, my app", *args)                  # several, comma-separated
        self.assertTrue((self.B.home / "Notes" / "x.txt").is_file())
        self.assertTrue((self.B.home / "Desktop" / "My App" / "main.py").is_file())
        readme = sh("git", "show", "main:README.md", cwd=self.vault)                # vault README is an index
        self.assertIn("**3 projects: ", readme)
        self.assertEqual(readme.count("Restore only this project on a new computer"), 3)
        self.assertRegex(readme, r"install\.sh \| sh -s -- \S+ --only photos-app-[0-9a-f]{6}")
        self.assertIn("setup --only notes-", readme)
        bad = self.B.run("setup", "--only", "nope", *args, check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("Photos App", bad.stdout)                                # tells you what exists

    def test_secrets_sync_as_is_by_default_and_policies_still_work(self):
        self.A.add(self.pA, "s1", entry("user", "k1", "a3", str(self.pA), f"key {FAKE_KEY}"))
        self.A.run("init", str(self.vault))
        self.A.run("sync", cwd=self.pA)
        files = sh("git", "ls-tree", "-r", "--name-only", "main", cwd=self.vault).split()
        everything = "".join(sh("git", "show", f"main:{f}", cwd=self.vault) for f in files
                             if f.endswith((".jsonl", ".env")))
        self.assertIn(FAKE_KEY, everything)                                   # chats and .env, keys included
        self.A.add(self.pA, "s1", entry("user", "k2", "k1", str(self.pA), f"again {FAKE_KEY}"))
        self.A.run("config", "secrets", "ask")
        p = self.A.run("sync", cwd=self.pA, check=False)
        self.assertEqual(p.returncode, T.EXIT_SECRETS, p.stdout)
        self.A.run("config", "secrets", "redact")
        self.A.run("sync", cwd=self.pA)
        chat = next(f for f in sh("git", "ls-tree", "-r", "--name-only", "main", cwd=self.vault).split() if f.endswith("/s1.jsonl"))
        self.assertNotIn(FAKE_KEY, sh("git", "show", f"main:{chat}", cwd=self.vault))

    def test_files_git_would_skip_still_reach_the_vault_byte_for_byte(self):
        # what broke a real restore: a global ignore rule (Claude Code adds settings.local.json),
        # a Claude Code worktree (its .git is a file), a folder whose own .gitignore says "*"
        ignore = self.A.home / ".gitignore_global"
        ignore.write_text("**/.claude/settings.local.json\n")
        (self.A.home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {ignore}\n")
        (self.pA / ".claude").mkdir()
        (self.pA / ".claude" / "settings.local.json").write_text('{"permissions": {"allow": ["Bash(npm test)"]}}\n')
        sh("git", "worktree", "add", "-q", "-b", "wt", str(self.pA / ".claude" / "worktrees" / "w1"), cwd=self.pA)
        sdd = self.pA / ".superpowers" / "sdd"
        sdd.mkdir(parents=True)
        (sdd / ".gitignore").write_text("*\n")
        (sdd / "progress.md").write_text("task 3 done\n")
        crlf = self.pA / "notes"
        crlf.mkdir()
        (crlf / ".gitattributes").write_text("* text=auto eol=lf\n")
        (crlf / "win.txt").write_bytes(b"line one\r\nline two\r\n")
        pB, out = self.first_sync_and_setup_B()
        self.assertNotIn("missing from the vault", out)
        self.assertEqual(tree(pB), tree(self.pA))
        self.assertEqual((pB / "notes" / "win.txt").read_bytes(), b"line one\r\nline two\r\n")
        self.assertTrue((pB / ".claude" / "worktrees" / "w1" / "main.py").is_file())

    def test_vault_turns_an_old_nested_repo_link_back_into_files(self):
        vd = self.tmp / "vclone"
        sh("git", "clone", "-q", str(self.vault), str(vd))
        sh("git", "update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",p/wt", cwd=vd)  # what 2.1.3 left
        sh("git", "commit", "-qm", "old", cwd=vd)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=vd)
        (vd / "p" / "wt").mkdir(parents=True, exist_ok=True)
        (vd / "p" / "wt" / "a.txt").write_text("kept\n")
        env = dict(os.environ, **GIT_ENV)
        old_env = dict(os.environ)
        os.environ.update(env)
        try:
            self.assertEqual(T.vault_commit_push(vd, "main", "fix", str(self.vault)), "pushed")
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        self.assertIn("p/wt/a.txt", sh("git", "ls-tree", "-r", "--name-only", "main", cwd=self.vault).split())

    def test_everything_mode_is_one_to_one_on_every_computer(self):
        pB, _ = self.first_sync_and_setup_B()
        self.A.run("sync", "--files", "everything", cwd=self.pA)
        self.B.run("sync", cwd=pB)
        self.assertEqual(tree(pB, skip=()), tree(self.pA, skip=()))   # node_modules too
        self.assertIn("1:1", self.B.run("sync", cwd=pB).stdout)       # rule sticks to the project

    def test_open_chat_is_detected(self):
        sessions = self.A.home / ".claude" / "sessions"
        sessions.mkdir()
        (sessions / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": "s1"}))
        (sessions / "2.json").write_text(json.dumps({"pid": 999999, "sessionId": "gone"}))
        code = "import transfer as T; print(T.chat_is_open('s1'), T.chat_is_open('gone'), T.chat_is_open('x'))"
        env = dict(os.environ, HOME=str(self.A.home), PYTHONPATH=str(SCRIPT.parent))
        env.pop("CLAUDE_CONFIG_DIR", None)
        out = subprocess.run([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, text=True).stdout
        self.assertEqual(out.split(), ["True", "False", "False"])

    def test_snapshot_without_recorded_rules_uses_the_defaults(self):
        vp = self.tmp / "vp"
        (vp / "files").mkdir(parents=True)
        (vp / "files" / "files.json").write_text(json.dumps({"kind": "git", "untracked": []}))  # 2.0-era snapshot
        self.assertIn("node_modules", T.rules_for(vp, {}, {})["skip_dirs"])

    def test_first_restore_makes_an_existing_folder_identical_and_keeps_a_backup(self):
        self.A.run("init", str(self.vault))
        self.A.run("sync", cwd=self.pA)
        pB = self.B.home / "Desktop" / "My App"
        sh("git", "clone", "-q", str(self.code), str(pB))
        (pB / "main.py").write_text("print('old stuff on bob')\n")
        (pB / "scratch.txt").write_text("bob's leftover\n")
        (pB / ".env").write_text("OLD=1\n")
        out = self.B.run("setup", str(self.vault), "--no-plugin", "--no-resume", "--yes").stdout
        self.assertEqual(tree(pB), tree(self.pA))
        self.assertIn("kept in", out)
        self.assertIn("claude-transfer backup", sh("git", "stash", "list", cwd=pB))
        backups = list((self.B.home / ".claude-transfer" / "backups").rglob(".env"))
        self.assertTrue(backups and backups[0].read_text() == "OLD=1\n")

    def test_global_claude_setup_follows_you(self):
        cfgA = self.A.home / ".claude"
        (cfgA / "CLAUDE.md").write_text("Always answer in English.\n")
        (cfgA / "agents").mkdir()
        (cfgA / "agents" / "reviewer.md").write_text("---\nname: reviewer\n---\nReview code.\n")
        (cfgA / "statusline.sh").write_text("#!/bin/sh\necho ok\n")
        (cfgA / "settings.json").write_text(json.dumps({"statusLine": {"type": "command", "command": f"{cfgA}/statusline.sh"}}))
        g = json.loads((self.A.home / ".claude.json").read_text())
        g["mcpServers"] = {"search": {"command": "srv", "env": {"TOKEN": FAKE_KEY}}}
        (self.A.home / ".claude.json").write_text(json.dumps(g))
        pB, _ = self.first_sync_and_setup_B()
        cfgB = self.B.home / ".claude"
        self.assertEqual((cfgB / "CLAUDE.md").read_text(), "Always answer in English.\n")
        self.assertTrue((cfgB / "agents" / "reviewer.md").is_file())
        self.assertEqual(json.loads((cfgB / "settings.json").read_text())["statusLine"]["command"], f"{cfgB}/statusline.sh")
        self.assertEqual(json.loads((self.B.home / ".claude.json").read_text())["mcpServers"]["search"]["env"]["TOKEN"], FAKE_KEY)
        (cfgB / "CLAUDE.md").write_text("Answer in English, briefly.\n")
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=self.pA)
        self.assertEqual((cfgA / "CLAUDE.md").read_text(), "Answer in English, briefly.\n")

    def test_second_computer_keeps_its_own_global_settings(self):
        cfgA, cfgB = self.A.home / ".claude", self.B.home / ".claude"
        (cfgA / "settings.json").write_text(json.dumps({"model": "opus", "enabledPlugins": {"transfer@claude-transfer": True}}))
        (cfgA / "CLAUDE.md").write_text("Rule from A.\n")
        # B already has a richer setup of its own (what overwrote the Linux laptop in 2.1.2)
        (cfgB / "settings.json").write_text(json.dumps({
            "model": "sonnet", "statusLine": {"type": "command", "command": f"{cfgB}/line.sh"},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify"}]}]},
            "permissions": {"allow": ["Bash(ls:*)"]}, "enabledPlugins": {"github@official": True}}))
        (cfgB / "CLAUDE.md").write_text("Rule from B.\n")
        pB, _ = self.first_sync_and_setup_B()
        b = json.loads((cfgB / "settings.json").read_text())
        self.assertEqual(b["model"], "sonnet")                                   # B's own value kept
        for key in ("statusLine", "hooks", "permissions"):
            self.assertIn(key, b)                                                # nothing of B's dropped
        self.assertEqual(b["enabledPlugins"], {"github@official": True, "transfer@claude-transfer": True})
        self.assertEqual(set((cfgB / "CLAUDE.md").read_text().split()), {"Rule", "from", "A.", "B."})
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=self.pA)
        same = lambda comp: json.loads((comp.home / ".claude" / "settings.json").read_text().replace(str(comp.home), "~"))  # noqa: E731
        self.assertEqual(same(self.A), same(self.B))
        self.assertEqual(same(self.A)["model"], "sonnet")   # the computer that joined keeps its value; A adopts it
        self.assertEqual(json.loads((cfgA / "settings.json").read_text())["statusLine"]["command"], f"{cfgA}/line.sh")
        # after that, edits flow key by key: a deletion on A and an addition on B both land everywhere
        a = json.loads((cfgA / "settings.json").read_text())
        del a["hooks"]
        (cfgA / "settings.json").write_text(json.dumps(a))
        b = json.loads((cfgB / "settings.json").read_text())
        b["theme"] = "dark"
        (cfgB / "settings.json").write_text(json.dumps(b))
        self.A.run("sync", cwd=self.pA)
        self.B.run("sync", cwd=pB)
        self.A.run("sync", cwd=self.pA)
        for cfg in (cfgA, cfgB):
            d = json.loads((cfg / "settings.json").read_text())
            self.assertNotIn("hooks", d)
            self.assertEqual(d.get("theme"), "dark")

    def test_merge3(self):
        L = {"a": 1, "keep": {"x": 1}, "list": [1, 2], "gone": 1}
        R = {"a": 2, "keep": {"y": 2}, "list": [1, 3], "new": 5}
        B = {"a": 1, "keep": {}, "list": [1, 2], "gone": 1}
        self.assertEqual(T.merge3(L, R, B, prefer_local=True),
                         {"a": 2, "keep": {"x": 1, "y": 2}, "list": [1, 3], "new": 5})   # 'gone' deleted on R
        self.assertEqual(T.merge3({"m": "mine", "only": 1}, {"m": "theirs", "other": 2}, None, prefer_local=True),
                         {"m": "mine", "only": 1, "other": 2})                          # first sync: nothing dropped

    def test_start_hook_points_out_chats_waiting_in_the_vault(self):
        pB, _ = self.first_sync_and_setup_B()
        self.A.add(self.pA, "fresh", entry("user", "f1", None, str(self.pA), "new idea", sid="fresh"))
        self.A.run("sync", cwd=self.pA)
        self.B.run("status", cwd=pB)  # status does not fetch; pull does
        self.B.run("pull", cwd=pB)
        self.assertIn("fresh", self.B.uuids(pB))
        hook = self.B.run("hook-session-start", stdin=json.dumps({"cwd": str(pB)})).stdout
        self.assertEqual(hook.strip(), "")  # nothing missing any more


if __name__ == "__main__":
    unittest.main()
