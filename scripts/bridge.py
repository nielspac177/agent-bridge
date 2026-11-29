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

__version__ = "0.2.0"

RUNS = Path.home() / ".cache" / "agent-bridge" / "runs"
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".remember"}
MAX_FILES = 50000
MAX_DIFF_CHARS = 60000
TERM_GRACE_S = 10
HASH_CAP_BYTES = 64 * 1024 * 1024
FINGERPRINT_BUDGET_S = 120

# The bridge's own git calls ignore user and system git config, so a config
# planted outside the repository cannot change what they do.
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

# Set from command-line flags in main().
TRUST_WORKSPACE = False
ALLOW_UNSANDBOXED = False
ALLOW_UNVERIFIED_MAIN = False

# Backends with no read-only mode of their own. In review mode they run under
# an OS sandbox that denies writes to the reviewed folder, or not at all.
NEEDS_OS_SANDBOX = {"kimi", "qwen", "muse"}  # plus any "qwen:<model>"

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


def _qwen(model):
    # Qwen Code, e.g. with an Alibaba Model Studio coding plan. It has no
    # read-only flag, so reviews run under the OS sandbox.
    def build(prompt, cwd, mode):
        return ["qwen", "-p", prompt, "-m", model, "-o", "json"], {}
    return build


def _muse(prompt, cwd, mode):
    # Muse Code. `muse exec` prints the answer on stdout, diagnostics on stderr.
    return ["muse", "exec", "--workspace", str(cwd), prompt], {}


def _codex(prompt, cwd, mode):
    sandbox = "read-only" if mode == "review" else "workspace-write"
    return ["codex", "exec", "--skip-git-repo-check", "--sandbox", sandbox,
            "-C", str(cwd), prompt], {}


def _claude(prompt, cwd, mode):
    perm = "plan" if mode == "review" else "acceptEdits"
    return ["claude", "-p", prompt, "--output-format", "json",
            "--permission-mode", perm], {}


# Model-id prefixes -> model family, for names given as "<host>:<model>".
FAMILY_BY_PREFIX = (
    ("claude", "anthropic"), ("gpt", "openai"), ("codex", "openai"), ("o3", "openai"),
    ("gemini", "google"), ("grok", "xai"), ("cursor-grok", "xai"), ("kimi", "moonshot"),
    ("glm", "zai"), ("qwen", "alibaba"), ("muse", "meta"), ("composer", "cursor"),
    ("minimax", "minimax"), ("deepseek", "deepseek"),
)
# Hosts that can run many models: "<host>:<model-id>" works as a backend name.
HOSTS = {
    # host: (adapter factory, serial_lock, command that lists its models)
    "cursor": (_cursor, True, ["cursor-agent", "models"]),
    "agy": (_agy, False, [_agy_bin(), "models"]),
    "opencode": (_opencode, False, ["opencode", "models"]),
    "qwen": (_qwen, False, None),
}


def model_family(model):
    m = model.split("/")[-1].lower()
    for prefix, family in FAMILY_BY_PREFIX:
        if m.startswith(prefix):
            return family
    return "unknown:" + m  # unknown models never count as the same family


class Backends(dict):
    """Named backends, plus any "<host>:<model-id>" built on demand."""

    def __missing__(self, name):
        host, sep, model = name.partition(":")
        if not sep or host not in HOSTS or not model:
            raise KeyError(name)
        factory, lock, _ = HOSTS[host]
        return (model_family(model), factory(model), lock, False)


def backend_name(name):
    try:
        BACKENDS[name]
    except KeyError:
        raise argparse.ArgumentTypeError(
            f"unknown backend {name!r}. Use one of: {', '.join(sorted(BACKENDS))}, "
            f"or <host>:<model-id> with host in {', '.join(sorted(HOSTS))} "
            "(see `agent-bridge models`)") from None
    return name


BACKENDS = Backends({
    # name: (family, adapter, serial_lock, tested)
    "glm": ("zai", _opencode("zai-coding-plan/glm-5.3"), False, True),
    "glm-fast": ("zai", _opencode("zai-coding-plan/glm-5.3-flash"), False, False),
    "kimi": ("moonshot", _kimi, False, True),
    "gemini": ("google", _agy("gemini-4-neon-high"), False, True),
    "carbon": ("google", _agy("gemini-4-carbon-high"), False, False),
    "carbon-cursor": ("google", _cursor("gemini-4-carbon-high"), True, True),
    "cursor": ("cursor", _cursor("composer-2.5"), True, True),
    "grok": ("xai", _cursor("grok-4.7-high"), True, True),
    # Cursor-hosted models from vendors with no direct backend above.
    "gpt-sol": ("openai", _cursor("gpt-5.6-sol-high"), True, True),
    "gpt-terra": ("openai", _cursor("gpt-5.6-terra-high"), True, True),
    "gpt-luna": ("openai", _cursor("gpt-5.6-luna-high"), True, True),
    "deepseek": ("deepseek", _cursor("deepseek-v41-flash-1017-high"), True, True),
    "muse-wonder": ("meta", _cursor("muse-wonder-1.0-high"), True, True),
    # Cursor-hosted models that overlap a direct backend, labelled cursor-*.
    "cursor-claude": ("anthropic", _cursor("claude-opus-5-5-high"), True, True),
    "cursor-fable": ("anthropic", _cursor("claude-fable-5-2-high"), True, True),
    "cursor-sonnet": ("anthropic", _cursor("claude-sonnet-5-5-high"), True, True),
    "cursor-codex": ("openai", _cursor("gpt-5.3-codex-high"), True, True),
    "cursor-gemini": ("google", _cursor("gemini-4-neon-high"), True, True),
    "cursor-carbon": ("google", _cursor("gemini-4-carbon-high"), True, True),
    "cursor-kimi": ("moonshot", _cursor("kimi-k3-high"), True, True),
    "cursor-glm": ("zai", _cursor("glm-5.2-max"), True, True),
    "cursor-muse": ("meta", _cursor("muse-spark-1.3-high"), True, True),
    "codex": ("openai", _codex, False, True),
    "muse": ("meta", _muse, False, True),
    "qwen": ("alibaba", _qwen("qwen3.7-plus"), False, False),
    "claude": ("anthropic", _claude, False, True),
})

# Key holding the answer for CLIs that wrap it in one JSON object.
JSON_ANSWER_KEY = {"cursor-agent": "result", "agy": "response", "claude": "result", "qwen": "result"}


def pick_reviewer(builder_family):
    """Choose which backend reviews work produced by `builder_family`.

    TODO(user): this is the routing policy and it is yours to shape. The
    default returns the first installed backend from a different model
    family, fastest first. You may prefer e.g. glm for long files (1M
    context), carbon for risky changes, or cursor for frontend.
    """
    order = ["glm", "kimi", "gemini", "muse", "codex", "cursor", "qwen", "carbon", "claude"]
    for name in order:
        if BACKENDS[name][0] != builder_family and shutil.which(_binary(name)):
            return name
    return None


def _binary(name):
    argv, _ = BACKENDS[name][1]("x", Path("."), "review")
    return argv[0]


# --------------------------------------------------------------------------
def _file_id(path):
    """Content id of one file. Opens only regular files, never follows a
    link, never blocks on a FIFO or device, and reads at most HASH_CAP_BYTES."""
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return ("link", os.readlink(path))
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ("unreadable",)
    try:
        st = os.fstat(fd)  # the file actually opened, not the earlier lstat
        if not stat.S_ISREG(st.st_mode):
            return ("special", stat.S_IFMT(st.st_mode))
        h, left = hashlib.sha256(), HASH_CAP_BYTES
        while left > 0:
            chunk = os.read(fd, min(1 << 20, left))
            if not chunk:
                break
            h.update(chunk)
            left -= len(chunk)
        ident = ("sha256", h.hexdigest(), st.st_size, st.st_mode & 0o777)
        if st.st_size > HASH_CAP_BYTES:
            # The tail past the cap is not hashed. Inode and change time stand
            # in for it: a normal user cannot set ctime back after a write.
            ident += (st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
        return ident
    except OSError:
        return ("unreadable",)
    finally:
        os.close(fd)


def git_dirs(root):
    """Git directories for root, found by reading .git directly (no git call,
    so a broken or hostile git setup cannot hide them).

    Returns (dirs, ok). ok is False when a .git entry exists but could not be
    resolved; callers must then treat the check as unverified."""
    cur = os.path.realpath(str(root))
    while True:
        dot = os.path.join(cur, ".git")
        if os.path.lexists(dot):
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return [], True  # not a git repository
        cur = parent
    try:
        if os.path.isdir(dot):
            gd = os.path.realpath(dot)
        else:
            line = Path(dot).read_text().strip()
            if not line.startswith("gitdir:"):
                return [], False
            gd = os.path.realpath(os.path.join(cur, line[len("gitdir:"):].strip()))
        dirs = {gd}
        common = os.path.join(gd, "commondir")
        if os.path.isfile(common):
            dirs.add(os.path.realpath(os.path.join(gd, Path(common).read_text().strip())))
        if not all(os.path.isdir(d) for d in dirs):
            return sorted(dirs), False
        return sorted(dirs), True
    except OSError:
        return [], False


def fingerprint(root):
    """Map of path -> content id for every file under root, plus the git
    config, hooks and refs, which can run code or redirect work later.

    Returns (entries, unverified). unverified is True whenever the picture is
    incomplete: too many files, time budget spent, or git state unreadable."""
    entries, walk_errors = {}, []
    # Git config, hooks and info first: they are few, they can run code, and
    # they must be compared even if the file walk below is cut short.
    dirs, ok = git_dirs(root)
    for gd in dirs:
        sensitive = [os.path.join(gd, f) for f in ("config", "config.worktree", "packed-refs")]
        for sub in ("hooks", "info"):
            d = os.path.join(gd, sub)
            if os.path.isdir(d):
                sensitive += [os.path.join(d, f) for f in sorted(os.listdir(d))]
        for p in sensitive:
            if os.path.lexists(p):
                entries["<git>" + p] = _file_id(p)
    truncated = False
    deadline = time.time() + FINGERPRINT_BUDGET_S
    own_logs = os.path.realpath(RUNS.parent)  # never fingerprint the bridge's own run logs
    for dirpath, dirnames, filenames in os.walk(root, onerror=walk_errors.append):
        keep = []
        for d in sorted(dirnames):
            p = os.path.join(dirpath, d)
            if os.path.islink(p):  # os.walk does not descend into it; record where it points
                entries[os.path.relpath(p, root)] = _file_id(p)
            elif d not in SKIP_DIRS and os.path.realpath(p) != own_logs:
                keep.append(d)
        dirnames[:] = keep
        for fn in sorted(filenames):
            p = os.path.join(dirpath, fn)
            entries[os.path.relpath(p, root)] = _file_id(p)
            if len(entries) >= MAX_FILES or time.time() > deadline:
                truncated = True
                break
        if truncated:
            break
    unverified = (not ok) or bool(walk_errors) or truncated
    if dirs:
        # What is staged: object ids and modes, which a plain `git status`
        # does not change (it only refreshes cached file times).
        staged = git(root, "ls-files", "--stage", "-z")
        if staged.returncode != 0:
            unverified = True
        entries["<git index>"] = hashlib.sha256(staged.stdout.encode()).hexdigest()
        # Where HEAD and every ref point.
        head = git(root, "rev-parse", "-q", "--verify", "HEAD")      # fails only in an empty repo
        branch = git(root, "symbolic-ref", "-q", "HEAD")             # fails only when detached
        refs = git(root, "for-each-ref", "--format=%(refname) %(objectname)")
        if refs.returncode != 0:
            unverified = True
        state = "\n".join((head.stdout, branch.stdout, refs.stdout))
        entries["<git state>"] = hashlib.sha256(state.encode()).hexdigest()
    if any(v == ("unreadable",) for v in entries.values()):
        unverified = True  # a file or hook that cannot be read is a blind spot
    return entries, unverified


def sandbox_prefix(cwd, also=()):
    """argv prefix that denies writes to cwd and its git dirs, or None."""
    if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
        return None
    dirs, ok = git_dirs(cwd)
    if not ok:
        return None  # cannot tell what to protect: no sandbox, so the caller refuses
    paths = [os.path.realpath(str(cwd))] + dirs + [os.path.realpath(str(p)) for p in also]
    rules = " ".join('(subpath "%s")' % p.replace("\\", "\\\\").replace('"', '\\"') for p in paths)
    return ["sandbox-exec", "-p", f"(version 1)(allow default)(deny file-write* {rules})"]


def diff_fingerprints(a, b):
    return {
        "added": sorted(b.keys() - a.keys()),
        "removed": sorted(a.keys() - b.keys()),
        "modified": sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
    }


def _kill_group(pid, sig):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def run_agent(argv, env, cwd, timeout, run_dir, lock, tag="", lock_name=None, on_start=None):
    """Run one agent. Returns a dict with "started": False when it never ran.

    lock_name names the program to serialise (argv[0] may be a sandbox
    wrapper). on_start is called once the run is certain to begin, after any
    wait for the lock."""
    out_path, err_path = run_dir / f"stdout{tag}.txt", run_dir / f"stderr{tag}.txt"
    name = lock_name or os.path.basename(argv[0])

    def not_started(code, why, waited=0.0):
        return {"started": False, "exit_code": code, "timed_out": False,
                "duration_s": round(waited, 1), "stdout": "", "stderr": why}

    lock_fh, waited = None, 0.0
    if lock:
        # One run at a time for this program. The wait is announced and is
        # charged to the same time limit, so a busy backend never looks like
        # a hang and never doubles the limit.
        lock_fh = open(RUNS.parent / f"{name}.lock", "w")
        told = False
        while True:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if not told:
                    print(f"agent-bridge: another run is using {name}; waiting up to {timeout}s",
                          file=sys.stderr, flush=True)
                    told = True
                if waited >= timeout:
                    lock_fh.close()
                    return not_started(75, f"another agent-bridge run kept {name} busy for "
                                           f"{int(waited)}s; this run did not start", waited)
                time.sleep(0.5)
                waited += 0.5
    remaining = timeout - waited
    if remaining <= 0:  # the wait used the whole limit
        fcntl.flock(lock_fh, fcntl.LOCK_UN)
        lock_fh.close()
        return not_started(75, f"another agent-bridge run kept {name} busy for {int(waited)}s; "
                               "no time was left to start this run", waited)
    proc, timed_out, start = None, False, time.time()
    try:
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            if on_start:
                on_start()
            try:
                proc = subprocess.Popen(
                    argv, cwd=cwd, env={**os.environ, **env}, stdin=subprocess.DEVNULL,
                    stdout=out, stderr=err, start_new_session=True,
                )
            except OSError as exc:
                return not_started(127, f"could not start {argv[0]}: {exc}")
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=TERM_GRACE_S)
                except subprocess.TimeoutExpired:
                    pass
    finally:
        if proc is not None:
            # The agent runs in its own session, so nothing else will stop it.
            # Whatever happened (normal exit, timeout, Ctrl-C, an error here),
            # no member of its process group may outlive this call: a leftover
            # child could keep writing after the read-only check.
            _kill_group(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
    return {
        "started": True,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "duration_s": round(time.time() - start + waited, 1),
        "stdout": out_path.read_text(errors="replace"),
        "stderr": err_path.read_text(errors="replace"),
    }


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def extract_text(backend, stdout):
    text = ANSI.sub("", stdout)
    key = JSON_ANSWER_KEY.get(os.path.basename(_binary(backend)))
    if key:
        try:
            try:
                data = json.loads(text)                       # one object or an array of events
            except ValueError:
                data = json.loads(text.strip().splitlines()[-1])
            if isinstance(data, list):
                data = next(e for e in reversed(data) if isinstance(e, dict) and key in e)
            return str(data.get(key, text))
        except (ValueError, IndexError, AttributeError, StopIteration):
            return text
    return text


FINAL_BLOCK = re.compile(r"```(?:json)?[ \t]*\n\s*(\{.*?\})\s*```\s*$", re.S)


def extract_verdict(text):
    """The verdict is the fenced JSON block that ENDS the answer.

    A verdict-shaped object anywhere else (an echoed prompt, a quoted diff,
    an example) is ignored, so a reviewer that printed one and then failed is
    not read as an approval."""
    text = text.rstrip()
    m = None
    for m in re.finditer(r"```(?:json)?[ \t]*\n", text):
        pass                                   # m = opening fence of the last block
    if m is None:
        return None
    tail = FINAL_BLOCK.match(text, m.start())
    if not tail:
        return None
    try:
        obj = json.loads(tail.group(1))
    except ValueError:
        return None
    if isinstance(obj, dict) and obj.get("verdict") in ("approve", "changes_requested"):
        if not isinstance(obj.get("findings"), list):
            obj["findings"] = []
        return obj
    return None


def git(cwd, *args, config=()):
    # The bridge's own git calls never run hooks or an fsmonitor program.
    opts = ["-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor="]
    # User and system git config are ignored (GIT_ENV), which also drops the
    # user's safe.directory list. The folder is named as safe only when this
    # user owns it and its git directories; otherwise git refuses, as it should.
    real = os.path.realpath(str(cwd))
    try:
        owned = all(os.stat(p).st_uid == os.getuid() for p in [real] + git_dirs(real)[0])
    except OSError:
        owned = False
    if owned:
        opts += ["-c", f"safe.directory={real}"]
    env = {**os.environ, **GIT_ENV}
    # Overrides go through GIT_CONFIG_KEY_n / GIT_CONFIG_VALUE_n, which take
    # the key and the value separately, so a key containing "=" cannot be
    # misread the way it can with `-c key=value`.
    env["GIT_CONFIG_COUNT"] = str(len(config))
    for i, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return subprocess.run(["git", *opts, "-C", str(cwd), *args], capture_output=True,
                          encoding="utf-8", errors="replace", env=env)


def new_run_dir(verb, backend):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", backend)[:60]
    d = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}-{verb}-{safe}-{os.urandom(3).hex()}"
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
def do_review(backend, cwd, prompt, timeout, run_dir, tag="", protect=()):
    family, adapter, lock, tested = BACKENDS[backend]
    full = prompt + VERDICT_INSTRUCTIONS
    (run_dir / f"review-prompt{tag}.txt").write_text(full)
    argv, env = adapter(full, cwd, "review")
    program = os.path.basename(argv[0])  # before any sandbox wrapper is added
    sandboxed = None
    if backend in NEEDS_OS_SANDBOX or backend.startswith("qwen:"):
        prefix = sandbox_prefix(cwd, protect)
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
    snap = {}

    def take_before():  # after any wait for the lock, so that wait is not blamed on the reviewer
        snap["before"], snap["unverified"] = fingerprint(cwd)

    res = run_agent(argv, env, cwd, timeout, run_dir, lock, f"-review{tag}",
                    lock_name=program, on_start=take_before)
    if not res["started"]:
        return {"backend": backend, "family": family, "adapter_tested": tested,
                "status": "not_started", "verdict": None, "findings": [],
                "read_only_violated": False, "files_changed_by_reviewer": {},
                "read_only_unverified": False, "os_sandboxed": sandboxed,
                "exit_code": res["exit_code"], "duration_s": res["duration_s"],
                "tail": res["stderr"][-1500:]}
    after, unverified_after = fingerprint(cwd)
    truncated = snap["unverified"] or unverified_after
    changes = diff_fingerprints(snap["before"], after)
    violated = any(changes.values())
    text = extract_text(backend, res["stdout"])
    verdict = extract_verdict(text)
    adjusted = False
    if verdict and verdict["verdict"] == "approve" and any(
            isinstance(f, dict) and str(f.get("severity", "")).lower() in ("high", "medium")
            for f in verdict["findings"]):
        # The reviewer was told to approve only without high or medium
        # findings. If it listed some anyway, the findings win.
        verdict["verdict"], adjusted = "changes_requested", True
    failed_findings = verdict["findings"] if verdict else []
    if res["timed_out"]:
        status, verdict = "timeout", None
    elif res["exit_code"] != 0:
        # Whatever it printed, a reviewer that ended in error did not finish.
        status, verdict = ("reviewer_failed" if verdict else "no_verdict"), None
    elif verdict is None:
        status = "no_verdict"  # includes auth failures and crashes
    else:
        status = "ok"
    tail = ""
    if verdict is None:  # say why: the error stream first when the reviewer failed
        failed = res["exit_code"] not in (0, None)
        tail = ((res["stderr"].strip() if failed else "") or text.strip() or res["stderr"].strip())[-1500:]
    return {
        "backend": backend, "family": family, "adapter_tested": tested, "status": status,
        "verdict": verdict["verdict"] if verdict else None,
        # Findings are kept for information even when the verdict is void.
        "findings": verdict["findings"] if verdict else failed_findings,
        "verdict_adjusted": adjusted,
        "read_only_violated": violated,
        "files_changed_by_reviewer": changes if violated else {},
        # Too many files, time budget spent or git state unreadable: the
        # read-only check is incomplete.
        "read_only_unverified": truncated,
        "os_sandboxed": sandboxed,
        "exit_code": res["exit_code"], "duration_s": res["duration_s"],
        "tail": tail,
    }


def make_worktree(cwd, label):
    top = git(Path(cwd).resolve(), "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        sys.exit("error: this needs a git repository (work happens in a separate worktree)")
    repo = Path(top.stdout.strip())
    # Short names: Cursor derives a per-project folder name from the full
    # workspace path and fails with ENAMETOOLONG on long ones.
    short = f"{time.strftime('%m%d%H%M%S')}-{os.urandom(3).hex()}"
    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.")[:40] or "agent"
    branch = f"bridge/{safe_label}-{short}"
    wt = repo.parent / ".abw" / f"{repo.name[:24]}-{short}"
    wt.parent.mkdir(exist_ok=True)
    add = git(repo, "worktree", "add", "-b", branch, str(wt), "HEAD")
    if add.returncode != 0:
        sys.exit(f"error: could not create worktree: {add.stderr.strip()}")
    base = git(wt, "rev-parse", "HEAD").stdout.strip()
    if not base:
        sys.exit("error: the repository has no commit to start from")
    return repo, wt, branch, base


def main_tree_state(repo):
    """Everything a builder must leave alone in the user's own checkout:
    the content of every file (tracked or not), git config and hooks, and
    which commit and branch the checkout is on.

    The shared ref list is left out on purpose: the builder's own branch
    lives in the same repository and is expected to move."""
    entries, unverified = fingerprint(repo)
    entries.pop("<git state>", None)
    head = git(repo, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").stdout
    entries["<checkout>"] = hashlib.sha256(head.encode()).hexdigest()
    return entries, unverified


def do_build(backend, wt, base, prompt, timeout, run_dir, tag="", repo=None):
    family, adapter, lock, tested = BACKENDS[backend]
    prompt += (f"\n\nWork only inside this folder: {wt}\nIt is a git worktree. Do not read or "
               "edit the original repository it was created from, even if you can find its path.")
    (run_dir / f"build-prompt{tag}.txt").write_text(prompt)
    argv, env = adapter(prompt, wt, "delegate")
    before = main_tree_state(repo) if repo else None
    res = run_agent(argv, env, wt, timeout, run_dir, lock, f"-build{tag}")
    # A builder is pointed at the worktree, but nothing forces it to stay
    # there: some agents follow the worktree back to the main checkout.
    outside, main_unverified = [], False
    if before:
        after = main_tree_state(repo)
        delta = diff_fingerprints(before[0], after[0])
        outside = sorted(delta["added"] + delta["removed"] + delta["modified"])
        main_unverified = before[1] or after[1]
    # Everything is compared with the commit the worktree started from, so
    # work the builder committed itself still counts.
    add = git(wt, "add", "-A")
    diff = git(wt, "diff", "--cached", base)
    git_error = (add.stderr if add.returncode else "") + (diff.stderr if diff.returncode else "")
    return {
        "backend": backend, "family": family, "adapter_tested": tested,
        "timed_out": res["timed_out"], "exit_code": res["exit_code"],
        "duration_s": res["duration_s"], "git_error": git_error.strip(),
        "main_tree_changed": outside,
        # True when the main checkout was too large or unreadable to compare fully.
        "main_tree_unverified": main_unverified,
        "diff_stat": git(wt, "diff", "--cached", "--stat", base).stdout,
        "diff": diff.stdout,
        "agent_said": (extract_text(backend, res["stdout"]).strip() or res["stderr"])[-1500:],
    }


def build_problem(b):
    """Why a build cannot be used, or None."""
    if b["timed_out"]:
        return "build_timeout"
    if b["git_error"]:
        return "git_failed"
    if b.get("main_tree_changed"):
        # The main checkout changed while the builder ran: the builder wrote
        # outside its worktree, or someone edited the checkout meanwhile.
        return "main_tree_changed"
    if b.get("main_tree_unverified") and not ALLOW_UNVERIFIED_MAIN:
        # Too large or unreadable to compare fully, so "nothing changed" is
        # not something the bridge can say. Opt in to accept that.
        return "main_tree_unverified"
    if b["exit_code"] != 0:
        return "builder_failed"  # crashed, logged out or not installed; see agent_said
    return None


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
def review_diff(cwd):
    top = git(cwd, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        sys.exit("error: review --diff needs a git repository")
    repo = Path(top.stdout.strip())
    # Clean/process filters also run during a diff. Disable every configured
    # driver for this invocation, without changing repository configuration.
    filters = git(repo, "config", "--null", "--name-only", "--get-regexp",
                  r"^filter\..*\.(clean|process|required)$")
    if filters.returncode not in (0, 1):  # 1 means no matching configuration
        sys.exit(f"error: could not read git filters: {filters.stderr.strip()}")
    opts = ["--no-optional-locks"]  # do not refresh the user's index
    drivers = {key.rsplit(".", 1)[0] for key in filters.stdout.split("\0") if key}
    overrides = [(f"{driver}.{key}", value) for driver in sorted(drivers)
                 for key, value in (("clean", ""), ("process", ""), ("required", "false"))]
    # Both commands run from cwd and are limited to it, so a repository that
    # is larger than the chosen folder (a dotfiles repo at $HOME, a monorepo)
    # never contributes files from outside that folder.
    tracked = git(cwd, *opts, "diff", "--no-ext-diff", "--no-textconv",
                  "--no-color", "HEAD", "--", ".", config=overrides)
    untracked = git(cwd, "ls-files", "--others", "--exclude-standard", "-z")
    for result in (tracked, untracked):
        if result.returncode != 0:
            sys.exit(f"error: could not read uncommitted changes: {result.stderr.strip()}")
    diff = tracked.stdout
    for name in untracked.stdout.split("\0"):
        if not name or len(diff) > MAX_DIFF_CHARS:
            continue
        path = Path(cwd) / name
        try:
            if path.is_symlink():
                content = os.readlink(path)
            elif path.is_file():
                with path.open("rb") as f:
                    raw = f.read(MAX_DIFF_CHARS + 1)
                if b"\0" in raw:  # 1. binary: describe it, never paste it
                    content = f"[binary file, {path.stat().st_size} bytes, not shown]"
                else:
                    content = raw.decode("utf-8", errors="replace")
            else:
                sys.exit(f"error: cannot read untracked file {name!r}: not a regular file")
        except OSError as exc:
            sys.exit(f"error: could not read untracked file {name!r}: {exc}")
        diff += f"\nUntracked file: {name}\n{content}\n"
    if not diff:
        sys.exit("error: no uncommitted changes to review")
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"
    return diff.replace("\0", "")  # a NUL cannot be passed on a command line


def cmd_review(args):
    cwd = Path(args.cwd).resolve()
    if not args.allow_home:
        if cwd == Path(cwd.anchor):
            sys.exit("error: refusing to review the filesystem root; pass --allow-home to override")
        if cwd == Path.home().resolve():
            sys.exit("error: refusing to review your home directory; pass --allow-home to override. "
                     "A whole-home review is misleading, and --trust-workspace trusts everything in it")
    prompt = read_prompt(args)
    if args.diff:
        prompt += ("\n\nUncommitted changes against HEAD (including untracked files):\n\n```diff\n"
                   + review_diff(cwd) + "\n```")
    run_dir = new_run_dir("review", args.backend)
    r = do_review(args.backend, cwd, prompt, args.timeout, run_dir)
    summary = {"verb": "review", **r, "run_dir": str(run_dir)}
    return finish(run_dir, summary, r["status"] == "ok" and not r["read_only_violated"]
                  and not r["read_only_unverified"])


def cmd_delegate(args):
    prompt = read_prompt(args)
    repo, wt, branch, base = make_worktree(args.cwd, args.backend)
    run_dir = new_run_dir("delegate", args.backend)
    b = do_build(args.backend, wt, base, prompt, args.timeout, run_dir, repo=repo)
    diff = b.pop("diff")
    status = build_problem(b) or ("changes_ready" if diff.strip() else "no_changes")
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
    if args.max_rounds < 1:
        sys.exit("error: --max-rounds must be at least 1")
    repo, wt, branch, base = make_worktree(args.cwd, f"loop-{builder}")
    run_dir = new_run_dir("loop", f"{builder}-{reviewer}")
    rounds, diff, status, open_findings = [], "", "max_rounds_reached", []
    build_prompt = task
    for n in range(1, args.max_rounds + 1):
        tag = f"-r{n}"
        b = do_build(builder, wt, base, build_prompt, args.timeout, run_dir, tag, repo=repo)
        new_diff = b.pop("diff")
        entry = {"round": n, "build": b}
        rounds.append(entry)
        previous, diff = diff, new_diff  # the patch on disk is always the latest state
        if build_problem(b):
            status = build_problem(b)
            break
        if not new_diff.strip():
            status = "build_made_no_changes"
            break
        if n > 1 and new_diff == previous:
            status = "builder_changed_nothing_after_review"
            break
        shown = diff if len(diff) <= MAX_DIFF_CHARS else diff[:MAX_DIFF_CHARS] + "\n[diff truncated]"
        r = do_review(reviewer, wt, (
            "Another agent was given this task:\n\n" + task +
            "\n\nReview its changes for correctness and for whether they do the task. "
            "The changed files are in this folder. The full diff against the starting "
            "point is:\n\n```diff\n" + shown + "\n```"), args.review_timeout, run_dir, tag, protect=(repo,))
        entry["review"] = r
        # Nothing is staged here: whatever a reviewer wrote must not end up
        # in the builder's patch.
        if r["status"] != "ok":
            status = "review_failed"
            break
        if r["read_only_violated"]:
            status = "reviewer_modified_files"
            break
        if r["read_only_unverified"]:
            status = "review_unverifiable"
            break
        open_findings = r["findings"]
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
        "final_diff_stat": git(wt, "diff", "--cached", "--stat", base).stdout,
        # Findings of the last completed review, kept even if a later round stopped early.
        "open_findings": [] if status == "approved" else open_findings,
        "rounds": rounds,
        **worktree_info(repo, wt, branch, run_dir, diff),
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


def cmd_models(args):
    """List model ids usable as <host>:<model-id>."""
    hosts = [args.host] if args.host else sorted(HOSTS)
    for host in hosts:
        cmd = HOSTS[host][2]
        if not cmd or not shutil.which(cmd[0]):
            continue
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                                 stdin=subprocess.DEVNULL).stdout
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in ANSI.sub("", out).splitlines():
            token = line.strip().split(" ")[0].split("\t")[0]
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*[0-9a-z]", token) and ("-" in token or "/" in token):
                print(f"{host}:{token}")
    return 0


def cmd_pick(args):
    print(pick_reviewer(args.builder) or "none")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"agent-bridge {__version__}")
    sub = ap.add_subparsers(dest="verb", required=True)
    for verb, fn, default_timeout in (("review", cmd_review, 600), ("delegate", cmd_delegate, 1800),
                                      ("loop", cmd_loop, 1800)):
        p = sub.add_parser(verb)
        p.add_argument("backend", type=backend_name,
                       help="a named backend or <host>:<model-id>; see `doctor` and `models`")
        p.add_argument("--cwd", default=".")
        p.add_argument("--prompt")
        p.add_argument("--prompt-file")
        p.add_argument("--timeout", type=int, default=default_timeout,
                       help="seconds per agent run")
        if verb == "review":
            p.add_argument("--allow-home", action="store_true",
                           help="allow reviewing your home directory or the filesystem root")
            p.add_argument("--diff", action="store_true",
                           help="append uncommitted changes against HEAD and nonignored untracked files")
        if verb in ("review", "loop"):
            p.add_argument("--trust-workspace", action="store_true",
                           help="let Cursor trust this folder (its workspace config may run)")
            p.add_argument("--allow-unsandboxed-reviewer", action="store_true",
                           help="allow a reviewer with no read-only mode when no OS sandbox exists")
        if verb in ("delegate", "loop"):
            p.add_argument("--allow-unverified-main-tree", action="store_true",
                           help="accept a build when your checkout is too large to compare fully")
        if verb == "loop":
            p.add_argument("--reviewer", type=backend_name)
            p.add_argument("--max-rounds", type=int, default=2)
            p.add_argument("--review-timeout", type=int, default=600)
            p.add_argument("--allow-same-family", action="store_true")
        p.set_defaults(fn=fn)
    sub.add_parser("doctor").set_defaults(fn=cmd_doctor)
    p = sub.add_parser("models", help="list model ids usable as <host>:<model-id>")
    p.add_argument("host", nargs="?", choices=sorted(HOSTS))
    p.set_defaults(fn=cmd_models)
    p = sub.add_parser("pick-reviewer")
    p.add_argument("--builder", required=True,
                   help="model family that wrote the code: anthropic, openai, google, zai, moonshot, cursor, xai, deepseek, meta, alibaba")
    p.set_defaults(fn=cmd_pick)
    args = ap.parse_args()
    global TRUST_WORKSPACE, ALLOW_UNSANDBOXED, ALLOW_UNVERIFIED_MAIN
    ALLOW_UNVERIFIED_MAIN = getattr(args, "allow_unverified_main_tree", False)
    TRUST_WORKSPACE = getattr(args, "trust_workspace", False)
    ALLOW_UNSANDBOXED = getattr(args, "allow_unsandboxed_reviewer", False)
    RUNS.mkdir(parents=True, exist_ok=True)
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
