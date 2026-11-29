# Notes for agents working in this repository

- The whole tool is `scripts/bridge.py`: standard library only, Python 3.9+.
  Do not add dependencies or split it into a package.
- Run `python3 -m unittest discover -s tests` before proposing a change. The
  tests use fake agents; never make them call a real CLI.
- A backend's "tested" flag and the README table describe real runs. Do not
  mark anything tested unless a real `review` and `delegate` were run.
- Safety behaviour is deliberate and has tests: only the final fenced JSON
  block is a verdict, exit code 0 is never approval, a failed builder is
  `builder_failed`, reviews are fingerprinted, and nothing is ever merged.
  Do not loosen these to make a backend "work".
- `SKILL.md` is the instruction file agents load to use the tool. Keep it in
  step with the command line.
- Record user-visible changes in `CHANGELOG.md` under Unreleased.
- Commits carry the repository owner's name only.
