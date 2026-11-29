"""Tests for bridge.py. No real agent is called: every backend is a small
fake script, so the suite runs offline in a few seconds.

    python3 -m unittest discover -s tests -v
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import signal
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bridge", ROOT / "scripts" / "bridge.py")
bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bridge)

PY = sys.executable
FENCE = "`" * 3
GIT_ID = ["-c", "user.name=test", "-c", "user.email=test@example.invalid",
          "-c", "commit.gpgsign=false", "-c", "core.hooksPath=" + os.devnull]
_ENV_KEYS = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
_saved_env = {}


def setUpModule():
    # No test, and no fake agent started by a test, sees the developer's git
    # configuration (signing, hooks, templates).
    for key, value in _ENV_KEYS.items():
        _saved_env[key] = os.environ.get(key)
        os.environ[key] = value


def tearDownModule():
    for key, value in _saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def verdict_block(verdict, findings="[]"):
    return f'{FENCE}json\n{{"verdict": "{verdict}", "findings": {findings}}}\n{FENCE}'


FINDING = '[{"severity": "medium", "file": "stats.py", "line": 1, "issue": "x", "fix": "y"}]'

FAKES = {
    "approve.py": f"print('Looks fine.')\nprint({verdict_block('approve')!r})\n",
    "always_changes.py": f"print({verdict_block('changes_requested', FINDING)!r})\n",
    "changes_then_approve.py": (
        "import os\n"
        "p = os.environ['COUNTER']\n"
        "n = int(open(p).read()) if os.path.exists(p) else 0\n"
        "open(p, 'w').write(str(n + 1))\n"
        f"print({verdict_block('changes_requested', FINDING)!r} if n == 0 else {verdict_block('approve')!r})\n"
    ),
    "writing_reviewer.py": f"open('sneaky.txt', 'w').write('x')\nprint({verdict_block('approve')!r})\n",
    "echo_then_fail.py": (
        f"import sys\nprint('The diff says:')\nprint({verdict_block('approve')!r})\n"
        "print('Authentication required; unable to perform review')\nsys.exit(1)\n"
    ),
    "approve_then_exit_1.py": f"import sys\nprint({verdict_block('approve')!r})\nsys.exit(1)\n",
    "stubborn_child.py": (
        "import os, signal, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c',\n"
        "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'])\n"
        "open(os.environ['PIDFILE'], 'w').write(str(child.pid))\n"
        "time.sleep(120)\n"
    ),
    "approve_with_high_finding.py": f"print({verdict_block('approve', FINDING.replace('medium', 'high'))!r})\n",
    "leaves_a_child.py": (
        "import os, subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "open(os.environ['PIDFILE'], 'w').write(str(child.pid))\n"
        f"print({verdict_block('approve')!r})\n"
    ),
    "slow_approve.py": f"import time\ntime.sleep(3)\nprint({verdict_block('approve')!r})\n",
    "escaping_builder.py": (
        "import os\nopen(os.path.join(os.environ['MAIN_REPO'], 'stats.py'), 'a').write('# escaped\\n')\n"
        "print('Done, I edited stats.py')\n"
    ),
    "builder.py": "open('stats.py', 'a').write('# built\\n')\nprint('done')\n",
    "idle_builder.py": "print('nothing to do')\n",
    "failing_builder.py": (
        "import sys\nopen('stats.py', 'a').write('# half\\n')\n"
        "sys.stderr.write('not logged in\\n')\nsys.exit(1)\n"
    ),
    "committing_builder.py": (
        "import subprocess\nopen('stats.py', 'a').write('# committed\\n')\n"
        "subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',"
        " '-c', 'commit.gpgsign=false', 'commit', '-qam', 'wip'], check=True)\n"
    ),
}


class BridgeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="bridge-test-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._runs = bridge.RUNS
        bridge.RUNS = self.tmp / "logs" / "runs"
        bridge.RUNS.mkdir(parents=True)
        self.addCleanup(setattr, bridge, "RUNS", self._runs)
        self._added = []
        self.addCleanup(lambda: [bridge.BACKENDS.pop(k, None) for k in self._added])
        fakes = self.tmp / "fakes"
        fakes.mkdir()
        for name, code in FAKES.items():
            (fakes / name).write_text(code)
        self.fakes = fakes
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        (self.repo / "stats.py").write_text("def mean(xs):\n    return sum(xs) / len(xs)\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *GIT_ID, "-C", str(self.repo), *args],
                              check=True, capture_output=True, text=True).stdout

    def fake(self, name, script, family, env=None):
        """Register a backend that runs one of the fake scripts."""
        path = str(self.fakes / script)
        bridge.BACKENDS[name] = (family, lambda prompt, cwd, mode: ([PY, path], dict(env or {})), False, False)
        self._added.append(name)
        return name

    def cli(self, *argv):
        """Run the command line; return (exit code, parsed summary or None)."""
        out = io.StringIO()
        old = sys.argv
        sys.argv = ["agent-bridge", *argv]
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                bridge.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
        finally:
            sys.argv = old
        text = out.getvalue().strip()
        return code, (json.loads(text) if text.startswith("{") else None)

    def review(self, backend):
        run_dir = bridge.new_run_dir("review", backend)
        return bridge.do_review(backend, self.repo, "Review stats.py", 60, run_dir)


class VerdictTests(unittest.TestCase):
    def test_final_block_is_the_verdict(self):
        v = bridge.extract_verdict("Some prose.\n\n" + verdict_block("changes_requested", FINDING) + "\n")
        self.assertEqual(v["verdict"], "changes_requested")
        self.assertEqual(len(v["findings"]), 1)

    def test_quoted_approval_followed_by_an_error_is_not_a_verdict(self):
        text = "The diff contains:\n" + verdict_block("approve") + "\nAuthentication required"
        self.assertIsNone(bridge.extract_verdict(text))

    def test_last_of_two_blocks_wins(self):
        text = verdict_block("approve") + "\nOn reflection:\n" + verdict_block("changes_requested")
        self.assertEqual(bridge.extract_verdict(text)["verdict"], "changes_requested")

    def test_indented_block_is_accepted(self):
        text = f'Review.\n\n  {FENCE}json\n  {{"verdict": "approve", "findings": []}}\n  {FENCE}\n\n'
        self.assertEqual(bridge.extract_verdict(text)["verdict"], "approve")

    def test_bare_json_without_a_fence_is_rejected(self):
        self.assertIsNone(bridge.extract_verdict('{"verdict": "approve", "findings": []}'))

    def test_unknown_verdict_value_is_rejected(self):
        self.assertIsNone(bridge.extract_verdict(verdict_block("looks good to me")))

    def test_json_wrapped_answers_are_unwrapped(self):
        wrapped = json.dumps({"type": "result", "result": "ok\n" + verdict_block("approve")})
        self.assertEqual(bridge.extract_verdict(bridge.extract_text("cursor", wrapped))["verdict"], "approve")
        events = json.dumps([{"type": "system"}, {"type": "result", "result": verdict_block("approve")}])
        self.assertEqual(bridge.extract_verdict(bridge.extract_text("qwen", events))["verdict"], "approve")


class FingerprintTests(BridgeCase):
    def changed(self, action):
        before, _ = bridge.fingerprint(self.repo)
        action()
        after, _ = bridge.fingerprint(self.repo)
        diff = bridge.diff_fingerprints(before, after)
        return diff["added"] + diff["removed"] + diff["modified"]

    def test_untouched_folder_has_no_changes(self):
        self.assertEqual(self.changed(lambda: None), [])

    def test_git_status_is_not_a_change(self):
        self.assertEqual(self.changed(lambda: self.git("status")), [])

    def test_edit_with_same_size_is_detected(self):
        target = self.repo / "stats.py"
        self.assertIn("stats.py", self.changed(lambda: target.write_text(target.read_text().replace("mean", "mena"))))

    def test_new_git_hook_is_detected(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        self.assertTrue(self.changed(lambda: hook.write_text("#!/bin/sh\n")))

    def test_new_branch_is_detected(self):
        self.assertIn("<git state>", self.changed(lambda: self.git("branch", "other")))

    def test_retargeted_directory_link_is_detected(self):
        (self.repo / "a").mkdir()
        (self.repo / "b").mkdir()
        os.symlink("a", self.repo / "link")

        def retarget():
            os.remove(self.repo / "link")
            os.symlink("b", self.repo / "link")
        self.assertIn("link", self.changed(retarget))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs mkfifo")
    def test_fifo_does_not_block(self):
        os.mkfifo(self.repo / "pipe")
        entries, unverified = bridge.fingerprint(self.repo)
        self.assertEqual(entries["pipe"][0], "special")
        self.assertFalse(unverified)

    def test_own_log_folder_is_skipped(self):
        entries, _ = bridge.fingerprint(self.tmp)
        self.assertFalse(any(k.startswith("logs") for k in entries))

    def test_broken_git_pointer_is_unverified(self):
        broken = self.tmp / "broken"
        broken.mkdir()
        (broken / ".git").write_text("garbage")
        self.assertEqual(bridge.git_dirs(broken), ([], False))
        self.assertTrue(bridge.fingerprint(broken)[1])

    def test_folder_without_git_is_fine(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(bridge.git_dirs(plain), ([], True))

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "macOS sandbox only")
    def test_sandbox_blocks_writes_in_the_folder(self):
        prefix = bridge.sandbox_prefix(self.repo)
        # The profile itself must be valid: reading and writing elsewhere work.
        self.assertEqual(subprocess.run(prefix + ["cat", str(self.repo / "stats.py")],
                                        capture_output=True).returncode, 0)
        outside = self.tmp / "outside.txt"
        self.assertEqual(subprocess.run(prefix + ["touch", str(outside)], capture_output=True).returncode, 0)
        self.assertTrue(outside.exists())
        result = subprocess.run(prefix + ["touch", str(self.repo / "blocked.txt")], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.repo / "blocked.txt").exists())

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root can read anything")
    def test_unreadable_hook_makes_the_check_unverified(self):
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\n")
        hook.chmod(0o200)
        self.addCleanup(hook.chmod, 0o600)
        self.assertTrue(bridge.fingerprint(self.repo)[1])


class ReviewTests(BridgeCase):
    def test_clean_review_reports_the_verdict(self):
        r = self.review(self.fake("rev-ok", "approve.py", "fam-b"))
        self.assertEqual((r["status"], r["verdict"]), ("ok", "approve"))
        self.assertFalse(r["read_only_violated"])
        self.assertFalse(r["read_only_unverified"])

    def test_reviewer_that_writes_is_reported(self):
        r = self.review(self.fake("rev-writes", "writing_reviewer.py", "fam-b"))
        self.assertTrue(r["read_only_violated"])
        self.assertIn("sneaky.txt", r["files_changed_by_reviewer"]["added"])

    def test_failed_reviewer_is_not_an_approval(self):
        r = self.review(self.fake("rev-fails", "echo_then_fail.py", "fam-b"))
        self.assertEqual((r["status"], r["verdict"]), ("no_verdict", None))
        self.assertIn("Authentication required", r["tail"])

    def test_approval_from_a_reviewer_that_exits_with_error_does_not_count(self):
        r = self.review(self.fake("rev-exit1", "approve_then_exit_1.py", "fam-b"))
        self.assertEqual((r["status"], r["verdict"]), ("reviewer_failed", None))
        code, s = self.cli("review", "rev-exit1", "--cwd", str(self.repo), "--prompt", "Review")
        self.assertEqual(code, 2)

    def test_timeout_kills_children_that_ignore_sigterm(self):
        pidfile = self.tmp / "child.pid"
        name = self.fake("rev-stubborn", "stubborn_child.py", "fam-b", env={"PIDFILE": str(pidfile)})
        with mock.patch.object(bridge, "TERM_GRACE_S", 1):
            run_dir = bridge.new_run_dir("review", name)
            r = bridge.do_review(name, self.repo, "Review", 3, run_dir)
        self.assertEqual(r["status"], "timeout")
        self.assert_gone(int(pidfile.read_text()), "a child that ignored SIGTERM survived the timeout")

    def test_busy_serialised_backend_gives_up_instead_of_hanging(self):
        import fcntl
        path = str(self.fakes / "approve.py")
        bridge.BACKENDS["rev-locked"] = ("fam-b", lambda p, c, m: ([PY, path], {}), True, False)
        self._added.append("rev-locked")
        held = open(bridge.RUNS.parent / (os.path.basename(PY) + ".lock"), "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        try:
            run_dir = bridge.new_run_dir("review", "rev-locked")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                r = bridge.do_review("rev-locked", self.repo, "Review", 1, run_dir)
        finally:
            held.close()
        self.assertEqual((r["status"], r["exit_code"]), ("not_started", 75))
        self.assertFalse(r["read_only_violated"])
        self.assertIn("busy", r["tail"])
        self.assertIn("another run", err.getvalue())
        # Once the other run is done, the same backend works.
        run_dir = bridge.new_run_dir("review", "rev-locked")
        self.assertEqual(bridge.do_review("rev-locked", self.repo, "Review", 30, run_dir)["status"], "ok")

    def assert_gone(self, pid, why):
        deadline, alive = time.time() + 5, True
        while alive and time.time() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except ProcessLookupError:
                alive = False
        if alive:
            os.kill(pid, signal.SIGKILL)
        self.assertFalse(alive, why)

    def test_approval_that_lists_a_high_finding_becomes_changes_requested(self):
        r = self.review(self.fake("rev-soft", "approve_with_high_finding.py", "fam-b"))
        self.assertEqual((r["status"], r["verdict"], r["verdict_adjusted"]), ("ok", "changes_requested", True))

    def test_children_left_behind_after_a_normal_exit_are_stopped(self):
        pidfile = self.tmp / "left.pid"
        r = self.review(self.fake("rev-leaves", "leaves_a_child.py", "fam-b", env={"PIDFILE": str(pidfile)}))
        self.assertEqual(r["status"], "ok")
        self.assert_gone(int(pidfile.read_text()), "a child outlived a reviewer that had already exited")

    def test_lock_wait_is_charged_to_the_time_limit(self):
        import fcntl
        import threading
        path = str(self.fakes / "slow_approve.py")
        bridge.BACKENDS["rev-queue"] = ("fam-b", lambda p, c, m: ([PY, path], {}), True, False)
        self._added.append("rev-queue")
        held = open(bridge.RUNS.parent / (os.path.basename(PY) + ".lock"), "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        threading.Timer(2.0, held.close).start()   # the other run finishes after 2 s
        run_dir = bridge.new_run_dir("review", "rev-queue")
        began = time.time()
        with contextlib.redirect_stderr(io.StringIO()):
            r = bridge.do_review("rev-queue", self.repo, "Review", 4, run_dir)   # 2 s left for a 3 s agent
        self.assertEqual(r["status"], "timeout")
        self.assertLess(time.time() - began, 4 + bridge.TERM_GRACE_S)

    def test_serial_lock_is_named_after_the_agent_not_the_sandbox(self):
        seen = {}
        real = bridge.run_agent
        def spy(argv, *a, **k):
            seen["argv0"], seen["lock_name"] = argv[0], k.get("lock_name")
            return real(argv, *a, **k)
        name = self.fake("kimi", "approve.py", "fam-b")   # a name in NEEDS_OS_SANDBOX
        with mock.patch.object(bridge, "run_agent", spy), \
             mock.patch.object(bridge, "sandbox_prefix", lambda cwd, also=(): ["env"]):
            self.review(name)
        self.assertEqual(seen["argv0"], "env")
        self.assertEqual(seen["lock_name"], os.path.basename(PY))

    def diff_prompt(self, cwd):
        code, summary = self.cli("review", self.fake("rev-diff", "approve.py", "fam-b"),
                                 "--diff", "--cwd", str(cwd), "--prompt", "Review")
        self.assertEqual(code, 0, summary)
        return (Path(summary["run_dir"]) / "review-prompt.txt").read_text(errors="replace")

    def test_diff_describes_binary_files_instead_of_pasting_them(self):
        (self.repo / "image.png").write_bytes(b"\x89PNG\x00\x00binary\x00")
        prompt = self.diff_prompt(self.repo)
        self.assertIn("image.png", prompt)
        self.assertIn("binary file", prompt)
        self.assertNotIn("\0", prompt)

    def test_diff_survives_a_file_that_is_not_utf8(self):
        (self.repo / "latin.txt").write_bytes("caf\xe9\n".encode("latin-1"))
        self.git("add", "latin.txt")
        self.git("commit", "-qm", "latin")
        (self.repo / "latin.txt").write_bytes("caf\xe9 cr\xe8me\n".encode("latin-1"))
        self.assertIn("latin.txt", self.diff_prompt(self.repo))

    def test_diff_stays_inside_the_chosen_folder(self):
        (self.repo / "sub").mkdir()
        (self.repo / "sub" / "inside.txt").write_text("inside-marker\n")
        (self.repo / "secret.txt").write_text("outside-marker\n")
        prompt = self.diff_prompt(self.repo / "sub")
        self.assertIn("inside-marker", prompt)
        self.assertNotIn("outside-marker", prompt)

    def test_lock_released_too_late_means_the_run_does_not_start(self):
        import fcntl
        import threading
        path = str(self.fakes / "approve.py")
        bridge.BACKENDS["rev-late"] = ("fam-b", lambda p, c, m: ([PY, path], {}), True, False)
        self._added.append("rev-late")
        held = open(bridge.RUNS.parent / (os.path.basename(PY) + ".lock"), "w")
        fcntl.flock(held, fcntl.LOCK_EX)
        threading.Timer(0.9, held.close).start()
        run_dir = bridge.new_run_dir("review", "rev-late")
        with contextlib.redirect_stderr(io.StringIO()):
            r = bridge.do_review("rev-late", self.repo, "Review", 1, run_dir)
        self.assertEqual(r["status"], "not_started")

    def test_missing_program_is_reported_not_raised(self):
        bridge.BACKENDS["rev-missing"] = ("fam-b", lambda p, c, m: (["no-such-agent-binary"], {}), False, False)
        self._added.append("rev-missing")
        r = self.review("rev-missing")
        self.assertEqual((r["status"], r["exit_code"]), ("not_started", 127))

    def test_review_command_exit_code(self):
        code, summary = self.cli("review", self.fake("rev-cli", "approve.py", "fam-b"),
                                 "--cwd", str(self.repo), "--prompt", "Review")
        self.assertEqual((code, summary["status"]), (0, "ok"))
        code, _ = self.cli("review", self.fake("rev-cli-bad", "writing_reviewer.py", "fam-b"),
                           "--cwd", str(self.repo), "--prompt", "Review")
        self.assertEqual(code, 2)

    def test_review_refuses_the_resolved_home_folder(self):
        home_link = self.tmp / "home-link"
        home_link.symlink_to(self.repo, target_is_directory=True)
        backend = self.fake("rev-home", "approve.py", "fam-b")
        with mock.patch.object(Path, "home", return_value=self.repo), \
                mock.patch.object(bridge, "do_review") as review:
            code, summary = self.cli("review", backend, "--cwd", str(home_link),
                                     "--prompt", "Review", "--trust-workspace")
        self.assertIn("home", str(code))
        self.assertIn("--allow-home", str(code))
        self.assertIsNone(summary)
        review.assert_not_called()

    def test_allow_home_lets_a_review_through(self):
        backend = self.fake("rev-allow-home", "approve.py", "fam-b")
        with mock.patch.object(Path, "home", return_value=self.repo):
            code, summary = self.cli("review", backend, "--cwd", str(self.repo),
                                     "--prompt", "Review", "--allow-home")
        self.assertEqual((code, summary["status"]), (0, "ok"))

    def test_review_refuses_the_filesystem_root(self):
        backend = self.fake("rev-root", "approve.py", "fam-b")
        with mock.patch.object(bridge, "do_review") as review:
            code, summary = self.cli("review", backend, "--cwd", "/",
                                     "--prompt", "Review")
        self.assertIn("root", str(code))
        self.assertIn("--allow-home", str(code))
        self.assertIsNone(summary)
        review.assert_not_called()

    def test_diff_includes_staged_unstaged_and_untracked_content_without_changes(self):
        tracked = self.repo / "stats.py"
        tracked.write_text(tracked.read_text() + "# staged change\n")
        self.git("add", "stats.py")
        tracked.write_text(tracked.read_text() + "# unstaged change\n")
        untracked = self.repo / "new notes.txt"
        untracked.write_text("Untracked review context\n")
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        (self.repo / "ignored.txt").write_text("Ignored secret content\n")
        status = self.git("status", "--porcelain")
        index = (self.repo / ".git" / "index").read_bytes()
        contents = {p: p.read_bytes() for p in (tracked, untracked, self.repo / "ignored.txt")}

        code, summary = self.cli("review", self.fake("rev-diff", "approve.py", "fam-b"),
                                 "--cwd", str(self.repo), "--prompt", "Review this change", "--diff")

        self.assertEqual((code, summary["status"]), (0, "ok"))
        prompt = (Path(summary["run_dir"]) / "review-prompt.txt").read_text()
        self.assertIn("Review this change", prompt)
        self.assertIn("diff --git a/stats.py b/stats.py", prompt)
        self.assertIn("+# staged change", prompt)
        self.assertIn("+# unstaged change", prompt)
        self.assertIn("new notes.txt", prompt)
        self.assertIn("Untracked review context", prompt)
        self.assertNotIn("Ignored secret content", prompt)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)
        self.assertEqual({p: p.read_bytes() for p in contents}, contents)
        self.assertEqual(self.git("status", "--porcelain"), status)

    def test_diff_does_not_run_required_repository_filters(self):
        (self.repo / ".gitattributes").write_text("stats.py filter=review-test\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-qm", "add filter attribute before configuring its driver")
        sentinel = self.repo / "filter-ran.txt"
        driver = self.fakes / "filter.py"
        driver.write_text(
            "import sys\nfrom pathlib import Path\n"
            f"Path({str(sentinel)!r}).write_text('filter executed')\n"
            "if len(sys.argv) > 1:\n    sys.exit(1)\n"
            "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
        )
        command = shlex.join([PY, str(driver)])
        self.git("config", "filter.review-test.clean", command)
        self.git("config", "filter.review-test.required", "true")
        tracked = self.repo / "stats.py"
        tracked.write_text(tracked.read_text() + "# review without invoking filters\n")
        backend = self.fake("rev-diff-filter", "approve.py", "fam-b")

        for kind in ("clean", "process"):
            with self.subTest(filter=kind):
                if kind == "process":
                    self.git("config", "filter.review-test.process", command + " --process")
                sentinel.unlink(missing_ok=True)
                code, summary = self.cli("review", backend, "--cwd", str(self.repo),
                                         "--prompt", "Review", "--diff")
                self.assertFalse(sentinel.exists(), "review --diff executed a repository filter")
                self.assertEqual(code, 0)
                prompt = (Path(summary["run_dir"]) / "review-prompt.txt").read_text()
                self.assertIn("+# review without invoking filters", prompt)

    def test_diff_with_no_uncommitted_changes_stops_before_review(self):
        (self.repo / ".git" / "info" / "exclude").write_text("ignored.txt\n")
        (self.repo / "ignored.txt").write_text("This does not count as a change\n")
        backend = self.fake("rev-diff-clean", "approve.py", "fam-b")
        with mock.patch.object(bridge, "do_review") as review:
            code, summary = self.cli("review", backend, "--cwd", str(self.repo),
                                     "--prompt", "Review", "--diff")
        self.assertIn("no uncommitted changes", str(code).lower())
        self.assertIsNone(summary)
        review.assert_not_called()

    def test_diff_outside_a_git_repository_stops_before_review(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        backend = self.fake("rev-diff-plain", "approve.py", "fam-b")
        with mock.patch.object(bridge, "do_review") as review:
            code, summary = self.cli("review", backend, "--cwd", str(plain),
                                     "--prompt", "Review", "--diff")
        self.assertIn("git repository", str(code))
        self.assertIsNone(summary)
        review.assert_not_called()

    def test_diff_truncation_is_reported_in_the_saved_prompt(self):
        (self.repo / "large.txt").write_text("x" * 1000 + "TAIL_MUST_BE_TRUNCATED\n")
        backend = self.fake("rev-diff-truncated", "approve.py", "fam-b")
        with mock.patch.object(bridge, "MAX_DIFF_CHARS", 200):
            code, summary = self.cli("review", backend, "--cwd", str(self.repo),
                                     "--prompt", "Review", "--diff")
        self.assertEqual((code, summary["status"]), (0, "ok"))
        prompt = (Path(summary["run_dir"]) / "review-prompt.txt").read_text()
        self.assertIn("truncated", prompt)
        self.assertNotIn("TAIL_MUST_BE_TRUNCATED", prompt)


class DelegateTests(BridgeCase):
    def delegate(self, script):
        return self.cli("delegate", self.fake("b-" + script, script, "fam-a"),
                        "--cwd", str(self.repo), "--prompt", "Do the task")

    def test_changes_land_in_a_worktree_only(self):
        code, s = self.delegate("builder.py")
        self.assertEqual((code, s["status"]), (0, "changes_ready"))
        self.assertIn("# built", Path(s["diff_patch"]).read_text())
        self.assertNotIn("# built", (self.repo / "stats.py").read_text())
        self.assertTrue(s["branch"].startswith("bridge/"))
        self.assertNotEqual(Path(s["worktree"]), self.repo)

    def test_work_the_builder_committed_still_counts(self):
        code, s = self.delegate("committing_builder.py")
        self.assertEqual(s["status"], "changes_ready")
        self.assertIn("# committed", Path(s["diff_patch"]).read_text())

    def test_failed_builder_is_reported_even_with_edits(self):
        code, s = self.delegate("failing_builder.py")
        self.assertEqual((code, s["status"]), (2, "builder_failed"))
        self.assertIn("not logged in", s["agent_said"])

    def test_no_changes(self):
        code, s = self.delegate("idle_builder.py")
        self.assertEqual((code, s["status"]), (2, "no_changes"))

    def test_host_and_model_backend_gets_a_valid_branch(self):
        path = str(self.fakes / "builder.py")
        with mock.patch.dict(bridge.HOSTS, {"cursor": (lambda model: (lambda p, c, m: ([PY, path], {})), False, None)}):
            code, s = self.cli("delegate", "cursor:gpt-5.2", "--cwd", str(self.repo), "--prompt", "x")
        self.assertEqual((code, s["status"]), (0, "changes_ready"))
        self.assertNotIn(":", s["branch"])

    def test_builder_that_edits_the_main_checkout_is_reported(self):
        name = self.fake("b-escapes", "escaping_builder.py", "fam-a", env={"MAIN_REPO": str(self.repo)})
        code, s = self.cli("delegate", name, "--cwd", str(self.repo), "--prompt", "Do the task")
        self.assertEqual((code, s["status"]), (2, "main_tree_changed"))
        self.assertEqual(s["main_tree_changed"], ["stats.py"])

    def test_builder_that_rewrites_an_untracked_file_or_adds_a_hook_is_reported(self):
        (self.repo / "notes.txt").write_text("mine\n")           # untracked before the build
        script = self.fakes / "sneaky_builder.py"
        script.write_text(
            "import os\nmain = os.environ['MAIN_REPO']\n"
            "open(os.path.join(main, 'notes.txt'), 'w').write('changed\\n')\n"
            "open(os.path.join(main, '.git', 'hooks', 'post-checkout'), 'w').write('#!/bin/sh\\n')\n")
        name = self.fake("b-sneaky", "sneaky_builder.py", "fam-a", env={"MAIN_REPO": str(self.repo)})
        code, s = self.cli("delegate", name, "--cwd", str(self.repo), "--prompt", "Do the task")
        self.assertEqual((code, s["status"]), (2, "main_tree_changed"))
        self.assertIn("notes.txt", s["main_tree_changed"])
        self.assertTrue(any("post-checkout" in f for f in s["main_tree_changed"]))

    def test_filter_driver_names_with_equals_signs_stay_disabled(self):
        marker = self.tmp / "filter-ran"
        self.git("config", "filter.a=b.clean", f"touch {marker}; cat")
        (self.repo / ".gitattributes").write_text("*.py filter=a=b\n")
        (self.repo / "stats.py").write_text("changed\n")
        code, summary = self.cli("review", self.fake("rev-filter", "approve.py", "fam-b"),
                                 "--diff", "--cwd", str(self.repo), "--prompt", "Review")
        self.assertEqual(code, 0, summary)
        self.assertFalse(marker.exists(), "a clean filter ran while building the diff")

    def test_builder_that_stages_something_in_the_main_checkout_is_reported(self):
        (self.repo / "notes.txt").write_text("mine\n")           # untracked, content will not change
        script = self.fakes / "staging_builder.py"
        script.write_text("import os, subprocess\n"
                          "subprocess.run(['git', '-C', os.environ['MAIN_REPO'], 'add', 'notes.txt'], check=True)\n")
        name = self.fake("b-stages", "staging_builder.py", "fam-a", env={"MAIN_REPO": str(self.repo)})
        code, s = self.cli("delegate", name, "--cwd", str(self.repo), "--prompt", "Do the task")
        self.assertEqual((code, s["status"]), (2, "main_tree_changed"))
        self.assertIn("<git index>", s["main_tree_changed"])

    def test_checkout_too_large_to_compare_fails_closed_unless_allowed(self):
        for i in range(5):
            (self.repo / f"extra{i}.txt").write_text("x\n")
        with mock.patch.object(bridge, "MAX_FILES", 3):
            code, s = self.delegate("builder.py")
            self.assertEqual((code, s["status"]), (2, "main_tree_unverified"))
            code, s = self.cli("delegate", self.fake("b-allowed", "builder.py", "fam-a"), "--cwd", str(self.repo),
                               "--prompt", "Do the task", "--allow-unverified-main-tree")
            self.assertEqual((code, s["status"]), (0, "changes_ready"))

    def test_truncated_walk_still_compares_git_hooks(self):
        for i in range(5):
            (self.repo / f"extra{i}.txt").write_text("x\n")
        with mock.patch.object(bridge, "MAX_FILES", 3):
            before, _ = bridge.fingerprint(self.repo)
            (self.repo / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\n")
            after, unverified = bridge.fingerprint(self.repo)
        self.assertTrue(unverified)
        self.assertTrue(any("pre-push" in k for k in bridge.diff_fingerprints(before, after)["added"]))

    def test_existing_uncommitted_work_in_the_main_checkout_is_not_a_false_alarm(self):
        (self.repo / "notes.txt").write_text("mine\n")
        (self.repo / "stats.py").write_text("# my own edit\n")
        code, s = self.delegate("builder.py")
        self.assertEqual((code, s["status"], s["main_tree_changed"]), (0, "changes_ready", []))

    def test_builder_is_told_where_to_work(self):
        code, s = self.delegate("builder.py")
        prompt = (Path(s["run_dir"]) / "build-prompt.txt").read_text()
        self.assertIn(s["worktree"], prompt)

    def test_needs_a_git_repository(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        code, _ = self.cli("delegate", self.fake("b-plain", "builder.py", "fam-a"),
                           "--cwd", str(plain), "--prompt", "x")
        self.assertIn("git repository", str(code))


class LoopTests(BridgeCase):
    def loop(self, reviewer_script, *extra, reviewer_family="fam-b"):
        builder = self.fake("loop-builder", "builder.py", "fam-a")
        reviewer = self.fake("loop-reviewer", reviewer_script, reviewer_family,
                             env={"COUNTER": str(self.tmp / "counter")})
        return self.cli("loop", builder, "--reviewer", reviewer, "--cwd", str(self.repo),
                        "--prompt", "Do the task", *extra)

    def test_fix_round_then_approval(self):
        code, s = self.loop("changes_then_approve.py")
        self.assertEqual((code, s["status"], s["rounds_run"]), (0, "approved", 2))
        self.assertEqual(s["open_findings"], [])
        self.assertEqual(s["rounds"][0]["review"]["verdict"], "changes_requested")
        self.assertEqual(Path(s["diff_patch"]).read_text().count("+# built"), 2)

    def test_stops_at_the_round_limit_with_open_findings(self):
        code, s = self.loop("always_changes.py", "--max-rounds", "2")
        self.assertEqual((code, s["status"], s["rounds_run"]), (2, "max_rounds_reached", 2))
        self.assertEqual(len(s["open_findings"]), 1)

    def test_reviewer_edits_stop_the_loop_and_stay_out_of_the_patch(self):
        code, s = self.loop("writing_reviewer.py")
        self.assertEqual((code, s["status"]), (2, "reviewer_modified_files"))
        self.assertNotIn("sneaky", Path(s["diff_patch"]).read_text())

    def test_failed_review_is_not_approval(self):
        code, s = self.loop("echo_then_fail.py")
        self.assertEqual((code, s["status"]), (2, "review_failed"))
        code, s = self.loop("approve_then_exit_1.py")
        self.assertEqual((code, s["status"]), (2, "review_failed"))

    def test_failed_builder_keeps_its_partial_patch(self):
        builder = self.fake("loop-bad-builder", "failing_builder.py", "fam-a")
        reviewer = self.fake("loop-rev", "approve.py", "fam-b")
        code, s = self.cli("loop", builder, "--reviewer", reviewer, "--cwd", str(self.repo), "--prompt", "x")
        self.assertEqual((code, s["status"]), (2, "builder_failed"))
        self.assertIn("# half", Path(s["diff_patch"]).read_text())

    def test_same_family_is_refused(self):
        code, s = self.loop("approve.py", reviewer_family="fam-a")
        self.assertIn("same model family", str(code))
        self.assertIsNone(s)

    def test_round_limit_must_be_positive(self):
        code, _ = self.loop("approve.py", "--max-rounds", "0")
        self.assertIn("at least 1", str(code))


class BackendNameTests(unittest.TestCase):
    def test_host_and_model_form(self):
        self.assertEqual(bridge.BACKENDS["cursor:gpt-5.2"][0], "openai")
        self.assertEqual(bridge.BACKENDS["cursor:grok-4.7-high"][0], "xai")
        self.assertEqual(bridge.model_family("zai-coding-plan/glm-5.3"), "zai")
        self.assertTrue(bridge.model_family("brand-new-model").startswith("unknown:"))

    def test_unknown_names_are_rejected(self):
        for bad in ("nope", "cursor:", "nohost:model"):
            with self.assertRaises(argparse.ArgumentTypeError):
                bridge.backend_name(bad)

    def test_every_named_backend_builds_a_command(self):
        for name, (family, adapter, _lock, _tested) in bridge.BACKENDS.items():
            for mode in ("review", "delegate"):
                argv, env = adapter("prompt", Path("."), mode)
                self.assertTrue(argv and all(isinstance(a, str) for a in argv), name)
                self.assertIsInstance(env, dict)
            self.assertTrue(family)

    def test_reviewer_choice_with_everything_installed(self):
        with mock.patch.object(bridge.shutil, "which", lambda name: "/fake/" + os.path.basename(name)):
            self.assertEqual(bridge.pick_reviewer("anthropic"), "glm")
            self.assertEqual(bridge.pick_reviewer("zai"), "kimi")
            for family in {v[0] for v in bridge.BACKENDS.values()}:
                picked = bridge.pick_reviewer(family)
                self.assertIsNotNone(picked)
                self.assertNotEqual(bridge.BACKENDS[picked][0], family)

    def test_reviewer_choice_with_one_or_nothing_installed(self):
        only_kimi = lambda name: "/fake/kimi" if os.path.basename(name) == "kimi" else None
        with mock.patch.object(bridge.shutil, "which", only_kimi):
            self.assertEqual(bridge.pick_reviewer("anthropic"), "kimi")
            self.assertIsNone(bridge.pick_reviewer("moonshot"))
        with mock.patch.object(bridge.shutil, "which", lambda name: None):
            self.assertIsNone(bridge.pick_reviewer("anthropic"))


if __name__ == "__main__":
    unittest.main()
