"""Google Antigravity CLI (``agy``) dispatch engine for Claude DevFleet.

Implements the same public interface as ``sdk_engine.py`` so DevFleet can run
missions autonomously via ``agy`` (Gemini 4 / Claude 5.5 / GPT via Antigravity):
  - ``dispatch_mission(session_id, mission, last_report, opts=None)``
  - ``resume_mission(session_id, mission, claude_session_id, opts=None)``
  - ``cancel_session(session_id) -> bool``
  - ``takeover_session(session_id) -> dict | None``
  - ``subscribe_session(session_id)``
  - ``running_tasks: dict[str, asyncio.Task]``

Key capabilities:
  - Streams ``agy --output-format stream-json`` NDJSON events directly to DevFleet SSE subscribers.
  - Persists ``conversation_id`` in ``agent_sessions.claude_session_id`` for seamless
    ``--conversation <id>`` session resume across Night Shift retries and merge-gate fix rounds.
  - Pre-flight & post-failure ``agy usage`` 5-hour and weekly quota awareness so missions
    pause cleanly as ``rate_limit_exhausted`` before exhausting interactive quota and
    auto-resume after the reset window.
  - Full worktree isolation, ``gate.py`` immutable external merge gate + gate-fix rounds,
    structured report extraction, and auto-merge parity with ``sdk_engine.py``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import db
import gate
from models import DispatchOptions
from prompt_template import build_prompt
from worktree import NIGHT_BRANCH, cleanup_worktree, create_worktree

log = logging.getLogger("devfleet.agy_engine")

AGY_BIN = os.environ.get("DEVFLEET_AGY_BIN") or shutil.which("agy") or "/opt/homebrew/bin/agy"
DEFAULT_AGY_MODEL = os.environ.get("DEVFLEET_AGY_MODEL", "").strip()
DEFAULT_AGY_EFFORT = os.environ.get("DEVFLEET_AGY_EFFORT", "high").strip()
AGY_PRINT_TIMEOUT_S = int(os.environ.get("DEVFLEET_AGY_TIMEOUT_S", "1800"))
AGY_MIN_5H_PCT = int(os.environ.get("DEVFLEET_AGY_MIN_5H_PCT", "8"))
AGY_MIN_WEEK_PCT = int(os.environ.get("DEVFLEET_AGY_MIN_WEEK_PCT", "5"))

# Legacy placeholder written by DevFleet routes when no explicit model was chosen.
_LEGACY_CLAUDE_DEFAULTS = {"claude-opus-4-6", "claude-sonnet-4-6", ""}

_USAGE_LIMIT_RE = re.compile(
    r"hit your [^\n]{0,40}limit|usage limit reached|quota exceeded|quota exhausted|"
    r"rate.?limit|five.?hour limit|weekly limit|resource_exhausted|429|limit · resets",
    re.IGNORECASE,
)

# In-memory runtime state (mirrors sdk_engine.py)
running_tasks: dict[str, asyncio.Task] = {}
_running_procs: dict[str, asyncio.subprocess.Process] = {}
_subscribers: dict[str, list[asyncio.Queue]] = {}
_event_buffers: dict[str, list[dict]] = {}
_takeover_sessions: set[str] = set()
MAX_BUFFER_EVENTS = 500


# ── Helpers: tags, quota, CLI command, NDJSON parsing ─────────────────────────

def _is_night(mission: dict) -> bool:
    tags = mission.get("tags") or []
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except ValueError:
            tags = []
    return "night" in tags


def _resolve_model_and_effort(mission: dict, opts: DispatchOptions | None = None) -> tuple[str, str]:
    tag_model, tag_effort = gate.run_settings(mission)
    raw_model = tag_model or (opts.model if opts and getattr(opts, "model", None) else "") or mission.get("model") or ""
    if raw_model in _LEGACY_CLAUDE_DEFAULTS:
        model = DEFAULT_AGY_MODEL
    else:
        model = raw_model
    effort = tag_effort or DEFAULT_AGY_EFFORT
    return model, effort


def infer_quota_bucket(model: str) -> str:
    ml = (model or "").lower()
    if any(k in ml for k in ("claude", "gpt", "sonnet", "opus")):
        return "claude_gpt"
    return "gemini"


def parse_agy_usage(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``agy usage`` TSV output into ``{bucket: {five_hour|weekly: {pct, reset}}}``."""
    out: dict[str, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) < 3:
            continue
        group_raw, metric, pct_str = parts[0], parts[1], parts[2]
        reset_str = parts[3] if len(parts) >= 4 else ""
        m = re.search(r"(\d+)\s*%", pct_str)
        if not m:
            continue
        pct = int(m.group(1))
        gl = group_raw.lower()
        bucket = "claude_gpt" if ("claude" in gl or "gpt" in gl) else "gemini"
        ml = metric.lower()
        slot = "five_hour" if "five hour" in ml else ("weekly" if "weekly" in ml else ml)
        out.setdefault(bucket, {})[slot] = {"pct": pct, "reset": reset_str}
    return out


async def check_agy_quota(model: str = "") -> tuple[bool, str]:
    """Check ``agy usage`` before starting a session.

    Returns ``(ok, detail_message)``. Fails open if ``agy usage`` is unreachable
    so transient CLI hiccups do not stall the queue.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            AGY_BIN, "usage",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
        text = stdout.decode(errors="replace") + "\n" + stderr.decode(errors="replace")
    except Exception as exc:
        log.debug("agy usage check unavailable (%s); proceeding", exc)
        return True, ""

    parsed = parse_agy_usage(text)
    bucket = infer_quota_bucket(model)
    info = parsed.get(bucket)
    if not info:
        return True, ""

    fh = info.get("five_hour")
    wk = info.get("weekly")
    if fh and fh["pct"] <= AGY_MIN_5H_PCT:
        return (
            False,
            f"agy {bucket} five-hour quota at {fh['pct']}% (floor {AGY_MIN_5H_PCT}%); resets at {fh.get('reset') or 'unknown'}",
        )
    if wk and wk["pct"] <= AGY_MIN_WEEK_PCT:
        return (
            False,
            f"agy {bucket} weekly quota at {wk['pct']}% (floor {AGY_MIN_WEEK_PCT}%); resets at {wk.get('reset') or 'unknown'}",
        )
    return True, f"agy {bucket} quota ok (5h={fh['pct'] if fh else '?'}%, wk={wk['pct'] if wk else '?'}%)"


def _hit_usage_limit(text: str) -> bool:
    return bool(_USAGE_LIMIT_RE.search(text or ""))


def _build_agy_cmd(
    prompt: str,
    model: str = "",
    effort: str = "high",
    conversation_id: str = "",
    settings_path: str = "",
) -> list[str]:
    cmd = [
        AGY_BIN,
        "-p",
        prompt,
        "--mode",
        "auto",
        "--dangerously-skip-permissions",
        "--output-format",
        "stream-json",
        "--print-timeout",
        f"{AGY_PRINT_TIMEOUT_S}s",
    ]
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if settings_path:
        cmd.extend(["--settings", settings_path])
    return cmd


def _parse_stream_line(line: str) -> dict[str, Any] | None:
    s = line.strip()
    if not s or not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def _parse_report_from_text(output: str) -> dict | None:
    """Extract structured mission report from ``---REPORT_START--- ... ---REPORT_END---``."""
    m = re.search(r"---REPORT_START---\s*(.*?)\s*---REPORT_END---", output or "", re.DOTALL)
    if not m:
        return None
    block = m.group(1)
    fields = {
        "files_changed": "",
        "what_done": "",
        "what_open": "",
        "what_tested": "",
        "what_untested": "",
        "next_steps": "",
        "errors_encountered": "",
        "preview_url": "",
    }
    key_map = {
        "FILES_CHANGED": "files_changed",
        "WHAT_DONE": "what_done",
        "WHAT_OPEN": "what_open",
        "WHAT_TESTED": "what_tested",
        "WHAT_UNTESTED": "what_untested",
        "NEXT_STEPS": "next_steps",
        "ERRORS": "errors_encountered",
        "ERRORS_ENCOUNTERED": "errors_encountered",
        "PREVIEW_URL": "preview_url",
    }
    current_key = None
    for raw_line in block.splitlines():
        matched = False
        for prefix, target in key_map.items():
            if raw_line.upper().startswith(prefix + ":"):
                current_key = target
                val = raw_line.split(":", 1)[1].strip()
                fields[current_key] = val
                matched = True
                break
        if not matched and current_key:
            fields[current_key] = (fields[current_key] + "\n" + raw_line).strip()
    return fields


def _broadcast(session_id: str, event: dict):
    buf = _event_buffers.setdefault(session_id, [])
    buf.append(event)
    if len(buf) > MAX_BUFFER_EVENTS:
        del buf[: len(buf) - MAX_BUFFER_EVENTS]
    for q in _subscribers.get(session_id, []):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


async def subscribe_session(session_id: str):
    """Async generator yielding SSE events for a running or completed session."""
    queue: asyncio.Queue = asyncio.Queue()
    _subscribers.setdefault(session_id, []).append(queue)
    try:
        if session_id in _event_buffers:
            for evt in _event_buffers[session_id]:
                yield evt
        else:
            conn = await db.get_db()
            try:
                rows = await conn.execute_fetchall(
                    "SELECT output_log, status FROM agent_sessions WHERE id=?", (session_id,),
                )
                if rows:
                    existing = dict(rows[0])
                    if existing["output_log"]:
                        yield {"type": "backfill", "text": existing["output_log"]}
                    if existing["status"] != "running":
                        yield {"type": "done", "status": existing["status"]}
                        return
            finally:
                await conn.close()

        while True:
            event = await queue.get()
            yield event
            if event.get("type") == "done":
                break
    finally:
        if session_id in _subscribers and queue in _subscribers[session_id]:
            _subscribers[session_id].remove(queue)


async def _worktree_had_commits(project_path: str, session_id: str, base: str = "HEAD") -> bool:
    branch = f"devfleet/{session_id[:8]}"
    proc = await asyncio.create_subprocess_exec(
        "git", "rev-list", "--count", f"{base}..{branch}",
        cwd=project_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _ = await proc.communicate()
    if proc.returncode != 0:
        return False
    try:
        return int(out.decode().strip()) > 0
    except ValueError:
        return False


async def _fail_night_without_worktree(session_id: str, mission: dict) -> None:
    ended_at = datetime.now(timezone.utc).isoformat()
    msg = f"Failed to create isolated worktree on {NIGHT_BRANCH} for night mission."
    conn = await db.get_db()
    try:
        await conn.execute(
            "UPDATE agent_sessions SET status='failed', ended_at=?, exit_code=1, error_log=?, error_type='worktree_failed' WHERE id=?",
            (ended_at, msg, session_id),
        )
        await conn.execute(
            "UPDATE missions SET status='failed', updated_at=? WHERE id=?",
            (ended_at, mission["id"]),
        )
        await conn.commit()
    finally:
        await conn.close()
    _broadcast(session_id, {"type": "done", "status": "failed", "error": msg, "error_type": "worktree_failed"})


async def _run_agy_subprocess(
    session_id: str,
    cmd: list[str],
    work_dir: str,
    output_chunks: list[str],
) -> dict[str, Any]:
    """Execute one ``agy --output-format stream-json`` invocation and stream events."""
    env = dict(os.environ)
    env.setdefault("PATH", f"/opt/homebrew/bin:/usr/local/bin:{Path.home() / '.local/bin'}:/usr/bin:/bin")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=work_dir,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    _running_procs[session_id] = proc

    conv_id = ""
    result_status = ""
    result_text = ""
    total_tokens = 0
    stderr_lines: list[str] = []

    async def _drain_stderr():
        assert proc.stderr is not None
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            txt = line.decode(errors="replace")
            stderr_lines.append(txt)

    stderr_task = asyncio.create_task(_drain_stderr())

    try:
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode(errors="replace")
            evt = _parse_stream_line(line)
            if not evt:
                continue

            etype = evt.get("event")
            if etype == "init":
                conv_id = str(evt.get("conversation_id") or conv_id)
                if conv_id:
                    conn = await db.get_db()
                    try:
                        await conn.execute(
                            "UPDATE agent_sessions SET claude_session_id=? WHERE id=?",
                            (conv_id, session_id),
                        )
                        await conn.commit()
                    finally:
                        await conn.close()
            elif etype == "step_update":
                su = evt.get("step_update") or {}
                conv_id = str(su.get("conversation_id") or conv_id)
                delta = su.get("text_delta") or ""
                if delta:
                    output_chunks.append(delta)
                    _broadcast(session_id, {"type": "text", "text": delta})
                step_type = su.get("step_type") or ""
                if step_type and step_type not in ("user_input", "agent_response"):
                    if su.get("state") == "ACTIVE":
                        _broadcast(session_id, {"type": "tool", "text": f"[{step_type}]\n"})
                usage = su.get("usage") or {}
                if usage.get("total_tokens"):
                    total_tokens = max(total_tokens, int(usage["total_tokens"]))
            elif etype == "result":
                res = evt.get("result") or {}
                conv_id = str(res.get("conversation_id") or conv_id)
                result_status = str(res.get("status") or "")
                result_text = str(res.get("response") or "")
                if result_text and not output_chunks:
                    output_chunks.append(result_text)
                    _broadcast(session_id, {"type": "text", "text": result_text})
                usage = res.get("usage") or {}
                if usage.get("total_tokens"):
                    total_tokens = max(total_tokens, int(usage["total_tokens"]))

        rc = await proc.wait()
        await stderr_task
    except asyncio.CancelledError:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        stderr_task.cancel()
        raise
    finally:
        _running_procs.pop(session_id, None)

    stderr_tail = "".join(stderr_lines)[-4000:]
    return {
        "returncode": rc,
        "conversation_id": conv_id,
        "status": result_status,
        "response": result_text,
        "total_tokens": total_tokens,
        "stderr": stderr_tail,
    }


async def _run_agent(
    session_id: str,
    mission: dict,
    prompt: str,
    work_dir: str,
    worktree_path: str | None,
    project_path: str,
    opts: DispatchOptions | None = None,
    resume_session_id: str | None = None,
    existing_output: str = "",
    existing_tokens: int = 0,
):
    model, effort = _resolve_model_and_effort(mission, opts)
    output_chunks: list[str] = []
    total_tokens = int(existing_tokens or 0)
    current_conv_id = resume_session_id or ""
    settings_tmp: Path | None = None

    try:
        # 1. Pre-flight `agy usage` quota check (preserves interactive quota & triggers Night auto-resume)
        quota_ok, quota_msg = await check_agy_quota(model)
        if not quota_ok:
            ended_at = datetime.now(timezone.utc).isoformat()
            log.warning("Session %s blocked on agy quota: %s", session_id, quota_msg)
            conn = await db.get_db()
            try:
                await conn.execute(
                    """UPDATE agent_sessions
                       SET status='failed', ended_at=?, exit_code=1, error_log=?, error_type='rate_limit_exhausted',
                           claude_session_id=?
                       WHERE id=?""",
                    (ended_at, quota_msg, current_conv_id, session_id),
                )
                await conn.execute(
                    "UPDATE missions SET status='failed', updated_at=? WHERE id=?",
                    (ended_at, mission["id"]),
                )
                await conn.commit()
            finally:
                await conn.close()
            _broadcast(
                session_id,
                {"type": "done", "status": "failed", "error": quota_msg, "error_type": "rate_limit_exhausted"},
            )
            return

        # 2. Run primary agy turn + optional immutable gate-fix rounds
        gate_ok = True
        gate_output = ""
        gate_round = 0
        next_prompt = prompt
        error_type = ""
        last_error = ""

        while True:
            cmd = _build_agy_cmd(
                prompt=next_prompt,
                model=model,
                effort=effort,
                conversation_id=current_conv_id,
                settings_path=str(settings_tmp) if settings_tmp else "",
            )
            log.info(
                "Session %s launching agy (model=%s effort=%s conv=%s gate_round=%d)",
                session_id, model or "default", effort, current_conv_id or "NEW", gate_round,
            )
            res = await _run_agy_subprocess(session_id, cmd, work_dir, output_chunks)
            if res["conversation_id"]:
                current_conv_id = res["conversation_id"]
            total_tokens += int(res["total_tokens"] or 0)

            tail_text = "".join(output_chunks[-3:]) + "\n" + res["stderr"]
            if _hit_usage_limit(tail_text) or res["status"].upper() in {"QUOTA_EXCEEDED", "RATE_LIMITED"}:
                error_type = "rate_limit_exhausted"
                last_error = f"agy usage limit reached: {res['stderr'][-400:] or tail_text[-400:]}"
                break

            if res["returncode"] != 0 or (res["status"] and res["status"].upper() != "SUCCESS"):
                error_type = "transient_exhausted" if res["returncode"] != 0 else "execution_error"
                last_error = res["stderr"][-1000:] or f"agy exited rc={res['returncode']} status={res['status']}"
                break

            # Run immutable external merge gate (DevFleet gate.py)
            gate_ok, gate_output = await gate.run_gate(mission, worktree_path or work_dir)
            if gate_ok or gate_round >= gate.GATE_FIX_ROUNDS or not current_conv_id:
                break
            gate_round += 1
            log.warning("Session %s gate failed (round %d/%d); resuming agy to fix", session_id, gate_round, gate.GATE_FIX_ROUNDS)
            _broadcast(session_id, {"type": "text", "text": f"\n[gate failed — fix round {gate_round}/{gate.GATE_FIX_ROUNDS}]\n"})
            next_prompt = gate.GATE_FIX_PROMPT.format(
                round=gate_round, rounds=gate.GATE_FIX_ROUNDS, output=gate_output,
            )

        full_output = "".join(output_chunks)
        if existing_output:
            full_output = existing_output + "\n--- RESUMED ---\n" + full_output
        ended_at = datetime.now(timezone.utc).isoformat()
        report_data = _parse_report_from_text(full_output)

        worktree_had_commits = False
        if worktree_path:
            try:
                worktree_had_commits = await _worktree_had_commits(
                    project_path, session_id, NIGHT_BRANCH if _is_night(mission) else "HEAD",
                )
            except Exception as e:
                log.warning("Failed to check worktree commits for %s: %s", session_id, e)

        validation_ok = bool(not error_type and (total_tokens > 0 or full_output.strip() or worktree_had_commits))

        merge_failed = False
        merge_error_msg = ""
        if validation_ok and gate_ok and worktree_path:
            merge_res = await cleanup_worktree(
                project_path, session_id, merge=True,
                into=NIGHT_BRANCH if _is_night(mission) else None,
            )
            if merge_res is False:
                merge_failed = True
                merge_error_msg = (
                    f"Auto-merge of devfleet/{session_id[:8]} into "
                    f"{NIGHT_BRANCH if _is_night(mission) else 'master'} failed; worktree preserved at {worktree_path}."
                )

        if error_type:
            final_status = "failed"
        elif not validation_ok:
            final_status = "failed"
            error_type = "no_work_done"
            last_error = "agy produced no output or commits."
        elif not gate_ok:
            final_status = "failed"
            error_type = "gate_failed"
            last_error = f"Integration gate failed after {gate_round} fix round(s). Tail:\n{gate_output[-1500:]}"
        elif merge_failed:
            final_status = "failed"
            error_type = "merge_blocked"
            last_error = merge_error_msg
        else:
            final_status = "completed"

        conn = await db.get_db()
        try:
            await conn.execute(
                """UPDATE agent_sessions
                   SET status=?, ended_at=?, exit_code=?, output_log=?, error_log=?,
                       claude_session_id=?, total_tokens=?, error_type=?
                   WHERE id=?""",
                (
                    final_status, ended_at, 0 if final_status == "completed" else 1,
                    full_output, last_error, current_conv_id, total_tokens,
                    error_type or None, session_id,
                ),
            )
            await conn.execute(
                "UPDATE missions SET status=?, updated_at=? WHERE id=?",
                (final_status, ended_at, mission["id"]),
            )
            if report_data:
                await conn.execute(
                    """INSERT INTO reports
                       (id, session_id, mission_id, files_changed, what_done, what_open,
                        what_tested, what_untested, next_steps, errors_encountered, preview_url)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()), session_id, mission["id"],
                        report_data["files_changed"], report_data["what_done"],
                        report_data["what_open"], report_data["what_tested"],
                        report_data["what_untested"], report_data["next_steps"],
                        report_data["errors_encountered"], report_data.get("preview_url", ""),
                    ),
                )
            await conn.execute(
                "INSERT OR REPLACE INTO conversations (session_id, messages_json, updated_at) VALUES (?, ?, ?)",
                (
                    session_id,
                    json.dumps([{"role": "user", "content": prompt}, {"role": "assistant", "content": full_output}]),
                    ended_at,
                ),
            )
            await conn.commit()
        finally:
            await conn.close()

        payload = {
            "type": "done",
            "status": final_status,
            "exit_code": 0 if final_status == "completed" else 1,
            "cost": 0.0,
            "tokens": total_tokens,
        }
        if final_status == "failed":
            payload["error"] = last_error
            payload["error_type"] = error_type
        _broadcast(session_id, payload)

        try:
            from plugins import run_hooks
            if final_status == "completed":
                await run_hooks("post_complete", mission, report_data or {})
            else:
                await run_hooks("post_fail", mission, {"error": last_error, "error_type": error_type, "tokens_used": total_tokens})
        except Exception as hook_exc:
            log.debug("Plugin hook warning for %s: %s", session_id, hook_exc)

    except asyncio.CancelledError:
        is_takeover = session_id in _takeover_sessions
        _takeover_sessions.discard(session_id)
        ended_at = datetime.now(timezone.utc).isoformat()
        full_output = (existing_output + "\n--- RESUMED ---\n" if existing_output else "") + "".join(output_chunks)
        new_status = "takeover" if is_takeover else "cancelled"
        mission_status = "running" if is_takeover else "failed"
        conn = await db.get_db()
        try:
            await conn.execute(
                "UPDATE agent_sessions SET status=?, ended_at=?, output_log=?, claude_session_id=?, total_tokens=? WHERE id=?",
                (new_status, ended_at, full_output, current_conv_id, total_tokens, session_id),
            )
            await conn.execute(
                "UPDATE missions SET status=?, updated_at=? WHERE id=?",
                (mission_status, ended_at, mission["id"]),
            )
            await conn.commit()
        finally:
            await conn.close()
        _broadcast(session_id, {"type": "done", "status": new_status})
    except Exception as exc:
        log.exception("agy_engine session %s crashed: %s", session_id, exc)
        ended_at = datetime.now(timezone.utc).isoformat()
        conn = await db.get_db()
        try:
            await conn.execute(
                "UPDATE agent_sessions SET status='failed', ended_at=?, exit_code=1, error_log=?, error_type='execution_error', claude_session_id=? WHERE id=?",
                (ended_at, str(exc)[:2000], current_conv_id, session_id),
            )
            await conn.execute(
                "UPDATE missions SET status='failed', updated_at=? WHERE id=?",
                (ended_at, mission["id"]),
            )
            await conn.commit()
        finally:
            await conn.close()
        _broadcast(session_id, {"type": "done", "status": "failed", "error": str(exc), "error_type": "execution_error"})
    finally:
        running_tasks.pop(session_id, None)
        if settings_tmp and settings_tmp.exists():
            try:
                settings_tmp.unlink()
            except OSError:
                pass


# ── Public Engine Interface (matches sdk_engine.py) ───────────────────────────

async def dispatch_mission(
    session_id: str,
    mission: dict,
    last_report: dict | None,
    opts: DispatchOptions | None = None,
):
    from app import resolve_path

    full_prompt = build_prompt(mission, last_report)
    project_path = resolve_path(mission["project_path"])
    worktree_path = await create_worktree(
        project_path, session_id, base=NIGHT_BRANCH if _is_night(mission) else "HEAD",
    )
    if not worktree_path and _is_night(mission):
        return await _fail_night_without_worktree(session_id, mission)
    work_dir = worktree_path or project_path

    await _run_agent(
        session_id=session_id,
        mission=mission,
        prompt=full_prompt,
        work_dir=work_dir,
        worktree_path=worktree_path,
        project_path=project_path,
        opts=opts,
    )


async def resume_mission(
    session_id: str,
    mission: dict,
    claude_session_id: str,
    opts: DispatchOptions | None = None,
):
    from app import resolve_path

    project_path = resolve_path(mission["project_path"])
    conn = await db.get_db()
    try:
        rows = await conn.execute_fetchall(
            "SELECT output_log, total_tokens FROM agent_sessions WHERE id=?", (session_id,),
        )
        existing = dict(rows[0]) if rows else {}
    finally:
        await conn.close()

    worktree_path = await create_worktree(
        project_path, session_id, base=NIGHT_BRANCH if _is_night(mission) else "HEAD",
    )
    if not worktree_path and _is_night(mission):
        return await _fail_night_without_worktree(session_id, mission)
    work_dir = worktree_path or project_path

    await _run_agent(
        session_id=session_id,
        mission=mission,
        prompt="Continue where you left off. Complete the remaining work, run tests, and commit.",
        work_dir=work_dir,
        worktree_path=worktree_path,
        project_path=project_path,
        opts=opts,
        resume_session_id=claude_session_id,
        existing_output=existing.get("output_log", ""),
        existing_tokens=existing.get("total_tokens") or 0,
    )


async def cancel_session(session_id: str) -> bool:
    task = running_tasks.get(session_id)
    if task and not task.done():
        task.cancel()
        return True
    conn = await db.get_db()
    try:
        rows = await conn.execute_fetchall(
            "SELECT status, mission_id FROM agent_sessions WHERE id=?", (session_id,),
        )
        if not rows:
            return False
        data = dict(rows[0])
        if data["status"] not in ("running", "takeover"):
            return False
        await conn.execute(
            "UPDATE agent_sessions SET status='cancelled', ended_at=datetime('now') WHERE id=?",
            (session_id,),
        )
        await conn.execute(
            "UPDATE missions SET status='failed', updated_at=datetime('now') WHERE id=? AND status='running'",
            (data["mission_id"],),
        )
        await conn.commit()
        return True
    finally:
        await conn.close()


async def takeover_session(session_id: str) -> dict | None:
    task = running_tasks.get(session_id)
    if task and not task.done():
        _takeover_sessions.add(session_id)
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass

    conn = await db.get_db()
    try:
        rows = await conn.execute_fetchall(
            """SELECT s.output_log, s.claude_session_id, p.path AS project_path
               FROM agent_sessions s
               JOIN missions m ON s.mission_id = m.id
               JOIN projects p ON m.project_id = p.id
               WHERE s.id=?""",
            (session_id,),
        )
        if not rows:
            return None
        row = dict(rows[0])
        return {
            "work_dir": row["project_path"],
            "output_log": row.get("output_log", ""),
            "claude_session_id": row.get("claude_session_id", ""),
        }
    finally:
        await conn.close()
