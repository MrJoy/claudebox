"""Running one review pass through DeepSeek Harness (AGENT=dsh).

The counterpart of passes.run_pass and codex_pass.run_pass: one
`dsh --profile headless --json` invocation, its event stream consumed as it
arrives, its stderr captured to a temp file, and the same PassResult handed
back. docs/superpowers/specs/2026-12-14-dsh-agent-design.md has the
measurements every choice here rests on.

dsh takes its configuration as `--patch` files, each a list of entries that
target a plugin by id. A pass gets three:

  STATIC_PATCH   root-owned, baked into the image: turns off everything in the
                 reviewed repo that dsh would otherwise load (AGENTS.md,
                 CLAUDE.md, skills) and everything that phones DeepSeek.
  the pass file  written here for this pass alone: the Ollama Cloud provider,
                 the model, and the persona as the system prompt's suffix.
  the MCP file   written once by the entrypoint when Linear or kindex is on,
                 and passed in mcp_args.

The persona rides in the pass file on every invocation, resumed included, the
way --append-system-prompt does for Claude: a resumed dsh session takes the
persona from the patch it was started with this time (measured).
"""

import json
import os
import re
import subprocess
import tempfile
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

import passes
from common import EFFORTS, ConfigError, Pair, log

STATIC_PATCH = "/opt/claudebox/dsh/claudebox.patch.yml"
OLLAMA_BASE_URL = "https://ollama.com/v1"
PROVIDER_ID = "ollama"

# dsh-headless's own persona prefix, restated: a patch replaces an entry's
# config wholesale, so setting the suffix alone would drop it.
PERSONA_PREFIX = "You are a coding agent powered by the {{model}} model."

# dsh refuses a level its model entry does not declare, and a resumed session
# keeps the last level it was given (both measured). So all of them are declared
# on every pass, EFFORT or not: a session that ran with one still resumes after
# the operator takes it away. Declaring them changes nothing in the request.
REASONING_EFFORTS = {level: level for level in EFFORTS}

_WHITESPACE = re.compile(r"[\n\t ]+")

# How dsh reports a plugin entry it could not start, after a
# "dsh: warning: N entry did not activate" line. The run carries on without
# it, even with failOnStartupError set (measured), so a pass can succeed having
# never had the tools the prompt promised.
_INACTIVE_ENTRY = re.compile(r"^\S+ \(@[^)]+\): ")


def check_env(env: Mapping[str, str]) -> None:
    """What AGENT=dsh needs from the environment before anything starts."""
    if not env.get("OLLAMA_API_KEY"):
        raise ConfigError(
            "AGENT=dsh needs OLLAMA_API_KEY (from https://ollama.com/settings/keys): "
            "DeepSeek Harness reaches its model through Ollama Cloud.")


def template_problem(text: str) -> str:
    """Why dsh would refuse this as persona text, or "".

    dsh renders the persona as a template: every `{{` with a `}}` anywhere
    after it is either a variable reference or an error, and there is no
    escape. Either way the text would not reach the model as written. The
    shipped personas never hit this, because `{{PERSONA}}` is replaced before
    the text leaves the supervisor; a mounted persona directory might.
    """
    start = text.find("{{")
    while start >= 0:
        if text.find("}}", start + 2) >= 0:
            snippet = text[start:start + 24].replace("\n", " ")
            return f"it contains a template group dsh cannot pass through verbatim, at {snippet!r}"
        start = text.find("{{", start + 2)
    return ""


def pass_patch(model: str, persona_prompt: str, effort: str = "") -> str:
    """The pass file: provider, model, effort, persona.

    JSON, because JSON is YAML and json.dumps quotes every string, so no
    persona text can turn into YAML structure. ensure_ascii keeps it to escapes
    YAML's double-quoted scalars read the same way.
    """
    selection = {"provider": PROVIDER_ID, "model": model}
    if effort:
        selection["reasoningEffort"] = effort
    entries = [
        {"id": "llm-pi-ai", "config": {"providers": {PROVIDER_ID: {
            "apiKeyEnv": "OLLAMA_API_KEY",
            "api": "openai-completions",
            "baseURL": OLLAMA_BASE_URL,
            "models": [{"id": model, "reasoningEfforts": REASONING_EFFORTS}],
        }}}},
        {"id": "agent-default-model", "config": selection},
        {"id": "system-prompt", "config": {
            "personaPrefix": PERSONA_PREFIX,
            "personaSuffix": persona_prompt,
        }},
    ]
    return json.dumps(entries, indent=1, ensure_ascii=True) + "\n"


def build_argv(session_id: Optional[str], pass_file: str, prompt: str,
               mcp_args: Sequence[str] = ()) -> List[str]:
    """The dsh invocation, fresh or resumed.

    --patch is a launcher flag and must come before the headless app's own
    flags. danger-full-access is the preset that turns off dsh's sandbox and
    its approval prompts, the counterpart of the other agents' bypass flags:
    the container is the sandbox. `--` keeps a prompt that starts with a dash
    from being read as a flag.
    """
    argv = ["dsh", "--profile", "headless",
            "--patch", STATIC_PATCH, "--patch", pass_file, *mcp_args,
            "--json", "--permission-mode", "danger-full-access"]
    if session_id:
        argv += ["--session-id", session_id]
    argv += ["--", prompt]
    return argv


def _collapse(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    return _WHITESPACE.sub(" ", text).strip()


def format_event(event: Dict[str, Any]) -> List[str]:
    """Human-readable lines for one event, or none."""
    etype = event.get("type")
    if etype == "session":
        return [f"  ▸ session {event.get('sessionId')} started"]
    if etype == "text":
        text = event.get("text") or ""
        return text.split("\n") if text else []
    if etype == "tool_call":
        payload = json.dumps(event.get("input"), separators=(",", ":"))[:200]
        return [f"  → {event.get('tool')}: {payload}"]
    if etype == "tool_result":
        status = event.get("status")
        mark = "  ← " if status == "completed" else f"  ← ({status}) "
        return [mark + _collapse(event.get("result") or "")[:200]]
    if etype == "final":
        kind = (event.get("reason") or {}).get("kind")
        return [f"  ✓ result ({kind})"]
    return []


def add_usage(total: List[int], event: Dict[str, Any]) -> None:
    """Add one step's tokens to [uncached, cached, output].

    dsh reports usage per model request, on the event that ends a step, and
    counts cached tokens outside inputTokens, both the ones read and the ones
    written. A written token was sent in full, so it counts as uncached here as
    it does for Claude. Ollama Cloud reports no writes today. dsh leaves usage
    off a step it could not measure in full.
    """
    usage = event.get("usage")
    if event.get("type") != "status" or not isinstance(usage, dict):
        return
    for i, key in ((0, "inputTokens"), (0, "cacheWriteTokens"),
                   (1, "cacheReadTokens"), (2, "outputTokens")):
        value = usage.get(key)
        if isinstance(value, int):
            total[i] += value


def error_text(event: Dict[str, Any]) -> str:
    """The failure a final event reports, or "".

    Only the final event's reason, never the review's own text: a reviewer
    writing about rate limits is not a limit.
    """
    if event.get("type") != "final":
        return ""
    reason = event.get("reason") or {}
    if reason.get("kind") in (None, "completed"):
        return ""
    error = reason.get("error") or {}
    message = str(error.get("message") or "")
    code = str(error.get("code") or "")
    return f"{code}: {message}" if code else (message or f"run ended: {reason.get('kind')}")


def inactive_entry_line(stderr: str) -> str:
    """The first plugin entry dsh reported as not started, truncated, or ""."""
    for line in stderr.splitlines():
        if _INACTIVE_ENTRY.match(line):
            return line[:400]
    return ""


def run_pass(
    pair: Pair,
    prompt: str,
    session_id: Optional[str],
    persona_prompt: str,
    model: str,
    cwd: str,
    mcp_args: Sequence[str] = (),
    effort: str = "",
    popen: Callable[..., Any] = subprocess.Popen,
) -> passes.PassResult:
    recovered = session_id
    errors: List[str] = []
    final_kind: Optional[str] = None
    tokens = [0, 0, 0]

    with tempfile.TemporaryDirectory(prefix="dsh-pass-") as tmp:
        pass_file = os.path.join(tmp, "pass.yml")
        fd = os.open(pass_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(pass_patch(model, persona_prompt, effort))
        argv = build_argv(session_id, pass_file, prompt, mcp_args)

        with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errfile:
            # stdin closed: `-` as the task reads it, and nothing here should
            # ever wait on PID 1's.
            proc = popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=errfile, cwd=cwd, text=True, bufsize=1)
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                # Recovered as the stream arrives, so a pass that started a
                # session and then hit a limit still has a resumable one.
                if event.get("type") in ("session", "final") and event.get("sessionId"):
                    recovered = event["sessionId"]
                if event.get("type") == "final":
                    final_kind = (event.get("reason") or {}).get("kind")
                add_usage(tokens, event)
                text = error_text(event)
                if text:
                    errors.append(text)
                for out in format_event(event):
                    log(out, pair=pair)
            if any(tokens):
                log(passes.usage_line(*tokens), pair=pair)
            proc.stdout.close()
            rc = proc.wait()
            errfile.seek(0)
            stderr = errfile.read()

    if rc != 0 or final_kind not in (None, "completed"):
        evidence = "\n".join([stderr] + errors)
        limited = passes.is_usage_limit(evidence)
        limit_line = passes.usage_limit_line(evidence) if limited else ""
        log(f"WARN: dsh exited {rc}:", pair=pair)
        # Truncated as passes.run_pass truncates, and for the same reason:
        # stderr cannot be assumed credential-free.
        for tail in [ln for ln in (stderr.splitlines() + errors) if ln.strip()][-5:]:
            log(f"  {tail[:400]}", pair=pair)
        return passes.PassResult(rc=rc or 1, session_id=recovered,
                                 limited=limited, limit_line=limit_line)

    inactive = inactive_entry_line(stderr)
    if inactive:
        log(f"WARN: a dsh plugin did not start; this pass ran without it: {inactive}",
            pair=pair)
    return passes.PassResult(rc=0, session_id=recovered, limited=False, limit_line="")
