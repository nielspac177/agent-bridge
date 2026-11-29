# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.1.0] - 2026-11-29

First tagged version.

### Added

- `review`: a second agent reads a folder and returns a verdict and findings
  as JSON. The folder is hashed before and after, including git config, hooks
  and refs, and any change is reported.
- `delegate`: an agent does a task in a new git worktree on its own branch.
- `loop`: one agent builds, an agent from another model family reviews, and
  the builder fixes, for a bounded number of rounds.
- `doctor`, `models`, `pick-reviewer` and `--version`.
- Named backends for GLM-5.3 (OpenCode), Kimi, Gemini 4 Neon and Carbon
  (Antigravity CLI), Cursor Composer, Grok, GPT-5.6, DeepSeek, Codex, Claude
  Code, Muse and Qwen, plus `cursor-*` names for Cursor-hosted models that
  also have a direct backend.
- `<host>:<model-id>` form for any model offered by Cursor, Antigravity,
  OpenCode or Qwen.
- A macOS sandbox for reviewers that have no read-only mode of their own.
- `install.sh`, which adds the `agent-bridge` command and links the skill into
  the skills folder of each agent it finds.
- A test suite that runs against fake agents, and CI on Linux and macOS.

### Security

- Only the JSON block that ends a reviewer's answer counts as its verdict.
- A builder that exits with an error is reported as failed, even if it left
  edits behind.
- Cursor trusts a folder only when `--trust-workspace` is passed.
- The bridge's own git calls ignore user and system git config and never run
  hooks.

[Unreleased]: https://github.com/nielspac177/agent-bridge/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/nielspac177/agent-bridge/releases/tag/v0.1.0
