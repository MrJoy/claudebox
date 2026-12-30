# Token efficiency: measurements and R&D candidates

Measured on 2026-12-28 from the session logs of four running containers, all on
`AGENT=dsh` with `deepseek-v4.1-flash:1214`: 1,647 passes over 103 PRs, code
mode only. Claude Code and Codex may spend differently.

| Tokens | Total |
|---|---|
| Uncached input | 291M |
| Cached input | 3,552M |
| Output | 29M |

| Round | Passes | Uncached input | Cached input | Posts, replies included |
|---|---|---|---|---|
| 1 | 514 | 98.6M | 1,979M | 582 |
| 2 | 440 | 54.1M | 660M | 155 |
| 3 and later | 675 | 128.5M | 881M | 28 |

A further 18 passes had no readable round. "Posts" counts `gh` commands that
posted something. It says nothing about whether a finding was right or how much
it mattered, which is the main reason the ideas below are candidates and not
changes.

## Already done

- A session idle for `SESSION_MAX_IDLE_SECONDS` (two hours) is replaced. The
  prompt cache was gone for 95% of resumes past two hours, and those 295 passes
  used 115.6M uncached tokens. **Off by default under dsh since:** it saves tokens
  and costs time. See "Time, not tokens".
- A push that only merges the base, or only rebases, is not reviewed. Replayed
  over the logged pushes, that skips about 20 of them, 80 passes and 12M
  uncached tokens. Another 30 base merges carried conflict fixes and are still
  reviewed.
- Tools a review never uses are off in all three agents.
- kindex offers five tools where it offered eighteen, and its server's guide no
  longer reaches the model. The five made 10,208 of 10,256 kindex calls in 1,680
  passes. See the table below.
- Every pass logs its token use, which is how to judge anything tried below.

What each agent sends about kindex, measured on 2026-12-29 with the image's CLIs
against a local fake API (claude 2.1.358, codex-cli 0.162.1, dsh 0.3.0-rc.2,
kindex 0.55.0), in characters of JSON:

| Agent | Tools offered | Tool definitions | Guide in the prompt | First request |
|---|---|---|---|---|
| dsh | 18, now 5 | 12,725, now 5,465 | whole, now none | 27,367, now 15,213 |
| Claude Code, tool search | 18, now 5 | names only | first 4,100 characters or so, now none | 22,889, now 18,171 |
| Claude Code, no tool search | 18, now 5 | 12,149, now 5,305 | the same, now none | 34,663, now 23,421 |
| Codex | 18, now 5 | none up front | none up front | 44,138, unchanged |

Codex hands a pass its MCP tools when it asks for them, with the guide joined to
each description: 94,676 characters for all eighteen, now 4,198 for the five.
These requests carried a one-word persona, so the totals are only good for
comparing before with after.

## Candidates

None of these is planned. Each gives something up, so each needs an experiment
first.

### 1. Fewer personas from round 3 on

372 passes at round 3 or later were set off by a push with no new comment. They
used 79M uncached tokens and made 5 posts.

Options: run Adversarial alone from round 3, or hold a late round until the PR's
diff has changed by more than some number of lines.

What it could cost: a late push that brings in a security hole gets no Red Team
pass. Before trying it, read those 5 posts, and the 23 others from late rounds,
and work out which persona found each one and whether it mattered.

### 2. Skip Sage when its siblings posted nothing

After round 1, Sage ran 149 times on a round where no other persona had posted.
Those passes used 15.2M uncached tokens and made 3 posts.

What it could cost: rebutting siblings is Sage's second job. Its first is
finding needless complexity in the code, and a quiet round says nothing about
that. Before trying it, read the 3 posts.

### 3. Read less of each file

`git show <ref>:<path>` made up 22% of all tool output, and results over 20,000
characters made up 35%. Everything a pass reads is carried by each later request
in that session.

Options: ask in the prompt for line ranges around the hunks, or cap what one
command can return.

What it could cost: findings that depend on code far from the hunk, which are
often the good ones. Before trying it, compare findings on the same PRs with and
without the limit.

## Measuring

The per-pass line is `tokens: N uncached in, N cached in, N out`:

    docker logs <container> 2>&1 | grep 'tokens:'

The ranking above leans on uncached input. For an Ollama plan with session and
weekly limits that is the wrong measure.

## Time, not tokens

Ollama's older plans meter GPU time, which depends on how long requests run; its
newer ones charge per token. A 429 that names a session or weekly limit means an
older plan. The nearest thing the logs hold is the time from a request going out
to its answer ending, in dsh's session files (`step/start` to
`assistant/message`). It includes any queueing.

Measured on 2026-12-29 over six hours of five containers, against the four days
above: 132 minutes of it per active hour, up from 48.

| Where it went | Share | Minutes a pass |
|---|---|---|
| Reviewed PRs back at round 1 after a restart | 41% | 6.6 |
| New PRs, round 1 | 36% | 3.5 |
| claudebox's own PRs, all rounds | 10% | 1.7 |
| Fresh sessions after two idle hours | 9% | 2.5 |
| Other later rounds | 3% | 0.3 |

An idle resume, which the fresh sessions replaced, took 0.9 minutes a pass. The
PRs were also larger, a median of 848 changed lines against 286. For its PR's
size a round 1 pass still took 20% longer than before. Turning the unused tools
off is one suspect: tool calls per request fell from 2.43 to 2.21. Nothing here
proves it.

Judge the candidates above by this measure before trying one on such a plan.
