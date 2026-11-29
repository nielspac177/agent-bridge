---
name: agent-bridge
description: Ask another coding agent for a code review, hand it a coding task, or run an automatic build-review-fix loop between two agents. Backends - GLM-5.3 (OpenCode), Kimi, Gemini 4 Neon and Carbon (Antigravity CLI), Cursor Composer, Codex, Claude Code, Muse, Qwen (Alibaba). Use when the user wants a second opinion from another model, a cross-model review, "que lo revise GLM/Kimi/Gemini/Cursor", to delegate a self-contained task, or a build and review loop.
---

# agent-bridge

One command drives every backend:

```
agent-bridge <verb> <backend> --cwd <dir> --prompt-file <file>
```

If `agent-bridge` is not on PATH, run `python3 <this folder>/scripts/bridge.py`
with the same arguments.

## Backends

Direct: `glm` `kimi` `gemini` `carbon` `codex` `claude` `muse` `qwen` `glm-fast`

Through Cursor: `cursor` (Composer) `grok` `gpt-sol` `gpt-terra` `gpt-luna`
`deepseek` `muse-wonder`, and `cursor-claude` `cursor-fable` `cursor-sonnet`
`cursor-codex` `cursor-gemini` `cursor-carbon` `cursor-kimi` `cursor-glm`
`cursor-muse` for vendors that also have a direct backend. Prefer the direct
backend when both exist; it does not draw on Cursor credit.

Any model offered by Cursor, Antigravity, OpenCode or Qwen also works as
`<host>:<model-id>` (hosts: `cursor`, `agy`, `opencode`, `qwen`), for example
`cursor:kimi-k3-high`. `agent-bridge models [host]` lists the ids. These are
untested combinations; say so. Cursor-hosted models need `--trust-workspace`
in a new folder, and models from other vendors inside Cursor may be billed
beyond the subscription.

Run `agent-bridge doctor` to see which are installed. Never pick the backend
that is the same model family as yourself: it adds little. Ask
`agent-bridge pick-reviewer --builder <your family>` (anthropic, openai,
google, zai, moonshot, cursor, xai, deepseek, meta, alibaba) for a default.

Speed, from small test runs: `kimi` and `glm` about 20 s, `gemini` and `codex`
about 30 s, `cursor` about 45 s, `carbon` two to three minutes. Keep `carbon`
for hard or risky changes.

## review (read-only second opinion)

1. Write the request to a file: what changed, what to look for, the diff or
   the file paths. The reviewer cannot see this conversation. Choose a project
   folder: the resolved home directory and filesystem root are refused unless
   `--allow-home` is passed. A home-wide review gives misleading results, and
   `--trust-workspace` would trust everything in it.
2. `agent-bridge review <backend> --cwd <project> --prompt-file <file>`
   Add `--diff` to append uncommitted changes against `HEAD`: a unified diff
   of staged and unstaged tracked changes, plus non-ignored untracked file
   contents. This requires a git repository and stops without running an
   agent if there are no changes. It does not stage files or modify the index
   or working tree. Appended changes are capped at `MAX_DIFF_CHARS` (60,000
   characters), with a truncation notice.
3. Read the JSON summary:
   - `status: ok`: use `verdict` and `findings`.
   - `status: no_verdict`, `reviewer_failed`, `not_started` or `timeout`: the review did NOT happen. Read `tail`
     (often a login error) and tell the user. Never treat it as approval.
   - `read_only_violated: true`: the reviewer changed the files listed in
     `files_changed_by_reviewer`. Stop and show the user.
   - `read_only_unverified: true` or `status: refused_unsandboxed`: the
     read-only guarantee could not be checked. Tell the user; do not add
     `--allow-unsandboxed-reviewer` on your own.
   - Cursor says "Workspace Trust Required": ask the user before re-running
     with `--trust-workspace`. It lets that folder's Cursor config run.
4. Check each finding against the code before acting on it. A finding is a
   claim, not a fact.

## delegate (another agent writes code)

Only for a self-contained task in a git repository.

1. Write a complete brief to a file: goal, files, constraints, what done looks like.
2. `agent-bridge delegate <backend> --cwd <repo> --prompt-file <file>`
3. The agent works in a new worktree on a `bridge/...` branch started from
   `HEAD`. Uncommitted changes in the main tree are not included.
4. Read `diff_patch`, review it yourself, show the user. `cleanup` holds the
   command that discards the worktree.

## loop (build, review, fix)

`agent-bridge loop <builder> [--reviewer <backend>] [--max-rounds 2] --cwd <repo> --prompt-file <file>`

The builder works in a worktree, the reviewer judges the diff, findings go
back to the builder, for at most `--max-rounds` rounds. Final `status`:

- `approved`: the reviewer approved. Still read `diff_patch` yourself.
- `max_rounds_reached`: see `open_findings`.
- `main_tree_changed`: the user's own checkout changed during the build. The
  builder wrote outside its worktree, or the user edited meanwhile. Stop, show
  the files in `main_tree_changed`, and do not use the patch until the user
  has looked.
- `main_tree_unverified`: the checkout was too large to compare, so the bridge
  cannot say the builder stayed in its worktree. Tell the user; pass
  `--allow-unverified-main-tree` only if they agree.
- `builder_failed` (crashed, logged out or not installed; read `agent_said`),
  `git_failed`, `review_failed`, `review_unverifiable`, `build_timeout`,
  `build_made_no_changes`, `builder_changed_nothing_after_review`,
  `reviewer_modified_files`: the loop stopped early; read the last round and
  tell the user. `delegate` reports `builder_failed` and `git_failed` too.

## Rules

- Never merge a `bridge/...` branch without the user's go-ahead.
- One delegate or loop at a time per repository.
- Exit code 0 never means approval; only a parsed verdict does.
- Do not call the bridge from inside a bridge run (no nested delegation).
- `gemini` and `carbon` cannot run shell commands, so they cannot run tests.
- `claude -p` and third-party models inside Cursor may be billed separately
  from the base subscription; mention cost before long runs.
