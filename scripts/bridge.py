#!/usr/bin/env python3
"""agent-bridge: let one coding agent use another as a reviewer or a worker.

  bridge.py review   <backend> --cwd DIR  (--prompt TEXT | --prompt-file F)
  bridge.py delegate <backend> --cwd REPO (--prompt TEXT | --prompt-file F)
  bridge.py loop     <builder> --cwd REPO (--prompt TEXT | --prompt-file F)
                     [--reviewer NAME] [--max-rounds N]
  bridge.py doctor
  bridge.py pick-reviewer --builder <family>

review   read-only second opinion. The folder is fingerprinted before and
         after; any change is reported. The verdict comes from a JSON block
         the reviewer must emit, never from the exit code.
delegate the backend writes code in a fresh git worktree on a new branch.
loop     build -> review -> fix, with a builder and a reviewer from different
         model families, for a bounded number of rounds, in one worktree.

Nothing is ever merged. One JSON summary is printed on stdout; full logs are
kept under ~/.cache/agent-bridge/runs/.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

RUNS = Path.home() / ".cache" / "agent-bridge" / "runs"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".remember"}
MAX_FILES = 50000
MAX_DIFF_CHARS = 60000

# The bridge's own git calls ignore user and system git config, so a config
# planted outside the repository cannot change what they do.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

# Set from command-line flags in main().
TRUST_WORKSPACE = False
ALLOW_UNSANDBOXED = False

# Backends with no read-only mode of their own. In review mode they run under
# an OS sandbox that denies writes to the reviewed folder, or not at all.
NEEDS_OS_SANDBOX = {"kimi"}

VERDICT_INSTRUCTIONS = """

You are a READ-ONLY reviewer. Do not create, edit or delete any file and do not
run commands that change state. End your answer with exactly one fenced JSON
block of this shape and nothing after it:

```json
{"verdict": "approve" | "changes_requested", "findings": [{"severity": "high|medium|low", "file": "path", "line": 0, "issue": "what is wrong", "fix": "what to do"}]}
```
Use "approve" only when there is no high or medium finding.
"""

NO_SHELL = ("\n\nRead and edit files only with your built-in file tools. "
            "Do NOT run shell commands: they are denied in this mode.")


# --------------------------------------------------------------------------
# Adapters. Each returns (argv, extra_env); `mode` is "review" or "delegate".
# --------------------------------------------------------------------------
def _opencode(model):
    def build(prompt, cwd, mode):
        argv = ["opencode", "run", prompt, "-m", model, "--dir", str(cwd), "--pure"]
        argv += ["--agent", "plan"] if mode == "review" else ["--auto"]
        return argv, {"OPENCODE_DISABLE_CLAUDE_CODE": "1"}
    return build


def _cursor(model):
    # The model is pinned: Cursor's "auto" may route to any vendor, which
    # would defeat a cross-family review.
    def build(prompt, cwd, mode):
        argv = ["cursor-agent", "-p", "--output-format", "json",
                "--workspace", str(cwd), "--model", model]
        if mode == "review":
            argv += ["--mode", "ask"]
            # Headless Cursor refuses a folder it has not seen before. Trusting
            # it lets workspace config run, so it is opt-in (--trust-workspace).
            if TRUST_WORKSPACE:
                argv.append("--trust")
        else:
            argv.append("--force")
        return argv + [prompt], {}
    return build


AGY_PATHS = ("agy", "/Applications/Gemini.app/Contents/Helpers/agy")


def _agy_bin():
    for c in AGY_PATHS:
        found = shutil.which(c)
        if found:
            return found
    return "agy"


def _agy(model):
    # Antigravity CLI, signed in with a Google account. In print mode it
    # denies shell commands, and denies writes unless --mode accept-edits.
    # `--mode plan` is avoided: it writes a plan file instead of answering.
    def build(prompt, cwd, mode):
        argv = [_agy_bin(), "-p", prompt + NO_SHELL, "--model", model,
                "--output-format", "json"]
        if mode == "delegate":
            argv += ["--mode", "accept-edits"]
        return argv, {}
    return build


def _kimi(prompt, cwd, mode):
    # `kimi -p` auto-approves everything and rejects --plan, so reviews run
    # under an OS sandbox (see NEEDS_OS_SANDBOX).
    return ["kimi", "-p", prompt, "--output-format", "text"], {}


def _codex(prompt, cwd, mode):
    sandbox = "read-only" if mode == "review" else "workspace-write"
    return ["codex", "exec", "--skip-git-repo-check", "--sandbox", sandbox,
            "-C", str(cwd), prompt], {}


def _claude(prompt, cwd, mode):
    perm = "plan" if mode == "review" else "acceptEdits"
    return ["claude", "-p", prompt, "--output-format", "json",
            "--permission-mode", perm], {}


BACKENDS = {
    # name: (family, adapter, serial_lock, tested)
    "glm": ("zai", _opencode("zai-coding-plan/glm-5.3"), False, True),
    "glm-fast": ("zai", _opencode("zai-coding-plan/glm-5.3-flash"), False, False),
    "kimi": ("moonshot", _kimi, False, True),
    "gemini": ("google", _agy("gemini-4-neon-high"), False, True),
    "carbon": ("google", _agy("gemini-4-carbon-high"), False, True),
    "carbon-cursor": ("google", _cursor("gemini-4-carbon-high"), True, True),
    "cursor": ("cursor", _cursor("composer-2.5"), True, True),
    "codex": ("openai", _codex, False, True),
    "claude": ("anthropic", _claude, False, True),
}

# Key holding the answer for CLIs that wrap it in one JSON object.
JSON_ANSWER_KEY = {"cursor-agent": "result", "agy": "response", "claude": "result"}


def pick_reviewer(builder_family):
    """Choose which backend reviews work produced by `builder_family`.

    TODO(user): this is the routing policy and it is yours to shape. The
    default returns the first installed backend from a different model
    family, fastest first. You may prefer e.g. glm for long files (1M
    context), carbon for risky changes, or cursor for frontend.
    """
    order = ["glm", "kimi", "gemini", "cursor", "codex", "carbon", "claude"]
    for name in order:
        if BACKENDS[name][0] != builder_family and shutil.which(_binary(name)):
            return name
    return None


def _binary(name):
    argv, _ = BACKENDS[name][1]("x", Path("."), "review")
    return argv[0]


# --------------------------------------------------------------------------
def _file_id(path):
    """Content hash of a regular file. Never opens FIFOs, sockets or devices."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return ("link", os.readlink(path))
        if not stat.S_ISREG(st.st_mode):
            return ("special", stat.S_IFMT(st.st_mode))
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return ("sha256", h.hexdigest(), st.st_mode & 0o777)
    except OSError:
        return ("unreadable",)


def git_dirs(root):
    """Absolute git directories for root (the worktree's own and the shared one)."""
    out = set()
    for flag in ("--absolute-git-dir", "--git-common-dir"):
        r = git(root, "rev-parse", flag)
        if r.returncode == 0 and r.stdout.strip():
            out.add(os.path.realpath(os.path.join(str(root), r.stdout.strip())))
    return sorted(out)


def fingerprint(root):
    """Map of path -> content id for every file under root, plus the git
    config and hooks, which can run code later. Returns (entries, truncated)."""
    entries = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            entries[os.path.relpath(p, root)] = _file_id(p)
            if len(entries) >= MAX_FILES:
                return entries, True
    for gd in git_dirs(root):
        sensitive = [os.path.join(gd, f) for f in ("config", "config.worktree", "packed-refs")]
        for sub in ("hooks", "info"):
            d = os.path.join(gd, sub)
            if os.path.isdir(d):
                sensitive += [os.path.join(d, f) for f in sorted(os.listdir(d))]
        for p in sensitive:
            if os.path.lexists(p):
                entries["<git>" + p] = _file_id(p)
    # Where HEAD and every ref point. The index is left out on purpose: a
    # harmless `git status` rewrites it.
    for name, args in (("HEAD", ("rev-parse", "HEAD")), ("branch", ("symbolic-ref", "-q", "HEAD")),
                       ("refs", ("for-each-ref", "--format=%(refname) %(objectname)"))):
        r = git(root, *args)
        if r.returncode == 0:
            entries[f"<git state>{name}"] = hashlib.sha256(r.stdout.encode()).hexdigest()
    return entries, False


def sandbox_prefix(cwd):
    """argv prefix that denies writes to cwd and its git dirs, or None."""
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        return None
    paths = [os.path.realpath(str(cwd))] + git_dirs(cwd)
    rules = " ".join('(subpath "%s")' % p.replace("\\", "\\\\").replace('"', '\\"') for p in paths)
    return ["sandbox-exec", "-p", f"(version 1)(allow default)(deny file-write* {rules})"]


def diff_fingerprints(a, b):
    return {
        "added": sorted(b.keys() - a.keys()),
        "removed": sorted(a.keys() - b.keys()),
        "modified": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
    }


def run_agent(argv, env, cwd, timeout, run_dir, lock, tag=""):
    out_path, err_path = run_dir / f"stdout{tag}.txt", run_dir / f"stderr{tag}.txt"
    lock_fh = None
    if lock:
        lock_fh = open(RUNS.parent / f"{os.path.basename(argv[0])}.lock", "w")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)  # serialise this backend
    start = time.time()
    timed_out = False
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            proc = subprocess.Popen(
                argv, cwd=cwd, env={**os.environ, **env}, stdin=subprocess.DEVNULL,
                stdout=out, stderr=err, start_new_session=True,
            )
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                for sig, grace in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
                    try:
                        os.killpg(proc.pid, sig)
                        proc.wait(timeout=grace)
                        break
                    except (subprocess.TimeoutExpired, ProcessLookupError):
                        continue
    finally:
        if lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
    return {
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "duration_s": round(time.time() - start, 1),
        "stdout": out_path.read_text(errors="replace"),
        "stderr": err_path.read_text(errors="replace"),
    }


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def extract_text(backend, stdout):
    text = ANSI.sub("", stdout)
    key = JSON_ANSWER_KEY.get(os.path.basename(_binary(backend)))
    if key:
        try:
            return str(json.loads(text.strip().splitlines()[-1]).get(key, text))
        except (ValueError, IndexError, AttributeError):
            return text
    return text


def extract_verdict(text):
    """Last JSON object in the text that carries a valid 'verdict'."""
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    candidates += re.findall(r"(\{[^{}]*\"verdict\".*\})", text, flags=re.S)
    for raw in reversed(candidates):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("verdict") in ("approve", "changes_requested"):
            if not isinstance(obj.get("findings"), list):
                obj["findings"] = []
            return obj
    return None


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV})


def new_run_dir(verb, backend):
    d = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}-{verb}-{backend}-{os.getpid()}"
    d.mkdir(parents=True)
    return d


def read_prompt(args):
    if args.prompt_file:
        return Path(args.prompt_file).read_text()
    if args.prompt:
        return args.prompt
    sys.exit("error: give --prompt or --prompt-file")


def finish(run_dir, summary, ok):
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return 0 if ok else 2


# ------------------------------------------------------------ building blocks
def do_review(backend, cwd, prompt, timeout, run_dir, tag=""):
    family, adapter, lock, tested = BACKENDS[backend]
    full = prompt + VERDICT_INSTRUCTIONS
    (run_dir / f"review-prompt{tag}.txt").write_text(full)
    argv, env = adapter(full, cwd, "review")
    sandboxed = None
    if backend in NEEDS_OS_SANDBOX:
        prefix = sandbox_prefix(cwd)
        sandboxed = prefix is not None
        if prefix:
            argv = prefix + argv
        elif not ALLOW_UNSANDBOXED:
            return {"backend": backend, "family": family, "adapter_tested": tested,
                    "status": "refused_unsandboxed", "verdict": None, "findings": [],
                    "read_only_violated": False, "files_changed_by_reviewer": {},
                    "read_only_unverified": True, "exit_code": None, "duration_s": 0,
                    "tail": f"{backend} has no read-only mode and no OS sandbox is available here. "
                            "Pick another reviewer or pass --allow-unsandboxed-reviewer."}
    before, truncated = fingerprint(cwd)
    res = run_agent(argv, env, cwd, timeout, run_dir, lock, f"-review{tag}")
    after, _ = fingerprint(cwd)
    changes = diff_fingerprints(before, after)
    violated = any(changes.values())
    text = extract_text(backend, res["stdout"])
    verdict = extract_verdict(text)
    if res["timed_out"]:
        status = "timeout"
    elif verdict is None:
        status = "no_verdict"  # includes auth failures and crashes
    else:
        status = "ok"
    return {
        "backend": backend, "family": family, "adapter_tested": tested, "status": status,
        "verdict": verdict["verdict"] if verdict else None,
        "findings": verdict["findings"] if verdict else [],
        "read_only_violated": violated,
        "files_changed_by_reviewer": changes if violated else {},
        # Too many files to fingerprint: the read-only check is incomplete.
        "read_only_unverified": truncated,
        "os_sandboxed": sandboxed,
        "exit_code": res["exit_code"], "duration_s": res["duration_s"],
        "tail": "" if verdict else (text.strip() or res["stderr"])[-1500:],
    }


def make_worktree(cwd, label):
    top = git(Path(cwd).resolve(), "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        sys.exit("error: this needs a git repository (work happens in a separate worktree)")
    repo = Path(top.stdout.strip())
    # Short names: Cursor derives a per-project folder name from the full
    # workspace path and fails with ENAMETOOLONG on long ones.
    short = f"{time.strftime('%m%d%H%M%S')}-{os.getpid()}"
    branch = f"bridge/{label}-{short}"
    wt = repo.parent / ".abw" / f"{repo.name[:24]}-{short}"
    wt.parent.mkdir(exist_ok=True)
    add = git(repo, "worktree", "add", "-b", branch, str(wt), "HEAD")
    if add.returncode != 0:
        sys.exit(f"error: could not create worktree: {add.stderr.strip()}")
    return repo, wt, branch


def do_build(backend, wt, prompt, timeout, run_dir, tag=""):
    family, adapter, lock, tested = BACKENDS[backend]
    (run_dir / f"build-prompt{tag}.txt").write_text(prompt)
    argv, env = adapter(prompt, wt, "delegate")
    res = run_agent(argv, env, wt, timeout, run_dir, lock, f"-build{tag}")
    git(wt, "add", "-A")
    return {
        "backend": backend, "family": family, "adapter_tested": tested,
        "timed_out": res["timed_out"], "exit_code": res["exit_code"],
        "duration_s": res["duration_s"],
        "diff_stat": git(wt, "diff", "--cached", "--stat", "HEAD").stdout,
        "diff": git(wt, "diff", "--cached", "HEAD").stdout,
        "agent_said": (extract_text(backend, res["stdout"]).strip() or res["stderr"])[-1500:],
    }


def worktree_info(repo, wt, branch, run_dir, diff):
    (run_dir / "diff.patch").write_text(diff)
    return {
        "worktree": str(wt), "branch": branch,
        "diff_patch": str(run_dir / "diff.patch"), "run_dir": str(run_dir),
        "main_tree_had_uncommitted_changes_not_included":
            bool(git(repo, "status", "--porcelain").stdout.strip()),
        "cleanup": f"git -C '{repo}' worktree remove --force '{wt}' && git -C '{repo}' branch -D '{branch}'",
    }


# ------------------------------------------------------------------- commands
def cmd_review(args):
    run_dir = new_run_dir("review", args.backend)
    r = do_review(args.backend, Path(args.cwd).resolve(), read_prompt(args), args.timeout, run_dir)
    summary = {"verb": "review", **r, "run_dir": str(run_dir)}
    return finish(run_dir, summary, r["status"] == "ok" and not r["read_only_violated"]
                  and not r["read_only_unverified"])


def cmd_delegate(args):
    prompt = read_prompt(args)
    repo, wt, branch = make_worktree(args.cwd, args.backend)
    run_dir = new_run_dir("delegate", args.backend)
    b = do_build(args.backend, wt, prompt, args.timeout, run_dir)
    diff = b.pop("diff")
    status = "timeout" if b.pop("timed_out") else ("changes_ready" if diff.strip() else "no_changes")
    summary = {"verb": "delegate", "status": status, **b,
               **worktree_info(repo, wt, branch, run_dir, diff)}
    return finish(run_dir, summary, status == "changes_ready")


def cmd_loop(args):
    task = read_prompt(args)
    builder = args.backend
    reviewer = args.reviewer or pick_reviewer(BACKENDS[builder][0])
    if reviewer is None:
        sys.exit("error: no reviewer from a different model family is installed")
    if BACKENDS[reviewer][0] == BACKENDS[builder][0] and not args.allow_same_family:
        sys.exit(f"error: {builder} and {reviewer} are the same model family; "
                 "pick another reviewer or pass --allow-same-family")
    repo, wt, branch = make_worktree(args.cwd, f"loop-{builder}")
    run_dir = new_run_dir("loop", f"{builder}-{reviewer}")
    rounds, diff, status = [], "", "max_rounds_reached"
    build_prompt = task
    for n in range(1, args.max_rounds + 1):
        tag = f"-r{n}"
        b = do_build(builder, wt, build_prompt, args.timeout, run_dir, tag)
        new_diff = b.pop("diff")
        entry = {"round": n, "build": b}
        rounds.append(entry)
        if b["timed_out"]:
            status = "build_timeout"
            break
        if not new_diff.strip():
            status = "build_made_no_changes"
            break
        if n > 1 and new_diff == diff:
            status = "builder_changed_nothing_after_review"
            break
        diff = new_diff
        shown = diff if len(diff) <= MAX_DIFF_CHARS else diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"
        r = do_review(reviewer, wt, (
            "Another agent was given this task:\n\n" + task +
            "\n\nReview its changes for correctness and for whether they do the task. "
            "The changed files are in this folder. The full diff against the starting "
            "point is:\n\n```diff\n" + shown + "\n```"), args.review_timeout, run_dir, tag)
        entry["review"] = r
        git(wt, "add", "-A")
        if r["status"] != "ok":
            status = "review_failed"
            break
        if r["read_only_violated"]:
            status = "reviewer_modified_files"
            break
        if r["read_only_unverified"]:
            status = "review_unverifiable"
            break
        if r["verdict"] == "approve":
            status = "approved"
            break
        build_prompt = (
            "You previously worked on this task in this folder:\n\n" + task +
            "\n\nA reviewer found the problems below in your changes. Fix each one that is "
            "valid. If a finding is wrong, leave that code as it is and say why.\n\n" +
            json.dumps(r["findings"], indent=2))
    summary = {
        "verb": "loop", "status": status, "builder": builder, "reviewer": reviewer,
        "rounds_run": len(rounds), "max_rounds": args.max_rounds,
        "final_diff_stat": git(wt, "diff", "--cached", "--stat", "HEAD").stdout,
        "open_findings": rounds[-1].get("review", {}).get("findings", []) if status != "approved" else [],
        "rounds": rounds,
        **worktree_info(repo, wt, branch, run_dir, git(wt, "diff", "--cached", "HEAD").stdout),
    }
    return finish(run_dir, summary, status == "approved")


def cmd_doctor(_args):
    report = {}
    for name, (family, _, _, tested) in BACKENDS.items():
        binary = _binary(name)
        report[name] = {"family": family, "binary": binary,
                        "installed": bool(shutil.which(binary)), "adapter_tested": tested}
    print(json.dumps(report, indent=2))
    return 0


def cmd_pick(args):
    print(pick_reviewer(args.builder) or "none")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="verb", required=True)
    for verb, fn, default_timeout in (("review", cmd_review, 600), ("delegate", cmd_delegate, 1800),
                                      ("loop", cmd_loop, 1800)):
        p = sub.add_parser(verb)
        p.add_argument("backend", choices=sorted(BACKENDS))
        p.add_argument("--cwd", default=".")
        p.add_argument("--prompt")
        p.add_argument("--prompt-file")
        p.add_argument("--timeout", type=int, default=default_timeout,
                       help="seconds per agent run")
        if verb in ("review", "loop"):
            p.add_argument("--trust-workspace", action="store_true",
                           help="let Cursor trust this folder (its workspace config may run)")
            p.add_argument("--allow-unsandboxed-reviewer", action="store_true",
                           help="allow a reviewer with no read-only mode when no OS sandbox exists")
        if verb == "loop":
            p.add_argument("--reviewer", choices=sorted(BACKENDS))
            p.add_argument("--max-rounds", type=int, default=2)
            p.add_argument("--review-timeout", type=int, default=600)
            p.add_argument("--allow-same-family", action="store_true")
        p.set_defaults(fn=fn)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    p = sub.add_parser("pick-reviewer")
    p.add_argument("--builder", required=True,
                   help="model family that wrote the code: anthropic, openai, google, zai, moonshot, cursor")
    p.set_defaults(fn=cmd_pick)
    args = ap.parse_args()
    global TRUST_WORKSPACE, ALLOW_UNSANDBOXED
    TRUST_WORKSPACE = getattr(args, "trust_workspace", False)
    ALLOW_UNSANDBOXED = getattr(args, "allow_unsandboxed_reviewer", False)
    RUNS.mkdir(parents=True, exist_ok=True)
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
