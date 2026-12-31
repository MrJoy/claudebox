# claudebox — autonomous PR reviewer

Using a different model to review code than the model that wrote it produces a better quality of result by avoiding group-think.  Copilot is nicely integrated into Github, allowing for automated back-and-forth between the model writing the code and the model reviewing it -- but Copilot is not the most effective reviewer model available.

This is a Docker image that runs a hands-off pull-request reviewer, built on the claude CLI infrastructure. It can point Claude Code at whichever backend you like: **Ollama Cloud** (the default — no API costs beyond your Ollama plan, and a *different* model than the one that wrote the code), **Anthropic's own API**, a **Cloudflare AI Gateway** (fronting Anthropic, Bedrock, or Vertex), or **any other Anthropic-compatible endpoint**. Out of the box it runs glm-5.2 on Ollama Cloud, which I've found to be impressively thorough compared to both Copilot and GPT 5.5.

The container bundles the **Claude Code CLI** and the **GitHub CLI**. Claude Code talks directly to the configured provider (via the Anthropic-compatible API — no proxy, and no local `ollama` binary needed) and runs in non-interactive "YOLO" mode on a loop, reviewing open PRs and posting findings as comments.

> **Group-think caveat:** the value of an independent reviewer comes from it being a *different* model than the one that wrote the code. Pointing this at Anthropic to review Claude-authored PRs re-introduces the group-think this tool exists to avoid — and that's just as true of a Claude model reached via Bedrock, Vertex, or a gateway. The non-Ollama providers are there for reviewing code written by other tools, or when you simply prefer a specific model.

It is designed so the loop *cannot cause damage*:

- Runs as an **unprivileged user** inside the container.
- Makes a cheap **local clone** of a **read-only** mount of your primary repo and works only in that clone, so your source is never modified.
- Uses a **privilege-minimized GitHub token** that can read the repo/PRs and write PR comments — nothing else (no push, merge, or admin).

## Choosing a provider

Set `PROVIDER` (default `ollama`) to pick the backend. The entrypoint validates the credentials that provider needs and wires the corresponding Claude Code environment variables for you:

| `PROVIDER` | Credential you set | Endpoint | Default `REVIEW_MODEL` |
| --- | --- | --- | --- |
| `ollama` *(default)* | `OLLAMA_API_KEY` | `https://ollama.com` | `glm-5.2:cloud` |
| `anthropic` | `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, *or* mounted creds | Anthropic's default | `claude-opus-4-8` |
| `custom` | `ANTHROPIC_AUTH_TOKEN` *or* `ANTHROPIC_API_KEY` | your `ANTHROPIC_BASE_URL` | *(none — you must set `REVIEW_MODEL`)* |
| `cloudflare` | depends on `GATEWAY_UPSTREAM` — see [below](#cloudflare-ai-gateway) | your Cloudflare AI Gateway | *(none — you must set `REVIEW_MODEL`)* |
| `workersai` | `CLOUDFLARE_ACCOUNT_ID` + `CLOUDFLARE_API_TOKEN` | Cloudflare Workers AI, via a bundled translator | `@cf/zai-org/glm-5.2` |
| `openai` | `OPENAI_API_KEY` | OpenAI's API, via the same translator | `gpt-6.1-sol` |

- **`ollama`** — Ollama Cloud's native Anthropic-compatible API. Auth goes through `ANTHROPIC_AUTH_TOKEN` (a Bearer token), so `ANTHROPIC_API_KEY` is blanked.
- **`anthropic`** — Anthropic's own API, at its default endpoint. You don't have to paste an API key: the entrypoint takes the first credential it finds, in this order — `ANTHROPIC_API_KEY` (console key), else `CLAUDE_CODE_OAUTH_TOKEN`, else a mounted credentials file — and only errors if none exists. See [Reusing your existing `claude` login](#reusing-your-existing-claude-login).
- **`custom`** — any other Anthropic-compatible endpoint. Set `ANTHROPIC_BASE_URL`, a `REVIEW_MODEL` the endpoint serves, and whichever auth the endpoint expects: `ANTHROPIC_AUTH_TOKEN` for a Bearer header (most gateways/compatible services) or `ANTHROPIC_API_KEY` for `x-api-key`.
- **`cloudflare`** — a [Cloudflare AI Gateway](https://developers.cloudflare.com/ai-gateway/integrations/coding-agents/claude-code/) fronting Anthropic, Amazon Bedrock, or Google Vertex AI. See [Cloudflare AI Gateway](#cloudflare-ai-gateway).
- **`workersai`** — a model Cloudflare itself hosts, from the [Workers AI catalog](https://developers.cloudflare.com/workers-ai/models/). Needs no URL and no gateway; see [Cloudflare Workers AI](#cloudflare-workers-ai).
- **`openai`** — an OpenAI model, through the translator `workersai` uses. See [OpenAI](#openai).

> **Don't quote values in your env file.** `docker run --env-file` isn't a shell — it keeps everything after the `=` literally, so `ANTHROPIC_BASE_URL="https://…"` yields a value that really begins and ends with a quote, and Claude Code then fails on an unparseable URL at *request* time. Values with spaces or colons (`ANTHROPIC_CUSTOM_HEADERS`, `PR_SEARCH`) need no quoting. The entrypoint strips a matched surrounding pair and warns, and rejects a base URL that isn't `http(s)://` at startup, but the habit is the thing to fix. Shell quoting *is* required for launcher flags like `--search "is:open label:x"`, which is a different context.

Any provider also honors **`ANTHROPIC_CUSTOM_HEADERS`**, which Claude Code sends on every request to the provider. It's how a gateway token travels; required for two of the `cloudflare` upstreams, optional everywhere else.

Claude Code wants **one header per line**, which an env file cannot express — it's strictly one `KEY=VALUE` per line, with no continuation and no escape processing. So write several headers either way, and the entrypoint assembles the real multi-line value:

```bash
# a literal backslash-n between headers...
ANTHROPIC_CUSTOM_HEADERS=cf-aig-gateway-id: my-gw\ncf-aig-authorization: Bearer <CF_AIG_TOKEN>

# ...or one numbered variable each (up to _20). Mixing both is fine; the
# numbered ones are appended after the unnumbered one, in index order.
ANTHROPIC_CUSTOM_HEADERS_1=cf-aig-gateway-id: my-gw
ANTHROPIC_CUSTOM_HEADERS_2=cf-aig-authorization: Bearer <CF_AIG_TOKEN>
```

Only the two-character sequence `\n` is translated — a `\t` or `\\` inside a token is left exactly as written. Each resulting line must look like `Name: value`; one that doesn't is a startup error naming the offending header (never its value, which is a credential).

### Cloudflare Workers AI

Cloudflare's own model catalog — glm-5.2, the Kimi models, and the rest — is a different thing from an AI Gateway, and needs a different provider. Set two variables and nothing else:

```bash
PROVIDER=workersai
CLOUDFLARE_ACCOUNT_ID=<your account id>
CLOUDFLARE_API_TOKEN=<token with the Workers AI Read permission>
# REVIEW_MODEL=@cf/zai-org/glm-5.2   # the default; see the catalog for others
```

Create the token at [dash.cloudflare.com/profile/api-tokens](https://dash.cloudflare.com/profile/api-tokens) — an **API token** with **Workers AI: Read**, not the Global API Key. The endpoint is derived from your account id, so there is no URL to paste and no chance of the doubled-path mistake.

Pick a model that lists **function calling** in the catalog. A reviewer that can't call tools can't read the diff, so a model without it fails in a confusing rather than obvious way. `@cf/zai-org/glm-5.2` (the default) and `@cf/moonshotai/kimi-k2.7-code` both do.

> **Why this needs a translator, and `cloudflare` doesn't.** Workers AI models are served only over an OpenAI-compatible schema — [Cloudflare's REST API docs](https://developers.cloudflare.com/ai-gateway/usage/rest-api/) state that the Anthropic-shaped `/ai/v1/messages` endpoint does *not* serve `@cf/` models — and Claude Code speaks nothing but the Anthropic Messages API. So this provider starts a [LiteLLM](https://docs.litellm.ai/docs/anthropic_unified/) proxy inside the container as an Anthropic→OpenAI translator, and points Claude Code at it. It's baked into the image (pinned; override with `--build-arg LITELLM_VERSION=…`), listens on **loopback only**, and runs only for this provider and `openai`. Every other provider still talks straight to its endpoint with no extra process. Your Cloudflare token stays behind the translator: it's taken out of the environment at startup and handed to the translator process alone, and Claude Code is given a random per-container key instead, so a PR that tries to prompt-inject its way to your credentials won't find them in the environment. (The translator runs as the same user as the reviewer, so a determined attempt could still read it out of `/proc`.) Set `LITELLM_PORT` if 4000 is taken.
>
> Bundling it roughly doubles the image (~1.1GB to ~1.9GB) — it drags in Python and LiteLLM's dependency tree. That only affects `PROVIDER=workersai` and `PROVIDER=openai`; the other providers ignore it entirely, but they do carry the bytes.
>
> If a model rejects the translated requests, set `LITELLM_DEBUG=1` to log the actual request bodies to `litellm.log`. They include your token, so turn it back off for unattended runs.
>
> The translator is started before the first review pass and waited on, and re-checked every cycle — if it dies, the container fails loudly instead of grinding through passes that can't reach a model. `docker exec <container> cat litellm.log` has its output.
>
> **And one more hop, for the Kimi models.** LiteLLM leaves the `content` field out entirely on an assistant message that carries only a tool call. That's legal OpenAI and glm-5.2 accepts it, but the Kimi models reject it outright — `Invalid value at messages[N].content` — and Claude Code produces such a message on *every* tool call, so those models would fail on essentially every review. So a small normalizer (`workersai-shim.py`, ~150 lines of Python standard library) runs between the translator and Cloudflare and fills in `content: ""`. It has to be a separate process because the omission happens in LiteLLM's output, after the translation its own plugin hooks can reach. Like the translator, it's loopback-only and this provider only; `SHIM_PORT` moves it off 4001 and `SHIM_NORMALIZE=0` removes it, though there's little reason to — an empty string is valid for every model, so it's one path that always gets exercised rather than a special case for one family. Its output is in `shim.log`.

### OpenAI

```bash
PROVIDER=openai
OPENAI_API_KEY=<key from platform.openai.com/api-keys>
# REVIEW_MODEL=gpt-6.1-sol   # the default
```

Claude Code only speaks Anthropic's API, so this provider runs the same bundled LiteLLM translator as [`workersai`](#cloudflare-workers-ai), with the same loopback bind, startup wait, per-cycle check and `LITELLM_DEBUG`/`LITELLM_PORT` settings. The OpenAI key gets the same treatment as the Cloudflare token: only the translator process holds it, and Claude Code gets the per-container key.

The translator talks to OpenAI over the **Responses API**, the opposite of `workersai`. `gpt-6.1-sol` only calls tools over Responses, and Chat Completions serves it only for requests without tools. There's no normalizer either, because OpenAI accepts the message shape the Kimi models reject.

Any `REVIEW_MODEL` that calls tools over the Responses API should work. Run `claudebox.sh test` against a model before you leave it unattended.

### Cloudflare AI Gateway

`PROVIDER=cloudflare` points the reviewer at an AI Gateway, and `GATEWAY_UPSTREAM` says which upstream that gateway fronts — Claude Code speaks to each of the three differently. It defaults to `anthropic`, the one upstream where it changes nothing; name `bedrock` or `vertex` explicitly, since each reads a different base-URL variable and switches the wire protocol. `REVIEW_MODEL` is always required, because each upstream names models its own way.

| `GATEWAY_UPSTREAM` | Set these | Example `REVIEW_MODEL` |
| --- | --- | --- |
| `anthropic` | `ANTHROPIC_BASE_URL` (`…/<GATEWAY_ID>/anthropic`) + `ANTHROPIC_API_KEY` (an **Anthropic** key — see below) | `claude-opus-4-8` |
| `bedrock` | `ANTHROPIC_BEDROCK_BASE_URL` (`…/aws-bedrock/bedrock-runtime/<AWS_REGION>/`) + `ANTHROPIC_CUSTOM_HEADERS` | `us.anthropic.claude-opus-4-5-v1:0` |
| `vertex` | `ANTHROPIC_VERTEX_BASE_URL` (`…/google-vertex-ai/v1`) + `ANTHROPIC_VERTEX_PROJECT_ID` + `CLOUD_ML_REGION` + `ANTHROPIC_CUSTOM_HEADERS` | `claude-opus-4-5@20251101` |

This is a **gateway-only** path, deliberately: the gateway holds the cloud credentials and Claude Code skips its own AWS/GCP auth, so the entrypoint sets `CLAUDE_CODE_USE_BEDROCK`/`CLAUDE_CODE_USE_VERTEX` and `CLAUDE_CODE_SKIP_BEDROCK_AUTH`/`CLAUDE_CODE_SKIP_VERTEX_AUTH` itself. Don't set those four yourself — a value that contradicts your `GATEWAY_UPSTREAM`, or one asking Claude Code to authenticate to AWS/GCP directly, is a startup error rather than something quietly overridden. There are no AWS or GCP credentials in this container and nothing mounts any, so on `bedrock` and `vertex` the `cf-aig-authorization` header **is** the only credential — hence `ANTHROPIC_CUSTOM_HEADERS` being required there. For the same reason, those two arms drop any `ANTHROPIC_BASE_URL`/`ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` left in the environment, so a stale key can't confuse which endpoint is really in use.

On the `anthropic` upstream, `ANTHROPIC_API_KEY` and `ANTHROPIC_CUSTOM_HEADERS` are **two different credentials**: the first is an Anthropic API key for the upstream, the second is the gateway token. Cloudflare's page shows the gateway token reused as `ANTHROPIC_API_KEY`, which works only if the gateway has a stored provider key to inject — otherwise Anthropic answers `x-api-key header is required`, which Claude Code reports as the misleading "Invalid API key". Note also that `ANTHROPIC_AUTH_TOKEN` is *not* an equivalent alternative here the way it is for `PROVIDER=custom`: Anthropic accepts `Authorization: Bearer` only for OAuth subscription tokens, so a console key put there starts up cleanly and then fails every request. The entrypoint warns if you do that.

```bash
PROVIDER=cloudflare
GATEWAY_UPSTREAM=bedrock
REVIEW_MODEL=us.anthropic.claude-opus-4-5-v1:0
ANTHROPIC_BEDROCK_BASE_URL=https://gateway.ai.cloudflare.com/v1/<ACCOUNT_ID>/<GATEWAY_ID>/aws-bedrock/bedrock-runtime/us-east-1/
ANTHROPIC_CUSTOM_HEADERS=cf-aig-authorization: Bearer <CF_AIG_TOKEN>
```

### Reusing your existing `claude` login

With `PROVIDER=anthropic` you can authenticate the reviewer with the same subscription/OAuth credentials `claude` already uses on your machine, instead of a separate API key. The container has its own home and can't see your host credentials automatically, so pick one of:

- **Long-lived token (recommended, cross-platform).** On your host run `claude setup-token` (needs a Pro/Max/Team/Enterprise plan) and pass the result as `CLAUDE_CODE_OAUTH_TOKEN` in your `.env`. This is Anthropic's supported headless/CI path and works regardless of host OS.
- **Mount your credentials (Linux host only).** Bind-mount your host `~/.claude` into the reviewer's home so Claude Code finds `~/.claude/.credentials.json` itself — the launcher's `--mount-claude` flag does exactly this:

    ```bash
    ./claudebox.sh run --repo /path/to/repo --mount-claude
    # which adds:  -v "$HOME/.claude:/home/reviewer/.claude"   # NOT :ro — see below
    ```

  Caveats: mount it **read-write** (Claude Code refreshes the token and a `:ro` mount fails on refresh); the 0600 file must be readable by the container's `reviewer` user; and a **macOS** host keeps these credentials in the Keychain, not a file, so there's nothing to mount — use the token instead.

Whichever provider you pick, the entrypoint pins **every** model tier (`ANTHROPIC_MODEL` and each `..._DEFAULT_OPUS/SONNET/HAIKU/FABLE_MODEL`, plus the legacy `..._SMALL_FAST_MODEL`) to your one `REVIEW_MODEL`. On a non-Anthropic backend that's required: it has no Opus/Sonnet/Haiku models, so if a subagent or alias requested an un-overridden tier, Claude Code would error out on an unknown model. On Anthropic it's a deliberate simplification — one model does every part of the review, including any subagent work.

## Running on Codex (ChatGPT subscription)

`PROVIDER` picks a backend for Claude Code. `AGENT=codex` swaps Claude Code out for the [Codex CLI](https://github.com/openai/codex), which runs on your ChatGPT subscription instead of per-token billing. A different model reviewing than the one that wrote the code is the premise of this whole tool, so this suits Claude-written code well.

```bash
./claudebox.sh build
./claudebox.sh codex-login           # once: open the printed URL in any browser, enter the code
./claudebox.sh run --repo /path/to/repo --agent codex
```

Or put `AGENT=codex` in your env file and leave the flag off. The model defaults to `gpt-6.1-sol`; set `REVIEW_MODEL` to pick another. `PROVIDER` and its credentials are ignored, with a warning.

- **Its own login.** `codex-login` signs a Docker volume, `claudebox-codex`, in to your ChatGPT account. It's deliberately separate from your Mac's `codex` login: Codex refresh tokens are single-use, so two copies of one login sign each other out. For the same reason, only one Codex container runs per host, and the launcher refuses to start a second. `./claudebox.sh codex-login --status` shows whether the volume is signed in, and a container started without a login stops at once and tells you to run `codex-login`.
- **The volume holds a whole-account credential.** It's your ChatGPT login, not a scoped API key. At every startup the entrypoint deletes everything in the volume except `auth.json`, because Codex reads instruction files from there and the reviewer can write to it.
- **kindex and Linear work.** A mounted kindex store and `LINEAR_API_KEY` behave as they do under Claude, read-only. The keys are kept in files the reviewer's shells cannot see in their environment. kindex is required: if its server fails to start, the pass fails and the log says so. Linear is optional, so an outage skips it with a warning, and its tools can be missing from a pass's first request.
- **Usage limits.** When you hit your plan's limit, the loop keeps every session and backs off for `LIMIT_BACKOFF_SECONDS`. If you spend a reset, the next poll carries on where it stopped. Codex can also switch to a cheaper model by itself at a limit, and there's no setting to stop that. If the loop sees a switch, it logs a warning, finishes the PR it was on, and then backs off rather than reviewing more on a model you didn't choose.

## Running on DeepSeek Harness (Ollama Cloud)

`AGENT=dsh` runs every review through [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`), DeepSeek's own coding agent, with its model served by Ollama Cloud. The point is the harness: DeepSeek V4.1 Flash's December build makes parallel tool calls, and dsh is what runs them in parallel.

```bash
./claudebox.sh build
./claudebox.sh run --repo /path/to/repo --agent dsh
```

Or put `AGENT=dsh` in your env file. It needs `OLLAMA_API_KEY`, the same key the default `ollama` provider uses. The model defaults to `deepseek-v4.1-flash:1214`, pinned to that dated build because the undated tag still names the October one. Set `REVIEW_MODEL` to any model Ollama Cloud serves. `PROVIDER` is ignored, with a warning.

- **A developer preview.** dsh promises breaking changes between releases and says it has had no security audit. The image pins it (`DSH_VERSION`), and the container, the unprivileged user and the scoped token stay the safety boundaries, as they are for the other agents.
- **The reviewed repo stays out of its instructions.** Out of the box dsh loads a repo's `AGENTS.md`, `CLAUDE.md` and skill folders. claudebox turns all of those off, and turns off dsh's telemetry and its reporting to DeepSeek, through a patch baked into the image. The build fails if a dsh upgrade renames any plugin the patch turns off.
- **kindex and Linear work.** A mounted kindex store and `LINEAR_API_KEY` behave as they do under Claude. If a server fails to start, the pass carries on without it and the log says so.
- **`gh` is signed in through its config file.** dsh strips tokens from the environment of every shell it runs, `GITHUB_TOKEN` included, so the entrypoint stores the token in `gh`'s own config. `gh` checks a token as it saves it, so a classic token needs the `read:org` scope. Fine-grained tokens have no scopes to check.

## How it works

The reviewer runs **one Claude session per PR per mode per persona**. Each cycle the reviewer enumerates the candidate PRs (see [PR selection](#pr-selection)), works out each one's review mode, then reviews it with each persona enabled for that mode in its own session: a pair's first review starts a new session with that mode's review prompt; later cycles `--resume` that pair's session with the mode's followup prompt, so a persona remembers what it already flagged and avoids duplicate comments. The PR number is substituted into the prompt's `{{PR}}` token.

### Two review modes

There are two kinds of review, and a GitHub label picks which one a PR gets.

- Label a PR **`plan`** and it is reviewed as a proposal: all eight personas, a prompt that tells them to review the proposal rather than code, and an explicit instruction not to ask for tests or error handling in code nobody has written yet.
- Leave it unlabeled and it gets the code review: five personas and a prompt built around the diff, with Adversarial also checking the tests (see below).

Change the label with `PLAN_LABEL`. Nothing else has to change to keep today's behavior: an operator who never labels anything sees exactly the code review, since every unlabeled PR is code mode. The match is exact and case-sensitive: `PLAN_LABEL=Plan` will not match a label named `plan`, and every PR silently reviews as code mode with no warning to tell that apart from nobody having labeled anything.

Labeling a PR is a review-weakening control, not just a routing switch: plan mode drops Adversarial's test check entirely and tells every persona not to ask about tests or error handling. That's the right tradeoff when labeling requires triage permission, but it means a repo where every contributor has write access is a repo where any contributor can turn off that scrutiny on their own PR.

Put a plan in a PR the same way you put code in one. Write the design document on a branch, open the PR, add the label, and the reviewer reads the diff as the proposal. When you revise the plan in response to a comment, push the revision to the same branch: each persona resumes its own session, reads the new revision knowing what it already said about the old one, and drops the points your revision settles.

A plan review is built to converge. Each persona's findings carry a severity, and on a plan only two kinds get posted: `blocking`, meaning the plan cannot work as written or builds the wrong thing, and `should-fix`, meaning a decision in it is worse than an alternative the reviewer can name. Edge-case behaviour, retry counts, state names and the like are left to the spec for the phase that builds them, and a flaw in something a revision added to answer an earlier finding is first answered by asking whether it should exist at all. The bar also rises with the rounds: round 1 reads the whole plan, round 2 reads only your revisions, and from round 3 on a persona posts only `blocking` findings and treats the architecture as settled. After `PLAN_MAX_ROUNDS` rounds (default 4) that persona stops reviewing the plan, even when you push again. The log says "Finished reviewing" for such a PR, and a new container starts the count over unless [`PERSIST=1`](#keeping-state-across-containers) kept it.

With `PR_IDS`, where each PR's labels are looked up one at a time, a lookup that fails skips that PR for the cycle with a warning in the log and retries it next cycle. It is never guessed into the wrong mode, because a wrong-mode review posts real comments you would have to go and delete. The other four selectors read their labels from the `gh pr list` call that finds the PRs in the first place, so there is no per-PR lookup to fail: a failed listing simply yields no candidates that cycle, and the log says so.

A persona is an angle of attack, borrowed from [advocate](https://github.com/jmcentire/advocate): Red Team wants the change to survive assault, Adversarial wants its logic to hold under challenge, Sage wants it simplified, Subject Matter Expert wants a peer to sign off, User wants a stranger to navigate it, Good Friend applies the 3am test, and Pat Helland wants every fact to have exactly one owner. These are **plan-review** personas on loan. advocate wrote them to interrogate a proposal before the work happens, which is why plan mode runs all of them and code mode runs the four that survive contact with a diff: `user` and `good_friend` were written against designs and whole projects, so on a narrow diff they reach for material that is not in it, and `helland` looks for ownership and reconciliation defects across system boundaries, which most diffs never cross.

The eighth persona is claudebox's own. Minimalist (`minimalist`) treats every line as a liability and wants each part of the change to trace back to a stated requirement: the PR's title and body, the ticket it links, or the callers and tests already in the repo. It raises speculative parameters, defensive checks for inputs no caller can produce, and code nobody needs, and it never asks for anything to be added. Sage asks whether the approach could be simpler; Minimalist asks whether this line could go. It runs in both modes by default. All eight ship in both modes, so you can opt any of them into code review with `PERSONAS` if you want it.

Personas are deliberately **blind to each other**. Nothing tells a persona to defer to another's comments, because that would anchor it to a review it did not do, and avoiding that kind of group-think is the reason this tool exists. Overlapping findings between two angles of attack are a signal that something is worth two comments, not noise to suppress. Each comment is signed with the persona that raised it, e.g. `-claudebox (Red Team)`.

**A cycle is (candidate PRs x that PR's personas) sessions, and a PR's personas run at the same time.** The reviewer takes one PR, starts all of that PR's personas together, waits for every one of them to finish, and only then moves to the next PR. So four PRs and five personas is still twenty reviews before `REVIEW_INTERVAL_SECONDS` starts counting, but they take about four PRs' worth of wall clock rather than twenty reviews' worth, and a plan-labeled PR contributes eight sessions rather than five. Set `--persona` to one name for the cheapest code-mode run; it does not touch `PLAN_PERSONAS`, so a labeled PR still costs eight sessions until you set that too.

A PR nobody has touched since its last review is not re-reviewed. What brings it back is a new head commit, or a comment or review from anybody other than claudebox — the reviewer signs its own with `-claudebox` and reads an unsigned comment as somebody acting on the PR. Because of that, `REVIEW_INTERVAL_SECONDS` is a *poll* interval rather than a review interval, and its default is low (60s): a poll that finds nothing changed costs one lightweight `gh` call, not a persona fan-out, so checking often is cheap. A push that only merges the base branch into the PR, or rebases it, doesn't bring it back either, unless the merge carries conflict fixes or other edits. `SETTLE_SECONDS` (default 30) holds a PR back from the poll right after it changes, so a burst of a few pushes in a row costs one review instead of one per push. Set `REVIEW_ON_CHANGE=0` to go back to reviewing every candidate on every poll.

The PR is the unit of fan-out because it is what bounds how much of your usage allowance is in flight at any moment: one PR's worth of passes, never the whole candidate list at once. `--max-concurrent-passes N` (or `MAX_CONCURRENT_PASSES`) caps it further, to at most N of a PR's personas at a time; `1` reviews one persona at a time, which is what the reviewer did before this. Nothing is ever killed mid-pass, including when one persona hits a usage limit: a killed pass may have posted some of its findings and not others, so the rest of the PR's personas are left to finish and the cycle ends after them.

> **Concurrency changes what the reviewer is told, and what it can do.** All of a PR's personas share one git working copy, so a persona running `git checkout` would change the diff its siblings are reading mid-review. Two things stop that, and both switch on only when a mode really does run more than one persona at once. The reviewer is told the working copy is shared and to read the change through `gh pr diff`/`gh pr view` rather than writing to it — and that instruction is appended to your `REVIEW_PROMPT`/`FOLLOWUP_PROMPT` override too, one of only two things that ever reach the reviewer on top of a prompt you supplied (the other is a line saying which review round this is). And the working clone's `.git` is made read-only for the whole run, lifted only for the cycle's own `git fetch`, so a persona that tries anyway gets a permission error instead of corrupting the review. `MAX_CONCURRENT_PASSES=1` turns both off, in every mode, whatever your persona lists say.

```bash
# Every invocation carries --strict-mcp-config, and --mcp-config as well when a
# Linear key produced a config to point it at. The "--" is load-bearing:
# --mcp-config is variadic, so without it the prompt would be parsed as another
# MCP config path.

# a (PR, mode, persona) pair's first review — new session
claude -p --output-format stream-json --verbose --dangerously-skip-permissions \
  --model <REVIEW_MODEL> --append-system-prompt <that persona's prompt> \
  --strict-mcp-config [--mcp-config ~/mcp.json] \
  -- <that mode's review prompt, with {{PR}} replaced by the PR number> <the round line>
# later cycles — resume that pair's session
claude -p --resume <that pair's session id> --output-format stream-json --verbose \
  --dangerously-skip-permissions --model <REVIEW_MODEL> \
  --append-system-prompt <that persona's prompt> \
  --strict-mcp-config [--mcp-config ~/mcp.json] \
  -- <that mode's followup prompt, with {{PR}} replaced> <the round line>
```

Each pass streams as `stream-json`; the reviewer pretty-prints the events live to its log (so `docker logs -f` shows the play-by-play) and takes the session id out of the same stream to resume that pair next cycle. Log lines from inside a pass are prefixed with the pair that produced them, e.g. `[14:22:07] [#12 code/sage] …`.

**The container runs two programs, in two languages.** `entrypoint.sh` does startup: the hardening checks, `gh`/`git` auth, the provider environment, the working clone, and the Workers AI translator when one is configured. Then it `exec`s `reviewer/review_loop.py` and hands the container over.

That Python loop is the supervisor. It controls cadence (`git fetch`, enumerate PRs, review one PR at a time with its personas running together, then sleep), keeps an in-memory (PR, mode, persona)→session map, so a PR whose label changes starts fresh in its new mode instead of resuming a session that was reviewing it as something else, and starts a fresh session for a pair if its pass fails (so that persona may re-comment once on that PR). Claude itself uses `gh` (and read-only `git`) to inspect the PR and post one comment per finding, attached to the line of the diff it is about so each finding has its own thread. A finding with no line to attach to is an ordinary PR comment. `MAX_PASSES_PER_SESSION` rotates a pair's session after N passes to bound its context growth (per pair).

The line between them is what each half produces. Building an environment for a child process is a job shell handles well. Holding structured state per task is not, and that state is all the loop is: which pairs are still owed a review, which session each one resumes, where a cut cycle stopped, whether a failure was a usage limit or a dead endpoint. Almost every bug this thing has had lived on the second side of that line. Nothing about running or configuring it changed with the move, and `reviewer/` is standard-library Python, so the image installs nothing extra to run it.

`MAX_CYCLES` says how many cycles to run before the process exits. Unset or `0` is forever, which is what an unattended container wants; `MAX_CYCLES=1` gives you a single pass over the candidate PRs that you can watch to the end. The launcher has no flag for it, so put it in your env file if you want `./claudebox.sh test` to stop on its own.

The round line says which review round this is, and it goes at the end of the prompt because Claude Code records the first pass's system prompt and sends it again on every resume. In the system prompt it would tell round 3 to review the whole PR as round 1. Keeping the system prompt the same also lets a resumed pass reuse the provider's prompt cache. `--append-system-prompt` is still passed on *both* forms, since older releases of Claude Code forget it on resume.

A pass that fails on a usage or rate limit is treated differently from one that fails for any other reason: it keeps its session, ends the cycle once the rest of that PR's personas have finished instead of walking the remaining PRs into the same limit, and waits `LIMIT_BACKOFF_SECONDS` (default 1800). Dropping the session there would make the next attempt re-read the whole PR and re-post findings already posted, spending more of the allowance that just ran out.

A cycle cut short does not simply start over, and it remembers two things. It remembers the PR it was cut at, and the next cycle begins at the PR *after* it, wrapping around, so an allowance that only covers a few passes per backoff window works its way through the whole set instead of reviewing the first few PRs forever. And it remembers which personas were owed: the ones the limit prevented, plus every persona of every PR the cycle never reached. When the rotation comes back round to a PR that is owed something, it runs only what it owes, because the rest of that PR's personas already had their turn. Both the skipped pairs and the owed ones are named in the log. That memory is in-process, so a container restart loses it and the next cycle starts at the first PR with nothing owed, unless you set [`PERSIST=1`](#keeping-state-across-containers).

Three failures in a row that are **not** limits — connection refused, a dead translator, a gateway 502 — also end the cycle, with a log line saying so, on the ordinary `REVIEW_INTERVAL_SECONDS` rather than the backoff. Each such failure drops its pair's session, so walking the rest of the list into a dead endpoint would cost a duplicate-comment burst per pair. The count is taken once per PR, after its personas finish, and any successful pass on that PR resets it — a success anywhere means the provider is alive.

> Why not `/loop`? Claude Code's `/loop` needs a live *interactive* session — scheduled wake-ups only fire while a session is running and idle, and headless `-p` mode exits after each response. The supervisor's own loop plus `--resume` gives the same continuous, context-retaining behavior while staying headless and crash-safe.

## The `claudebox.sh` launcher

`claudebox.sh` wraps the whole lifecycle — build, run, logs, shell, stop, status — and bakes in the required hardening flags so you can't forget them. It's the easiest way to drive the container; `docker` is always there if you'd rather do it by hand ([Run](#run) shows the raw commands).

```bash
./claudebox.sh --help                          # self-describing reference
./claudebox.sh build
./claudebox.sh run --repo /path/to/your/repo   # detached + hardened
./claudebox.sh run --repo /path/to/your/repo --mount-claude   # reuse your `claude` login
./claudebox.sh run --repo /path/to/your/repo --export-sessions   # export transcripts to host ~/.claude
./claudebox.sh logs                            # follow the play-by-play
./claudebox.sh test --repo /path/to/your/repo  # one-off, foreground, --rm
./claudebox.sh stop
./claudebox.sh config validate .github/claudebox.json   # check a hosted-App config offline
```

**Per-repo config & naming.** Run the launcher from inside a repo's working copy and it
infers everything from the cwd, announcing each inference loudly:

- **Env file:** it auto-selects `.env.claudebox` (preferred) or `.env` from the current
  directory, so a repo can carry its own claudebox credentials in `.env.claudebox` without
  disturbing the project's own `.env`. Override with `--env-file PATH`.
- **Repo:** defaults to the current directory (override with `--repo PATH`).
- **Repository to review:** `GITHUB_REPOSITORY` from the env file, or the repo's `origin` remote
  when the env file leaves it empty. See [Which repository](#which-repository).
- **Container name:** derived as `claudebox--<org>--<repo>` from `GITHUB_REPOSITORY` (in the
  env file) or the repo's git `origin` remote — e.g. `claudebox--mrjoy--hordes-of-orcs-next`.
  This is what lets several claudeboxes run at once, one per repo. Override with `--name`.

The same inference runs for `logs`, `shell`, `stop`, and `status`, so from a repo's working copy
`claudebox logs` / `stop` target that repo's container with no flags. Add `--tail` to `run`
to start the container and immediately follow its logs.

Add `--dry-run` to any command to print the exact `docker` invocation without running it. The sections below document the underlying `docker` commands the launcher assembles.

### Keeping state across containers

A new container normally starts new review sessions, and a new session takes several times as long as a resumed one. Set this in the repo's `.env.claudebox` and what the reviewer remembers is kept in a directory on your host, so a recreated container carries on where the last one stopped:

```
PERSIST=1
```

The launcher reads it from the env file it uses, and there is no flag. `claudebox.sh test` leaves the directory alone, so you can try another model while the reviewer runs.

It keeps the review sessions, their round counts, what each persona last reviewed, what a usage limit left owing, and the `PR_NEW` cutoff. It works with all three agents, through `docker stop`, a rebuild or a crash. A review that was running when the container died is done again from the start, and may repeat a comment it had already posted. With `--mount-claude` or `--export-sessions`, the unfinished session file is kept beside the restored one as `<file>.interrupted`.

The directory is `<repo>/.claudebox/state/<container name>/<agent>`. The launcher puts a `.gitignore` in `.claudebox` so git never sees it. `PERSIST_DIR=/some/dir` in the same file picks another place, which `--no-repo` needs. It has to be an absolute path or start with `~/`. It has to be a directory only claudebox uses: a review pass can read and change everything in it, so claudebox won't start on one that holds other files. Two containers can't share one directory, and the second refuses to start. To start over, stop the container and delete the directory.

Some changes start clean, and the log says so: another model, another agent version after a rebuild, or adding or dropping `--export-sessions`. The old records are kept as `claudebox-state.json.rejected`. A few things behave differently from a container without it:

- **`PLAN_MAX_ROUNDS` holds across restarts.** Raise it or delete the directory to have a finished plan reviewed again.
- **A changed persona** starts new sessions under Claude Code and Codex, which can't take new persona text in an old session.

With plain `docker`, `PERSIST` does nothing but log a warning. Create the directory yourself and add `-v /some/dir:/claudebox-state -e STATE_DIR=/claudebox-state`.

> **Safety trade-off:** the container can write to this directory, and a review pass runs in YOLO mode. A pass that a malicious PR has taken over could rewrite a review session's history or mark PRs as reviewed. Without `PERSIST` that ends with the container; with it, the next one inherits it. It could also fill your disk. Configuration, instructions and credentials are never read back from the directory, and nothing on your host reads it. Leave it off for repos that take PRs from strangers, and delete the directory if you suspect anything.

> **Host caveat:** on a **native Linux host** the container's `reviewer` user (uid 1001) can't write to a directory you own. The reviewer then warns and runs without saving. `sudo chown -R 1001 <the directory>` fixes it.

### Exporting review sessions to your host

By default the reviewer's Claude Code transcripts live on the container's
ephemeral filesystem and vanish when it's removed. `--export-sessions` writes
them to your host `~/.claude` instead, filed under the **same** project folder
your host `claude` uses for this repo — so you can compare in-container review
sessions against your own sessions for the repo (e.g. in a session-viewer tool)
and have them grouped together.

```bash
./claudebox.sh run --repo /path/to/your/repo --export-sessions
```

It works by two coupled steps: it bind-mounts your host
`~/.claude/projects/<repo-folder>` into the container read-write, and it runs
the review clone at your repo's *host path* inside the container so Claude Code
encodes the session folder to that same `<repo-folder>` name. It therefore
requires a mounted repo (it can't be combined with `--no-repo`). If you're
already using `--mount-claude`, all of `~/.claude` is mounted, so the narrow
mount is skipped and only the path alignment is added.

> **Safety trade-off:** this bind-mounts one host session folder **read-write**
> into a container running in YOLO mode — the container can read and rewrite
> *this repo's* transcripts. The mount is deliberately narrow (just this one
> repo's folder), so every other project's transcripts stay untouched. It's
> off by default; enable it only when you want the export.

> **Host caveat:** this reliably works on **macOS/Windows Docker Desktop**,
> which squashes bind-mount ownership to your host user. On a **native Linux
> host**, the container's `reviewer` user (uid 1001) may not be able to write
> to a host folder owned by your uid, so the export can silently fail to
> write — same caveat as `--mount-claude`.

## Build

```bash
./claudebox.sh build     # or: docker build -t claudebox .
```

### Tests

Provider wiring — which credential and endpoint variables each `PROVIDER` ends up handing Claude Code — is covered by a test suite that needs no Docker, network, or credentials:

```bash
./test-python.sh                 # unit tests for the review loop
./test-providers.sh              # all cases
./test-providers.sh cloudflare   # only cases whose label matches
./test-personas.sh               # persona selection and the per-persona loop
./test-shim.sh                   # the workersai normalizer
bash -n entrypoint.sh && bash -n claudebox.sh   # syntax only
python3 -m py_compile reviewer/*.py             # the same, for the Python
```

`test-python.sh` covers the review loop itself, which is Python: prompt assembly against captured fixtures, persona resolution, PR selection and label routing, usage-limit classification, the stream formatter, and the cycle bookkeeping — the resume point after a cut cycle, the consecutive-failure count, session rotation. It runs in under a second and needs nothing installed. What the bash suites below check is the environment the loop gets handed, down to which credential var ends up set. Everything the loop then decides with it is checked here.

It stubs `gh`/`git`/`claude`, plus `curl`, `sleep`, and a `python3` that dispatches on the script path (the Workers AI normalizer is faked, the review supervisor is the real one), and checks either the startup error the entrypoint refused with or the exact environment it built. That's a narrow claim on purpose: it proves the wiring matches intent, not that a provider accepts it. Before trusting a newly configured provider unattended, do one live `./claudebox.sh test --repo …` and watch it actually get a response.

`test-personas.sh` covers persona selection and the per-persona review loop. It runs **two** cycles rather than one, because the property that matters most cannot be observed in a single cycle: a resumed pass has only the system text it is given again, so the assertion that has to exist is that a *resumed* pass still carries its persona and its own round. It captures one dump per `claude` invocation and asserts the invocation count, each invocation's argv, the resume targets, and the usage-limit path. It also covers review-mode routing: that a labeled PR resolves the plan persona set and the plan prompts, that an unlabeled PR in the same cycle resolves the code set, that a PR gaining the label starts a fresh session rather than resuming a code-mode one, and that an override written for one mode never reaches the other.

`test-shim.sh` covers the `workersai` normalizer, which the suite above only ever sees stubbed. It runs the real script against a local echo server — still no Docker, network, or credentials — and checks the content injection *and its restraint* (nothing else in the request is rewritten), that a streamed response is relayed as it arrives rather than buffered to the end, and that the listener stays on loopback.

## Run

1. Create the GitHub token with **only** these permissions (fine-grained token, scoped to the target repo):
   - Contents: **Read**
   - Pull requests: **Read and write** (read PRs/diffs, post comments)
   - Issues: **Read and write** (PR comments use the issues API)
2. Get the credential for your provider:
   - **Ollama Cloud** (default): an API key from the [Ollama settings page](https://ollama.com/settings/keys) → `OLLAMA_API_KEY`.
   - **Anthropic**: set `PROVIDER=anthropic` and provide either an API key from the [Anthropic Console](https://console.anthropic.com/) → `ANTHROPIC_API_KEY`, or reuse your existing `claude` login → [Reusing your existing `claude` login](#reusing-your-existing-claude-login).
   - **Cloudflare AI Gateway**: set `PROVIDER=cloudflare`, `GATEWAY_UPSTREAM` (`anthropic`/`bedrock`/`vertex`), a `REVIEW_MODEL`, and that upstream's base URL plus its credential. See [Cloudflare AI Gateway](#cloudflare-ai-gateway).
   - **Custom endpoint**: set `PROVIDER=custom`, `ANTHROPIC_BASE_URL`, a `REVIEW_MODEL`, and `ANTHROPIC_AUTH_TOKEN` (or `ANTHROPIC_API_KEY`). See [Choosing a provider](#choosing-a-provider).
3. Fill in env vars (copy `.env.example` to `.env`):

    ```bash
    cp .env.example .env   # then edit
    ```

4. Run, seeding from your **primary repo**. Only its `.git` is mounted, read-only at `/repo/.git` — the reviewer clones that and never sees your working tree. It's a long-running unattended service, so run it **detached** (`-d`), give it a **name** so you can attach to its logs, and let it **restart** if it crashes. Easiest via the launcher:

    ```bash
    ./claudebox.sh run --repo /path/to/your/repo
    ./claudebox.sh logs                            # watch it (see Monitoring)
    ```

    which is exactly this `docker run`:

    ```bash
    docker run -d --name claudebox --restart unless-stopped --init \
      --env-file .env \
      -v /path/to/your/repo/.git:/repo/.git:ro \
      --cap-drop ALL \
      --security-opt no-new-privileges \
      --pids-limit 512 \
      --memory 4g \
      claudebox

    docker logs -f claudebox   # watch it (see Monitoring)
    ```

    For a quick one-off test, run it in the foreground with `--rm` (ephemeral — the container and its logs are removed on exit):

    ```bash
    ./claudebox.sh test --repo /path/to/your/repo
    # equivalently:
    docker run --rm -it --init --env-file .env -v /path/to/your/repo/.git:/repo/.git:ro --cap-drop ALL --security-opt no-new-privileges --pids-limit 512 --memory 4g claudebox
    ```

On startup the reviewer makes a cheap **local clone** of `/repo/.git` into its own writable working dir — it reuses the local git object store, so no objects are downloaded over the network, and your repo is never written to. It then repoints `origin` at GitHub and fetches only the new PR refs each cycle.

**Why only `.git` and not the whole repo.** That startup clone is the only thing that ever reads the mount; nothing touches it again for the rest of the container's life. A whole-repo mount would leave every ignored file in your tree — a Unity `Library/`, nested worktrees, build output — reachable to a reviewer that decides to go wandering, and on a VirtIO-backed mount (Docker Desktop on macOS) walking a tree that size can pin file descriptors hard enough to take the host down. Mounting the object store alone means there is nothing there to walk. The mount point is unchanged (`REPO_PATH`, default `/repo`), so if you drive `docker run` by hand and mount the whole repo at `/repo:ro`, its `.git` sits at the same place and everything still works.

The mount is optional: if you omit it, the reviewer does a full network clone of `GITHUB_REPOSITORY` on startup. Seeding from your primary repo just avoids that initial download.

> **Note:** seed from the *primary* repo, not a `git worktree` of it. A worktree keeps its objects in the parent repo and only holds a link back to it, so a worktree mounted on its own is structurally unusable inside the container. In a worktree `.git` is a file rather than a directory, so `claudebox.sh` refuses one at startup and says so.

### Hardening (enforced)

Because the loop runs unattended in YOLO mode, the command above locks the container down. What each flag buys you:

- `--cap-drop ALL` — drop all Linux capabilities; the reviewer needs none.
- `--security-opt no-new-privileges` — block privilege escalation via setuid.
- `--pids-limit 512` — cap runaway process spawning. The limit counts threads, and a Codex pass runs about 50, so the launcher raises its default to 2048 under `AGENT=codex`.
- `--init` — not a security boundary, and the entrypoint doesn't check for it. It runs an init process as PID 1 that reaps processes a review pass orphans. Without it each one stays a zombie and holds a PID slot until the container restarts.
- `--memory 4g` — bound memory use.

The entrypoint **verifies these on startup** and refuses to run if a security boundary is missing: it aborts when running as root, or without `no-new-privileges`, or without `--cap-drop ALL`. The two resource bounds (`--pids-limit`, `--memory`) only print a `WARN` if absent, since they cap runaway use rather than form a safety boundary. To run somewhere these checks don't apply (e.g. a non-Docker runtime, or a deliberate test), set `ALLOW_UNHARDENED=1` to downgrade the hard failures to warnings.

Don't add `--read-only` to the root filesystem: the loop needs to write its working copy under the user's home.

## Monitoring

The reviewer logs its whole heartbeat — and a live play-by-play of each pass — to stdout. The detached, **named** container from [Run](#run) (named `claudebox--<org>--<repo>`) is what makes its logs attachable. `./claudebox.sh logs` / `shell` / `status` re-derive that name from the cwd, so they cover the common views with no flags; the raw commands:

```bash
docker logs -f claudebox          # follow live  (./claudebox.sh logs)
docker logs --tail 100 claudebox  # last 100 lines
docker logs --since 10m claudebox # last 10 minutes
```

Each cycle you'll see the scaffolding (`Fetching latest refs…`, `Starting review pass (new|resuming session <id>)…`, `Review pass complete (session <id>, pass N)`, rotations, `Sleeping Ns…`, and `WARN:` lines on failures) interleaved with the streamed pass detail:

```text
  ▸ session <id> started
  → Bash: {"command":"gh pr list ..."}
  ← <tool result, truncated>
  ✓ result (success): <Claude's summary of the pass>
```

Other useful views:

```bash
docker exec -it claudebox bash    # poke around inside:
#   gh auth status                          # token working?
#   gh pr list                              # what it sees
#   git -C ~/work/repo log --oneline -5     # working-clone state
docker stats claudebox            # CPU / memory / network
```

The real deliverable, of course, is on GitHub — the comments it posts. Watch those with `gh pr list --repo owner/repo` and `gh pr view <num> --repo owner/repo --comments`.

## Configuration

All configuration is via environment variables — see `.env.example`. Always required:

- `GITHUB_TOKEN`
- `GITHUB_REPOSITORY` (`owner/repo`), unless `claudebox.sh` can take it from the mounted repo's `origin` remote (see [below](#which-repository))
- exactly one PR selector (see [PR selection](#pr-selection) below)

### Which repository

With `GITHUB_REPOSITORY` unset or empty, the launcher reads `owner/repo` from the mounted repo's `origin` remote, prints it, and passes it to the container. It accepts HTTPS and SSH URLs on `github.com`, and SSH host aliases such as `git@work:owner/repo`. A remote on any other host stops it with an error. A value in the env file always wins.

Set it yourself in three cases: `origin` is your fork and the PRs are on the upstream repo, you use `--no-repo`, or you run `docker` without the launcher.

### Reasoning effort

`EFFORT` takes `low`, `medium`, `high`, `xhigh` or `max` for every agent and provider. Anything else stops the container at startup.

| Setup | Asked for when `EFFORT` is unset |
| --- | --- |
| Claude Code, most models | `high` |
| `PROVIDER=workersai` | nothing, so Cloudflare's default (`max` for glm-5.2) |
| `AGENT=codex` with `gpt-6.1-sol` | `low` |
| `AGENT=dsh` | nothing, so Ollama's default |

What a level does is up to the model. Older Claude models such as Sonnet 4.5 ignore it, and Cloudflare's glm-5.2 only has `high` and `max`, so it treats `low` and `medium` as `high`. Try a level with `claudebox.sh test` before you leave it running, because a provider can also refuse one it doesn't know. Under `AGENT=dsh` a session keeps the last level it was given, so after you remove `EFFORT`, sessions kept with `PERSIST=1` stay at the old level until they're replaced.

### Providers and options

Provider selection and its credential (see [Choosing a provider](#choosing-a-provider)):

- `PROVIDER` — `ollama` (default), `anthropic`, `custom`, or `cloudflare`
- The credential for that provider: `OLLAMA_API_KEY` (ollama); for anthropic one of `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` / a mounted `~/.claude` (see [Reusing your existing `claude` login](#reusing-your-existing-claude-login)); `ANTHROPIC_BASE_URL` + `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` (custom); or, for cloudflare, `GATEWAY_UPSTREAM` and that upstream's base URL and credential (see [Cloudflare AI Gateway](#cloudflare-ai-gateway))

Optional:

- `REVIEW_MODEL` (provider-specific default; **required** for `PROVIDER=custom` and `PROVIDER=cloudflare`)
- `EFFORT` (`low`, `medium`, `high`, `xhigh` or `max`; unset leaves it to the agent) — how hard the model reasons; see [Reasoning effort](#reasoning-effort)
- `ANTHROPIC_CUSTOM_HEADERS` (optional on any provider; **required** for `GATEWAY_UPSTREAM=bedrock`/`vertex`) — extra request headers, `Name: value` per line
- `REVIEW_INTERVAL_SECONDS` (default `60`) — how often the reviewer polls; a poll that finds nothing changed costs one `gh` call, not a review, so this is a poll interval and not the delay between reviews
- `REVIEW_ON_CHANGE` (default on) — `0` reviews every candidate PR on every poll, the whole-cadence behavior from before change-driven re-review existed
- `SETTLE_SECONDS` (default `30`, `0` disables it) — how young a PR's newest change has to be before this poll leaves it for the next one, so a burst of pushes costs one review instead of one per push; only takes effect while `REVIEW_ON_CHANGE` is on, since `REVIEW_ON_CHANGE=0` has no settle window to wait out
- `MAX_CYCLES` (how many review cycles to run before exiting; unset or `0` runs forever, `1` gives a one-shot run)
- `REVIEW_PROMPT` (a (PR, persona) pair's first review, new session; uses the `{{PR}}` token)
- `FOLLOWUP_PROMPT` (a pair's resumed review; uses the `{{PR}}` token)

  > The default prompts tell the reviewer how to work within the minimized token: pass an explicit `--json` field list to `gh pr view`, and don't use `gh pr checks` at all. Both need a permission a fine-grained PAT can't be granted — a bare `gh pr view` implicitly fetches `statusCheckRollup` and fails outright, which reads like a broken token rather than a missing permission. **If you override `REVIEW_PROMPT`/`FOLLOWUP_PROMPT` you get your text verbatim, so carry those constraints over yourself** (or add them via the `_SUFFIX` variables, which apply to overrides too). Verbatim has one exception with every agent, and a second with all but `AGENT=dsh`, where one line saying which review round this is goes at the very end. The first: when a PR's personas run concurrently, the shared-worktree constraint is appended to your override as well, after your `_SUFFIX`, and `MAX_CONCURRENT_PASSES=1` removes it. CI status is simply unavailable to the reviewer; it judges the code, not the build.
  >
  > The defaults name no review topics. They tell each persona to review from its own angle and nothing else, because a topic list in the prompt makes every persona review every topic and post the same findings. Keep that in mind when you write an override: a list of things to look at in your `REVIEW_PROMPT` reaches every persona.
  >
  > Code-mode Adversarial also checks the tests, for a failure mode plain "review the tests" doesn't catch: a PR whose new tests pass unchanged with the production change reverted. Its persona turns that into a procedure it runs per added test. It works out which lines of the non-test change the test depends on, mentally reverts them, and asks whether the test would still pass. It also tries the related mutations (a moved boundary, a negated condition, a deleted error branch, a constant return) and looks for as-implemented smells: assertions that restate the implementation, recompute the expected value the same way the code does, assert a mock's own stubbed return, or freeze current output as a snapshot. It lives in the persona, so overriding the prompt keeps it, and dropping `adversarial` from `PERSONAS` drops it.
- `REVIEW_PROMPT_SUFFIX` / `FOLLOWUP_PROMPT_SUFFIX` (append extra instructions to the corresponding prompt — default or overridden; also supports the `{{PR}}` token)
- `PLAN_REVIEW_PROMPT` / `PLAN_FOLLOWUP_PROMPT` and `PLAN_REVIEW_PROMPT_SUFFIX` / `PLAN_FOLLOWUP_PROMPT_SUFFIX` (the plan-mode counterparts of the four above, used for a PR carrying `PLAN_LABEL`; same `{{PR}}` token, same verbatim-override rule and the same two exceptions to it)

  > The bare names are code mode, so tuning your code-review prompt never changes what a plan PR is asked. The URLs, ids, credentials and selector values above each have one matched pair of surrounding quotes stripped at startup; the eight prompt variables deliberately do not, because a quote at either end of free text can be exactly what you meant to send. That is an exemption, not a safety net: quote nothing in your env file, since `docker run --env-file` keeps quotes literally and several values here are stripped by nothing at all.
- `PLAN_LABEL` (default `plan`), the GitHub label that routes a PR to plan mode; see [Two review modes](#two-review-modes)
- `PLAN_MAX_ROUNDS` (default `4`; how many rounds each persona reviews a plan PR before it stops, `0` = no cap; see [Two review modes](#two-review-modes))
- `MAX_PASSES_PER_SESSION` (rotate a session to a fresh one every N passes, per (PR, mode, persona) pair; `0` = never). A rotated pair is reviewed again on the next poll even if its PR hasn't changed, so this costs tokens on a quiet PR. To save them, use the next setting.
- `SESSION_MAX_IDLE_SECONDS` (default `7200`, or `0` under `AGENT=dsh`; `0` = never) starts a fresh session for a pair whose last one has sat this long, when that pair is next due for a review. By then the provider has usually dropped its cached copy of the history, and resuming would pay full price to read it all again. dsh resumes anyway, because Ollama's session and weekly limits count time and a fresh session takes longer. On an Ollama plan billed per token, `7200` is a little cheaper.
- `MAX_CONCURRENT_PASSES` / `--max-concurrent-passes` (how many of a PR's personas review it at the same time; unset or `0` is all of them, `1` reviews one at a time — see [Personas](#personas))
- `LINEAR_API_KEY` (optional Linear ticket context; use a **read-only** key — see [Linear ticket context](#linear-ticket-context))
- `--no-kindex` / `--kindex-profile NAME` / `--kindex-dir DIR` (launcher flags, not env vars) control the reviewer's read-only kindex graph access, on by default when `kin` is on your `PATH`; see [kindex knowledge graph](#kindex-knowledge-graph)
- `VOYAGE_API_KEY` (optional kindex vector search; see [kindex knowledge graph](#kindex-knowledge-graph))
- `PERSIST` (default off; `1` turns it on) and `PERSIST_DIR` keep the reviewer's state for the next container. The launcher acts on them, and there is no flag; see [Keeping state across containers](#keeping-state-across-containers)
- `--export-sessions` (launcher flag, not an env var) — export review transcripts to the host and align the session folder; see [Exporting review sessions to your host](#exporting-review-sessions-to-your-host)

### PR selection

Set **exactly one** of these (or pass the matching launcher flag), except that `PR_NEW` may also be paired with `PR_ASSIGNEE` or `PR_AUTHOR`. Zero, or any other combination, is a startup error. `PR_EXCLUDE`, `OLDEST_FIRST` and `SKIP_DRAFTS`, below the table, are not selectors and go with any of them.

| Env var | Launcher flag | Reviews |
|---|---|---|
| `PR_ALL=1` | `--all` | all open PRs |
| `PR_ASSIGNEE=login` | `--assignee login` | open PRs assigned to that user |
| `PR_AUTHOR=login` | `--author login` | open PRs opened by that user (an app's login carries an `app/` prefix, e.g. `app/dependabot`) |
| `PR_IDS=12,15,20` | `--prs 12,15,20` | exactly those PR numbers, each once even if you list it twice |
| `PR_SEARCH=is:open label:x` | `--search "…"` | PRs matching a gh search query (you control state) |
| `PR_NEW=1` | `--new` | open PRs created after this container started (cutoff captured once at startup, reset on restart unless `PERSIST=1` keeps it) |

`PR_NEW` is the one selector that pairs with a second selector: set it alongside `PR_ASSIGNEE` or `PR_AUTHOR` (`--assignee login --new`, `--author login --new`) to review only that user's PRs opened after startup. Those pairs stay off the search API, filtering the listing by `createdAt` itself, so they work on a privilege-minimized token even though `PR_NEW` alone does not. `PR_ASSIGNEE` and `PR_AUTHOR` cannot be combined with each other.

`PR_EXCLUDE=1630,1754` (`--exclude 1630,1754`) takes those PR numbers out of whatever the selector finds, so `--author alice --exclude 1630,1754` reviews every open PR alice opened except those two. It is not a selector itself: it goes with any selector, the `PR_NEW` pairs included, and it never counts toward the exactly-one rule. An excluded PR is never looked up, under `PR_IDS` included. A non-numeric entry is a startup error.

`OLDEST_FIRST=1` (`--oldest-first`) walks the candidates oldest-created first. Without it the list selectors go newest first, which is the order `gh pr list` returns, and `PR_IDS` keeps the order you wrote. The sort is by PR number, since GitHub numbers a repo's PRs in the order they were opened; it never uses `updatedAt`. It combines with any selector. The list selectors fetch at most 100 open PRs, the newest 100, so in a repo with more than that the oldest few are never candidates in either order.

`SKIP_DRAFTS=1` (`--no-drafts`) leaves PRs in draft status out of every cycle, whichever selector found them. Once it is marked ready for review it is a candidate again, and the change gate treats it like any other PR: one never reviewed gets its first review, and one reviewed before it went back to draft is reviewed again only if it has a new commit or comment. The log names the drafts it skipped each cycle. Converting a PR to draft also drops what a usage limit left owed on it, as closing it would.

> **`PR_SEARCH` and `PR_NEW` need a token that can search.** Both are backed by GitHub's issue/PR search, which returns nothing for a fine-grained PAT — so on a privilege-minimized token they silently find no PRs. `PR_ALL`, `PR_ASSIGNEE`, `PR_AUTHOR`, and `PR_IDS` avoid search (`PR_ASSIGNEE` and `PR_AUTHOR` list open PRs and match the login themselves), so they work with a PR-read-only token. Use a classic PAT with `repo` scope if you need the search-backed selectors.

All eight prompt variables use a `{{PR}}` token (substituted with the PR number), and `MAX_PASSES_PER_SESSION` applies per (PR, mode, persona) pair.

### Personas

| Variable | Flag | Default | Meaning |
|---|---|---|---|
| `PERSONAS` | `--persona` | `red_team,adversarial,sme,minimalist,sage` | Code-mode personas. Comma list of ids, or `all`. Order is honoured. An unknown name is a startup error. |
| `PLAN_PERSONAS` | — | all eight | Plan-mode personas. Same spelling and the same rules as `PERSONAS`. |
| `PLAN_LABEL` | — | `plan` | The GitHub label that puts a PR in plan mode. |
| `MAX_CONCURRENT_PASSES` | `--max-concurrent-passes` | `0` (all of them) | How many of a PR's personas review it at the same time. `1` reviews one at a time. Not a non-negative integer is a startup error. |
| `PERSONA_DIR` | — | `/opt/claudebox/personas` | Where definitions are read from. Point it at a read-only mount to supply your own set. |
| `LIMIT_BACKOFF_SECONDS` | — | `1800` | How long to wait after a pass fails on a usage or rate limit, instead of `REVIEW_INTERVAL_SECONDS`. |

Available ids in both modes: `red_team`, `adversarial`, `sage`, `sme`, `user`, `good_friend`, `helland`, `minimalist`. `aggregate` is reserved.

`PERSONA_DIR` holds one tree per mode: `code/` and `plan/`, each with its own eight definitions and its own `_shared.md`. A definition file is frontmatter (`label`, `success`) plus a body that becomes the pass's system prompt; the tree's `_shared.md` is appended to every body in it and carries the output contract and the independence rule. If you mount your own directory, it needs both subdirectories, and a flat directory of `.md` files is a startup error that says so. It also needs a definition for every id the selectors resolve to: with `PERSONAS` and `PLAN_PERSONAS` unset that is the default sets, which now include `minimalist`, so a tree carrying only advocate's seven refuses to start with `unknown persona 'minimalist'` until you add the file or set both selectors. Both trees are read and validated at boot whether or not any PR is currently labeled, so a broken plan persona stops the container instead of surfacing the first time somebody adds a label.

Each persona multiplies the sessions per cycle, and a plan-labeled PR runs eight of them by default rather than five. On a fixed-price plan the binding resource is usage allowance, so start with one or two personas and widen once you have seen what a cycle costs you.

A PR's personas run at the same time, so widening the set costs allowance rather than wall clock. `MAX_CONCURRENT_PASSES` caps how many of them are in flight at once, which is the knob to reach for when the provider starts rate-limiting you or the container runs into its `--memory` ceiling: every concurrent pass is another `claude` process inside the same limits. Setting it to `1` reviews one persona at a time and also switches off the shared-worktree instruction and the read-only `.git` that concurrency brings with it, in every mode.

### Linear ticket context

Set `LINEAR_API_KEY` and the reviewer also reads the Linear ticket a PR references — its description *and* its comments, where later feedback and revised requirements usually live — and raises divergence from what the ticket asked for as a finding, alongside the usual code findings. Unset, nothing about the review changes. This only happens with the default prompts, though (the plan-mode defaults carry the same Linear stanza): the Linear instructions are appended to those defaults, not injected independently, so if you override either prompt, your prompt runs verbatim (bar the two additions described under `REVIEW_PROMPT` above) with the Linear MCP server available but no instruction to use it — tell the reviewer yourself to consult the ticket if you want that behavior with a custom prompt. If you just want to add your own instructions on top of the defaults (Linear stanza included), `REVIEW_PROMPT_SUFFIX`/`FOLLOWUP_PROMPT_SUFFIX` are the cleaner route — they append to whichever prompt is in effect instead of replacing it.

Get a key from **Settings → Security & access → Personal API keys**. Linear's MCP server accepts an API key straight through as an `Authorization: Bearer` header ([Linear docs](https://linear.app/docs/mcp)), so there is no interactive OAuth step and the loop stays headless.

> **Use a read-only key.** Linear lets you restrict a personal API key to `Read`. The reviewer runs with `--dangerously-skip-permissions`, so a write-capable key would let an unattended session modify your tickets. Like `GITHUB_TOKEN`, the key's scope can't be inspected from inside the container — minimizing it is on you.

Read-only bounds what the reviewer can change, not what it can see: a personal API key is scoped to your whole Linear workspace, not to the one ticket a PR claims to reference. The reviewer already treats PR titles, bodies, and diffs as untrusted input, and it can post PR comments — so Linear ticket content becomes a second untrusted input channel into a permission-skipped session, and a hostile or careless PR body can in principle steer it into reading unrelated tickets and pasting their contents into a comment on a possibly-public PR. Don't enable `LINEAR_API_KEY` on repos that take PRs from untrusted contributors, and prefer a key from an account with minimal Linear visibility over your main one.

The entrypoint writes the key into a generated MCP config at `$HOME/mcp.json` (mode `600`), and the review loop passes that file to Claude Code with `--mcp-config`. Every review pass also runs with `--strict-mcp-config`, whether or not Linear is configured: the reviewed repo is untrusted input, and strict mode means a repository that ships its own `.mcp.json` can't get MCP servers of its choosing loaded into a permission-skipped session.

### kindex knowledge graph

If the reviewed repo has a [kindex](https://github.com/jmcentire/kindex) knowledge graph on the host, the reviewer gets a read-only copy of it: recorded decisions, constraints, open questions, prior findings, searchable through the kindex MCP tools alongside Linear. It's on **by default** whenever `kin` is on your `PATH` and you're mounting a repo: `claudebox.sh` resolves the store the same way kindex itself would for that repo, mounts the store itself read-only, and the container makes its own private copy before it refreshes each review cycle. `--no-repo` skips this resolution, since there's no repo to resolve it against; give `--kindex-profile` or `--kindex-dir` to name a store anyway.

Reviewers get five kindex tools, whichever agent runs them: `search`, `show`, `list_nodes`, `changelog` and `ask`. kindex runs behind a small filter that offers those and refuses everything else, so a reviewer can't record anything, even in its own copy.

**The exposure: reviewers can read the whole resolved store, and can post anything they read there onto a PR.** kindex has no per-PR or per-persona scoping, and nothing here adds one. The reviewer's write channel is PR comments, so whatever's in the graph can end up in a comment on a possibly-public PR. How well that's contained comes down to how you've partitioned kindex profiles on your host; a repo that falls back to your default profile exposes everything in it.

Three launcher flags control it:

- `--no-kindex`: don't give the reviewer a kindex graph at all.
- `--kindex-profile NAME`: use this named profile instead of whatever kindex would otherwise resolve.
- `--kindex-dir DIR`: mount this data directory directly (it must hold a `kindex.db`), skipping resolution entirely.

Both overrides work under `--no-repo` too. `--kindex-profile` then resolves from your current directory rather than the repo, since there isn't one; `--kindex-dir` never asked kindex anything to begin with.

**Vector search is optional.** Put `VOYAGE_API_KEY` in your env file and the reviewer's kindex searches also match on meaning, using the embeddings already stored in your host graph. Without it, search runs on keywords and graph links alone, as it always has. With it, each search query the reviewer runs goes to Voyage AI to be embedded, and that query text can come from the PR under review; nothing else in the graph is sent, and the container never embeds nodes. The key is handed to the kindex MCP server alone and removed from the reviewer's environment, so a pass running `env` won't print it. That doesn't stop a hijacked pass from finding it, since the MCP server runs as the same user, which is the same exposure `LINEAR_API_KEY` has. Only the embeddings your host already made are searched: vectors kindex writes for nodes newer than the last snapshot come with the next cycle's refresh, and a host using a non-default kindex embedding config gets no vector hits in the container.

The container never opens your live store: it's mounted read-only as a source, and the loop copies it into the container before anything queries it, verifying the copy before use. Nothing the reviewer does can write back to your host graph.

Rebuild after upgrading kindex on the host. `claudebox.sh build` pins the image's kindex to your host's `kin --version`, so an image older than the schema your store was written with fails the first snapshot at startup with a message telling you to rebuild; an older host schema is migrated into the copy instead of refused. Upgrading kindex on the host while a container is already running shows up later instead, at the next cycle's refresh, as a WARN that keeps the last good snapshot until you rebuild.

## Hosted config (preview)

`.github/claudebox.json` configures the hosted GitHub App, which is still being built. When the App reviews a repo, it will read this file from the repo's default branch, and org-wide defaults from the same path in the org's `.github` repository. Local mode doesn't read it. A container started with `run` or `test` logs one line at startup when the reviewed repo carries the file, and keeps taking its configuration from the env file (`.env.claudebox`).

The design names YAML for this file. It's JSON for now, by a founder ruling, with the design's keys, nesting and meaning:

```json
{
  "$schema": "https://raw.githubusercontent.com/MrJoy/claudebox/main/schema/claudebox.schema.json",
  "version": 1,
  "trigger": "auto",
  "profile": "main",
  "plan": { "label": "plan", "personas": "all" },
  "code": { "personas": "red_team,adversarial,sme,sage" },
  "max_concurrent_personas": 0,
  "rounds": { "cap": 4 },
  "kindex": { "store": "none" }
}
```

The `$schema` line points an editor at `schema/claudebox.schema.json` for completion and squiggles. The loader is stricter than the schema, and the loader decides. An unknown key is an error rather than a silent fall back to the org default, and so is an unknown `version` (a missing one means 1). A repo file overrides the org file key by key. An invalid repo file falls back to the org defaults; when the org file is invalid too, the repo isn't reviewed. The persona fields take the same selector syntax as `PERSONAS` and `PLAN_PERSONAS`.

Check a file before you commit it:

```bash
./claudebox.sh build                                    # once: validation runs inside the image
./claudebox.sh config validate .github/claudebox.json
./claudebox.sh config validate .github/claudebox.json --org path/to/org-defaults.json
./claudebox.sh config validate .github/claudebox.json --deploy claudebox.deploy.json --repo-name OWNER/NAME
```

It runs in a throwaway container with no network, the files mounted read-only, so it needs a built image. Without `--deploy` it checks the file's shape alone and says plainly that `profile`, `model`, `team` and `kindex.store` went unchecked, since only a deployment can judge those. With `--deploy`, it also checks the merged config against the operator's deployment file (`claudebox.deploy.json`): the profile exists, the model is one the profile allows, and the org kindex store is there and shared with this repo (that last check needs `--repo-name`). Whatever only the running App can know, such as whether a team exists or the repo is private, is printed as `NOT CHECKED HERE` and never counted as a pass. The repo file is judged strictly. A problem in it fails the run even though the App would fall back to the org defaults, and the output says which fallback would apply.

## Notes & caveats

- **Model names move fast, and there is no fallback.** `REVIEW_MODEL` must name a model your chosen provider actually serves; a wrong name is a hard error, not a silent fall-through to some other model. For Ollama the `:cloud` suffix is stable but exact versions change — browse [Ollama's model registry](https://ollama.com/search?c=cloud). For Anthropic, see the current model IDs in the [Anthropic docs](https://docs.anthropic.com/en/docs/about-claude/models).
- The token is the real safety boundary. Verify it has no write access beyond PR comments before running unattended.
- Because each (PR, persona) pair is reviewed in its own resumed session, each persona remembers what it already flagged on that PR and won't re-raise the same findings. If a pair's pass fails it starts a fresh session for that pair next cycle (losing that in-session memory), so that persona may occasionally re-comment after a failure — harmless, just noise. The session map is in-memory unless you set [`PERSIST=1`](#keeping-state-across-containers), but even without it a restart does not re-review a PR that nothing has happened to: if claudebox's last comment on it covers the current head and nobody has commented since, its personas wait for the next push or reply. A PR that has moved gets fresh sessions, and when the supervisor has posted a "No findings" (below) on an earlier commit, its personas review only what came after that commit. Otherwise each **persona** reviews the whole PR again, the same multiplier the interval note above warns about. Whenever a PR's comments can't be read, claudebox leaves it and tries again on up to three more polls, then reviews it. When every persona finishes a round with nothing to say, the supervisor posts one comment, `No findings at <commit>.`, signed `-claudebox (Supervisor)`, which is also what tells a restarted container that the PR was covered. When the personas only answered in threads, or somebody has commented since that comment went up and the next round finds nothing, it reads `No new findings at <commit>.` instead.
- Each session's context grows over time. Set `MAX_PASSES_PER_SESSION` to rotate a (PR, persona) pair's session to a fresh one every N passes and bound that growth (the trade-off: the new session forgets that pair's earlier passes, so that persona may re-raise findings once after a rotation). Left at `0`, a pair's session grows until it sits idle for `SESSION_MAX_IDLE_SECONDS` or the container restarts.

## Reference

- [Comparison of model price/performance for code review tasks](https://capy.ai/research/frontier-review)
