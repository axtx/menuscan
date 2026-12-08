"""The only place Claude is called: a stateless headless `claude -p` worker with pinned model, effort,
tools and output schema. Billed to the logged-in Claude plan (never an API key: the env is scrubbed).

Every call is cached by content (identical request -> stored answer, zero cost on re-runs) and logged
to llm_call for `menuscan cost`.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import threading
import time
from pathlib import Path

from . import db

PROMPTS = Path(__file__).resolve().parent / "prompts"
SCHEMAS = Path(__file__).resolve().parent / "schemas"
_db_lock = threading.Lock()
_rate = {"until": 0.0}
_rate_lock = threading.Lock()

KEEP_ENV = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL")


class LLMError(RuntimeError):
    pass


class RateLimited(LLMError):
    pass


class DryRun(LLMError):
    """A dry run reached a call that is not in the cache."""


def claude_bin() -> str:
    """MENUSCAN_CLAUDE, else the usual install places, else whatever `claude` the caller's PATH finds."""
    import shutil
    for c in (os.environ.get("MENUSCAN_CLAUDE"), str(Path.home() / ".local/bin/claude"), "/opt/homebrew/bin/claude",
              "/usr/local/bin/claude", shutil.which("claude")):
        if c and Path(c).exists():
            return c
    return "claude"


def scrubbed_env() -> dict:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:" + str(Path.home() / ".local/bin")
    env["TERM"] = "dumb"
    env.setdefault("LANG", "en_US.UTF-8")
    return env  # no CLAUDE_CODE_*, no ANTHROPIC_API_KEY: plan login only, no nesting side effects


def load_prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text()


def load_schema(name: str) -> dict:
    return json.loads((SCHEMAS / f"{name}.json").read_text())


def _file_hash(p: str | Path) -> str:
    try:
        return hashlib.sha256(Path(p).read_bytes()).hexdigest()[:16]
    except OSError:
        return "missing"


def cache_key(**parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _wait_rate():
    with _rate_lock:
        delay = _rate["until"] - time.time()
    if delay > 0:
        time.sleep(delay)


def call(stage: str, task: str, *, system: str, schema: dict, model: str = "haiku", effort: str = "low",
         tools: tuple[str, ...] = (), images: tuple[str, ...] = (), con=None, run_id=None, subject: str | None = None,
         rung: str | None = None, use_cache: bool = True, timeout: int = 420, max_retries: int = 4,
         dry_run: bool = False, cache_task: str | None = None) -> dict:
    """Run one worker call and return its schema-validated structured output."""
    key = cache_key(stage=stage, task=cache_task if cache_task is not None else task, system=system, schema=schema,
                    model=model, effort=effort, tools=sorted(tools), images=[_file_hash(i) for i in images])
    if use_cache and con is not None:
        with _db_lock:
            hit = con.execute("SELECT response FROM llm_cache WHERE key = ?", (key,)).fetchone()
        if hit:
            return json.loads(hit["response"])
    if dry_run:
        raise DryRun(f"dry-run: would call {model}/{effort} for {stage} {subject or ''}")

    work = db.data_dir() / "work"
    work.mkdir(parents=True, exist_ok=True)
    tool_list = ",".join(tools)
    cmd = [claude_bin(), "-p", "--model", model, "--effort", effort, "--safe-mode",
           "--tools", tool_list, "--permission-prompts", "none", "--no-session-persistence",
           "--system-prompt", system, "--json-schema", json.dumps(schema), "--output-format", "json"]
    if tool_list:
        cmd += ["--allowedTools", tool_list]
    dirs = sorted({str(Path(i).resolve().parent) for i in images})
    for d in dirs:
        cmd += ["--add-dir", d]
    cmd += ["--", task]

    attempt = 0
    while True:
        attempt += 1
        _wait_rate()
        t0 = time.time()
        err = None
        out = None
        try:
            r = subprocess.run(cmd, cwd=work, env=scrubbed_env(), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=timeout)
            raw = r.stdout.strip()
            try:
                out = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                out = None
            if out is None:
                err = f"exit {r.returncode}: {(r.stderr or raw)[-400:]}"
            elif out.get("is_error") or out.get("subtype") != "success":
                err = f"{out.get('subtype')}: {str(out.get('result'))[:400]}"
            elif out.get("structured_output") is None:
                err = "no structured_output"
        except subprocess.TimeoutExpired:
            err = f"timeout after {timeout}s"
        dur = int((time.time() - t0) * 1000)
        usage = (out or {}).get("usage") or {}
        _log(con, run_id, stage, subject, model, effort, rung, usage, out, dur, err)
        if err is None:
            result = out["structured_output"]
            if con is not None:
                with _db_lock:
                    con.execute("INSERT OR REPLACE INTO llm_cache(key, stage, response) VALUES (?,?,?)",
                                (key, stage, json.dumps(result, ensure_ascii=False)))
            return result
        low = err.lower()
        limited = any(s in low for s in ("rate limit", "rate_limit", "429", "overloaded", "usage limit", "529"))
        limit_attempts = max(1, max_retries) if limited else min(max(1, max_retries), 2)
        if attempt >= limit_attempts:
            raise (RateLimited if limited else LLMError)(f"{stage} {subject or ''}: {err}")
        backoff = (60 * attempt if limited else 5 * attempt) + random.uniform(0, 3)
        if limited:
            with _rate_lock:
                _rate["until"] = max(_rate["until"], time.time() + backoff)
        time.sleep(0 if limited else backoff)


def _log(con, run_id, stage, subject, model, effort, rung, usage, out, dur, err):
    if con is None:
        return
    mu = (out or {}).get("modelUsage") or {}
    models = list(mu.keys())
    # web searches are reported per model in modelUsage (usage.server_tool_use stays 0 in headless output)
    searches = sum(int(v.get("webSearchRequests") or 0) for v in mu.values()) or \
        (usage.get("server_tool_use") or {}).get("web_search_requests")
    with _db_lock:
        con.execute(
            "INSERT INTO llm_call(run_id, stage, subject, model, effort, rung, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens, web_searches, cost_usd, duration_ms, ok, error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, stage, subject, models[0] if models else model, effort, rung,
             usage.get("input_tokens"), usage.get("output_tokens"), usage.get("cache_read_input_tokens"),
             usage.get("cache_creation_input_tokens"), searches,
             (out or {}).get("total_cost_usd"), dur, 1 if err is None else 0, err))
