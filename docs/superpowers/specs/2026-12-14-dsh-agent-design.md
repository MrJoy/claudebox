# DeepSeek Harness as a review agent (`AGENT=dsh`)

Date: 2026-12-14. Status: shipped on `feat/dsh-agent`.

## Why

DeepSeek V4.1 Flash's 2026-12-14 build (`deepseek-v4.1-flash:1214` on Ollama
Cloud) makes parallel tool calls. Claude Code under `PROVIDER=ollama` can
already run DeepSeek models, but the parallel calls are something the agent
harness has to drive, so the founder asked for DeepSeek's own harness, `dsh`,
as a third agent beside Claude Code and Codex, served by Ollama's servers.

## Approaches considered

- **`PROVIDER=ollama REVIEW_MODEL=deepseek-...` under Claude Code.** No code,
  and it runs DeepSeek models today. Rejected: the point is DeepSeek's harness
  driving the model, not the model alone.
- **`ollama launch dsh`.** Ollama's launcher writes dsh's provider config for
  you, but it needs a local Ollama daemon signed in to Ollama Cloud. The
  container runs no daemon, and adding one buys nothing dsh cannot do itself.
- **dsh direct to Ollama Cloud (chosen).** dsh speaks the OpenAI Chat
  Completions API, which Ollama Cloud serves at `https://ollama.com/v1` with
  the same `OLLAMA_API_KEY` the `ollama` provider uses. One process per pass,
  no proxy.

## What was measured

All against dsh 0.3.0-rc.2 in a container with `--cap-drop ALL` and
`no-new-privileges`, talking to Ollama Cloud with a real key. These are the
facts the code rests on. Re-run them before bumping `DSH_VERSION`.

1. **Headless shape.** `dsh --profile headless --json [--session-id ID]
   --permission-mode danger-full-access -- TASK` answers one task and exits 0
   when it completed, 1 otherwise. `--` before the task is accepted. Launcher
   flags (`--patch`) must come before the headless app's flags.
2. **Events.** `--json` writes one object per line: `session {sessionId, cwd}`,
   `status {phase: turn_start|step_start|step_end|turn_end}`, `thinking
   {text}`, `text {text}`, `tool_call {callId, tool, input}`, `tool_result
   {callId, status, result}`, and `final {sessionId, reason: {kind, error?},
   text}`. A failure is `reason.kind: "error"` with `error {message, code,
   status}`, and stderr carries `dsh: CODE: message`: `PI_AI_ERROR: 404` for an
   unknown model, `AUTH: 401` for a bad key.
3. **Provider.** A patch setting `llm-pi-ai`'s `providers.ollama` to
   `{apiKeyEnv: OLLAMA_API_KEY, api: openai-completions, baseURL:
   https://ollama.com/v1, models: [{id: MODEL}]}` plus `agent-default-model`
   `{provider: ollama, model: MODEL}` works. The undated
   `deepseek-v4.1-flash` tag still pointed at the 2026-10-17 build, so the
   default is pinned to `:1214`.
4. **Parallel tool calls.** Asked to read two files at once, the model emitted
   two `tool_call` events in one step, and dsh ran both before the next step.
5. **Persona.** dsh has no system-prompt flag. A `--patch` setting
   `system-prompt`'s `personaSuffix` reaches the model, and on a
   `--session-id` resume the persona is whichever the current invocation's
   patch carries. So the persona rides every invocation, as
   `--append-system-prompt` does for Claude.
6. **Persona text is a template.** dsh interpolates `{{name}}` in the persona
   strictly and has no escape: an unknown name, or any malformed `{{...}}`,
   fails the run. claudebox replaces `{{PERSONA}}` before the text leaves the
   supervisor, so the shipped personas never contain one.
7. **The reviewed repo loads by default.** With dsh's stock headless profile,
   the working directory's `AGENTS.md` and `CLAUDE.md` reached the system
   prompt and its `.agents/skills` and `.dsh/skills` reached the skill catalog.
   Disabling the plugins `agent-instructions`, `skill`, `skill-filesystem`,
   `tool-skill` and `upstream-skills` stopped all four.
8. **The repo's `.env`.** dsh reads `.env` from the working directory. A name
   in it only fills a variable the environment left unset, and dsh itself
   refuses to start when the file sets one of its bootstrap names (`DSH_HOME`,
   proxy settings, code and instruction roots).
9. **Shell environment.** dsh scrubs credentials from the environment of the
   shells it runs. `OLLAMA_API_KEY`, `GH_TOKEN` and `GITHUB_TOKEN` were absent,
   and `GITHUB_REPOSITORY` and an arbitrary non-credential name were present.
10. **MCP.** A patch `insert` of `@deepseek-ai/dsh-mcp-client` entries works,
    for stdio and Streamable HTTP. Tools are named `mcp__SERVER__TOOL`. The
    client has no tool allowlist. A server that fails to start prints
    `dsh: warning: N entry did not activate` and the failing entry's line, and
    the run carries on and exits 0, `failOnStartupError: true` included.
11. **Unknown patch targets.** An entry naming an id dsh does not have prints
    `patch: entry "X" not found` and is skipped. The run still starts.
12. **Reporting to DeepSeek.** The stock profile mounts OTel telemetry
    (`FEEDBACK_ONLY` by default), a session-log uploader for requests to
    DeepSeek's own API, a plugin inventory, and web search backed by DeepSeek's
    search API (`DEEPSEEK_API_KEY`).
13. **Concurrency and footprint.** Five passes at once against one fresh
    `DSH_HOME` all completed. A pass peaked around 17 threads, so the 512 PID
    limit holds for eight personas. dsh writes nothing into the working tree.

## Design

- **`reviewer/dsh_pass.py`** is the pass runner and returns the same
  `PassResult` as the other two. Each pass gets three patches in order: the
  root-owned `/opt/claudebox/dsh/claudebox.patch.yml`, a mode-600 pass file in
  a temporary directory holding the provider, model and persona (deleted when
  the pass ends), and the entrypoint's MCP patch when there is one. A pass
  fails when dsh exits non-zero or its `final` event's kind is not
  `completed`. The limit classifier reads stderr and the `final` error, never
  the review's own text. A plugin that did not start is a WARN.
- **`dsh/claudebox.patch.yml`** disables the plugins in measurements 7 and 12.
  `web_fetch` stays, as Claude Code's WebFetch does. `dsh/check_patch.py` runs
  at image build and fails it unless every id the patch disables exists and
  comes out disabled, because of measurement 11.
- **`reviewer/mcp_filter.py`** sits between dsh and kin-mcp. It drops every
  tool outside `kindex_tools.READ_TOOLS` from `tools/list` and answers a
  `tools/call` for any other name itself. It fails closed on a line that is
  not JSON. Linear needs no filter, as under Claude.
- **The entrypoint** empties `DSH_HOME` at startup, because `--restart
  unless-stopped` brings back the same filesystem and the reviewer can write
  dsh's own patch layers there. It exports `DSH_TELEMETRY_DISABLED`,
  `DSH_TELEMETRY_MODE=DISABLED` and `DSH_PERMISSION_MODE=danger-full-access`,
  which a repo `.env` cannot override (measurement 8). It signs `gh` in through
  its config file, because of measurement 9. It writes the MCP patch at mode
  600 with the Linear and Voyage keys inside, the same exposure `mcp.json` has
  under Claude.
- **Preflight** under `AGENT=dsh` requires `OLLAMA_API_KEY` and refuses a
  persona whose text dsh would reinterpret (measurement 6). `PROVIDER` is
  ignored with a warning.
- **The image** moves to `node:24-bookworm-slim`, since dsh requires Node
  `^24.22.3`. npm 11 skips install scripts it has not been told to allow.
  Claude Code ships its native binary without its postinstall, and dsh's only
  script with an effect on Linux images is a chmod on macOS helpers, so none
  are allowed.

## Residual exposure

- A pass can still read the MCP patch, `gh`'s `hosts.yml` and
  `/proc/<pid>/environ` of dsh itself, since everything runs as `reviewer`.
  That matches Claude's `mcp.json` and the Codex key files. A second uid would
  close it, and none of the agents has one.
- Between container restarts, a pass can write dsh's profile patch layers
  under `DSH_HOME`, and later passes compose them under claudebox's. Codex's
  `CODEX_HOME` and Claude's `~/.claude` have the same window.
- A repo `.env` can still set names dsh reads that claudebox does not export,
  for example `DEEPSEEK_API_KEY`. Nothing claudebox enables uses one.
- dsh is a developer preview whose own `SAFETY.md` says it has had no security
  audit. The container, the unprivileged user and the token are the
  boundaries, as for the other two agents.

## Verification for a version bump

1. The image build passes `check_patch.py`.
2. `./test-python.sh`, `./test-providers.sh dsh`, `./test-launcher.sh`.
3. A live run with a probe persona that only reads, checking: the persona
   prefix in the reply, `gh auth status` from a pass's shell, a kindex search,
   exactly the `READ_TOOLS` kindex tools listed, no `AGENTS.md` in the prompt,
   and two tool calls in one step.
