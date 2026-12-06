"""Night shift check: night missions stack on the review branch, main never moves,
and the window gate holds. Run: .venv/bin/python test_nightshift.py"""
import asyncio
import subprocess
import tempfile
from datetime import datetime, timezone

import worktree
from mission_watcher import NIGHT_WINDOW
from night_window import is_within_window


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


async def main():
    repo = tempfile.mkdtemp()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    main_sha = git(repo, "rev-parse", "main")

    for sid in ("aaaaaaaa-1", "bbbbbbbb-2"):
        wt = await worktree.create_worktree(repo, sid, base=worktree.NIGHT_BRANCH)
        assert await worktree.create_worktree(repo, sid, base=worktree.NIGHT_BRANCH) == wt  # resume reuses it
        open(f"{wt}/{sid}.txt", "w").write(sid)
        git(wt, "config", "user.email", "t@t"); git(wt, "config", "user.name", "t")
        assert await worktree.cleanup_worktree(repo, sid, merge=True, into=worktree.NIGHT_BRANCH)

    files = git(repo, "ls-tree", "--name-only", worktree.NIGHT_BRANCH).split()
    assert files == ["aaaaaaaa-1.txt", "bbbbbbbb-2.txt"], files
    assert git(repo, "rev-parse", "main") == main_sha, "main moved"

    at = lambda h: datetime(2026, 1, 15, h, 0, tzinfo=timezone.utc)  # January: London == UTC
    assert is_within_window(NIGHT_WINDOW, at(20)) and is_within_window(NIGHT_WINDOW, at(3))
    assert not is_within_window(NIGHT_WINDOW, at(8)) and not is_within_window(NIGHT_WINDOW, at(14))
    print("nightshift ok")


asyncio.run(main())
