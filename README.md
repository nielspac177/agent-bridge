<div align="center">

# agent-bridge

<img src="assets/loop.svg" alt="build, review, fix loop" width="640">

**One coding agent asks another to review or write code, and gets a structured answer back.**

![python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)
![dependencies](https://img.shields.io/badge/dependencies-none-2ea44f)
![platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey)
![license](https://img.shields.io/badge/license-MIT-blue)

</div>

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

Nothing is ever merged for you. Every run ends with a patch file and a branch
that you look at first.

## Supported agents

| Name | Runs | Model | Review | Build |
|---|---|---|:---:|:---:|
| `glm` | `opencode run` | GLM-5.3 (Z.AI Coding Plan) | ✅ | ✅ |
| `kimi` | `kimi -p` | Kimi Code default | ✅ | ✅ |
| `gemini` | `agy -p` | Gemini 4 Neon | ✅ | ✅ |
| `carbon` | `agy -p` | Gemini 4 Carbon | ✅ | ➖ |
| `cursor` | `cursor-agent -p` | Composer 2.5 | ✅ | ✅ |
| `carbon-cursor` | `cursor-agent -p` | Gemini 4 Carbon | ✅ | ✅ |
| `grok` | `cursor-agent -p` | Grok 4.7 | ✅ | ✅ |
| `codex` | `codex exec` | Codex default | ✅ | ✅ |
| `claude` | `claude -p` | Claude Code default | ✅ | ✅ |
| `muse` | `muse exec` | Muse Code default | ✅ | ✅ |
| `qwen` | `qwen -p` | Qwen 3.7 Plus (Alibaba Model Studio plan) | ➖ | ➖ |
| `glm-fast` | `opencode run` | GLM-5.3-flash | ➖ | ➖ |

Any other model those CLIs offer works too, written as `<host>:<model-id>`:

```bash
agent-bridge models cursor            # list ids, e.g. cursor:kimi-k3-high
agent-bridge review cursor:gpt-5.2 --trust-workspace --cwd . --prompt "..."
agent-bridge review opencode:zai-coding-plan/glm-5.3-flash --cwd . --prompt "..."
```

Hosts are `cursor`, `agy`, `opencode` and `qwen`. These combinations are not
individually tested.

✅ means I ran it on a small test repository in November 2026. ➖ means the
adapter is written and I have not run it. These CLIs change their flags often,
so run `agent-bridge doctor` and a small review before you trust a backend
with real work.

## Install

```bash
git clone https://github.com/nielspac177/agent-bridge.git
cd agent-bridge
./install.sh
```

`install.sh` puts an `agent-bridge` command in `~/.local/bin` and links this
folder into the skills directory of every agent it finds (`~/.claude/skills`,
`~/.codex/skills`, `~/.agents/skills`, `~/.cursor/skills`, `~/.gemini/skills`,
`~/.qwen/skills`). It never replaces a folder that is already there.

You also need each agent's CLI installed and signed in. The bridge does not
handle logins.

## Use it

Ask for a second opinion on the current folder:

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

Hand a task to another agent:

```bash
agent-bridge delegate kimi --cwd . --prompt-file task.md
```

Run the whole loop, with Gemini building and Kimi reviewing:

```bash
agent-bridge loop gemini --reviewer kimi --max-rounds 2 --cwd . --prompt-file task.md
```

If you leave out `--reviewer`, the bridge picks an installed agent from a
different model family than the builder. A model reviewing its own output
finds less.

From inside an agent you can skip the commands and ask in plain language:
"have GLM review this change" or "run a build and review loop with Kimi and
Gemini". The bundled `SKILL.md` tells the agent how to call the bridge.

## How the loop works

1. The bridge creates a git worktree from `HEAD` on a branch named `bridge/...`.
2. The builder works there on your task.
3. The reviewer gets the task and the full diff, and must end with a JSON verdict.
4. On `approve` the loop stops. On `changes_requested` the findings go back to
   the builder, who fixes the valid ones.
5. After `--max-rounds` (default 2) it stops and reports what is still open.

The summary lists every round, the open findings, the path to the final patch,
and a one-line command to throw the worktree away.

## Safety rules built in

- **Exit code 0 is never treated as approval.** Only the JSON block that ends
  the reviewer's answer counts. A verdict quoted earlier in the output is
  ignored, and a crashed or logged-out agent reports `no_verdict`.
- **A failed builder is reported as failed.** A non-zero exit ends the run with
  `builder_failed`, even when it left edits behind. Changes are measured from
  the commit the worktree started at, so work the builder committed still counts.
- **Reviews are checked, not trusted.** The bridge hashes every file before
  and after a review, including the git config and hooks. If the reviewer
  changed anything, the summary says which files. If the folder has too many
  files to hash, the review is reported as unverified instead of passing.
- **A reviewer with no read-only mode runs in an OS sandbox.** `kimi`, `muse`
  and `qwen` have no read-only flag, so on macOS the bridge runs them under
  `sandbox-exec` with writes to the reviewed folder denied. Where no sandbox
  exists the review is refused unless you pass `--allow-unsandboxed-reviewer`.
- **Cursor does not trust a folder unless you say so.** Headless Cursor
  refuses a folder it has not seen. Pass `--trust-workspace` to allow it,
  knowing that the folder's Cursor config can then run.
- **Builders never touch your working tree.** They work in a separate
  worktree. Uncommitted changes in your main tree are not copied over, and the
  summary tells you when that applies.
- **Every run has a time limit.** On timeout the whole process group gets
  SIGTERM, then SIGKILL.
- **Cursor runs one at a time.** Parallel headless Cursor runs are unreliable,
  so the bridge takes a lock.

## Limits you should know

- Gemini through `agy` cannot run shell commands in headless mode. It can read
  and edit files, but it cannot run your tests.
- The OS sandbox for Kimi, Muse and Qwen reviews exists on macOS only. It denies writes to
  the reviewed folder and its git directories. It does not stop a reviewer
  from writing elsewhere in your home folder, the same as when you run that
  agent yourself.
- The read-only check skips `node_modules`, `.venv`, `venv` and `__pycache__`
  to stay fast, so a change inside those folders is not detected.
- With `cursor` or `carbon-cursor` as the reviewer in a `loop`, you need
  `--trust-workspace`, because every loop runs in a new folder.
- Gemini 4 Carbon took two to three minutes per call in my tests. I use it for
  risky changes and a faster model for routine reviews.
- A reviewer's finding is a claim. Check it against the code before acting.
- Using a subscription from a script may or may not be allowed by each
  vendor's terms. Read them for the plans you use.

## Change who reviews what

The routing lives in `pick_reviewer()` in `scripts/bridge.py`. The default
takes the first installed agent from another model family, fastest first. It
is about ten lines and meant to be edited.

Adding an agent is one small function that builds the command line, plus one
row in the `BACKENDS` table.

## License

MIT. See [LICENSE](LICENSE).
