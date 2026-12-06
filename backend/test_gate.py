"""Gate + run-settings check. Run: .venv/bin/python test_gate.py"""
import asyncio
import os
import tempfile

import gate
import sdk_engine


async def main():
    gate.GATES_DIR = tempfile.mkdtemp()
    work = tempfile.mkdtemp()
    m = {"project_id": "p1", "tags": '["night", "model:claude-x", "effort:medium", "effort:bogus"]'}

    assert await gate.run_gate(m, work) == (True, "")  # no gate file: nothing blocks
    script = os.path.join(gate.GATES_DIR, "p1.sh")
    open(script, "w").write("set -e\necho checking\ntest -f PASS.txt\n")
    ok, out = await gate.run_gate(m, work)
    assert not ok and "checking" in out, (ok, out)
    open(os.path.join(work, "PASS.txt"), "w").write("ok")
    assert (await gate.run_gate(m, work))[0]  # runs in the worktree, passes once fixed

    gate.GATE_TIMEOUT_S = 1
    open(script, "w").write("sleep 30\n")
    ok, out = await gate.run_gate(m, work)
    assert not ok and "timed out" in out

    assert gate.run_settings(m) == ("claude-x", "medium")
    assert gate.run_settings({"tags": ["night"]}) == (None, None)
    opts = sdk_engine._build_sdk_options(m, None, work, session_id="s1")
    assert opts.model == "claude-x" and opts.extra_args.get("effort") == "medium", (opts.model, opts.extra_args)
    plain = sdk_engine._build_sdk_options({"project_id": "p1", "tags": "[]"}, None, work, session_id="s2")
    assert "effort" not in plain.extra_args and plain.model == os.environ.get("DEVFLEET_FORCE_MODEL", "claude-sonnet-5")
    print("gate ok")


asyncio.run(main())
