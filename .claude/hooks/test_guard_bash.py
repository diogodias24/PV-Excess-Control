"""Run: .venv/bin/python -m pytest .claude"""
import pytest
from guard_bash import check

BLOCKED = [
    "rm -rf /", "rm -rf ~", "rm -fr .", "rm -r -f *", "sudo rm -rf $HOME", "cd x && rm -rf .git", "rm -rf .claude/",
    "rm -rf build .git", "rm --recursive ..",
    "git clean -fdx", "git clean -f -x",
    "git push --force origin main", "git push -f origin fork-changes", "git push origin +main",
    "git push origin --delete fork-changes", "git push --force-with-lease origin HEAD:fork-changes",
    "git push --force", "git push -f origin", "git -C /x push --force origin main",
    "git reset --hard origin/fork-changes", "git reset --hard", "git reset --hard HEAD~1", "git reset -q --hard HEAD",
    "cd x && git -C /x reset HEAD~1 --hard", "git commit -m x --no-verify",
    "gh pr create --fill", "gh pr create --repo InventoCasa/PV-Excess-Control",
]
ALLOWED = [
    "rm -rf build", "rm -rf .pytest_cache", "rm -rf ./tmp/x", "rm notes.txt", "rm -rf .claude/hooks/__pycache__", "rm -rf /tmp/x",
    "git clean -fd", "git push", "git push origin main", "git push -u origin my-branch",
    "git push --force-with-lease origin update-to-0.4.9", "git push --follow-tags origin main",
    "git reset HEAD~1", "git reset --soft HEAD~1", "git commit -m 'explain git reset --hard'", "git commit -m 'never use --force on main'", "grep -rf patterns .",
    "gh pr create --repo diogodias24/PV-Excess-Control --base fork-changes", "gh pr view",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_blocked(command):
    assert check(command)


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command):
    assert check(command) is None
