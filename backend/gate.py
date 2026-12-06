"""Merge gate and per-mission run settings.

Gate: if data/gates/<project_id>.sh exists, it runs in the mission's worktree after
the agent finishes and BEFORE its work is merged. Non-zero exit (or timeout) means
no merge. The script lives outside the repo so an agent cannot weaken it.

Run settings: mission tags "model:<id>" and "effort:<low|medium|high|xhigh|max>"
choose the model and reasoning effort for that mission's session.
"""
import asyncio
import json
import os
import signal

GATES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "gates")
GATE_TIMEOUT_S = int(os.environ.get("DEVFLEET_GATE_TIMEOUT_S", "1800"))
GATE_FIX_ROUNDS = int(os.environ.get("DEVFLEET_GATE_FIX_ROUNDS", "3"))
EFFORTS = {"low", "medium", "high", "xhigh", "max"}

GATE_FIX_PROMPT = """The integration gate failed, so your work has NOT been merged. The gate is run by the harness in your working directory after you finish; you cannot change it. Fix the cause (do not weaken, skip or delete tests), commit, and finish again. Attempt {round} of {rounds}.

Gate output (tail):
{output}
"""


def gate_path(mission: dict) -> str | None:
    path = os.path.join(GATES_DIR, f"{mission.get('project_id', '')}.sh")
    return path if os.path.isfile(path) else None


async def run_gate(mission: dict, cwd: str | None) -> tuple[bool, str]:
    """Return (ok, output tail). No gate file or no worktree means ok."""
    path = gate_path(mission)
    if not path or not cwd:
        return True, ""
    proc = await asyncio.create_subprocess_exec(
        "bash", path, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,  # own process group, so a timeout kills test runners too
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), GATE_TIMEOUT_S)
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return False, f"gate timed out after {GATE_TIMEOUT_S}s"
    return proc.returncode == 0, out.decode(errors="replace")[-4000:]


def run_settings(mission: dict) -> tuple[str | None, str | None]:
    """(model, effort) from mission tags, each None when not set or invalid."""
    tags = mission.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = []
    model = effort = None
    for t in tags:
        if isinstance(t, str) and t.startswith("model:") and t[6:]:
            model = t[6:]
        elif isinstance(t, str) and t.startswith("effort:") and t[7:] in EFFORTS:
            effort = t[7:]
    return model, effort
