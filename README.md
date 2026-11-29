<div align="center">

# agent-bridge

**One coding agent asks another to review or write code, and gets a structured answer back.**

<img src="assets/loop.svg" alt="build, review, fix loop" width="640">

[![tests](https://github.com/nielspac177/agent-bridge/actions/workflows/test.yml/badge.svg)](https://github.com/nielspac177/agent-bridge/actions/workflows/test.yml)
[![release](https://img.shields.io/github/v/release/nielspac177/agent-bridge)](https://github.com/nielspac177/agent-bridge/releases)

</div>

## Install

```bash
git clone https://github.com/nielspac177/agent-bridge.git
cd agent-bridge
./install.sh
agent-bridge doctor
```

`doctor` lists the agent CLIs it found. Then ask one for a second opinion:

```bash
agent-bridge review glm --cwd . --prompt "Review stats.py for correctness bugs."
```

```json
{
  "status": "ok",
  "verdict": "changes_requested",
  "findings": [
    {"severity": "high", "file": "stats.py", "line": 6,
     "issue": "median returns the upper middle element for even-length lists",
     "fix": "average the two middle values"}
  ],
  "read_only_violated": false
}
```

Status: version 0.2.0, one maintainer, used daily on macOS. See
[Limits](#limits) for what is not tested.

## Why

I pay for several coding agents and each one misses different bugs. I wanted
the agent I am working in to hand a diff to a second model, read its findings,
and send the fixes back, without me copying text between terminals.

`agent-bridge` is one Python file with no dependencies. It runs each agent's
own CLI in headless mode, so it uses the subscriptions you already have.

## What it does

| Command | What happens |
|---|---|
| `review` | A second agent reads the code and returns a verdict plus findings as JSON. It is not allowed to write. |
| `delegate` | An agent does a task in a new git worktree on its own branch. |
| `loop` | One agent builds, another reviews, the builder fixes. Repeats until approved or the round limit. |
| `doctor` | Lists which agent CLIs are installed. |
| `models` | Lists every model id you can use as `<host>:<model-id>`. |

Nothing is ever merged for you. Every run ends with a patch file and a branch
that you look at first.

```bash
agent-bridge delegate kimi --cwd . --prompt-file task.md
agent-bridge loop gemini --reviewer kimi --max-rounds 2 --cwd . --prompt-file task.md
```

If you leave out `--reviewer`, the bridge picks an installed agent from a
different model family than the builder. A model reviewing its own output
finds less.

From inside an agent you can skip the commands and ask in plain language:
"have GLM review this change" or "run a build and review loop with Kimi and
Gemini". The bundled `SKILL.md` tells the agent how to call the bridge.

## Reviewing uncommitted changes

Add `--diff` to include uncommitted changes in the review prompt:

```bash
agent-bridge review glm --cwd . --diff --prompt "Review these changes for correctness bugs."
```

The folder must be inside a git repository. The prompt includes a unified
diff against `HEAD` for staged and unstaged tracked changes, plus the contents
of untracked files that are not ignored. This does not stage files or change
your index or working tree. The appended changes are capped at 60,000
characters (`MAX_DIFF_CHARS`), with a notice when truncated. If there are no
uncommitted changes, the command stops before starting an agent.

`review` refuses your home directory and the filesystem root after resolving
symlinks. Choose a project folder, or pass `--allow-home` to override this
guard. Reviewing a whole home folder gives misleading results, and
`--trust-workspace` would trust everything in it.

## Agents

| Name | Runs | Model | Review | Build |
|---|---|---|:---:|:---:|
| `glm` | `opencode run` | GLM-5.3 (Z.AI Coding Plan) | ✅ | ✅ |
| `kimi` | `kimi -p` | Kimi Code default | ✅ | ✅ |
| `gemini` | `agy -p` | Gemini 4 Neon | ✅ | ✅ |
| `carbon` | `agy -p` | Gemini 4 Carbon | ✅ | ➖ |
| `codex` | `codex exec` | Codex default | ✅ | ✅ |
| `claude` | `claude -p` | Claude Code default | ✅ | ✅ |
| `muse` | `muse exec` | Muse Code default | ✅ | ✅ |
| `cursor` | `cursor-agent -p` | Composer 2.5 | ✅ | ✅ |
| `grok` | `cursor-agent -p` | Grok 4.7 | ✅ | ✅ |
| `gpt-sol` `gpt-terra` `gpt-luna` | `cursor-agent -p` | GPT-5.6 Sol, Terra, Luna | ✅ | ✅ |
| `deepseek` | `cursor-agent -p` | DeepSeek v4.1 Flash | ✅ | ✅ |
| `muse-wonder` | `cursor-agent -p` | Muse Wonder 1.0 | ✅ | ✅ |
| `cursor-carbon` | `cursor-agent -p` | Gemini 4 Carbon | ✅ | ✅ |
| `cursor-claude` `cursor-fable` `cursor-sonnet` | `cursor-agent -p` | Claude Opus 5.5, Fable 5.2, Sonnet 5.5 | ✅ | ✅ |
| `cursor-codex` `cursor-gemini` `cursor-kimi` `cursor-glm` `cursor-muse` | `cursor-agent -p` | Same vendors as above, through Cursor | ✅ | ✅ |
| `qwen` | `qwen -p` | Qwen 3.7 Plus (Alibaba Model Studio plan) | ➖ | ➖ |
| `glm-fast` | `opencode run` | GLM-5.3-flash | ➖ | ➖ |

✅ means I ran it on a small test repository in November 2026. ➖ means the
adapter is written and I have not run it. These CLIs change their flags often,
so try a small review before you trust a backend with real work.

Any other model those CLIs offer works too, written as `<host>:<model-id>`,
with hosts `cursor`, `agy`, `opencode` and `qwen`:

```bash
agent-bridge models cursor
agent-bridge review cursor:gpt-5.2 --trust-workspace --cwd . --prompt "..."
```

## How the loop works

1. The bridge creates a git worktree from `HEAD` on a branch named `bridge/...`.
2. The builder works there on your task.
3. The reviewer gets the task and the full diff, and must end with a JSON verdict.
4. On `approve` the loop stops. On `changes_requested` the findings go back to
   the builder, who fixes the valid ones.
5. After `--max-rounds` (default 2) it stops and reports what is still open.

The summary lists every round, the open findings, the path to the final patch,
and a one-line command to throw the worktree away.

## Requirements

- Python 3.9 or newer and git. Check with `python3 --version` and `git --version`.
- macOS or Linux.
- At least one agent CLI, installed and signed in. The bridge does not handle
  logins. `agent-bridge doctor` shows which ones it can see.

`install.sh` puts an `agent-bridge` command in `~/.local/bin` and links this
folder into the skills directory of every agent it finds (`~/.claude/skills`,
`~/.codex/skills`, `~/.agents/skills`, `~/.cursor/skills`, `~/.gemini/skills`,
`~/.qwen/skills`). It never replaces a folder that is already there.

## Safety and data

- **Your quota, your accounts.** Every run spends the subscription or credit
  of the agent you name. Models from other vendors inside Cursor may be billed
  beyond the base plan.
- **No telemetry.** The bridge makes no network calls. The agent CLIs it
  starts send your prompt and the files they read to their vendors.
- **What is written to disk.** Prompts, outputs and patches go to
  `~/.cache/agent-bridge/runs/`. Builders write in a worktree next to your
  repository.
- **Exit code 0 is never treated as approval.** Only the JSON block that ends
  the reviewer's answer counts. A verdict quoted earlier in the output is
  ignored. A reviewer that crashes, is logged out or exits with an error
  reports `no_verdict` or `reviewer_failed`, whatever it printed. An
  "approve" that lists high or medium findings is recorded as
  `changes_requested`.
- **A failed builder is reported as failed.** A non-zero exit ends the run with
  `builder_failed`, even when it left edits behind. Changes are measured from
  the commit the worktree started at, so work the builder committed still counts.
- **Reviews are checked, not trusted.** The bridge hashes every file before
  and after a review, including the git config, hooks and refs. If the
  reviewer changed anything, the summary says which files. If the folder
  cannot be fully checked, the review is reported as unverified.
- **A reviewer with no read-only mode runs in an OS sandbox.** `kimi`, `muse`
  and `qwen` have no read-only flag, so on macOS the bridge runs them under
  `sandbox-exec` with writes to the reviewed folder denied. Where no sandbox
  exists the review is refused unless you pass `--allow-unsandboxed-reviewer`.
- **Cursor does not trust a folder unless you say so.** Headless Cursor
  refuses a folder it has not seen. Pass `--trust-workspace` to allow it,
  knowing that the folder's Cursor config can then run.
- **Builders are kept out of your working tree, and that is checked.** A
  builder works in a separate worktree and is told to stay there. In testing,
  one agent followed the worktree back to the main checkout and edited it, so
  the bridge now compares your checkout before and after every build and
  reports `main_tree_changed` with the files involved. A checkout too large
  to compare (over 50,000 files) ends with `main_tree_unverified` unless you
  pass `--allow-unverified-main-tree`. Uncommitted changes in
  your main tree are not copied to the worktree.
- **Every run has a time limit**, and Cursor runs one at a time. Waiting for
  a busy Cursor counts against the limit, and a run that never got its turn
  reports `not_started`. When a run ends, every process the agent started is
  killed.

More detail, and how to report a problem, in [SECURITY.md](SECURITY.md).

## Limits

- Every ✅ in the table comes from a six-line test file. On a real codebase
  (this repository, about 900 lines with its test suite) I have run reviews
  with `kimi`, `glm`, `gemini`, `muse`, `claude` and `codex`, which took 84 to
  399 seconds, and one full `loop` with `codex` building and `kimi`
  reviewing, which changed 5 files and was approved in one round. The other
  agents have not been run on a real project.
- Gemini through `agy` cannot run shell commands in headless mode. It can read
  and edit files, but it cannot run your tests.
- The OS sandbox for Kimi, Muse and Qwen reviews exists on macOS only. It
  denies writes to the reviewed folder and its git directories. It does not
  stop a reviewer from writing elsewhere in your home folder, the same as when
  you run that agent yourself.
- The read-only check skips `node_modules`, `.venv`, `venv`, `__pycache__`
  and `.remember` (dependency folders, and a notes folder some agent setups
  rewrite constantly), so a change inside those folders is not detected.
- With a Cursor-hosted reviewer in a `loop`, you need `--trust-workspace`,
  because every loop runs in a new folder.
- Gemini 4 Carbon took two to three minutes per call in my tests.
- A reviewer's finding is a claim. Check it against the code before acting.
- Using a subscription from a script may or may not be allowed by each
  vendor's terms. Read them for the plans you use.
- Linux is covered by the automated tests only. I have not run real agents there.

## Updating and uninstalling

```bash
git -C path/to/agent-bridge pull     # update; see CHANGELOG.md
```

To uninstall, delete `~/.local/bin/agent-bridge`, the `agent-bridge` links in
your agents' skills folders, the cloned folder, and `~/.cache/agent-bridge`.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The suite uses fake agents and runs offline in about ten seconds.

## Change who reviews what

The routing lives in `pick_reviewer()` in `scripts/bridge.py`. The default
takes the first installed agent from another model family, fastest first.
Adding an agent is one small function plus one row in the `BACKENDS` table;
[CONTRIBUTING.md](CONTRIBUTING.md) has the steps.

## License

MIT. See [LICENSE](LICENSE). Changes are listed in [CHANGELOG.md](CHANGELOG.md).
