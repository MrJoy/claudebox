# Inline findings and threaded replies (issue #27)

## Why

Every persona posted each finding as a top-level PR comment. Five personas
produce one flat list. A reader cannot reply to a single finding in its own
thread, and nobody can resolve one.

## Goals

- A finding sits on the diff line that demonstrates it, with its own thread.
- A persona answers a human reply inside the thread it was made in.
- The privilege-minimized token needs no new permission.

## Non-goals

- Pull request reviews. See Approaches.
- Personas resolving threads. That is the author's call, and the GraphQL
  mutation is believed to need Contents write on a fine-grained token
  (unmeasured).

## Approaches

1. **Standalone inline comments, posted by the model through `gh api`
   (chosen).** Contract text only. Each comment succeeds or fails alone, and a
   refused line falls back to `gh pr comment`.
2. **One review per persona per pass (the issue's proposal).** GitHub holds
   one pending review per account per PR. Personas share one token and run
   concurrently, and that token is often the operator's own. One refused line
   rejects the whole review. The one thing it buys is a single notification
   per pass.
3. **A root-owned helper command that posts for the persona.** It would
   enforce the fallback and the signature in code. Deferred until logs show
   models fumbling the `gh api` call.

## Design

- `personas/{code,plan}/_shared.md`: "How to report what you find" gives the
  inline command, the fallback, and the no-reviews rule. A new "Replies to
  your findings" section gives the thread listing and the reply command.
  System prompt text, so it reaches resumed passes and operator overrides.
- `personas/code/sage.md`: sibling findings are mostly inline now, so Sage
  lists them and rebuts inside the sibling's thread.
- `prompts._ROUND_DELTA` and its plan twin: "your own most recent comment"
  may be on a line.
- `gh.pr_signal`: skip a bodiless `COMMENTED` review. GitHub creates one
  around every standalone inline comment and reply, its body cannot carry the
  marker, and counting it would re-review the PR on every poll. The inline
  lookup reads 100 newest where it read 30.
- Task prompts and their fixtures are unchanged.

## Not verified

No live pass has posted an inline comment yet. Run `claudebox.sh test`
against a scratch PR before trusting this unattended, and watch for a model
that mis-anchors lines or skips the fallback.
