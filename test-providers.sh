#!/usr/bin/env bash
#
# Provider-selection tests for entrypoint.sh. No Docker, no network, no real
# provider: this stubs gh/git/claude onto PATH, runs the entrypoint far enough to
# wire the backend and start one review pass, and then checks what it did — the
# error it refused to start with, or the exact environment it handed `claude`.
#
#   ./test-providers.sh          # run everything
#   ./test-providers.sh vertex   # only cases whose label matches 'vertex'
#
# Scope is deliberately narrow: the "Backend selection" block and the model-tier
# pinning after it. Everything downstream (the real clone, gh, an actual model
# call) is stubbed out, so a green run says the env wiring is right — not that
# any provider accepts it. Test a new provider live with `claudebox.sh test`
# before trusting it unattended.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENTRYPOINT="$SCRIPT_DIR/entrypoint.sh"
FILTER="${1:-}"

# --- A bash that can run the entrypoint ------------------------------------
# entrypoint.sh uses `declare -A`, so it needs bash 4+. macOS ships bash 3.2 as
# /bin/bash, which is fine for this test script itself but can't run the thing
# under test; look for a newer one.
BASH_BIN=""
for candidate in "${BASH:-}" "$(command -v bash || true)" /opt/homebrew/bin/bash /usr/local/bin/bash /bin/bash; do
  [ -n "$candidate" ] && [ -x "$candidate" ] || continue
  if [ "$("$candidate" -c 'echo ${BASH_VERSINFO[0]}')" -ge 4 ] 2>/dev/null; then
    BASH_BIN="$candidate"; break
  fi
done
[ -n "$BASH_BIN" ] || { printf 'ERROR: no bash 4+ found; entrypoint.sh needs one (macOS /bin/bash is 3.2 — `brew install bash`).\n' >&2; exit 1; }

# The stubs below run under `env -i`, which is exactly what stops the python3
# stub from finding a real interpreter on its own. Resolve it here, while a
# normal PATH is still in scope, and pass it through explicitly.
REAL_PYTHON3="$(command -v python3 || true)"
[ -n "$REAL_PYTHON3" ] || { printf 'ERROR: python3 is required (the review supervisor is Python).\n' >&2; exit 1; }

# INTERRUPT_PROBE is the work directory to use when the interrupt case at the
# end runs this script again. Passed in, because macOS's mktemp ignores TMPDIR
# and the case has to find the pids the probe records.
WORK="${INTERRUPT_PROBE:-$(mktemp -d)}"
# The process group of the run in progress, if any. Emptied by stop_run.
RUN_PID=""
stop_run() {
  [ -n "$RUN_PID" ] || return 0
  kill -9 -- "-$RUN_PID" 2>/dev/null
  RUN_PID=""
}
# The nested suite the interrupt case starts, if it is running. SIGTERM lets its
# own trap end its run, which is in a process group this script can't see. Bash
# starts it with SIGINT ignored, so Ctrl-C alone would leave it going.
PROBE_PID=""
stop_probe() {
  [ -n "$PROBE_PID" ] || return 0
  kill -TERM "$PROBE_PID" 2>/dev/null
  wait "$PROBE_PID" 2>/dev/null
  PROBE_PID=""
}
trap 'stop_probe; stop_run; rm -rf "$WORK"' EXIT
BIN="$WORK/bin"; mkdir -p "$BIN"

# gh answers PR label queries (mode routing reads them) and otherwise only needs
# to succeed. Every case here leaves its PR unlabeled, so every case is code mode.
# The change gate adds a second question: stage one now also asks for the head
# commit and the last-updated stamp, and a PR whose stamp moved gets a stage-two
# lookup for its comments. This suite runs one cycle, so every PR is a first
# sighting and the gate is open regardless of what stage two answers -- deleting
# this stub's `api` arm still leaves all 75 cases green. It exists so the call
# has somewhere to land, not to prove its answer is read correctly; that
# coverage is test-personas.sh's "gate: a PR that has not moved is reviewed
# once, not again" (around line 1142), which runs a second cycle against a
# frozen PR and can tell a real stage-two failure from one the gate never
# reached.
cat >"$BIN/gh" <<'STUB'
#!/bin/sh
# AGENT=dsh stores the token in gh's own config: record how, since the token
# must arrive on stdin with GH_TOKEN out of the way, or gh refuses to save it.
if [ "$1" = "auth" ] && [ "$2" = "login" ]; then
  printf '%s stdin=%s gh_token=%s' "$*" "$(cat)" "${GH_TOKEN-<unset>}" >"$HOME/gh-login"
  exit 0
fi
# Stage two's inline-comment call. First, so it cannot fall through below.
if [ "$1" = "api" ]; then printf '[]\n'; exit 0; fi
if [ "$1" = "pr" ] && [ "$2" = "view" ]; then
  n="$3"
  # Stage two asks for comments and reviews; stage one asks for labels and the
  # head. Dispatch on the --json field list, which is the last argument.
  for a in "$@"; do last="$a"; done
  case "$last" in
    *comments*) printf '{"comments":[],"reviews":[]}\n'; exit 0 ;;
  esac
  # The fixed 2020 stamp is deliberate: it is far older than any settle window,
  # so no case here ever waits for a change to settle.
  printf '{"number":%s,"labels":[],"headRefOid":"abc123","updatedAt":"2020-01-01T00:00:00Z"}\n' "$n"
  exit 0
fi
# `gh repo clone REPO DEST` is the seed-less fallback; like git clone above it
# must leave a working clone behind, .git included -- the supervisor refuses to
# start when it cannot lock one.
if [ "$1" = "repo" ] && [ "$2" = "clone" ]; then mkdir -p "$4/.git"; fi
exit 0
STUB
# git succeeds at everything except the one probe whose ANSWER the entrypoint
# branches on: `git -C DIR rev-parse --git-dir` is how the clone block decides
# which mounted seed to use, so answer it honestly (does DIR exist?) and let
# seed selection be asserted. `git clone` stays a no-op: nothing downstream
# looks at the clone it would have made.
cat >"$BIN/git" <<'STUB'
#!/bin/sh
if [ "$1" = "-C" ] && [ "$3" = "rev-parse" ]; then
  [ -d "$2" ] || exit 1
fi
# A real clone creates its destination and puts a .git in it, and the loop cd's
# into it. The .git is not decoration: the supervisor locks it before the first
# pass and refuses to run concurrent personas against a clone it cannot lock.
if [ "$1" = "clone" ]; then for a in "$@"; do dest="$a"; done; mkdir -p "$dest/.git"; fi
exit 0
STUB
# One cycle per case, asked for directly: MAX_CYCLES=1 in the baseline below
# tells the supervisor to exit after the first pass. The loop's own interval is
# time.sleep() inside Python, so the old trick of a failing `sleep` stub ending
# the run through the entrypoint's `set -e` has nothing left to hook. sleep is
# still stubbed as a no-op because the entrypoint polls with it while waiting
# for the translator, and a failing sleep there would kill the run.
printf '#!/bin/sh\nexit 0\n' >"$BIN/sleep"

# PROVIDER=workersai starts the bundled LiteLLM translator and blocks until it
# answers its liveness probe. Both halves are stubbed: `litellm` just has to stay
# alive so the entrypoint's kill -0 check passes (`tail -f`, since the `sleep`
# stub above returns at once and would leave nothing running), and `curl`
# reports it ready on the first poll so the readiness wait returns immediately.
# It also records whether it inherited VOYAGE_API_KEY, which belongs to kin-mcp
# alone and must be gone from the environment before either helper starts, and
# which upstream credentials it was handed: the translator is the one process
# that is supposed to hold them. Both helper stubs also note their pid, so a
# case can check that neither outlives its run.
printf '#!/bin/sh\nprintf "%%s voyage=%%s cf=%%s openai=%%s" "$*" "${VOYAGE_API_KEY-<unset>}" "${CLOUDFLARE_API_TOKEN-<unset>}" "${OPENAI_API_KEY-<unset>}" >"$HOME/litellm-argv"\necho $$ >>"$HOME/helper-pids"\nexec tail -f /dev/null\n' >"$BIN/litellm"
printf '#!/bin/sh\nexit 0\n' >"$BIN/curl"

# python3 has two callers now, and only one of them may be stubbed. The
# normalizer between the translator and Cloudflare is launched as
# `python3 <script>`: record how it was invoked and stay alive so the
# entrypoint's kill -0 check passes, which keeps the suite from binding a real
# port and from caring whether one is already in use (the script's own behaviour
# is not what these cases test — they test that the chain is wired and ordered
# correctly, and that the credential-bearing hop stays on loopback). The review
# supervisor is the other caller, and it is REAL: the entrypoint ends in
# `exec python3 .../reviewer/review_loop.py`, so a blanket stub would swallow
# the loop and hang the suite forever on a `tail -f` that never ends. Dispatch
# on the script, remapping the supervisor's baked-in image path to this
# checkout, and hand anything else to the real interpreter.
cat >"$BIN/python3" <<'STUB'
#!/bin/sh
case "$1" in
  *workersai-shim.py)
    printf '%s upstream=%s port=%s voyage=%s cf=%s' "$*" "$SHIM_UPSTREAM_URL" "$SHIM_PORT" "${VOYAGE_API_KEY-<unset>}" "${CLOUDFLARE_API_TOKEN-<unset>}" >"$HOME/shim-argv"
    echo $$ >>"$HOME/helper-pids"
    exec tail -f /dev/null ;;
  */reviewer/review_loop.py)
    shift; exec "$REAL_PYTHON3" "$REVIEWER_MAIN" "$@" ;;
  *)
    exec "$REAL_PYTHON3" "$@" ;;
esac
STUB

# The `claude` stub is the probe: it records the environment the entrypoint built
# and the argv it was called with. The entrypoint sends claude's stderr to a temp
# file it then discards, so the dump goes to a file of our own instead.
cat >"$BIN/claude" <<'STUB'
#!/usr/bin/env bash
{
  echo "ARGV $*"
  for v in ANTHROPIC_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN \
           ANTHROPIC_CUSTOM_HEADERS ANTHROPIC_BEDROCK_BASE_URL \
           ANTHROPIC_VERTEX_BASE_URL ANTHROPIC_VERTEX_PROJECT_ID \
           CLOUD_ML_REGION CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX \
           CLAUDE_CODE_SKIP_BEDROCK_AUTH CLAUDE_CODE_SKIP_VERTEX_AUTH \
           ANTHROPIC_MODEL ANTHROPIC_DEFAULT_FABLE_MODEL \
           ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL \
           ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_SMALL_FAST_MODEL \
           VOYAGE_API_KEY CLOUDFLARE_API_TOKEN OPENAI_API_KEY CLAUDE_CODE_EFFORT_LEVEL; do
    # Escape newlines back to a literal \n: ANTHROPIC_CUSTOM_HEADERS is genuinely
    # multi-line, and one dump line per variable keeps the assertions greppable.
    # Backslashes are escaped FIRST, so a real newline (dumped as \n) can't be
    # confused with a literal backslash-n that was never translated (dumped \\n).
    if [ -n "${!v+set}" ]; then
      val="${!v}"; val="${val//\\/\\\\}"; echo "ENV $v=${val//$'\n'/\\n}"
    else echo "ENV $v=<unset>"; fi
  done
  # The generated translator config, so its YAML quoting can be asserted.
  if [ -f "$HOME/litellm.yaml" ]; then sed 's/^/CFG /' "$HOME/litellm.yaml"; fi
  # And the argv the translator was launched with — --host 127.0.0.1 is a
  # security boundary, not a preference, so it gets asserted.
  if [ -f "$HOME/litellm-argv" ]; then echo "PROXY $(cat "$HOME/litellm-argv")"; fi
  # Likewise for the normalizer behind it: which upstream it was pointed at, and
  # on which port, is the whole wiring of the chain.
  if [ -f "$HOME/shim-argv" ]; then echo "SHIM $(cat "$HOME/shim-argv")"; fi
  # The generated MCP config and the container's kindex profile, one compact
  # line each, so a case can assert what servers were wired and how.
  if [ -f "$HOME/mcp.json" ]; then echo "MCP $(jq -c . "$HOME/mcp.json")"; fi
  if [ -f "$HOME/.config/kindex/kin.yaml" ]; then echo "KINY $(jq -c . "$HOME/.config/kindex/kin.yaml")"; fi
} >"$HOME/dump"
exit 42
STUB
# The AGENT=dsh probe, the dsh counterpart of the claude stub above: its argv,
# the environment it was handed, the pass patch it was given (the second
# --patch, which dsh_pass.py deletes once the pass is over, so it is read here),
# the MCP patch the entrypoint wrote, and how gh was signed in.
cat >"$BIN/dsh" <<'STUB'
#!/usr/bin/env bash
{
  echo "ARGV $*"
  for v in OLLAMA_API_KEY DSH_HOME DSH_TELEMETRY_DISABLED DSH_TELEMETRY_MODE \
           DSH_PERMISSION_MODE DSH_MCP_PATCH LINEAR_API_KEY LINEAR_ENABLED \
           VOYAGE_API_KEY ANTHROPIC_BASE_URL ANTHROPIC_MODEL GH_TOKEN; do
    if [ -n "${!v+set}" ]; then echo "ENV $v=${!v}"; else echo "ENV $v=<unset>"; fi
  done
  patches=(); prev=""
  for a in "$@"; do [ "$prev" = --patch ] && patches+=("$a"); prev="$a"; done
  echo "PASSPATCH $(jq -c . "${patches[1]}")"
  if [ -f "$HOME/dsh-mcp.patch.yml" ]; then echo "DSHMCP $(jq -c . "$HOME/dsh-mcp.patch.yml")"; fi
  if [ -f "$HOME/gh-login" ]; then echo "GHLOGIN $(cat "$HOME/gh-login")"; fi
  if [ -d "$DSH_HOME" ]; then echo "DSHHOME $(ls -A "$DSH_HOME" | tr '\n' ' ')"; fi
} >"$HOME/dump"
exit 42
STUB
chmod +x "$BIN"/*

# A kindex-shaped store for the kindex cases, outside $HOME because each run
# wipes $HOME. KINDEX_PYTHON stands in for the image's kindex, which the
# supervisor runs once to open each snapshot: one that accepts it, one that
# refuses it the way a too-new schema would.
KSRC="$WORK/kindex-src"; mkdir -p "$KSRC"
"$REAL_PYTHON3" -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)'); c.commit()" "$KSRC/kindex.db"
printf '#!/bin/sh\nexit 0\n' >"$BIN/kindex-python"
printf '#!/bin/sh\necho "SchemaMigrationPending: schema 16 is newer than 15" >&2\nexit 1\n' >"$BIN/kindex-python-refuses"
chmod +x "$BIN/kindex-python" "$BIN/kindex-python-refuses"
KINDEX_ON=(KINDEX_SRC="$KSRC" KINDEX_PYTHON="$BIN/kindex-python" KINDEX_MCP_BIN=/opt/kindex/bin/kin-mcp)

PASS=0; FAIL=0; SKIP=0
FAILED_LABELS=""

# A run that never ends is a suite that never ends. MAX_CYCLES is the only thing
# that stops the supervisor now, and a *missing* one means "loop forever": an
# unparsable value is a hard ConfigError, but a baseline that lost the variable
# entirely would hang here instead of failing. Kill anything still alive after
# two minutes and note it in the captured output, so the case fails on its own
# assertions with the reason visible rather than stalling the run.
watchdog_wait() {
  local pid="$1" i=0
  while kill -0 "$pid" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 1200 ]; then
      kill -9 "$pid" 2>/dev/null
      printf 'WATCHDOG: run exceeded 120s and was killed\n' >>"$OUT"
      break
    fi
    sleep 0.1
  done
  wait "$pid" 2>/dev/null
}

# Run the entrypoint once. $1 = label, rest = VAR=VALUE for its environment.
# Leaves the log in $OUT and the claude-stub dump in $DUMP (absent if the
# entrypoint died before starting a pass).
run_entrypoint() {
  local label="$1"; shift
  HOME_DIR="$WORK/home"; OUT="$WORK/out"; DUMP="$HOME_DIR/dump"
  # A pre-made working clone short-circuits the "Prepare a writable working
  # copy" block, which is what every case except the seed-selection ones wants:
  # they are about the provider wiring downstream of it. PRESEED_WORK=0 leaves
  # it out so the clone block actually runs and its choice can be asserted.
  # $HOME/seed stands in for the /repo mount point, with its object store at
  # $HOME/seed/.git -- where the launcher's .git-only mount lands and where a
  # whole-repo mount keeps it too. $HOME/bare stands in for a bare repo mounted
  # at the mount point directly, which has no .git under it.
  rm -rf "$HOME_DIR"; mkdir -p "$HOME_DIR/seed/.git" "$HOME_DIR/bare"
  [ "${PRESEED_WORK:-1}" = 0 ] || mkdir -p "$HOME_DIR/work/repo/.git"
  # PRESEED_DSH=1 leaves a patch layer in DSH_HOME, as a previous container
  # life's pass could have, for the case that asserts it is gone.
  if [ "${PRESEED_DSH:-0}" = 1 ]; then
    mkdir -p "$HOME_DIR/.dsh"; printf '[]\n' >"$HOME_DIR/.dsh/cordis.patch.yml"
  fi
  # env -i so nothing from the caller's shell leaks in and quietly satisfies a
  # variable the case means to leave unset. Case-supplied vars come last, so a
  # case can override any default below (LITELLM_BIN, to test an image missing
  # the translator).
  # PERSONAS is pinned to a single persona so each case still produces exactly
  # ONE `claude` invocation: the stub below overwrites its dump per call, and
  # what this suite asserts (credentials, endpoints, model tiers) is identical
  # for every persona. Multi-persona behaviour lives in test-personas.sh, which
  # captures per invocation. KINDEX_SRC names a path that never exists, so a
  # host with a store at the default /kindex-src cannot switch kindex on for
  # a case that did not ask for it; the kindex cases pass their own.
  #
  # `set -m` puts the run in a process group of its own, so stop_run can end
  # everything it started. The entrypoint cannot do that itself: it finishes in
  # an exec, which drops the EXIT trap that stops the translator and the
  # normalizer. In the container they die with PID 1. Here they were left
  # running, two for every case that uses the translator. stdin is /dev/null
  # because a background group that reads the terminal is stopped, not refused.
  set -m
  env -i PATH="$BIN:$PATH" HOME="$HOME_DIR" \
    ALLOW_UNHARDENED=1 \
    GITHUB_TOKEN=x GITHUB_REPOSITORY=owner/repo PR_IDS=1 \
    REPO_PATH="$HOME_DIR/seed" REVIEW_INTERVAL_SECONDS=1 MAX_CYCLES=1 \
    LITELLM_BIN="$BIN/litellm" SHIM_BIN="$SCRIPT_DIR/workersai-shim.py" \
    REAL_PYTHON3="$REAL_PYTHON3" REVIEWER_MAIN="$SCRIPT_DIR/reviewer/review_loop.py" \
    PERSONA_DIR="$SCRIPT_DIR/personas" PERSONAS=red_team \
    KINDEX_SRC="$HOME_DIR/nonexistent" \
    "$@" "$BASH_BIN" "$ENTRYPOINT" </dev/null >"$OUT" 2>&1 &
  RUN_PID=$!
  set +m
  watchdog_wait "$RUN_PID"
  stop_run
}

ok()   { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); FAILED_LABELS="$FAILED_LABELS
  - $1"; printf 'FAIL %s\n       %s\n' "$1" "$2"; [ -s "$OUT" ] && sed 's/^/       | /' "$OUT"; }

# Should the case named $1 run at all?
selected() {
  [ -z "$FILTER" ] && return 0
  case "$1" in *"$FILTER"*) return 0 ;; *) SKIP=$((SKIP + 1)); return 1 ;; esac
}

# refuses LABEL EXPECTED-SUBSTRING -- VAR=VALUE...
# The entrypoint must abort with a message containing EXPECTED-SUBSTRING, and
# must never reach a review pass.
refuses() {
  local label="$1" want="$2"; shift 2
  [ "${1:-}" = "--" ] && shift
  selected "$label" || return 0
  run_entrypoint "$label" "$@"
  if [ -e "$DUMP" ]; then
    bad "$label" "expected a startup failure, but a review pass ran"
  elif ! grep -qF "$want" "$OUT"; then
    bad "$label" "expected the error to mention: $want"
  else
    ok "$label"
  fi
}

# wires LABEL 'VAR=VALUE...' -- ENVVAR=EXPECTED...
# The entrypoint must start a pass and hand `claude` exactly these values. Use
# the literal <unset> as EXPECTED to assert a variable is not in claude's env.
wires() {
  local label="$1"; shift
  local -a env_in=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do env_in+=("$1"); shift; done
  [ "${1:-}" = "--" ] && shift
  selected "$label" || return 0
  run_entrypoint "$label" ${env_in[@]+"${env_in[@]}"}
  if [ ! -e "$DUMP" ]; then
    bad "$label" "expected a review pass to start, but the entrypoint never reached one"
    return 0
  fi
  local expect missing=""
  for expect in "$@"; do
    # A LOG:<substring> expectation checks the run's log instead of the env dump.
    case "$expect" in
      LOG:*) grep -qF "${expect#LOG:}" "$OUT" || missing="$missing [log missing: ${expect#LOG:}]"; continue ;;
      # NOLOG:<substring> -- the log must NOT contain it (a credential, say).
      NOLOG:*) grep -qF -- "${expect#NOLOG:}" "$OUT" && missing="$missing [log should not have: ${expect#NOLOG:}]"; continue ;;
      # A CFG:<line> expectation checks a line of the generated litellm.yaml.
      CFG:*) grep -qxF "CFG ${expect#CFG:}" "$DUMP" || missing="$missing [config missing: ${expect#CFG:}]"; continue ;;
      # NOCFG:<substring> -- the generated translator config must NOT contain it.
      NOCFG:*) grep '^CFG ' "$DUMP" | grep -qF -- "${expect#NOCFG:}" && missing="$missing [config should not have: ${expect#NOCFG:}]"; continue ;;
      # A NOT:VAR=value expectation asserts claude did NOT get that exact value —
      # for a credential that must stay behind the translator, where the value it
      # legitimately holds instead is random and can't be matched positively.
      NOT:*) grep -qxF "ENV ${expect#NOT:}" "$DUMP" && missing="$missing [should not have: ${expect#NOT:}]"; continue ;;
      # A PROXY:<substring> expectation checks the translator's launch argv.
      PROXY:*) grep -q -- "PROXY .*${expect#PROXY:}" "$DUMP" || missing="$missing [proxy argv missing: ${expect#PROXY:}]"; continue ;;
      # NOPROXY:<substring> — the translator must NOT have been given that flag.
      NOPROXY:*) grep -q -- "PROXY .*${expect#NOPROXY:}" "$DUMP" && missing="$missing [proxy argv should not have: ${expect#NOPROXY:}]"; continue ;;
      # SHIM:<substring> / NOSHIM:<substring> — how the normalizer was launched.
      SHIM:*) grep -q -- "SHIM .*${expect#SHIM:}" "$DUMP" || missing="$missing [shim launch missing: ${expect#SHIM:}]"; continue ;;
      NOSHIM:*) grep -q -- "SHIM .*${expect#NOSHIM:}" "$DUMP" && missing="$missing [shim launch should not have: ${expect#NOSHIM:}]"; continue ;;
      # MCP:<substring> / NOMCP:<substring> -- the generated mcp.json, compacted.
      MCP:*) grep -qF -- "MCP " "$DUMP" && grep '^MCP ' "$DUMP" | grep -qF -- "${expect#MCP:}" || missing="$missing [mcp.json missing: ${expect#MCP:}]"; continue ;;
      NOMCP:*) grep '^MCP ' "$DUMP" 2>/dev/null | grep -qF -- "${expect#NOMCP:}" && missing="$missing [mcp.json should not have: ${expect#NOMCP:}]"; continue ;;
      # KINY:<substring> -- the container's kin.yaml, compacted.
      KINY:*) grep '^KINY ' "$DUMP" | grep -qF -- "${expect#KINY:}" || missing="$missing [kin.yaml missing: ${expect#KINY:}]"; continue ;;
      # ARGV:<substring> / NOARGV:<substring> — claude's own argv, which is where
      # the prompt lands. -F because prompt text is full of characters grep would
      # otherwise read as pattern syntax. Isolating the ARGV line is "everything
      # before the first ENV line", not "lines starting with ARGV " — a persona's
      # --append-system-prompt value is itself multi-paragraph, and the latter
      # would silently truncate at its first blank line.
      ARGV:*) grep -qF -- "${expect#ARGV:}" <(awk '/^ENV /{exit} {print}' "$DUMP") || missing="$missing [argv missing: ${expect#ARGV:}]"; continue ;;
      NOARGV:*) grep -qF -- "${expect#NOARGV:}" <(awk '/^ENV /{exit} {print}' "$DUMP") && missing="$missing [argv should not have: ${expect#NOARGV:}]"; continue ;;
      # DUMP:<substring> / NODUMP:<substring> -- anywhere in the probe's dump,
      # for the dsh stub's PASSPATCH, DSHMCP, GHLOGIN and DSHHOME lines.
      DUMP:*) grep -qF -- "${expect#DUMP:}" "$DUMP" || missing="$missing [dump missing: ${expect#DUMP:}]"; continue ;;
      NODUMP:*) grep -qF -- "${expect#NODUMP:}" "$DUMP" && missing="$missing [dump should not have: ${expect#NODUMP:}]"; continue ;;
    esac
    grep -qxF "ENV $expect" "$DUMP" || missing="$missing $expect(was: $(grep "^ENV ${expect%%=*}=" "$DUMP" | sed 's/^ENV //'))"
  done
  if [ -n "$missing" ]; then
    bad "$label" "wrong environment:$missing"
  else
    ok "$label"
  fi
}

# The interrupt probe: one run that the case at the end stops partway. The
# claude stub hangs here, so the run is still going when the
# signal lands, whatever the machine's speed.
if [ -n "${INTERRUPT_PROBE:-}" ]; then
  printf '#!/bin/sh\necho $$ >>"$HOME/helper-pids"\nexec tail -f /dev/null\n' >"$BIN/claude"
  run_entrypoint probe PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=t
  exit 1
fi

printf 'Running provider tests with %s (bash %s)\n\n' "$BASH_BIN" "$("$BASH_BIN" -c 'echo $BASH_VERSION')"

# --- ollama (default) -------------------------------------------------------
wires "ollama: default model, Bearer auth, x-api-key blanked" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  -- ANTHROPIC_BASE_URL=https://ollama.com ANTHROPIC_AUTH_TOKEN=k ANTHROPIC_API_KEY= \
     ANTHROPIC_MODEL=glm-5.2:cloud ANTHROPIC_SMALL_FAST_MODEL=glm-5.2:cloud
wires "ollama: is the default provider" \
  OLLAMA_API_KEY=k \
  -- ANTHROPIC_BASE_URL=https://ollama.com ANTHROPIC_MODEL=glm-5.2:cloud
refuses "ollama: missing key" "OLLAMA_API_KEY" -- PROVIDER=ollama

# --- anthropic --------------------------------------------------------------
wires "anthropic: API key wins and blanks the Bearer token" \
  PROVIDER=anthropic ANTHROPIC_API_KEY=k ANTHROPIC_AUTH_TOKEN=stray \
  -- ANTHROPIC_API_KEY=k ANTHROPIC_AUTH_TOKEN= ANTHROPIC_BASE_URL='<unset>' \
     ANTHROPIC_MODEL=claude-opus-4-8
# The OAuth-token path must UNSET the key vars, not blank them: an empty
# ANTHROPIC_API_KEY outranks the token in Claude Code and would shadow it.
wires "anthropic: OAuth token path unsets the key vars" \
  PROVIDER=anthropic CLAUDE_CODE_OAUTH_TOKEN=tok \
  -- ANTHROPIC_API_KEY='<unset>' ANTHROPIC_AUTH_TOKEN='<unset>' ANTHROPIC_MODEL=claude-opus-4-8
refuses "anthropic: no credential at all" "needs a credential" -- PROVIDER=anthropic
# The third credential path: a mounted ~/.claude, as --mount-claude provides.
# providers.py re-implements the shell's `[ -r "$creds_file" ]`, which no case
# reached until review on PR #14 found it unpinned. CLAUDE_CONFIG_DIR points
# outside $HOME because run_entrypoint wipes $HOME per case.
mkdir -p "$WORK/claude-creds"; : >"$WORK/claude-creds/.credentials.json"
wires "anthropic: a mounted credentials file is a credential" \
  PROVIDER=anthropic CLAUDE_CONFIG_DIR="$WORK/claude-creds" \
  -- ANTHROPIC_API_KEY='<unset>' ANTHROPIC_AUTH_TOKEN='<unset>' ANTHROPIC_MODEL=claude-opus-4-8 \
     "LOG:authenticating with mounted credentials at $WORK/claude-creds/.credentials.json"

# --- custom -----------------------------------------------------------------
wires "custom: Bearer auth" \
  PROVIDER=custom ANTHROPIC_BASE_URL=https://example.test/ REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN=k \
  -- ANTHROPIC_BASE_URL=https://example.test/ ANTHROPIC_AUTH_TOKEN=k ANTHROPIC_API_KEY= ANTHROPIC_MODEL=m
refuses "custom: no base URL" "ANTHROPIC_BASE_URL" -- PROVIDER=custom REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN=k
refuses "custom: no model" "REVIEW_MODEL" -- PROVIDER=custom ANTHROPIC_BASE_URL=https://example.test/ ANTHROPIC_AUTH_TOKEN=k
refuses "custom: no credential" "needs an auth credential" -- PROVIDER=custom ANTHROPIC_BASE_URL=https://example.test/ REVIEW_MODEL=m

# --- cloudflare: shared requirements ---------------------------------------
CF_HDR='cf-aig-authorization: Bearer cftok'
# GATEWAY_UPSTREAM is optional and defaults to the upstream that needs no
# switches; bedrock/vertex must be named because they change the wire protocol.
wires "cloudflare: GATEWAY_UPSTREAM defaults to anthropic" \
  PROVIDER=cloudflare REVIEW_MODEL=m ANTHROPIC_BASE_URL=https://gw.test/anthropic \
  ANTHROPIC_API_KEY=k \
  -- ANTHROPIC_BASE_URL=https://gw.test/anthropic CLAUDE_CODE_USE_BEDROCK='<unset>' \
     CLAUDE_CODE_USE_VERTEX='<unset>' LOG:provider=cloudflare/anthropic
refuses "cloudflare: unknown GATEWAY_UPSTREAM" "unknown GATEWAY_UPSTREAM" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=azure REVIEW_MODEL=m
refuses "cloudflare: no REVIEW_MODEL (no default for any upstream)" "REVIEW_MODEL" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock

# --- cloudflare/anthropic ---------------------------------------------------
wires "cloudflare/anthropic: base URL + gateway token as x-api-key" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=claude-opus-4-8 \
  ANTHROPIC_BASE_URL=https://gw.test/anthropic ANTHROPIC_API_KEY=cftok ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" \
  -- ANTHROPIC_BASE_URL=https://gw.test/anthropic ANTHROPIC_API_KEY=cftok ANTHROPIC_AUTH_TOKEN= \
     "ANTHROPIC_CUSTOM_HEADERS=$CF_HDR" ANTHROPIC_MODEL=claude-opus-4-8 \
     CLAUDE_CODE_USE_BEDROCK='<unset>' CLAUDE_CODE_USE_VERTEX='<unset>'
refuses "cloudflare/anthropic: no base URL" "ANTHROPIC_BASE_URL" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m ANTHROPIC_API_KEY=k
refuses "cloudflare/anthropic: no credential" "needs a credential" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m ANTHROPIC_BASE_URL=https://gw.test/anthropic
# Anthropic authenticates API keys with x-api-key only, so on this upstream the
# two auth styles are NOT interchangeable: x-api-key wins, and a lone Bearer
# earns a warning naming the error it otherwise produces at request time.
wires "cloudflare/anthropic: x-api-key wins over a stray Bearer" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m \
  ANTHROPIC_BASE_URL=https://gw.test/anthropic ANTHROPIC_API_KEY=realkey ANTHROPIC_AUTH_TOKEN=stray \
  -- ANTHROPIC_API_KEY=realkey ANTHROPIC_AUTH_TOKEN=
wires "cloudflare/anthropic: Bearer-only warns about x-api-key" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m \
  ANTHROPIC_BASE_URL=https://gw.test/anthropic ANTHROPIC_AUTH_TOKEN=tok \
  -- ANTHROPIC_AUTH_TOKEN=tok ANTHROPIC_API_KEY= "LOG:x-api-key header is required"

# --- cloudflare/bedrock -----------------------------------------------------
wires "cloudflare/bedrock: switches set, stale Anthropic vars dropped" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=us.anthropic.claude-opus-4-5-v1:0 \
  ANTHROPIC_BEDROCK_BASE_URL=https://gw.test/aws-bedrock/bedrock-runtime/us-east-1/ \
  ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" ANTHROPIC_API_KEY=stale ANTHROPIC_BASE_URL=https://stale.test/ \
  -- ANTHROPIC_BEDROCK_BASE_URL=https://gw.test/aws-bedrock/bedrock-runtime/us-east-1/ \
     CLAUDE_CODE_USE_BEDROCK=1 CLAUDE_CODE_SKIP_BEDROCK_AUTH=1 CLAUDE_CODE_USE_VERTEX='<unset>' \
     "ANTHROPIC_CUSTOM_HEADERS=$CF_HDR" \
     ANTHROPIC_BASE_URL='<unset>' ANTHROPIC_API_KEY='<unset>' ANTHROPIC_AUTH_TOKEN='<unset>' \
     ANTHROPIC_MODEL=us.anthropic.claude-opus-4-5-v1:0 \
     ANTHROPIC_DEFAULT_HAIKU_MODEL=us.anthropic.claude-opus-4-5-v1:0
refuses "cloudflare/bedrock: no base URL" "ANTHROPIC_BEDROCK_BASE_URL" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m ANTHROPIC_CUSTOM_HEADERS="$CF_HDR"
# The gateway header is the ONLY credential here (cloud auth is skipped), so its
# absence has to be a startup error rather than a per-request 403.
refuses "cloudflare/bedrock: no gateway header" "ANTHROPIC_CUSTOM_HEADERS" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m ANTHROPIC_BEDROCK_BASE_URL=https://gw.test/b/
refuses "cloudflare/bedrock: asked to do its own AWS auth" "gateway-only" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m ANTHROPIC_BEDROCK_BASE_URL=https://gw.test/b/ \
     ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" CLAUDE_CODE_SKIP_BEDROCK_AUTH=0

# --- cloudflare/vertex ------------------------------------------------------
wires "cloudflare/vertex: switches, project, and region all wired" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=claude-opus-4-5@20251101 \
  ANTHROPIC_VERTEX_BASE_URL=https://gw.test/google-vertex-ai/v1 ANTHROPIC_VERTEX_PROJECT_ID=proj \
  CLOUD_ML_REGION=us-east5 ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" \
  -- ANTHROPIC_VERTEX_BASE_URL=https://gw.test/google-vertex-ai/v1 ANTHROPIC_VERTEX_PROJECT_ID=proj \
     CLOUD_ML_REGION=us-east5 CLAUDE_CODE_USE_VERTEX=1 CLAUDE_CODE_SKIP_VERTEX_AUTH=1 \
     CLAUDE_CODE_USE_BEDROCK='<unset>' ANTHROPIC_API_KEY='<unset>' \
     ANTHROPIC_MODEL=claude-opus-4-5@20251101
refuses "cloudflare/vertex: no project id" "ANTHROPIC_VERTEX_PROJECT_ID" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
     ANTHROPIC_VERTEX_BASE_URL=https://gw.test/v1 CLOUD_ML_REGION=us-east5 ANTHROPIC_CUSTOM_HEADERS="$CF_HDR"
refuses "cloudflare/vertex: no region" "CLOUD_ML_REGION" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
     ANTHROPIC_VERTEX_BASE_URL=https://gw.test/v1 ANTHROPIC_VERTEX_PROJECT_ID=proj ANTHROPIC_CUSTOM_HEADERS="$CF_HDR"
refuses "cloudflare/vertex: asked to do its own GCP auth" "gateway-only" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
     ANTHROPIC_VERTEX_BASE_URL=https://gw.test/v1 ANTHROPIC_VERTEX_PROJECT_ID=proj CLOUD_ML_REGION=us-east5 \
     ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" CLAUDE_CODE_SKIP_VERTEX_AUTH=0

# A CLAUDE_CODE_USE_* switch, not GATEWAY_UPSTREAM, is what Claude Code actually
# reads to pick an API — so a contradicting one must fail loudly, never be
# quietly overridden.
refuses "cloudflare: USE_BEDROCK contradicts upstream=anthropic" "contradicts GATEWAY_UPSTREAM" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m \
     ANTHROPIC_BASE_URL=https://gw.test/anthropic ANTHROPIC_API_KEY=k CLAUDE_CODE_USE_BEDROCK=1
refuses "cloudflare: USE_VERTEX contradicts upstream=bedrock" "contradicts GATEWAY_UPSTREAM" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m \
     ANTHROPIC_BEDROCK_BASE_URL=https://gw.test/b/ ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" CLAUDE_CODE_USE_VERTEX=1
refuses "cloudflare: USE_BEDROCK contradicts upstream=vertex" "contradicts GATEWAY_UPSTREAM" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
     ANTHROPIC_VERTEX_BASE_URL=https://gw.test/v1 ANTHROPIC_VERTEX_PROJECT_ID=proj CLOUD_ML_REGION=us-east5 \
     ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" CLAUDE_CODE_USE_BEDROCK=1

# --- ANTHROPIC_CUSTOM_HEADERS is provider-agnostic --------------------------
wires "custom headers pass through on a non-gateway provider" \
  PROVIDER=ollama OLLAMA_API_KEY=k ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" \
  -- "ANTHROPIC_CUSTOM_HEADERS=$CF_HDR" ANTHROPIC_BASE_URL=https://ollama.com
refuses "custom headers must look like a header" "ANTHROPIC_CUSTOM_HEADERS" \
  -- PROVIDER=ollama OLLAMA_API_KEY=k ANTHROPIC_CUSTOM_HEADERS=missing-the-colon

# --- several custom headers -------------------------------------------------
# An env file can't hold a multi-line value, so both one-line spellings have to
# arrive at claude as the real multi-line value Claude Code expects. The dump
# re-escapes newlines to \n, which is also how they're written on input.
wires "several headers: literal \\n in one value becomes a newline" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  'ANTHROPIC_CUSTOM_HEADERS=cf-aig-gateway-id: gw\ncf-aig-authorization: Bearer t' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=cf-aig-gateway-id: gw\ncf-aig-authorization: Bearer t'
wires "several headers: numbered vars are joined in index order" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  ANTHROPIC_CUSTOM_HEADERS_2='cf-aig-authorization: Bearer t' \
  ANTHROPIC_CUSTOM_HEADERS_1='cf-aig-gateway-id: gw' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=cf-aig-gateway-id: gw\ncf-aig-authorization: Bearer t'
wires "several headers: the two spellings mix, unnumbered first" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  'ANTHROPIC_CUSTOM_HEADERS=a: 1\nb: 2' ANTHROPIC_CUSTOM_HEADERS_1='c: 3' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=a: 1\nb: 2\nc: 3'
wires "several headers: a skipped index warns but sends everything" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  ANTHROPIC_CUSTOM_HEADERS_1='a: 1' ANTHROPIC_CUSTOM_HEADERS_3='c: 3' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=a: 1\nc: 3' 'LOG:indices skip a number'
wires "several headers: quotes are stripped from a numbered value too" \
  PROVIDER=ollama OLLAMA_API_KEY=k ANTHROPIC_CUSTOM_HEADERS_1='"a: 1"' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=a: 1' 'LOG:ANTHROPIC_CUSTOM_HEADERS_1 was wrapped in quotes'
refuses "several headers: one bad entry among several is rejected" "ANTHROPIC_CUSTOM_HEADERS" \
  -- PROVIDER=ollama OLLAMA_API_KEY=k \
     'ANTHROPIC_CUSTOM_HEADERS=a: 1\nmissing-the-colon'
# On bedrock/vertex the header block IS the only credential, so a numbered-only
# spelling has to satisfy the requirement the same as the unnumbered one.
wires "several headers: numbered vars satisfy the bedrock credential check" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m \
  ANTHROPIC_BEDROCK_BASE_URL=https://gw.example/bedrock \
  ANTHROPIC_CUSTOM_HEADERS_1='cf-aig-authorization: Bearer t' \
  -- 'ANTHROPIC_CUSTOM_HEADERS=cf-aig-authorization: Bearer t' CLAUDE_CODE_USE_BEDROCK=1
# A numbered value that is only a pair of quotes joins as nothing, so bedrock
# still has no credential and must refuse at startup, as the shell's `:?` on the
# joined value did. The quotes are still there when the --check --provider
# pre-flight runs: build_custom_headers strips the numbered vars after it.
refuses "several headers: a quoted-empty numbered value is not a credential" \
  "ANTHROPIC_CUSTOM_HEADERS" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m \
     ANTHROPIC_BEDROCK_BASE_URL=https://gw.example/bedrock ANTHROPIC_CUSTOM_HEADERS_1="''"

# --- workersai (Cloudflare Workers AI via the bundled translator) ------------
# Only the wiring is tested; the stubbed litellm never translates anything.
wires "workersai: defaults to glm-5.2 behind the local translator" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- ANTHROPIC_BASE_URL=http://127.0.0.1:4000 ANTHROPIC_API_KEY= \
     ANTHROPIC_MODEL=@cf/zai-org/glm-5.2 ANTHROPIC_SMALL_FAST_MODEL=@cf/zai-org/glm-5.2 \
     LOG:'Translator ready.'
# The Cloudflare token must NOT reach Claude Code: it stays behind the translator,
# so a prompt-injected review cannot read it out of the environment.
wires "workersai: the Cloudflare token is not handed to claude" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- NOT:ANTHROPIC_AUTH_TOKEN=cftok NOT:ANTHROPIC_API_KEY=cftok \
     CLOUDFLARE_API_TOKEN='<unset>' \
     CFG:'      api_key: os.environ/CLOUDFLARE_API_TOKEN'
# Nor to the normalizer: only the translator, which sends it upstream, holds it.
wires "workersai: only the translator holds the Cloudflare token" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- PROXY:'cf=cftok' SHIM:'cf=<unset>'
# Load-bearing, not a tuning knob: without it LiteLLM translates /v1/messages into
# the OpenAI *Responses* API, which Cloudflare does not serve for these models, and
# every request fails its schema union.
wires "workersai: the translator is forced onto chat/completions" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- CFG:'  use_chat_completions_url_for_anthropic_messages: true'
wires "workersai: LITELLM_DEBUG adds detailed logging and warns about credentials" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  LITELLM_DEBUG=1 \
  -- PROXY:'--detailed_debug' LOG:'INCLUDING CREDENTIALS'
wires "workersai: no detailed logging by default" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- NOPROXY:'--detailed_debug'
# The proxy is unauthenticated by default and holds a Cloudflare token, and its
# own default host is 0.0.0.0. Loopback-only is a boundary, so assert it.
wires "workersai: the translator is bound to loopback only" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- PROXY:'--host 127.0.0.1' PROXY:'--num_workers 1'
wires "workersai: LITELLM_PORT moves the local endpoint" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  LITELLM_PORT=4123 \
  -- ANTHROPIC_BASE_URL=http://127.0.0.1:4123
# The config is generated through jq, so a model id full of '@' and '/' comes out
# as a quoted scalar rather than breaking the YAML.
wires "workersai: the model id is emitted as a quoted YAML scalar" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  REVIEW_MODEL=@cf/moonshotai/kimi-k2.7-code \
  -- CFG:'  - model_name: "@cf/moonshotai/kimi-k2.7-code"' \
     CFG:'      model: "openai/@cf/moonshotai/kimi-k2.7-code"'

# --- openai (OpenAI's API via the bundled translator) ------------------------
# Only the wiring is tested here too. What the translator puts on the wire for
# gpt-6.1-sol was captured against an echo server (see CLAUDE.md).
wires "openai: defaults to gpt-6.1-sol behind the local translator" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai \
  -- ANTHROPIC_BASE_URL=http://127.0.0.1:4000 ANTHROPIC_API_KEY= \
     ANTHROPIC_MODEL=gpt-6.1-sol ANTHROPIC_SMALL_FAST_MODEL=gpt-6.1-sol \
     CFG:'      model: "openai/gpt-6.1-sol"' \
     CFG:'      api_base: "https://api.openai.com/v1"' \
     LOG:'Translator ready.'
wires "openai: REVIEW_MODEL picks the model" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai REVIEW_MODEL=gpt-6-astra \
  -- ANTHROPIC_MODEL=gpt-6-astra CFG:'  - model_name: "gpt-6-astra"'
# The OpenAI key reaches the translator and nothing else: not claude, whose
# shell a prompt-injected review controls.
wires "openai: only the translator holds the OpenAI key" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai \
  -- OPENAI_API_KEY='<unset>' NOT:ANTHROPIC_AUTH_TOKEN=sk-oai \
     PROXY:'openai=sk-oai' CFG:'      api_key: os.environ/OPENAI_API_KEY'
wires "openai: a quoted OPENAI_API_KEY is unquoted before it is handed over" \
  PROVIDER=openai OPENAI_API_KEY='"sk-oai"' \
  -- PROXY:'openai=sk-oai$' OPENAI_API_KEY='<unset>'
# The opposite of workersai: gpt-6.1-sol calls tools only over the Responses
# API, and the chat/completions switch is global.
wires "openai: the translator stays on the Responses API" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai \
  -- 'NOCFG:use_chat_completions_url_for_anthropic_messages'
wires "openai: no normalizer" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai \
  -- NOSHIM:'upstream='
wires "openai: the translator is bound to loopback only" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai \
  -- PROXY:'--host 127.0.0.1' PROXY:'--num_workers 1'
refuses "openai: no API key" "OPENAI_API_KEY" -- PROVIDER=openai
refuses "openai: translator missing from the image" "PROVIDER=openai needs the bundled LiteLLM translator" \
  -- PROVIDER=openai OPENAI_API_KEY=sk-oai LITELLM_BIN=/nonexistent

# --- workersai: the normalizer between the translator and Cloudflare ----------
# The chain is Claude Code -> LiteLLM -> normalizer -> Cloudflare. LiteLLM omits
# `content` entirely on a tool-call-only assistant message, which the Kimi models
# reject outright ("Invalid value at messages[N].content"), and the defect is in
# LiteLLM's output, past the reach of its own hooks. So: assert the hop exists and
# that the translator is pointed at it rather than straight at Cloudflare.
wires "workersai: the translator is pointed at the normalizer, not Cloudflare" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- CFG:'      api_base: "http://127.0.0.1:4001"' \
     SHIM:'upstream=https://api.cloudflare.com/client/v4/accounts/acct/ai/v1' \
     LOG:'Normalizer ready.'
wires "workersai: SHIM_PORT moves the normalizer, and the translator follows it" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  SHIM_PORT=4222 \
  -- CFG:'      api_base: "http://127.0.0.1:4222"' SHIM:'port=4222'
# SHIM_NORMALIZE=0 collapses the chain back to LiteLLM talking to Cloudflare. This
# is also the case that proves the account id is jq-quoted into the YAML, since
# that is the only arm where the Cloudflare URL is the api_base.
wires "workersai: SHIM_NORMALIZE=0 removes the hop and warns" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID='acct: "odd"' CLOUDFLARE_API_TOKEN=cftok \
  SHIM_NORMALIZE=0 \
  -- CFG:'      api_base: "https://api.cloudflare.com/client/v4/accounts/acct: \"odd\"/ai/v1"' \
     NOSHIM:'upstream=' LOG:'SHIM_NORMALIZE is off'
# One process is a plain relay for a credential-bearing request; the other is an
# unauthenticated-by-default gateway holding the token. Neither may be reachable
# from off the container, so loopback is asserted for both.
wires "workersai: the normalizer is bound to loopback only" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- ANTHROPIC_BASE_URL=http://127.0.0.1:4000 CFG:'      api_base: "http://127.0.0.1:4001"'
refuses "workersai: normalizer missing from the image" "normalizer at /nonexistent" \
  -- PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
     SHIM_BIN=/nonexistent/shim.py
# Two listeners, two ports. Sharing one would have the second bind fail at
# startup, which is a confusing way to learn about a typo.
refuses "workersai: normalizer and translator cannot share a port" "two separate ports" \
  -- PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
     LITELLM_PORT=4400 SHIM_PORT=4400
refuses "workersai: no account id" "CLOUDFLARE_ACCOUNT_ID" \
  -- PROVIDER=workersai CLOUDFLARE_API_TOKEN=cftok
refuses "workersai: no API token" "CLOUDFLARE_API_TOKEN" \
  -- PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct
refuses "workersai: translator missing from the image" "LiteLLM translator" \
  -- PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
     LITELLM_BIN=/nonexistent/litellm

# --- EFFORT -----------------------------------------------------------------
# CLAUDE_CODE_EFFORT_LEVEL outranks --effort inside Claude Code (measured), so a
# leftover one would quietly win.
wires "effort: reaches claude as a flag, and nothing outranks it" \
  OLLAMA_API_KEY=k EFFORT=low CLAUDE_CODE_EFFORT_LEVEL=max \
  -- ARGV:'--effort low' CLAUDE_CODE_EFFORT_LEVEL='<unset>' LOG:'effort=low'
wires "effort: unset leaves everything as it was" \
  OLLAMA_API_KEY=k CLAUDE_CODE_EFFORT_LEVEL=max \
  -- NOARGV:'--effort' CLAUDE_CODE_EFFORT_LEVEL=max NOLOG:'effort='
wires "effort: a quoted value is unwrapped" \
  OLLAMA_API_KEY=k EFFORT='"high"' -- ARGV:'--effort high'
refuses "effort: an unknown level" "EFFORT" -- OLLAMA_API_KEY=k EFFORT=hihg
# LiteLLM drops effort on the chat route, and lowers xhigh and max on both, for a
# model it has no entry for.
wires "effort: workersai tells the translator to pass it on" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok EFFORT=max \
  -- CFG:'      allowed_openai_params: ["reasoning_effort"]' \
     CFG:'      supports_max_reasoning_effort: true'
wires "effort: openai tells the translator the model takes xhigh and max" \
  PROVIDER=openai OPENAI_API_KEY=sk-oai EFFORT=xhigh \
  -- CFG:'    model_info:' CFG:'      supports_xhigh_reasoning_effort: true' \
     CFG:'      supports_max_reasoning_effort: true' NOCFG:allowed_openai_params
wires "effort: unset leaves the translator's config alone" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  -- NOCFG:reasoning_effort NOCFG:model_info
wires "effort: dsh gets it in the pass patch" \
  AGENT=dsh OLLAMA_API_KEY=k EFFORT=high \
  -- DUMP:'"reasoningEffort":"high"'

# --- unknown provider -------------------------------------------------------
refuses "unknown PROVIDER" "unknown PROVIDER" -- PROVIDER=azure

# --- quoted values ----------------------------------------------------------
# `docker --env-file` keeps quotes literally, so a quoted line in an env file
# arrives with the quotes as part of the value. These assert we repair that
# instead of shipping a nonsense URL/header to the provider.
wires "quoted base URL is unwrapped" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=anthropic REVIEW_MODEL=m \
  ANTHROPIC_BASE_URL='"https://gw.test/v1/acct/gw/anthropic"' ANTHROPIC_API_KEY='"cftok"' \
  -- ANTHROPIC_BASE_URL=https://gw.test/v1/acct/gw/anthropic ANTHROPIC_API_KEY=cftok
wires "single-quoted values are unwrapped too" \
  PROVIDER=ollama OLLAMA_API_KEY="'k'" ANTHROPIC_CUSTOM_HEADERS="'$CF_HDR'" \
  -- ANTHROPIC_AUTH_TOKEN=k "ANTHROPIC_CUSTOM_HEADERS=$CF_HDR"
# The launcher takes a quoted PERSIST, so the container has to read it the same.
wires "quoted PERSIST is unwrapped and still warns without a mount" \
  PROVIDER=ollama OLLAMA_API_KEY=k PERSIST='"1"' \
  -- 'LOG:PERSIST was wrapped in quotes' 'LOG:PERSIST is set but no state directory'
# Quotes only come off in matched pairs — a value that merely contains one is
# left alone.
wires "an interior quote is left alone" \
  PROVIDER=custom ANTHROPIC_BASE_URL=https://example.test/ REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN='ab"cd' \
  -- 'ANTHROPIC_AUTH_TOKEN=ab"cd'
# Not a var claude itself reads -- the supervisor does -- so this asserts the
# repair through the log rather than the dump. `wires` also requires the run to
# reach a review pass, which is the other half: unrepaired, the supervisor
# refuses the quoted value with a message about non-negative integers that says
# nothing about quoting, and no pass ever starts.
wires "quoted concurrency cap is unwrapped rather than refused" \
  PROVIDER=ollama OLLAMA_API_KEY=k MAX_CONCURRENT_PASSES='"2"' \
  -- 'LOG:MAX_CONCURRENT_PASSES was wrapped in quotes'
refuses "quoted vertex project id still fails on a bad URL" "must be an http(s) URL" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
     ANTHROPIC_VERTEX_BASE_URL=gw.test/v1 ANTHROPIC_VERTEX_PROJECT_ID='"proj"' \
     CLOUD_ML_REGION=us-east5 ANTHROPIC_CUSTOM_HEADERS="$CF_HDR"

# --- base URLs must be URLs -------------------------------------------------
refuses "custom: base URL with no scheme" "must be an http(s) URL" \
  -- PROVIDER=custom ANTHROPIC_BASE_URL=example.test REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN=k
refuses "cloudflare/bedrock: base URL with no scheme" "must be an http(s) URL" \
  -- PROVIDER=cloudflare GATEWAY_UPSTREAM=bedrock REVIEW_MODEL=m \
     ANTHROPIC_BEDROCK_BASE_URL=gw.test/aws-bedrock/ ANTHROPIC_CUSTOM_HEADERS="$CF_HDR"
# Claude Code appends /v1/messages to the base URL, so one that already ends in
# an endpoint path 404s every request -- an easy copy-from-a-curl-example mistake.
refuses "custom: base URL ending in an endpoint path" "ends with an endpoint path" \
  -- PROVIDER=custom REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN=t \
     ANTHROPIC_BASE_URL=https://api.example/accounts/a/ai/v1/chat/completions
refuses "custom: base URL ending in /v1/messages" "ends with an endpoint path" \
  -- PROVIDER=custom REVIEW_MODEL=m ANTHROPIC_AUTH_TOKEN=t \
     ANTHROPIC_BASE_URL=https://api.example/ai/v1/messages/
# A bare trailing /v1 is legitimate -- the Vertex base URL requires one.
wires "vertex: a bare trailing /v1 base URL is fine" \
  PROVIDER=cloudflare GATEWAY_UPSTREAM=vertex REVIEW_MODEL=m \
  ANTHROPIC_VERTEX_BASE_URL=https://gw.test/google-vertex-ai/v1 \
  ANTHROPIC_VERTEX_PROJECT_ID=p CLOUD_ML_REGION=us-east5 \
  ANTHROPIC_CUSTOM_HEADERS="$CF_HDR" \
  -- ANTHROPIC_VERTEX_BASE_URL=https://gw.test/google-vertex-ai/v1 CLAUDE_CODE_USE_VERTEX=1
refuses "ollama: overridden base URL must still be a URL" "must be an http(s) URL" \
  -- PROVIDER=ollama OLLAMA_API_KEY=k ANTHROPIC_BASE_URL=ollama.com

# --- Prompts ------------------------------------------------------------------
# The default prompts tell the reviewer how to use gh under a privilege-minimized
# token: `gh pr view` needs an explicit --json field list (the bare form also
# fetches statusCheckRollup, which a fine-grained PAT cannot be granted), and
# `gh pr checks` cannot work at all. Getting this wrong is invisible in the
# wiring and only shows up as a session failing its first few tool calls.
wires "prompt: the default names the working gh pr view invocation" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  -- ARGV:'gh pr view 1 --json number,title,body,author,url,state,isDraft,headRefName,headRefOid,baseRefName,labels,files,commits,comments,reviews' \
     ARGV:'do not use `gh pr checks`'
# {{PR}} must survive into the prompt as the real number, including inside the
# --json invocation the reviewer is told to run.
wires "prompt: {{PR}} is substituted throughout" \
  PROVIDER=ollama OLLAMA_API_KEY=k PR_IDS=77 \
  -- ARGV:'pull request #77' ARGV:'gh pr view 77 --json number,title'
# An operator-supplied prompt reaches claude verbatim -- same convention as the
# Linear stanza. If they need the gh constraints, REVIEW_PROMPT_SUFFIX adds them.
wires "prompt: an override is verbatim, with no gh stanza appended" \
  PROVIDER=ollama OLLAMA_API_KEY=k REVIEW_PROMPT='just review {{PR}} please' \
  -- ARGV:'just review 1 please' NOARGV:'gh pr checks'
# The test-mutation procedure: a test that passes with the change reverted is
# the failure it exists to catch. It is Adversarial's own, in its system prompt,
# so it reaches a resumed pass and an operator override alike. It used to sit in
# the default task prompt, where every persona ran it; test-personas.sh asserts
# that the others no longer do.
wires "prompt: Adversarial is told to mutation-check the tests" \
  PROVIDER=ollama OLLAMA_API_KEY=k PERSONAS=adversarial \
  -- ARGV:'The tests are yours' ARGV:'lock in as-implemented behavior'
wires "prompt: the default task prompt carries no test procedure" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  -- NOARGV:'The tests are yours' NOARGV:'lock in as-implemented behavior'
wires "prompt: a suffix appends to an override" \
  PROVIDER=ollama OLLAMA_API_KEY=k REVIEW_PROMPT='review {{PR}}' \
  REVIEW_PROMPT_SUFFIX='and skip the tests' \
  -- ARGV:'review 1 and skip the tests'

# --- kindex -------------------------------------------------------------------
# A store mounted at KINDEX_SRC is snapshotted by the supervisor and served by
# kin-mcp under the fixed container profile `claudebox`. KIN_PROFILE in the
# server's env is what outranks the `profile:` key a reviewed repo's tracked
# .kin/config may carry. kin-mcp never faces an agent itself: mcp_filter.py runs
# in front of it and is what holds the reviewer to the read tools.
wires "kindex: a mounted store wires the filter in front of kin-mcp, and the profile" \
  PROVIDER=ollama OLLAMA_API_KEY=k "${KINDEX_ON[@]}" \
  -- 'MCP:/python3","args":["/opt/claudebox/reviewer/mcp_filter.py","/opt/kindex/bin/kin-mcp"],"env":{"KIN_PROFILE":"claudebox"}}' \
     'MCP:"kindex":{"type":"stdio","command":"/' \
     'NOMCP:"command":"/opt/kindex/bin/kin-mcp"' \
     'KINY:"default_profile":"claudebox"' \
     "KINY:\"data_dir\":\"$WORK/home/kindex\"" \
     NOARGV:'--disallowedTools' \
     ARGV:'kindex knowledge graph' \
     LOG:'kindex MCP enabled'
wires "kindex: no store means no server, no flag, no stanza" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  -- 'NOMCP:"kindex"' NOARGV:'kindex knowledge graph'
wires "kindex: an env-file KINDEX_ENABLED without a store does nothing" \
  PROVIDER=ollama OLLAMA_API_KEY=k KINDEX_ENABLED=1 KINDEX_SRC="$WORK/nonexistent" \
  -- NOARGV:'kindex knowledge graph'
wires "kindex: alongside Linear, both servers are wired" \
  PROVIDER=ollama OLLAMA_API_KEY=k LINEAR_API_KEY=lin_x "${KINDEX_ON[@]}" \
  -- 'MCP:"linear":{"type":"http"' 'MCP:"kindex":{"type":"stdio"' LOG:'Linear MCP enabled'
# VOYAGE_API_KEY turns on kindex's vector search. It belongs to kin-mcp alone:
# written into that server's env in mcp.json, and unset before the supervisor
# runs, so claude (and every shell a pass spawns) never inherits it.
wires "kindex: VOYAGE_API_KEY reaches kin-mcp and nothing else" \
  PROVIDER=ollama OLLAMA_API_KEY=k VOYAGE_API_KEY=pa-voy "${KINDEX_ON[@]}" \
  -- 'MCP:"env":{"KIN_PROFILE":"claudebox","VOYAGE_API_KEY":"pa-voy"}' \
     VOYAGE_API_KEY='<unset>' \
     LOG:'kindex vector search enabled' NOLOG:'pa-voy'
wires "kindex: a quoted VOYAGE_API_KEY is unquoted before it is wired" \
  PROVIDER=ollama OLLAMA_API_KEY=k VOYAGE_API_KEY='"pa-voy"' "${KINDEX_ON[@]}" \
  -- 'MCP:"VOYAGE_API_KEY":"pa-voy"}' VOYAGE_API_KEY='<unset>'
wires "kindex: without VOYAGE_API_KEY the server env is unchanged" \
  PROVIDER=ollama OLLAMA_API_KEY=k "${KINDEX_ON[@]}" \
  -- 'MCP:"env":{"KIN_PROFILE":"claudebox"}}' 'NOMCP:VOYAGE_API_KEY' \
     NOLOG:'vector search'
wires "kindex: VOYAGE_API_KEY never reaches the Workers AI translator or shim" \
  PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=cftok \
  VOYAGE_API_KEY=pa-voy "${KINDEX_ON[@]}" \
  -- PROXY:'voyage=<unset>' SHIM:'voyage=<unset>' \
     'MCP:"VOYAGE_API_KEY":"pa-voy"' VOYAGE_API_KEY='<unset>'
wires "kindex: VOYAGE_API_KEY with no store is unused and still unset" \
  PROVIDER=ollama OLLAMA_API_KEY=k VOYAGE_API_KEY=pa-voy \
  -- 'NOMCP:"kindex"' VOYAGE_API_KEY='<unset>' LOG:'VOYAGE_API_KEY is set but kindex is not enabled'
wires "kindex: VOYAGE_API_KEY with a store and Linear stays out of the linear server" \
  PROVIDER=ollama OLLAMA_API_KEY=k LINEAR_API_KEY=lin_x VOYAGE_API_KEY=pa-voy "${KINDEX_ON[@]}" \
  -- 'MCP:"linear":{"type":"http","url":"https://mcp.linear.app/mcp","headers":{"Authorization":"Bearer lin_x"}}' \
     'MCP:"VOYAGE_API_KEY":"pa-voy"' VOYAGE_API_KEY='<unset>'
refuses "kindex: a store the image cannot open stops the container" \
  "kindex snapshot failed: kindex refused the copy: SchemaMigrationPending: schema 16 is newer than 15" \
  -- PROVIDER=ollama OLLAMA_API_KEY=k "${KINDEX_ON[@]}" KINDEX_PYTHON="$BIN/kindex-python-refuses"

# --- AGENT=dsh -----------------------------------------------------------------
# DeepSeek Harness talks to Ollama Cloud itself, so the backend block is skipped
# whole: none of Claude's ANTHROPIC_* wiring may reach it, and PROVIDER means
# nothing. What it does get is OLLAMA_API_KEY (dsh reads it by name), a fresh
# DSH_HOME, telemetry off, and gh signed in through its config file, since dsh
# scrubs GH_TOKEN from the shells it runs.
refuses "dsh: no Ollama key" "AGENT=dsh needs OLLAMA_API_KEY" -- AGENT=dsh
wires "dsh: Ollama key, fresh home, telemetry off, no Claude wiring" \
  AGENT=dsh OLLAMA_API_KEY=k \
  -- OLLAMA_API_KEY=k "DSH_HOME=$WORK/home/.dsh" DSH_TELEMETRY_DISABLED=1 \
     DSH_TELEMETRY_MODE=DISABLED DSH_PERMISSION_MODE=danger-full-access \
     ANTHROPIC_BASE_URL='<unset>' ANTHROPIC_MODEL='<unset>' DSH_MCP_PATCH='<unset>' \
     'ARGV:--profile headless --patch /opt/claudebox/dsh/claudebox.patch.yml' \
     'ARGV:--json --permission-mode danger-full-access --' \
     'DUMP:"model":"deepseek-v4.1-flash:1214"' 'DUMP:"baseURL":"https://ollama.com/v1"' \
     'DUMP:"personaSuffix":' 'LOG:provider=dsh (Ollama Cloud) model=deepseek-v4.1-flash:1214' \
     'NODUMP:DSHMCP'
wires "dsh: gh gets the token on stdin with GH_TOKEN out of the way" \
  AGENT=dsh OLLAMA_API_KEY=k \
  -- 'DUMP:GHLOGIN auth login --hostname github.com --with-token --insecure-storage stdin=x gh_token=<unset>' \
     GH_TOKEN=x
# Whatever a previous container life left in DSH_HOME is gone before the pass.
PRESEED_DSH=1 wires "dsh: a stale DSH_HOME is emptied" \
  AGENT=dsh OLLAMA_API_KEY=k \
  -- 'NODUMP:cordis.patch.yml'
wires "dsh: PROVIDER is ignored, with a warning" \
  AGENT=dsh OLLAMA_API_KEY=k PROVIDER=custom \
  -- 'LOG:PROVIDER=custom is ignored under AGENT=dsh' ANTHROPIC_BASE_URL='<unset>'
wires "dsh: REVIEW_MODEL overrides the default" \
  AGENT=dsh OLLAMA_API_KEY=k REVIEW_MODEL=glm-5.3 \
  -- 'DUMP:"models":[{"id":"glm-5.3",' 'NODUMP:deepseek-v4.1-flash'
wires "dsh: Linear goes into the MCP patch and out of the environment" \
  AGENT=dsh OLLAMA_API_KEY=k LINEAR_API_KEY=lin_x \
  -- LINEAR_API_KEY='<unset>' LINEAR_ENABLED=1 "DSH_MCP_PATCH=$WORK/home/dsh-mcp.patch.yml" \
     'DUMP:"serverName":"linear","url":"https://mcp.linear.app/mcp","headers":{"Authorization":"Bearer lin_x"}' \
     "ARGV:--patch $WORK/home/dsh-mcp.patch.yml --json" 'ARGV:Linear' \
     'LOG:Linear MCP enabled' 'NOLOG:lin_x'
wires "dsh: kindex runs behind the filter with the container profile" \
  AGENT=dsh OLLAMA_API_KEY=k VOYAGE_API_KEY=pa-voy "${KINDEX_ON[@]}" \
  -- VOYAGE_API_KEY='<unset>' \
     'DUMP:"serverName":"kindex"' 'DUMP:/reviewer/mcp_filter.py","/opt/kindex/bin/kin-mcp"]' \
     'DUMP:"env":{"KIN_PROFILE":"claudebox","VOYAGE_API_KEY":"pa-voy"}' \
     'DUMP:"failOnStartupError":true' 'NODUMP:"linear"' 'NOARGV:--disallowedTools' \
     'LOG:kindex MCP enabled'

# --- Seed selection ----------------------------------------------------------
# Which path the working clone is made from. The launcher mounts only the host
# repo's .git, at $REPO_PATH/.git, which is also where a hand-rolled whole-repo
# mount keeps it -- so the object store is tried first and $REPO_PATH itself is
# only the bare-repo fallback. These cases run with PRESEED_WORK=0 so the clone
# block is actually reached.
PRESEED_WORK=0 wires "seed: clones the object store under the mount point" \
  PROVIDER=ollama OLLAMA_API_KEY=k \
  -- "LOG:Local-cloning seed repo from $WORK/home/seed/.git (no network)"
PRESEED_WORK=0 wires "seed: falls back to the mount point itself for a bare repo" \
  PROVIDER=ollama OLLAMA_API_KEY=k REPO_PATH="$WORK/home/bare" \
  -- "LOG:Local-cloning seed repo from $WORK/home/bare (no network)"
PRESEED_WORK=0 wires "seed: falls back to a network clone when nothing is mounted" \
  PROVIDER=ollama OLLAMA_API_KEY=k REPO_PATH=/nonexistent \
  -- "LOG:cloning owner/repo over the network"

# --- Cleanup -----------------------------------------------------------------
# helpers_gone LABEL PIDFILE COUNT
# COUNT processes must have started, and none may still be alive. A killed
# process can linger until init reaps it, so each gets two seconds.
helpers_gone() {
  local label="$1" file="$2" want="$3" started=0 alive="" pid tries
  while read -r pid; do
    started=$((started + 1)); tries=0
    while kill -0 "$pid" 2>/dev/null && [ "$tries" -lt 20 ]; do tries=$((tries + 1)); sleep 0.1; done
    kill -0 "$pid" 2>/dev/null && alive="$alive $pid"
  done < <(cat "$file" 2>/dev/null)
  [ -z "$alive" ] || kill -9 $alive 2>/dev/null
  if [ "$started" -ne "$want" ]; then
    bad "$label" "expected $want helpers to start, saw $started"
  elif [ -n "$alive" ]; then
    bad "$label" "still running afterwards:$alive"
  else
    ok "$label"
  fi
}

label="cleanup: the translator and the normalizer end with their run"
if selected "$label"; then
  run_entrypoint "$label" PROVIDER=workersai CLOUDFLARE_ACCOUNT_ID=acct CLOUDFLARE_API_TOKEN=t
  helpers_gone "$label" "$HOME_DIR/helper-pids" 2
fi

# The EXIT trap is the only thing that ends a run the suite is stopped in the
# middle of. The probe's work directory goes with it, so the pids are copied
# out first. Its three are the translator, the normalizer and claude.
label="cleanup: stopping the suite ends the run in progress"
if selected "$label"; then
  OUT="$WORK/probe.out"
  INTERRUPT_PROBE="$WORK/probe" "$BASH" "${BASH_SOURCE[0]}" >"$OUT" 2>&1 &
  PROBE_PID=$!; tries=0
  while [ "$tries" -lt 300 ] && kill -0 "$PROBE_PID" 2>/dev/null; do
    cat "$WORK/probe/home/helper-pids" >"$WORK/probe-pids" 2>/dev/null
    [ "$(wc -l <"$WORK/probe-pids")" -ge 3 ] && break
    tries=$((tries + 1)); sleep 0.1
  done
  stop_probe
  helpers_gone "$label" "$WORK/probe-pids" 3
fi

# --- Result -----------------------------------------------------------------
printf '\n%d passed, %d failed' "$PASS" "$FAIL"
[ "$SKIP" -gt 0 ] && printf ', %d skipped (filter: %s)' "$SKIP" "$FILTER"
printf '\n'
if [ "$FAIL" -gt 0 ]; then
  printf 'Failed:%s\n' "$FAILED_LABELS"
  exit 1
fi
