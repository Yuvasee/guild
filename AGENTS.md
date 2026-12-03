# For coding agents

- Asked to install or set up Guild for the user: follow [SETUP.md](SETUP.md) step by step.
- Working on Guild's code: Python 3.12, `uv sync`, `uv run ruff check`, and tests: the whole suite runs on the worker host with `scripts/host-suite.sh [<commit>]` (it sends that commit, not the working tree, and runs `pytest -n auto` there: half the cores, at most 4, one parallel run per machine at a time). On a Mac a parallel run, or one that selects over 500 tests, refuses to start; name a few test files or node ids there and run them without `-n` (`GUILD_TESTS_ON_MAC=1` overrides, for emergencies).
  A test that sleeps or waits uses the `virtual_clock` fixture of tests/conftest.py (on for every test; `@pytest.mark.real_clock` opts out).
  Never run `bridge install-hooks`, `install-service` or `uv tool install` from a development checkout on a machine
  where Guild is already in use: they replace the user's live setup. Run tests and `bridge serve --port <spare>` with
  `HOME`, `BRIDGE_STATE_DIR` and `BRIDGE_CONFIG` pointing at a temp dir, and `agtermctl` in that config set to a stub:
  the default reaches the live agterm, where a scratch bridge's reconcile renames every live tab. A Claude or Codex
  started by hand for such a run (tmux, a script) also needs `AGTERM_*` unset: its hooks pin their resume line as your
  own tab's restore command.
  Tests that render a page in headless Chrome are skipped on macOS, where a render can open a system dialog on the
  user's screen; run them on Linux, or set `BRIDGE_RENDER_TESTS=1`.
- Writing an adapter (task tracker, chat, code host): [docs/adapters.md](docs/adapters.md).
- `scripts/leak-gate.py` refuses a commit or push that names what an install keeps private; its lists live outside
  the repo (`GUILD_LEAK_DIR` or `git config guild.leakDir`). Install it as `pre-commit` (`--staged`), `commit-msg`
  (`--commit-msg "$1"`) and `pre-push` (`--pre-push`) hooks in a clone that must not leak. Where a checkout has it
  configured, the PreToolUse guard also runs it on the titles and bodies `gh` would send to GitHub.
