#!/usr/bin/env bash
#
# PR-reviewer loop. Configures auth, prepares a writable working copy of the
# (read-only) seed repo, points Claude Code at the configured model provider
# (Ollama Cloud, Anthropic, or any Anthropic-compatible endpoint), then execs
# reviewer/review_loop.py, which runs the review loop until the container stops.
set -euo pipefail

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

# The supervisor, at the path the Dockerfile bakes it to. Named once because it
# has two call sites: the pre-flight --check below, and the exec that hands off
# to it at the end.
SUPERVISOR_MAIN=/opt/claudebox/reviewer/review_loop.py
# What each agent runs in place of kin-mcp. It starts kin-mcp itself and offers
# only kindex_tools.READ_TOOLS.
MCP_FILTER="$(dirname "$SUPERVISOR_MAIN")/mcp_filter.py"

# True (exit 0) when $1 is a truthy flag value: 1 / true / yes (any case).
# Kept here rather than with the PR selectors it was written for: those moved to
# reviewer/gh.py, and LITELLM_DEBUG and SHIM_NORMALIZE still read flags in shell.
pr_truthy() {
  case "$(printf '%s' "${1:-}" | tr 'A-Z' 'a-z')" in
    1|true|yes) return 0 ;;
    *) return 1 ;;
  esac
}

# --- Quoted-value repair ---------------------------------------------------
# `docker run --env-file` does NOT do shell-style quote processing: it takes
# everything after the '=' literally. So a perfectly natural-looking line
#
#   ANTHROPIC_BASE_URL="https://gateway.example/v1/acct/gw/anthropic"
#
# yields a value that literally starts and ends with a double quote, and the
# failure lands far away and late — Claude Code appends /v1/messages to it and
# every request dies on an unparseable URL, long after startup. Values that beg
# to be quoted (a URL, a header with a space and a colon, a search query) are the
# ones most likely to hit this. Strip one matched surrounding pair and say so
# rather than failing: the operator's intent is never "include these quotes".
strip_surrounding_quotes() {
  local name val
  for name in "$@"; do
    val="${!name:-}"
    case "$val" in
      '"'*'"'|"'"*"'") ;;
      *) continue ;;
    esac
    export "$name=${val:1:${#val}-2}"
    log "WARN: $name was wrapped in quotes; stripping them. (docker --env-file keeps quotes literally, so drop them from your env file.)"
  done
}

# Do this before anything reads these values.
strip_surrounding_quotes \
  AGENT PROVIDER GATEWAY_UPSTREAM REVIEW_MODEL EFFORT \
  ANTHROPIC_BASE_URL ANTHROPIC_BEDROCK_BASE_URL ANTHROPIC_VERTEX_BASE_URL \
  ANTHROPIC_VERTEX_PROJECT_ID CLOUD_ML_REGION ANTHROPIC_CUSTOM_HEADERS \
  ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN CLAUDE_CODE_OAUTH_TOKEN OLLAMA_API_KEY \
  CLOUDFLARE_ACCOUNT_ID CLOUDFLARE_API_TOKEN OPENAI_API_KEY \
  GITHUB_TOKEN GITHUB_REPOSITORY LINEAR_API_KEY VOYAGE_API_KEY \
  PR_ASSIGNEE PR_AUTHOR PR_IDS PR_SEARCH PR_EXCLUDE OLDEST_FIRST SKIP_DRAFTS \
  PERSONAS PLAN_PERSONAS PERSONA_DIR PLAN_LABEL LIMIT_BACKOFF_SECONDS MAX_CYCLES \
  MAX_CONCURRENT_PASSES REPO_PATH SETTLE_SECONDS REVIEW_ON_CHANGE PLAN_MAX_ROUNDS SESSION_MAX_IDLE_SECONDS PERSIST STATE_DIR
# The prompt vars (REVIEW_PROMPT, FOLLOWUP_PROMPT, their _SUFFIX forms, and the
# PLAN_-prefixed counterparts of all four) are deliberately absent from that
# list. Everything else on it is a URL, an id, a credential, or a name or number
# drawn from a fixed vocabulary, where a leading or trailing quote is always
# operator error. A prompt is free text, so a quote at either end can be exactly
# what the operator meant to send, and stripping it would edit the prompt behind
# their back -- against the guarantee that nothing in an operator-supplied prompt
# is changed.

# VOYAGE_API_KEY belongs to kin-mcp alone. Take it out of the environment now,
# before anything below starts a child: the Workers AI translator and its shim
# are long-lived, and would otherwise carry it for the container's life. Held
# in an unexported variable and handed only to the jq that writes mcp.json.
voyage_api_key="${VOYAGE_API_KEY:-}"
unset VOYAGE_API_KEY
# LINEAR_ENABLED is ours alone, like KINDEX_ENABLED: an env-file value must not
# make the prompts promise a Linear server nobody wired.
unset LINEAR_ENABLED

# --- Required configuration ------------------------------------------------
# Provider-specific credentials are validated in "Backend selection" below.
: "${GITHUB_TOKEN:?set GITHUB_TOKEN (privilege-minimized: read repo/PRs, write PR comments)}"
: "${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY in owner/repo form}"

# --- Hardening checks ------------------------------------------------------
# The loop runs unattended in YOLO mode (--dangerously-skip-permissions), so it
# must not be able to cause damage. Verify the container was launched with the
# security boundaries the README requires and refuse to run if a security-
# critical one is missing. Resource bounds (pids/memory) only cap runaway use,
# not damage, and detecting them reliably varies across cgroup v1/v2, so a
# missing one is just a warning. Set ALLOW_UNHARDENED=1 to downgrade the hard
# failures to warnings (e.g. a non-Docker runtime, or a deliberate test).
ALLOW_UNHARDENED="${ALLOW_UNHARDENED:-0}"
hardening_failed=0

# Record an unmet security requirement. We collect all of them and decide
# whether to abort afterwards, so one run reports every problem at once.
require() {
  if [ "$ALLOW_UNHARDENED" = "1" ]; then
    log "WARN (unhardened, ignored via ALLOW_UNHARDENED): $*"
  else
    log "HARDENING ERROR: $*"
    hardening_failed=1
  fi
}

# Warn if no pids/memory limit is in effect. Best-effort: tries cgroup v2 then
# v1, and stays quiet if it can't tell (better than a false alarm).
check_resource_limit() {
  local name=$1 v2=$2 v1=$3 unlimited=$4 v
  if [ -r "$v2" ]; then v="$(cat "$v2")"
  elif [ -r "$v1" ]; then v="$(cat "$v1")"
  else log "WARN: cannot determine $name limit; consider setting it."; return 0; fi
  case "$v" in
    "$unlimited") log "WARN: no $name limit set; a runaway pass could exhaust host resources." ;;
    # cgroup v1 reports "unlimited" memory as a huge sentinel rather than 'max'.
    ''|*[!0-9]*) ;;
    *) if [ "$v" -ge 9223372036854000000 ]; then
         log "WARN: no $name limit set; a runaway pass could exhaust host resources."
       fi ;;
  esac
  # Always succeed: a "limit is fine" result must not leak a non-zero exit
  # status, or `set -e` would abort the script on a correctly-limited container.
  return 0
}

# --- Optional Linear context ------------------------------------------------
# LINEAR_API_KEY (optional) lets the reviewer read the Linear ticket a PR claims
# to implement. Linear's MCP server accepts an API key passed straight through as
# `Authorization: Bearer <key>` (https://linear.app/docs/mcp) instead of the
# interactive OAuth flow, so the unattended loop stays headless. Use a READ-ONLY
# key: this loop runs with --dangerously-skip-permissions, so a write-capable key
# would let it mutate your tickets. Same trust model as GITHUB_TOKEN — the key's
# scope can't be checked from in here, so it's on the operator.

# Write the MCP server config to $1 and return 0, or return 1 when there's
# nothing to configure: no Linear key and no kindex store. The keys are passed
# via env.LINEAR_API_KEY / env.VOYAGE_API_KEY (not --arg) so they never appear
# in the jq argv/`ps` output;
# jq's JSON string handling still does the escaping, so a key containing a quote
# or backslash can't produce a broken file. umask in a subshell makes the file
# 600 at creation, so the key is never briefly world-readable.
write_mcp_config() {
  [ -n "${LINEAR_API_KEY:-}" ] || [ "${KINDEX_ENABLED:-}" = 1 ] || return 1
  ( umask 077
    LINEAR_API_KEY="${LINEAR_API_KEY:-}" KINDEX_ENABLED="${KINDEX_ENABLED:-}" \
    VOYAGE_API_KEY="$voyage_api_key" KINDEX_MCP_BIN="$KINDEX_MCP_BIN" \
    PYTHON="$(command -v python3)" MCP_FILTER="$MCP_FILTER" \
    jq -n '{
      mcpServers: (
        (if env.LINEAR_API_KEY != "" then {
          linear: {
            type: "http",
            url: "https://mcp.linear.app/mcp",
            headers: { Authorization: ("Bearer " + env.LINEAR_API_KEY) }
          }
        } else {} end)
        + (if env.KINDEX_ENABLED == "1" then {
          kindex: {
            type: "stdio",
            command: env.PYTHON,
            args: [env.MCP_FILTER, env.KINDEX_MCP_BIN],
            env: ({ KIN_PROFILE: "claudebox" }
              + (if env.VOYAGE_API_KEY != ""
                 then { VOYAGE_API_KEY: env.VOYAGE_API_KEY } else {} end))
          }
        } else {} end)
      )
    }' >"$1" )
}

# AGENT=codex counterpart of write_mcp_config. Codex has no mcp.json that
# carries a secret, and a key in its environment or argv would be readable by
# the pass, so the keys go to files in $CODEX_MCP_DIR instead and the
# supervisor's flags point helpers at them (reviewer/codex_mcp.py). Returns 1
# when there is nothing to write: no Linear key and no kindex store. A voyage
# key is written only with a store, a Linear key only when non-empty. The
# subshell umask makes the directory 700 and the files 600 at creation; printf
# is a builtin, so no value reaches an argv.
write_codex_mcp_keys() {
  rm -rf "$1"
  [ -n "$linear_api_key" ] || [ "${KINDEX_ENABLED:-}" = 1 ] || return 1  # nothing to write
  # Each write ends the subshell on failure: the caller tests this function on
  # the left of `||`, where set -e is off, so the status is the last command's.
  ( umask 077
    mkdir "$1" && chmod 700 "$1" || exit 1
    if [ -n "$linear_api_key" ]; then
      { printf '%s' "$linear_api_key" >"$1/linear.key" && chmod 600 "$1/linear.key"; } || exit 1
    fi
    if [ "${KINDEX_ENABLED:-}" = 1 ] && [ -n "$voyage_api_key" ]; then
      { printf '%s' "$voyage_api_key" >"$1/voyage.key" && chmod 600 "$1/voyage.key"; } || exit 1
    fi
    exit 0 ) || return 2  # a failed write
}

# AGENT=dsh counterpart of write_mcp_config: the same two servers, written as a
# dsh patch that inserts MCP client entries. JSON is YAML, so jq writes it, and
# the keys come in through env.* rather than --arg, as for mcp.json, so they
# never reach an argv. failOnStartupError does not fail the run (measured); it is
# what makes dsh name a server that did not start, which dsh_pass.py turns into
# a WARN. Returns 1 when there is nothing to write.
write_dsh_mcp_patch() {
  [ -n "$linear_api_key" ] || [ "${KINDEX_ENABLED:-}" = 1 ] || return 1
  ( umask 077
    LINEAR_API_KEY="$linear_api_key" KINDEX_ENABLED="${KINDEX_ENABLED:-}" \
    VOYAGE_API_KEY="$voyage_api_key" KINDEX_MCP_BIN="$KINDEX_MCP_BIN" \
    PYTHON="$(command -v python3)" MCP_FILTER="$MCP_FILTER" \
    jq -n '[{insert: (
      (if env.LINEAR_API_KEY != "" then [{
        id: "mcp-linear",
        name: "@deepseek-ai/dsh-mcp-client",
        config: {
          transport: "streamable-http",
          serverName: "linear",
          url: "https://mcp.linear.app/mcp",
          headers: { Authorization: ("Bearer " + env.LINEAR_API_KEY) }
        }
      }] else [] end)
      + (if env.KINDEX_ENABLED == "1" then [{
        id: "mcp-kindex",
        name: "@deepseek-ai/dsh-mcp-client",
        config: {
          transport: "stdio",
          serverName: "kindex",
          command: env.PYTHON,
          args: [env.MCP_FILTER, env.KINDEX_MCP_BIN],
          env: ({ KIN_PROFILE: "claudebox" }
            + (if env.VOYAGE_API_KEY != ""
               then { VOYAGE_API_KEY: env.VOYAGE_API_KEY } else {} end)),
          failOnStartupError: true
        }
      }] else [] end)
    )}]' >"$1" )
}

# Unprivileged user. Claude Code also refuses --dangerously-skip-permissions as
# root, but check explicitly for a clear message (e.g. if run with --user root).
[ "$(id -u)" != "0" ] || require "running as root; run as an unprivileged user (don't override the image's 'reviewer' user with --user root)."

# no-new-privileges and dropped capabilities both read from /proc/self/status.
if [ -r /proc/self/status ]; then
  nnp="$(awk '/^NoNewPrivs:/ {print $2}' /proc/self/status)"
  capbnd="$(awk '/^CapBnd:/ {print $2}' /proc/self/status)"
  # Set by --security-opt no-new-privileges; blocks regaining privilege via setuid.
  [ "$nnp" = "1" ] || require "no-new-privileges is not set; run with --security-opt no-new-privileges."
  # --cap-drop ALL empties the bounding set; a default container keeps a non-zero set.
  { [ -z "$capbnd" ] || [ "$capbnd" = "0000000000000000" ]; } || require "Linux capabilities are not all dropped (CapBnd=$capbnd); run with --cap-drop ALL."
else
  log "WARN: cannot read /proc/self/status; skipping no-new-privileges and capability checks."
fi

check_resource_limit pids   /sys/fs/cgroup/pids.max   /sys/fs/cgroup/pids/pids.max                max
check_resource_limit memory /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory/memory.limit_in_bytes max

if [ "$hardening_failed" = "1" ]; then
  die "container is not hardened (see errors above). Re-run with the flags in README 'Run', or set ALLOW_UNHARDENED=1 to override."
fi

# --- Defaults --------------------------------------------------------------
# Where the seed repo is mounted. The launcher now mounts only the host repo's
# object store, at $REPO_PATH/.git, so the path convention is unchanged and a
# hand-rolled whole-repo `docker run -v repo:/repo:ro` still resolves to the
# same place. Read exactly once, to make the working clone below.
REPO_PATH="${REPO_PATH:-/repo}"
# Working-clone location. Normally a private dir under $HOME. With
# --export-sessions the launcher sets HOST_REPO_PATH to the *host's* repo path
# and bind-mounts ~/.claude/projects/<encoded> from the host; cloning and
# running the review at that same path makes Claude Code encode the session
# project folder identically to the host, so transcripts file under the shared
# folder. mkdir here both creates the path and proves it's writable — if it
# isn't (an exotic host root not pre-created in the image; see Dockerfile), we
# warn and fall back to the default so the loop still runs (sessions just won't
# line up).
if [ -n "${HOST_REPO_PATH:-}" ] && mkdir -p "$HOST_REPO_PATH" 2>/dev/null; then
  WORK_REPO="$HOST_REPO_PATH"
  WORK_DIR="$(dirname "$HOST_REPO_PATH")"
elif [ -n "${HOST_REPO_PATH:-}" ]; then
  log "WARN: HOST_REPO_PATH=$HOST_REPO_PATH is not creatable here; sessions won't line up. Using the default work dir."
  WORK_DIR="${WORK_DIR:-$HOME/work}"
  WORK_REPO="$WORK_DIR/repo"
else
  WORK_DIR="${WORK_DIR:-$HOME/work}"
  WORK_REPO="$WORK_DIR/repo"
fi
# How long to wait between polls. This is a POLL interval, not a review
# interval: a cycle that finds nothing changed costs one `gh pr list`, so
# polling often is cheap and the setting is what bounds the delay between
# somebody pushing and the first review of that push. Validation lives in the
# supervisor, with SETTLE_SECONDS and the rest of the numeric settings.
REVIEW_INTERVAL_SECONDS="${REVIEW_INTERVAL_SECONDS:-60}"
# How long to wait after a pass fails on a usage or rate limit, instead of the
# normal interval. Long by default: the limit that stopped us is measured in
# hours on most plans, and retrying into it costs the same allowance twice.
LIMIT_BACKOFF_SECONDS="${LIMIT_BACKOFF_SECONDS:-1800}"
case "$LIMIT_BACKOFF_SECONDS" in ''|*[!0-9]*) die "LIMIT_BACKOFF_SECONDS must be a non-negative integer";; esac
# REVIEW_MODEL's default depends on the provider; it is resolved in the
# "Backend selection" block below.
# Rotate to a fresh session after this many successful passes, to cap the
# growth of a long-lived resumed session's context. 0 = never rotate.
MAX_PASSES_PER_SESSION="${MAX_PASSES_PER_SESSION:-0}"
case "$MAX_PASSES_PER_SESSION" in ''|*[!0-9]*) die "MAX_PASSES_PER_SESSION must be a non-negative integer";; esac

# --- Pre-flight ------------------------------------------------------------
# Resolve the PR selector and both modes' persona sets NOW, before auth, before
# the working clone, and before the translator's blocking startup. The
# supervisor resolves them again on the other side of the exec -- same code,
# same message -- but by then a typo'd PERSONAS has already cost a network clone
# of the whole repo and up to 120s of LiteLLM, on every restart under
# `--restart unless-stopped`. This reads only what the environment already
# holds; nothing below exports anything it needs.
#
# --provider adds the provider credential checks, which live in
# reviewer/providers.py so the hosted gateway's profile loader can share them.
# They used to be the dies in "Backend selection" below; that block now only
# wires an environment this has already accepted.
# Which CLI runs a review pass: claude (default), codex, or dsh. --check
# validates it, skips the provider checks under codex, which uses no PROVIDER at
# all, and checks for the Ollama key under dsh, which uses Ollama Cloud alone.
AGENT="${AGENT:-claude}"
export AGENT
python3 "$SUPERVISOR_MAIN" --check --provider

# --- GitHub auth (gh + git) ------------------------------------------------
# gh reads GH_TOKEN from the environment; setup-git makes git reuse it for
# github.com over https, so PR branch fetches are authenticated.
export GH_TOKEN="$GITHUB_TOKEN"
gh auth setup-git

# --- Codex login (AGENT=codex) -----------------------------------------------
# The container has its own ChatGPT login in the claudebox-codex volume, set up
# once with `claudebox.sh codex-login`. Never the host's: refresh tokens are
# single-use, so two copies of one login sign each other out.
if [ "$AGENT" = codex ]; then
  export CODEX_HOME="$HOME/.codex"
  mkdir -p "$CODEX_HOME"
  # Everything but the credential goes. The volume outlives the container and
  # the reviewer can write to it, and Codex reads instruction files from it
  # (AGENTS.md even under --ignore-user-config), so anything else here could be
  # a planted instruction steering every later pass. Sessions go too: with
  # STATE_DIR set the supervisor puts back the ones it still refers to, and
  # nothing else.
  find "$CODEX_HOME" -mindepth 1 -maxdepth 1 ! -name auth.json -exec rm -rf {} +
  # `codex login status` passes any auth.json at all, `{}` included, so the
  # file's shape is checked too: a ChatGPT login with a refresh token. That also
  # refuses an API-key login, which would bill per token. A revoked login still
  # gets through; codex_pass names codex-login when a pass fails on auth.
  codex_status="$(codex login status 2>&1)" && case "$codex_status" in *ChatGPT*) ;; *) false ;; esac \
    && jq -e '.auth_mode == "chatgpt" and ((.tokens.refresh_token // "") != "")' \
         "$CODEX_HOME/auth.json" >/dev/null 2>&1 \
    || die "AGENT=codex needs a ChatGPT login in the claudebox-codex volume. Run: claudebox.sh codex-login"
  unset codex_status
  [ -z "${PROVIDER:-}" ] || log "WARN: PROVIDER=$PROVIDER is ignored under AGENT=codex."
  REVIEW_MODEL="${REVIEW_MODEL:-gpt-6.1-sol}"
  PROVIDER_LABEL="codex (ChatGPT login)"
  # Held unexported, like voyage_api_key: Codex gets it through a key file.
  linear_api_key="${LINEAR_API_KEY:-}"
  unset LINEAR_API_KEY
fi

# --- DeepSeek Harness (AGENT=dsh) ---------------------------------------------
# dsh reaches Ollama Cloud itself, over its OpenAI-compatible API, so none of
# the provider wiring below applies: reviewer/dsh_pass.py writes the provider
# into each pass's patch, and dsh reads the key from OLLAMA_API_KEY. dsh scrubs
# credentials from the environment of every shell it runs, so a pass's shell
# never sees that key (measured).
if [ "$AGENT" = dsh ]; then
  # DSH_HOME holds sessions and the profile's own patch layers, which dsh
  # composes under ours and the reviewer can write. --restart unless-stopped
  # brings the same filesystem back, so start empty: nothing a pass left in a
  # patch layer may steer the next container life. With STATE_DIR set the
  # supervisor puts back the sessions it still refers to, and nothing else.
  export DSH_HOME="$HOME/.dsh"
  rm -rf "$DSH_HOME"
  mkdir -p "$DSH_HOME"
  # Alongside the telemetry entries the static patch disables. Exported so a
  # reviewed repo's .env, which dsh reads but which only fills names left
  # unset, cannot turn telemetry back on.
  export DSH_TELEMETRY_DISABLED=1 DSH_TELEMETRY_MODE=DISABLED
  # The preset every pass asks for on its command line, as the default too, so
  # dsh's sandbox never starts in a mode the container cannot give it (bwrap
  # needs user namespaces, which --cap-drop ALL takes away).
  export DSH_PERMISSION_MODE=danger-full-access
  # The same scrub takes GH_TOKEN and GITHUB_TOKEN, which would leave the
  # personas' gh signed out. gh gets the token in its own config file instead.
  # GH_TOKEN stays exported for the supervisor's own gh calls, and outranks the
  # file wherever it is set. printf is a builtin, so the token reaches no argv.
  printf '%s' "$GITHUB_TOKEN" \
    | env -u GH_TOKEN -u GITHUB_TOKEN gh auth login --hostname github.com --with-token --insecure-storage \
    || die "AGENT=dsh: could not store GITHUB_TOKEN in gh's config (gh checks the token as it saves it; a classic token needs the read:org scope)."
  [ -z "${PROVIDER:-}" ] || log "WARN: PROVIDER=$PROVIDER is ignored under AGENT=dsh, which always uses Ollama Cloud."
  # Pinned to a dated build: the undated tag still names October's, which
  # predates parallel tool calls.
  REVIEW_MODEL="${REVIEW_MODEL:-deepseek-v4.1-flash:1214}"
  PROVIDER_LABEL="dsh (Ollama Cloud)"
  # Held unexported, like voyage_api_key: dsh gets it through its MCP patch.
  linear_api_key="${LINEAR_API_KEY:-}"
  unset LINEAR_API_KEY
fi
git config --global user.name  "PR Reviewer (bot)"
git config --global user.email "pr-reviewer@localhost"
git config --global --add safe.directory "$WORK_REPO"

# --- Extra request headers -------------------------------------------------
# Claude Code's ANTHROPIC_CUSTOM_HEADERS adds headers to every provider request,
# as "Name: value", and takes SEVERAL headers as a multi-line value. A multi-line
# value is inexpressible in an env file: `docker run --env-file` is strictly one
# KEY=VALUE per line, with no continuation and no escape processing. So accept two
# spellings that each fit on one line and assemble the real multi-line value here:
#
#   ANTHROPIC_CUSTOM_HEADERS=cf-aig-gateway-id: default\ncf-aig-authorization: Bearer t
#   ANTHROPIC_CUSTOM_HEADERS_1=cf-aig-gateway-id: default
#   ANTHROPIC_CUSTOM_HEADERS_2=cf-aig-authorization: Bearer t
#
# Numbered values are appended after the unnumbered one, in index order, so the
# two forms can be mixed. Some secondhand sources say Claude Code also accepts
# comma-separated headers; that is undocumented, and a header value may legitimately
# contain a comma, so we translate to the multi-line form it definitely takes
# rather than passing a comma-joined string through.
CUSTOM_HEADER_MAX=20

# Echo the assembled multi-line header block (empty when none is configured).
build_custom_headers() {
  local out i name val last=0 noncontiguous=0
  # The unnumbered var is already de-quoted with the rest of the config above.
  out="${ANTHROPIC_CUSTOM_HEADERS:-}"
  # Translate ONLY the two-character sequence \n. printf '%b' would be shorter but
  # also eats \t, \\ and \xNN, which could quietly mangle a token in a header value.
  out="${out//\\n/$'\n'}"
  for ((i = 1; i <= CUSTOM_HEADER_MAX; i++)); do
    name="ANTHROPIC_CUSTOM_HEADERS_$i"
    # >&2 because this function's stdout IS the assembled header block: a warning
    # on stdout would be captured into a header value.
    strip_surrounding_quotes "$name" >&2
    val="${!name:-}"
    [ -n "$val" ] || continue
    # A gap (…_1 and _3 set, no _2) is usually a typo. Use every value we found
    # regardless — dropping one silently would be worse — but say something.
    [ "$i" -gt $((last + 1)) ] && noncontiguous=1
    last=$i
    out="${out:+$out$'\n'}${val//\\n/$'\n'}"
  done
  [ "$noncontiguous" = 1 ] && log "WARN: ANTHROPIC_CUSTOM_HEADERS_* indices skip a number; all of them are still being sent, but check for a typo." >&2
  printf '%s' "$out"
}

_custom_headers="$(build_custom_headers)"
if [ -n "$_custom_headers" ]; then
  # Validate each header separately: one bad line among several would otherwise
  # surface as a provider 4xx with no hint which header caused it. Header values
  # are credentials, so failures name the header but never the whole value.
  while IFS= read -r _h; do
    [ -n "$_h" ] || continue
    case "$_h" in
      *:*) ;;
      *) die "ANTHROPIC_CUSTOM_HEADERS entry '${_h%%[[:space:]]*}…' is not 'Name: value' (no ':'). Separate several headers with a literal \\n, or use ANTHROPIC_CUSTOM_HEADERS_1, _2, …" ;;
    esac
  done <<<"$_custom_headers"
  export ANTHROPIC_CUSTOM_HEADERS="$_custom_headers"
fi
unset _custom_headers _h

# --- Anthropic -> OpenAI translator (LiteLLM) -------------------------------
# Two providers serve models only over OpenAI's schemas, and Claude Code speaks
# nothing but the Anthropic Messages API. For those we run LiteLLM's proxy
# in-container as a translator, streaming and tool calls included. Tool calling
# is the whole job of a reviewer, which is why an off-the-shelf translator that
# already gets it right beats one of our own.
#
#   workersai  Cloudflare's Workers AI catalog (glm-5.2, the Kimi models, ...).
#              Cloudflare's REST API docs state plainly that its Anthropic-shaped
#              /ai/v1/messages endpoint does not serve @cf/ models, so it goes
#              out over /chat/completions. The full chain is Claude Code ->
#              LiteLLM -> shim -> Cloudflare; the shim is workersai-shim.py, and
#              start_shim below says why the extra hop exists.
#   openai     OpenAI's own API. Current models (gpt-6.1-sol) call tools only
#              over the Responses API, which is LiteLLM's default for the
#              `openai` provider, so it goes out over /responses.
#
# The proxy is a local implementation detail: it listens on loopback, and it is
# the only process that holds the upstream credential (see start_litellm).
LITELLM_PORT="${LITELLM_PORT:-4000}"
LITELLM_CONFIG="$HOME/litellm.yaml"
LITELLM_PID=""
SHIM_PORT="${SHIM_PORT:-4001}"
SHIM_BIN="${SHIM_BIN:-/usr/local/bin/workersai-shim.py}"
SHIM_PID=""

# Shut the translators down with us. Without this a `docker stop` (or any die
# below) would leave them running until the container is reaped.
stop_litellm() {
  [ -n "$LITELLM_PID" ] || return 0
  kill "$LITELLM_PID" 2>/dev/null || true
  LITELLM_PID=""
}
stop_shim() {
  [ -n "$SHIM_PID" ] || return 0
  kill "$SHIM_PID" 2>/dev/null || true
  SHIM_PID=""
}
# LiteLLM first: it is the one holding a client connection open, and shutting the
# thing behind it down first would turn a clean stop into a burst of 502s.
#
# This covers PRE-EXEC failures only. The exec at the end of this file replaces
# the process image, so the trap is gone by the time the supervisor runs; both
# children are inherited by it instead (see check_litellm, which also reaps
# them). Inside a container that is moot -- PID 1 exiting tears the namespace
# down -- but on a local ALLOW_UNHARDENED=1 run that exits via MAX_CYCLES, the
# two processes are left holding their ports.
trap 'stop_litellm; stop_shim' EXIT

# Write the proxy config. The upstream credential is referenced as
# os.environ/<key_var> so it is never written to disk; the file still gets mode
# 600, since the account id and model choice are nobody else's business either.
# Values are emitted through jq so a model id full of '@' and '/' (or an account
# id with something odd in it) can't break the YAML -- a JSON scalar is a valid
# YAML scalar.
write_litellm_config() {
  local path=$1 model=$2 api_base=$3 key_var=$4 api=$5
  ( umask 077; : >"$path" )
  {
    printf 'model_list:\n'
    printf '  - model_name: %s\n' "$(jq -rn --arg v "$model" '$v|@json')"
    printf '    litellm_params:\n'
    # openai/ prefix = "talk to an OpenAI-compatible endpoint at api_base",
    # which both OpenAI and Cloudflare's /ai/v1 surface are.
    printf '      model: %s\n' "$(jq -rn --arg v "openai/$model" '$v|@json')"
    printf '      api_base: %s\n' "$(jq -rn --arg v "$api_base" '$v|@json')"
    printf '      api_key: os.environ/%s\n' "$key_var"
    if [ -n "${EFFORT:-}" ]; then
      # On the chat route LiteLLM drops reasoning_effort for a model it doesn't
      # know, and on both routes it lowers xhigh and max to high unless the
      # entry says the model takes them (measured on 1.95.0). It has no entry
      # for @cf/ models or the gpt-6 family. What the model does with a level it
      # doesn't have is the provider's business.
      [ "$api" != chat ] || printf '      allowed_openai_params: ["reasoning_effort"]\n'
      printf '    model_info:\n'
      printf '      supports_reasoning: true\n'
      printf '      supports_xhigh_reasoning_effort: true\n'
      printf '      supports_max_reasoning_effort: true\n'
    fi
    printf 'general_settings:\n'
    # Without a master key the proxy would accept unauthenticated requests from
    # anything that can reach the port. Loopback-only makes that a small window,
    # but it costs nothing to close it.
    printf '  master_key: os.environ/LITELLM_MASTER_KEY\n'
    printf 'litellm_settings:\n'
    # Claude Code sends Anthropic-specific parameters that have no OpenAI
    # equivalent. Dropping them beats failing the request outright.
    printf '  drop_params: true\n'
    if [ "$api" = chat ]; then
      # REQUIRED for workersai, not a tuning knob. For the "openai" provider
      # LiteLLM translates an incoming /v1/messages request into the OpenAI
      # *Responses* API by default (`input`/`instructions`/`max_output_tokens`,
      # and flat `{type,name,parameters}` tools). Cloudflare's /ai/v1 surface
      # serves Responses only for a couple of models -- not glm-5.2 -- so every
      # request failed its schema union with a wall of "required properties at
      # '/' are 'messages'" and, once per tool, "required properties at
      # '/tools/N/function' are 'name'". This flag routes through
      # /chat/completions instead, which emits `messages` and nested
      # `{type: function, function: {name, ...}}` tools -- the shape Cloudflare
      # wants. PROVIDER=openai must NOT get it: gpt-6.1-sol accepts tools only
      # over Responses, and the flag is global, not per model.
      printf '  use_chat_completions_url_for_anthropic_messages: true\n'
    fi
  } >>"$path"
}

# Start the translator and block until it answers, or die. Starting it lazily on
# the first request is not an option: the first review pass would fail while it
# was still booting, and a review pass that fails is a session thrown away.
#
# The upstream credential reaches LiteLLM and nothing else. The caller takes it
# out of the environment before calling this (and before start_shim), and it is
# exported here only inside the subshell that execs the proxy. Left exported, it
# would be inherited by the supervisor this script execs into, and from there by
# every claude pass and every shell a pass spawns, so a prompt-injected review
# could print it. A determined one still can: the proxy runs as `reviewer`, which
# can read /proc/<pid>/environ. Closing that takes a second uid.
start_litellm() {
  local model=$1 api_base=$2 key_var=$3 key=$4 api=$5 waited=0
  [ -x "${LITELLM_BIN:-}" ] || die "PROVIDER=$PROVIDER needs the bundled LiteLLM translator at ${LITELLM_BIN:-<LITELLM_BIN unset>}, which is missing. Rebuild the image (the Dockerfile installs it)."
  # A per-container random key, so it can't be anything an operator has reused.
  export LITELLM_MASTER_KEY="sk-$(head -c 24 /dev/urandom | base64 | tr -d '/+=')"
  write_litellm_config "$LITELLM_CONFIG" "$model" "$api_base" "$key_var" "$api"
  # --host 127.0.0.1 is load-bearing: the proxy defaults to 0.0.0.0, and it is an
  # unauthenticated-by-default gateway holding an upstream token. Nothing outside
  # this container has any business reaching it.
  # --num_workers 1 because the loop reviews one PR at a time; the default is one
  # worker per CPU, which would waste memory and eat into --pids-limit.
  # LITELLM_DEBUG=1 logs the translated request/response bodies, which is the only
  # practical way to see what the translator actually put on the wire when a
  # provider rejects a request. It is off by default because those bodies include
  # the Authorization header, i.e. the upstream token.
  local debug_args=()
  if pr_truthy "${LITELLM_DEBUG:-}"; then
    debug_args=(--detailed_debug)
    log "WARN: LITELLM_DEBUG is on; $HOME/litellm.log will contain full request bodies INCLUDING CREDENTIALS. Turn it off for unattended runs."
  fi
  (
    export "$key_var=$key"
    exec "$LITELLM_BIN" --config "$LITELLM_CONFIG" \
      --host 127.0.0.1 --port "$LITELLM_PORT" --num_workers 1 \
      ${debug_args[@]+"${debug_args[@]}"}
  ) >"$HOME/litellm.log" 2>&1 &
  LITELLM_PID=$!
  log "Starting the LiteLLM translator on 127.0.0.1:$LITELLM_PORT (pid $LITELLM_PID)..."
  # /health/liveliness is the proxy's own unauthenticated liveness probe.
  while [ "$waited" -lt 120 ]; do
    if ! kill -0 "$LITELLM_PID" 2>/dev/null; then
      log "--- last 40 lines of the translator log ---"
      tail -n 40 "$HOME/litellm.log" || true
      die "the LiteLLM translator exited while starting up (log above)."
    fi
    if curl -fsS -o /dev/null "http://127.0.0.1:$LITELLM_PORT/health/liveliness" 2>/dev/null; then
      log "Translator ready."
      return 0
    fi
    sleep 1
    waited=$((waited + 1))
  done
  log "--- last 40 lines of the translator log ---"
  tail -n 40 "$HOME/litellm.log" || true
  die "the LiteLLM translator did not become ready within ${waited}s (log above)."
}

# Start the normalizer that sits between LiteLLM and Cloudflare.
#
# It exists for one thing LiteLLM cannot be configured out of: on an assistant
# message that carries only tool_calls, LiteLLM omits the `content` key entirely.
# That is legal OpenAI, and Cloudflare's glm-5.2 accepts it, but the Kimi models
# reject it outright:
#
#   Model execution failed (User Input Error):
#   Invalid value at messages[N].content: Invalid input
#
# Confirmed by sending Cloudflare two otherwise byte-identical bodies: without
# the key, 400; with `content: ""`, 200. Claude Code emits a tool-only assistant
# turn on every single tool call, so for those models it is not an edge case --
# essentially every review pass dies on the second turn.
#
# It has to be a separate hop because the defect is in LiteLLM's *output*, after
# the Anthropic->OpenAI translation, which its own proxy hooks run before and so
# cannot reach. Two provider prefixes that do normalize content were ruled out
# for doing much more than that: `deepseek/` drops the tool-role message from the
# conversation, and `mistral/` rewrites tool_choice "required" to "any".
#
# Unconditional for this provider rather than per-model: `content: ""` is valid
# OpenAI on its own terms, so there is one code path here, and it is the one that
# gets exercised. SHIM_NORMALIZE=0 takes the hop out if it ever proves otherwise.
start_shim() {
  local upstream=$1 waited=0
  [ -f "$SHIM_BIN" ] || die "PROVIDER=workersai needs the normalizer at $SHIM_BIN, which is missing. Rebuild the image (the Dockerfile installs it)."
  [ "$SHIM_PORT" != "$LITELLM_PORT" ] || die "SHIM_PORT and LITELLM_PORT are both $SHIM_PORT; they are two separate local listeners and need two separate ports."
  SHIM_UPSTREAM_URL="$upstream" SHIM_PORT="$SHIM_PORT" \
    python3 "$SHIM_BIN" >"$HOME/shim.log" 2>&1 &
  SHIM_PID=$!
  log "Starting the Workers AI normalizer on 127.0.0.1:$SHIM_PORT (pid $SHIM_PID)..."
  # Block until it answers: LiteLLM starts next and must not be handed requests
  # for a port nothing is listening on. A GET is the normalizer's own probe --
  # any HTTP answer at all proves the socket is up, hence no curl -f.
  while [ "$waited" -lt 30 ]; do
    if ! kill -0 "$SHIM_PID" 2>/dev/null; then
      log "--- last 20 lines of the normalizer log ---"
      tail -n 20 "$HOME/shim.log" || true
      die "the Workers AI normalizer exited while starting up (log above)."
    fi
    if curl -sS -o /dev/null "http://127.0.0.1:$SHIM_PORT/" 2>/dev/null; then
      log "Normalizer ready."
      return 0
    fi
    sleep 1
    waited=$((waited + 1))
  done
  log "--- last 20 lines of the normalizer log ---"
  tail -n 20 "$HOME/shim.log" || true
  die "the Workers AI normalizer did not become ready within ${waited}s (log above)."
}

# --- Backend selection (Claude Code -> model provider) ---------------------
# Claude only, through the model-tier pinning below; AGENT=codex has its own
# login and model and never reads PROVIDER. Left unindented to keep the block's
# history readable.
if [ "$AGENT" = claude ]; then
# Claude Code speaks the Anthropic API. PROVIDER picks where those requests go:
#   ollama     - Ollama Cloud's native Anthropic-compatible API (default).
#   anthropic  - Anthropic's own API.
#   custom     - any other Anthropic-compatible endpoint you point us at.
#   cloudflare - a Cloudflare AI Gateway fronting Anthropic, Bedrock, or Vertex
#                (GATEWAY_UPSTREAM picks which).
#   workersai  - a Cloudflare Workers AI model, through the bundled translator.
#   openai     - an OpenAI model, through the same translator.
# Whichever backend is chosen, we pin EVERY model tier to the single
# $REVIEW_MODEL. A non-Anthropic backend has no Opus/Sonnet/Haiku models, so if
# a subagent or alias requests an un-overridden tier, Claude Code errors out on
# an unknown model; mapping them all to $REVIEW_MODEL keeps any request valid.
# (On Anthropic this also guarantees one model does every bit of the work.)
PROVIDER="${PROVIDER:-ollama}"
# What we report the backend as once it's wired. PROVIDER=cloudflare refines this
# to name the upstream too, since that's the part that decides model ID shape.
PROVIDER_LABEL="$PROVIDER"

echo
echo
echo "Using provider: ${PROVIDER}"
echo
echo

# No *) arm: providers.validate (the --check --provider pre-flight above) has
# already refused an unknown PROVIDER and an unknown GATEWAY_UPSTREAM.
case "$PROVIDER" in
  ollama)
    # Ollama serves a native Anthropic-compatible API; auth MUST go through
    # ANTHROPIC_AUTH_TOKEN (a Bearer token), not ANTHROPIC_API_KEY.
    export ANTHROPIC_BASE_URL="${ANTHROPIC_BASE_URL:-https://ollama.com}"
    export ANTHROPIC_AUTH_TOKEN="$OLLAMA_API_KEY"
    export ANTHROPIC_API_KEY=""
    REVIEW_MODEL="${REVIEW_MODEL:-glm-5.2:cloud}"
    ;;
  anthropic)
    # Anthropic's own API, using its default endpoint (base URL left unset).
    # Credential resolution, in precedence order — we take the first available so
    # you don't have to paste an API key if `claude` already has a login:
    #   1. ANTHROPIC_API_KEY        - explicit console key (x-api-key).
    #   2. CLAUDE_CODE_OAUTH_TOKEN  - long-lived subscription token; mint one on
    #                                 the host with `claude setup-token`. This is
    #                                 the portable, cross-platform headless path.
    #   3. a mounted credentials file - the SAME creds `claude` uses outside the
    #                                 container. Mount the host's ~/.claude into
    #                                 the reviewer's home; mount it READ-WRITE so
    #                                 Claude Code can refresh the token (a :ro
    #                                 mount fails on refresh), and note a macOS
    #                                 host keeps these in the Keychain, not a file.
    # An EMPTY ANTHROPIC_API_KEY outranks the OAuth token in Claude Code's
    # precedence, so for paths 2/3 we `unset` (not blank) the header vars to make
    # sure nothing shadows the credential we actually want used.
    creds_file="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/.credentials.json"
    if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
      export ANTHROPIC_AUTH_TOKEN=""   # explicit key wins; drop any stray Bearer
      log "PROVIDER=anthropic: authenticating with ANTHROPIC_API_KEY."
    elif [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
      unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
      log "PROVIDER=anthropic: authenticating with CLAUDE_CODE_OAUTH_TOKEN."
    else
      # providers.validate refused the run unless this file is readable.
      unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
      log "PROVIDER=anthropic: authenticating with mounted credentials at $creds_file."
    fi
    REVIEW_MODEL="${REVIEW_MODEL:-claude-opus-4-8}"
    ;;
  custom)
    # Any other Anthropic-compatible endpoint. The caller supplies the URL and a
    # model the endpoint serves; there is no sensible default for either.
    export ANTHROPIC_BASE_URL
    # Accept whichever auth style the endpoint expects: ANTHROPIC_AUTH_TOKEN
    # sends "Authorization: Bearer" (most gateways/compatible services),
    # ANTHROPIC_API_KEY sends Anthropic's native "x-api-key". providers.validate
    # required one.
    if [ -n "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
      export ANTHROPIC_API_KEY=""
    else
      export ANTHROPIC_AUTH_TOKEN=""
    fi
    ;;
  cloudflare)
    # A Cloudflare AI Gateway (see the "Claude Code" page under AI Gateway ->
    # Integrations -> Coding agents). The gateway fronts one of three upstreams,
    # and Claude Code talks to each of them differently, so GATEWAY_UPSTREAM says
    # which: the Anthropic API, Amazon Bedrock, or Google Vertex AI.
    #
    # GATEWAY-ONLY, deliberately: the gateway holds the cloud credentials and
    # Claude Code skips its own AWS/GCP auth. This container has no AWS or GCP
    # credentials and mounts none, so there is no direct-to-Bedrock/Vertex path
    # to support. The CLAUDE_CODE_USE_* / CLAUDE_CODE_SKIP_*_AUTH switches are
    # therefore ours to set, not the operator's; providers.validate has already
    # refused anything in the environment that contradicts the upstream picked,
    # and an upstream other than these three.
    #
    # Optional, defaulting to anthropic: that arm is the one where GATEWAY_UPSTREAM
    # changes nothing (a gateway URL in ANTHROPIC_BASE_URL, an Anthropic key, no
    # switches to flip), so requiring it there is a question with only one sensible
    # answer. bedrock and vertex do have to be asked for by name — each reads a
    # different base-URL variable and sets switches that change the wire protocol.
    GATEWAY_UPSTREAM="${GATEWAY_UPSTREAM:-anthropic}"

    case "$GATEWAY_UPSTREAM" in
      anthropic)
        # The gateway's Anthropic endpoint speaks the plain Anthropic API, so this
        # is the ordinary base-URL-plus-credential shape — with one sharp edge.
        # Anthropic authenticates API keys via x-api-key ONLY; Authorization:
        # Bearer is accepted there just for OAuth subscription tokens. So unlike
        # PROVIDER=custom, the two auth styles are NOT interchangeable here: a
        # console key placed in ANTHROPIC_AUTH_TOKEN starts up fine, then every
        # request comes back {"type":"authentication_error","message":"x-api-key
        # header is required"} — which Claude Code reports as "Invalid API key",
        # pointing at the key's value rather than the variable it's sitting in.
        # Bearer stays permitted (an OAuth token is legitimate), but say so.
        export ANTHROPIC_BASE_URL
        if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
          export ANTHROPIC_AUTH_TOKEN=""
        else
          export ANTHROPIC_API_KEY=""
          log "WARN: GATEWAY_UPSTREAM=anthropic is authenticating with ANTHROPIC_AUTH_TOKEN (Authorization: Bearer). Anthropic accepts Bearer only for OAuth subscription tokens; a console API key MUST go in ANTHROPIC_API_KEY instead, or every request fails with 'x-api-key header is required' (surfaced as 'Invalid API key')."
        fi
        ;;
      bedrock)
        # In Bedrock mode the Anthropic-API vars are dead weight at best; drop them
        # so a leftover key can't muddy which endpoint is really in use.
        unset ANTHROPIC_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
        export ANTHROPIC_BEDROCK_BASE_URL
        export CLAUDE_CODE_USE_BEDROCK=1
        export CLAUDE_CODE_SKIP_BEDROCK_AUTH=1
        ;;
      vertex)
        unset ANTHROPIC_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN
        export ANTHROPIC_VERTEX_BASE_URL ANTHROPIC_VERTEX_PROJECT_ID CLOUD_ML_REGION
        export CLAUDE_CODE_USE_VERTEX=1
        export CLAUDE_CODE_SKIP_VERTEX_AUTH=1
        ;;
    esac
    PROVIDER_LABEL="cloudflare/$GATEWAY_UPSTREAM"
    ;;
  workersai)
    # A model from Cloudflare's Workers AI catalog, reached through the bundled
    # LiteLLM translator (see "Workers AI translator" above for why one is needed).
    # Only two things to configure, because the endpoint is derivable: the account
    # the models are billed to, and a token that can invoke them.
    # The token goes to the translator alone (see start_litellm). Out of the
    # environment before start_shim too: the normalizer forwards the
    # Authorization header LiteLLM sends and has no use for the token itself.
    workersai_token="$CLOUDFLARE_API_TOKEN"
    unset CLOUDFLARE_API_TOKEN
    # glm-5.2 is the same model the default ollama provider uses, so the reviewer
    # behaves the same way on either backend. Other options in the catalog:
    # @cf/moonshotai/kimi-k2.7-code, @cf/moonshotai/kimi-k2.6, @cf/zai-org/glm-4.7-flash.
    REVIEW_MODEL="${REVIEW_MODEL:-@cf/zai-org/glm-5.2}"
    # Cloudflare's OpenAI-compatible surface. LiteLLM appends /chat/completions.
    workersai_base="https://api.cloudflare.com/client/v4/accounts/$CLOUDFLARE_ACCOUNT_ID/ai/v1"
    # Normalizer in front of Cloudflare (see start_shim), then LiteLLM in front of
    # that. Started innermost-first so each one is already answering before the
    # thing that talks to it comes up. SHIM_NORMALIZE=0 collapses the chain back to
    # LiteLLM talking to Cloudflare directly.
    if pr_truthy "${SHIM_NORMALIZE:-1}"; then
      start_shim "$workersai_base"
      workersai_upstream="http://127.0.0.1:$SHIM_PORT"
    else
      log "WARN: SHIM_NORMALIZE is off; models that require an explicit assistant content field (the Kimi models) will fail."
      workersai_upstream="$workersai_base"
    fi
    start_litellm "$REVIEW_MODEL" "$workersai_upstream" \
      CLOUDFLARE_API_TOKEN "$workersai_token" chat
    unset workersai_base workersai_upstream workersai_token
    # Point Claude Code at the translator, not at Cloudflare. Auth is the
    # translator's own per-container key; the Cloudflare token stays behind it, so
    # a prompt-injected review can't read a credential out of Claude Code's env.
    export ANTHROPIC_BASE_URL="http://127.0.0.1:$LITELLM_PORT"
    export ANTHROPIC_AUTH_TOKEN="$LITELLM_MASTER_KEY"
    export ANTHROPIC_API_KEY=""
    PROVIDER_LABEL="workersai (via the bundled LiteLLM translator)"
    ;;
  openai)
    # An OpenAI model, through the same translator as workersai, with no
    # normalizer behind it: OpenAI accepts the content-less assistant message
    # that the Kimi models reject. The translator talks to OpenAI over the
    # Responses API (see write_litellm_config for why that is the default here
    # and switched off for workersai).
    REVIEW_MODEL="${REVIEW_MODEL:-gpt-6.1-sol}"
    openai_key="$OPENAI_API_KEY"
    unset OPENAI_API_KEY
    start_litellm "$REVIEW_MODEL" "https://api.openai.com/v1" \
      OPENAI_API_KEY "$openai_key" responses
    unset openai_key
    # As for workersai: Claude Code authenticates to the translator with its
    # per-container key, and the OpenAI key stays behind it.
    export ANTHROPIC_BASE_URL="http://127.0.0.1:$LITELLM_PORT"
    export ANTHROPIC_AUTH_TOKEN="$LITELLM_MASTER_KEY"
    export ANTHROPIC_API_KEY=""
    PROVIDER_LABEL="openai (via the bundled LiteLLM translator)"
    ;;
esac

# Pin every model tier to the one review model (see the note above).
export ANTHROPIC_MODEL="$REVIEW_MODEL"
export ANTHROPIC_DEFAULT_FABLE_MODEL="$REVIEW_MODEL"
export ANTHROPIC_DEFAULT_OPUS_MODEL="$REVIEW_MODEL"
export ANTHROPIC_DEFAULT_SONNET_MODEL="$REVIEW_MODEL"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="$REVIEW_MODEL"
# Deprecated alias for the small/fast model; set too for older code paths.
export ANTHROPIC_SMALL_FAST_MODEL="$REVIEW_MODEL"
# Outranks the --effort flag a pass gets (measured), so EFFORT has to be alone.
[ -z "${EFFORT:-}" ] || unset CLAUDE_CODE_EFFORT_LEVEL
fi  # AGENT = claude

# --- Optional kindex knowledge graph ----------------------------------------
# claudebox.sh mounts the data dir kindex resolves for the reviewed repo at
# $KINDEX_SRC, read-only. It is never opened in place: the supervisor copies it
# to $KINDEX_DATA_DIR and refreshes the copy between cycles (reviewer/
# graph_snapshot.py), and kin-mcp serves the copy. The container has one kindex
# profile, `claudebox`, whatever the host's was called; the snapshot restamps
# its copy to match, and KIN_PROFILE in the server's env outranks the
# `profile:` key a reviewed repo's tracked .kin/config may carry.
#
# KINDEX_ENABLED is ours alone: unset first, so an env-file value cannot make
# the prompts promise tools nobody wired.
KINDEX_SRC="${KINDEX_SRC:-/kindex-src}"
KINDEX_MCP_BIN="${KINDEX_MCP_BIN:-/opt/kindex/bin/kin-mcp}"
KINDEX_DATA_DIR="$HOME/kindex"
unset KINDEX_ENABLED
if [ -f "$KINDEX_SRC/kindex.db" ]; then
  KINDEX_ENABLED=1
  mkdir -p "$HOME/.config/kindex"
  # JSON is YAML; jq quotes the path.
  jq -n --arg d "$KINDEX_DATA_DIR" \
    '{profiles: {claudebox: {data_dir: $d}}, default_profile: "claudebox"}' \
    >"$HOME/.config/kindex/kin.yaml"
fi

# --- MCP servers -----------------------------------------------------------
# We generate the config; the supervisor builds the flags. It passes
# --strict-mcp-config ALWAYS, and adds --mcp-config only when this file exists
# -- which is why the stale one is removed first, so a run without a Linear key
# cannot inherit the previous run's servers. Strict mode is load-bearing: the
# reviewed repo is untrusted input, and without it a repo shipping its own
# .mcp.json could get MCP servers of its choosing loaded into a
# --dangerously-skip-permissions session.
MCP_CONFIG_FILE="$HOME/mcp.json"
rm -f "$MCP_CONFIG_FILE"
CODEX_MCP_KEYS="$HOME/codex-mcp"
DSH_MCP_FILE="$HOME/dsh-mcp.patch.yml"
rm -f "$DSH_MCP_FILE"
if [ "$AGENT" = codex ]; then
  mcp_rc=0
  write_codex_mcp_keys "$CODEX_MCP_KEYS" || mcp_rc=$?
  if [ "$mcp_rc" = 0 ]; then
    export CODEX_MCP_DIR="$CODEX_MCP_KEYS"
    if [ -n "${linear_api_key:-}" ]; then
      export LINEAR_ENABLED=1
      log "Linear MCP enabled (expects a READ-ONLY Linear API key)."
    fi
    [ "${KINDEX_ENABLED:-}" != 1 ] || log "kindex MCP enabled (a read-only snapshot of $KINDEX_SRC; read tools only)."
    if [ "${KINDEX_ENABLED:-}" = 1 ] && [ -n "$voyage_api_key" ]; then
      log "kindex vector search enabled (VOYAGE_API_KEY set): reviewer search queries are sent to Voyage AI to be embedded."
    fi
  elif [ "$mcp_rc" = 2 ]; then
    # Same degrade as a failed mcp.json write: a half-written directory goes,
    # and the prompts must not promise servers that are not there.
    rm -rf "$CODEX_MCP_KEYS"
    unset KINDEX_ENABLED LINEAR_ENABLED
    log "WARN: could not write $CODEX_MCP_KEYS; kindex and Linear are off for this run."
  fi
  unset linear_api_key mcp_rc
elif [ "$AGENT" = dsh ]; then
  if write_dsh_mcp_patch "$DSH_MCP_FILE"; then
    export DSH_MCP_PATCH="$DSH_MCP_FILE"
    if [ -n "$linear_api_key" ]; then
      export LINEAR_ENABLED=1
      log "Linear MCP enabled (expects a READ-ONLY Linear API key)."
    fi
    [ "${KINDEX_ENABLED:-}" != 1 ] || log "kindex MCP enabled (a read-only snapshot of $KINDEX_SRC; read tools only)."
    if [ "${KINDEX_ENABLED:-}" = 1 ] && [ -n "$voyage_api_key" ]; then
      log "kindex vector search enabled (VOYAGE_API_KEY set): reviewer search queries are sent to Voyage AI to be embedded."
    fi
  else
    # Nothing to write, or a write that failed partway. Either way no file,
    # and the prompts must not promise servers that are not there.
    if [ -n "$linear_api_key" ] || [ "${KINDEX_ENABLED:-}" = 1 ]; then
      log "WARN: could not write $DSH_MCP_FILE; kindex and Linear are off for this run."
    fi
    rm -f "$DSH_MCP_FILE"
    unset KINDEX_ENABLED
  fi
  unset linear_api_key
elif write_mcp_config "$MCP_CONFIG_FILE"; then
  [ -z "${LINEAR_API_KEY:-}" ] || log "Linear MCP enabled (expects a READ-ONLY Linear API key)."
  [ "${KINDEX_ENABLED:-}" != 1 ] || log "kindex MCP enabled (a read-only snapshot of $KINDEX_SRC; read tools only)."
  if [ "${KINDEX_ENABLED:-}" = 1 ] && [ -n "$voyage_api_key" ]; then
    log "kindex vector search enabled (VOYAGE_API_KEY set): reviewer search queries are sent to Voyage AI to be embedded."
  fi
else
  # A write that created the file and then failed partway (jq killed, the disk
  # full after the open) would otherwise hand claude truncated JSON on every
  # pass, because the supervisor keys the flag off the file existing. Deleting
  # it degrades that to "no MCP servers", which is what the shell did when it
  # keyed the flag off the write succeeding. kindex goes with it, or the prompt
  # would promise a server that is not there.
  rm -f "$MCP_CONFIG_FILE"
  unset KINDEX_ENABLED
fi
# kin-mcp now has VOYAGE_API_KEY in its own env in mcp.json, and nothing else
# ever had it (see where it was unset, at the top). That keeps it out of an
# `env` a pass might paste into a comment; it does not hide it from a
# determined pass, which runs as the same user that can read mcp.json, the same
# exposure LINEAR_API_KEY has.
if [ -n "$voyage_api_key" ] && [ "${KINDEX_ENABLED:-}" != 1 ]; then
  log "VOYAGE_API_KEY is set but kindex is not enabled; ignoring it."
fi
unset voyage_api_key

# --- Prepare a writable working copy ---------------------------------------
# We make a cheap LOCAL clone of whatever seed is mounted: git copies the local
# object store rather than pulling over the network. --no-hardlinks is required
# because a bind mount is a different device than the container fs, so
# hardlinking (git clone --local's default) fails with "Invalid cross-device
# link". The clone is our own writable repo; the mount is never touched -- and
# is never read again after this point, which is why the launcher now mounts
# only the object store at $REPO_PATH/.git (see its --repo help). If no usable
# seed is mounted, fall back to a network clone.

# A clone made by an earlier run of this container survives a restart with its
# .git read-only, because the supervisor locks it (lock_git_dir) and nothing
# unlocks it on the way down. `git remote set-url` below writes .git/config
# through .git/config.lock, so without this the second boot dies under set -e
# and `--restart unless-stopped` turns that into a silent crash loop.
#
# Deliberately narrow: .git itself, not the .git/refs subtree the supervisor
# also locks. This line exists to serve the one write below it, and that write
# needs .git alone. Repairing the rest here would put a second copy of the
# repair in the one file the bash suites cannot exercise, since they stub git --
# so the supervisor repairs the whole subtree itself, unconditionally, before it
# records any mode. See the unlock_git_dir call at the top of its main().
#
# No `|| true` on the chmod, deliberately: a chmod we cannot perform means the
# clone is unwritable, and dying here says so where dying four lines down at
# `git remote set-url` says "could not lock config file". The `[ -d ]` guard is
# not the last command of the AND-list, so a first boot with no clone yet does
# not trip errexit.
[ -d "$WORK_REPO/.git" ] && chmod u+w "$WORK_REPO/.git"

git config --global --add safe.directory "$REPO_PATH/.git"
git config --global --add safe.directory "$REPO_PATH"
mkdir -p "$WORK_DIR"
if [ ! -d "$WORK_REPO/.git" ]; then
  # The object store first, which is all the launcher mounts and is also where
  # a whole-repo mount keeps it, so both mount styles land here. $REPO_PATH
  # itself is the fallback for a bare repo mounted directly.
  seed=""
  for candidate in "$REPO_PATH/.git" "$REPO_PATH"; do
    if git -C "$candidate" rev-parse --git-dir >/dev/null 2>&1; then seed="$candidate"; break; fi
  done
  if [ -n "$seed" ]; then
    log "Local-cloning seed repo from $seed (no network) -> $WORK_REPO"
    git clone --local --no-hardlinks "$seed" "$WORK_REPO"
  else
    log "No usable git repo at $REPO_PATH; cloning $GITHUB_REPOSITORY over the network"
    gh repo clone "$GITHUB_REPOSITORY" "$WORK_REPO"
  fi
fi

# Make sure 'origin' points at GitHub (the seed copy may have a local/other
# remote) so both git fetch and gh resolve to the right repository.
git -C "$WORK_REPO" remote set-url origin "https://github.com/${GITHUB_REPOSITORY}.git" \
  || git -C "$WORK_REPO" remote add origin "https://github.com/${GITHUB_REPOSITORY}.git"

# --- Hand off to the supervisor --------------------------------------------
# Everything above produced an environment or a filesystem state, which is what
# shell is for. Everything below the exec is a stateful supervisor with
# structured per-task results, which is what Python is for. Env is the ONLY
# thing that crosses this line: no JSON handoff file, no serialized arrays.
#
# exec, not a child process: any LiteLLM/shim children started above are
# inherited by the supervisor rather than orphaned, and it reaps them itself
# (see check_litellm). Everything else a pass orphans is reaped by the init
# claudebox.sh's --init puts at PID 1. Without --init the supervisor is PID 1,
# those orphans stay zombies holding --pids-limit slots, and `docker stop` is a
# no-op followed by the SIGKILL ten seconds later, since the kernel drops a
# default-disposition signal sent to PID 1 and the supervisor installs no
# SIGTERM handler. A handler that ends the in-flight pass is deferred.
export WORK_REPO
export REVIEW_MODEL
export MCP_CONFIG_FILE
if [ "${KINDEX_ENABLED:-}" = 1 ]; then
  export KINDEX_ENABLED KINDEX_SRC KINDEX_DATA_DIR KINDEX_MCP_BIN
fi
export LITELLM_PID="${LITELLM_PID:-}"
export SHIM_PID="${SHIM_PID:-}"
# Exported even though Python defaults them identically, so the value this
# script validated and logged is the value the supervisor uses. Two defaults in
# two languages is how the two drift.
export REVIEW_INTERVAL_SECONDS
export LIMIT_BACKOFF_SECONDS
export MAX_PASSES_PER_SESSION

log "Reviewer ready. repo=$GITHUB_REPOSITORY provider=$PROVIDER_LABEL model=$REVIEW_MODEL${EFFORT:+ effort=$EFFORT} interval=${REVIEW_INTERVAL_SECONDS}s"
exec python3 "$SUPERVISOR_MAIN"
