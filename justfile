# Worktrees have no .venv of their own: fall back to the main checkout's (override with HEXMIND_PYTHON).
repo := parent_directory(`git rev-parse --path-format=absolute --git-common-dir`)
python := env("HEXMIND_PYTHON", repo / ".venv/bin/python")

# full test suite (about 2 minutes)
test *args="tests -q":
    QT_QPA_PLATFORM=offscreen {{python}} -m pytest {{args}}

# secret scan of this branch's commits and the uncommitted changes
scan:
    gitleaks git --redact --log-opts=origin/main..HEAD .
    gitleaks git --redact --pre-commit .
    gitleaks git --redact --pre-commit --staged .
