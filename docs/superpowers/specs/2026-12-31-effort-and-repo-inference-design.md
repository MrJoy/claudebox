# `EFFORT`, and inferring the repository

Approved in conversation on 2026-12-31. Small enough that this is the plan too.

## What was asked for

One `EFFORT` setting for every model and agent where it means something, and no
need to write `GITHUB_REPOSITORY` when the mounted repo already says it.

## What was measured

Each CLI in the image (claude 2.1.358, codex-cli 0.162.1, dsh 0.3.0-rc.2, LiteLLM
1.95.0) ran against a local fake API with no key and no network.

| Setup | Unset | Level given |
| --- | --- | --- |
| Claude Code, default models | `high` | sent as is, new and resumed |
| Claude Code, sonnet-4-5 | a thinking budget | ignored |
| Codex, gpt-6.1-sol | `low` | sent as is, even a made-up one, new and resumed |
| dsh | nothing | refused unless the model entry declares it |
| LiteLLM, Responses (`openai`) | `high` | `xhigh` and `max` lowered to `high` |
| LiteLLM, chat (`workersai`) | nothing | dropped |

`CLAUDE_CODE_EFFORT_LEVEL` outranks `--effort`. A resumed dsh session that is given
no level keeps its last one, and fails if the model no longer declares it.

## Approaches

**Effort.** Chosen: one list of five levels, checked at startup, handed to each agent
in its own form, with LiteLLM told that its models take all of them. A table of
which model takes which level was turned down because it would go stale. Setting
only the environment variable was turned down because Claude Code alone reads one.

**Repository.** Chosen: the launcher reads the `origin` remote. The entrypoint could
have read it from the mounted `.git`, which would cover a hand-written `docker run`
as well, but it can't see the operator's URL rewrites, and the operator would only
learn the answer from the container's log.

## Decisions

- `EFFORT` unset changes no request.
- Any value but the five is a startup error, before the clone and the translator.
- There is no launcher flag. It goes in the env file, beside `REVIEW_MODEL`.
- A value in the env file always wins over the remote.
- `github.com` and SSH aliases (hosts with no dot) count as GitHub. Others are errors.
- `--no-repo` infers nothing, as with kindex: the current directory says nothing
  about which repo was meant.
- With nothing to go by, the launcher stops. It used to start a container that
  could only fail, over and over under `--restart unless-stopped`.

## Not checked

Whether each provider honors a level. That takes a live key: `claudebox.sh test`.
