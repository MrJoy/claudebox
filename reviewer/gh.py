"""PR selection and review-mode routing.

Which PRs to review is chosen by exactly one selector env var. Review mode is
decided here too, at the one seam that already decides what gets reviewed at
all, so nothing downstream asks GitHub a second time.

Everything that reads gh output treats "exited 0 with nothing usable" as the
default hazard rather than an edge case. That is not defensiveness for its own
sake: a successful-but-empty label query once dropped a PR with no log line, and
an unguarded number field once produced a candidate PR literally named `null`.
"""

import json
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, FrozenSet, List, Mapping

import signals
from common import ConfigError, log


@dataclass(frozen=True)
class PRSnapshot:
    """One candidate PR as stage one sees it.

    head_oid and updated_at ride along in the call that was already being made
    for labels, so change detection costs no request on a cycle where nothing
    happened. A field gh did not return becomes "", which never matches a
    recorded fingerprint and so reviews the PR: the safe direction.
    """

    number: int
    mode: str
    head_oid: str
    updated_at: str
    draft: bool = False
    # The branch the PR merges into, for telling a base merge from a change.
    base_ref: str = ""


def pr_truthy(value) -> bool:
    """True when the value is a truthy flag: 1 / true / yes, any case.

    Deliberately does not strip: the shell version piped through `tr` without
    trimming, so " true" was falsy there and stays falsy here.
    """
    return (value or "").lower() in ("1", "true", "yes")


def parse_pr_ids(raw: str, var: str = "PR_IDS") -> List[int]:
    """Split a comma/whitespace-separated list into ints, refusing anything else.

    A repeated number is kept once, where it first appears. Everything after
    this counts by PR number, and a PR listed twice would be counted twice.

    var names the setting in the error, since PR_EXCLUDE takes the same list.
    """
    out: List[int] = []
    for token in (raw or "").replace(",", " ").split():
        # ASCII digits only, which is what the shell's `*[!0-9]*` case guard
        # accepted. A bare str.isdigit() gate is both too wide and too narrow:
        # it lets through characters int() then refuses ('\u00b2' among them),
        # turning a typo into an uncaught ValueError traceback, and it accepts
        # non-ASCII decimal digits, so PR_IDS=١٢ would quietly review PR 12.
        if not (token.isascii() and token.isdigit()):
            raise ConfigError(
                f"{var} contains a non-numeric value: '{token}' (expected e.g. 12,15,20)"
            )
        out.append(int(token))
    return list(dict.fromkeys(out))


def resolve_pr_selection(env: Mapping[str, str]) -> str:
    """Return the single active selector, or raise."""
    active: List[str] = []
    if pr_truthy(env.get("PR_ALL")):
        active.append("all")
    if env.get("PR_ASSIGNEE"):
        active.append("assignee")
    if env.get("PR_AUTHOR"):
        active.append("author")
    if env.get("PR_IDS"):
        active.append("ids")
    if env.get("PR_SEARCH"):
        active.append("search")
    # PR_NEW alongside PR_ASSIGNEE or PR_AUTHOR narrows that selector to PRs
    # created after startup instead of counting as a second selector.
    if pr_truthy(env.get("PR_NEW")) and not (env.get("PR_ASSIGNEE") or env.get("PR_AUTHOR")):
        active.append("new")

    if not active:
        raise ConfigError(
            "no PR selector set; provide exactly one of PR_ALL, PR_ASSIGNEE, "
            "PR_AUTHOR, PR_IDS, PR_SEARCH, PR_NEW (launcher: --all / --assignee "
            "/ --author / --prs / --search / --new)."
        )
    if len(active) > 1:
        raise ConfigError(
            "multiple PR selectors set; provide exactly one of PR_ALL, "
            "PR_ASSIGNEE, PR_AUTHOR, PR_IDS, PR_SEARCH, PR_NEW (PR_NEW may "
            "also be combined with PR_ASSIGNEE or PR_AUTHOR)."
        )
    selector = active[0]
    # Validate the ID lists up front so a bad value fails fast, not every cycle.
    if selector == "ids":
        parse_pr_ids(env.get("PR_IDS", ""))
    excluded_prs(env)
    return selector


def excluded_prs(env: Mapping[str, str]) -> FrozenSet[int]:
    """The PR numbers PR_EXCLUDE takes out of whatever the selector found.

    Not a selector: it narrows any of them, and it never counts toward the
    exactly-one rule.
    """
    return frozenset(parse_pr_ids(env.get("PR_EXCLUDE", ""), "PR_EXCLUDE"))


def skips_drafts(env: Mapping[str, str]) -> bool:
    """True when SKIP_DRAFTS (launcher --no-drafts) leaves draft PRs out."""
    return pr_truthy(env.get("SKIP_DRAFTS"))


def _stage_one_fields(env: Mapping[str, str]) -> str:
    """The --json list every stage-one gh call asks for.

    isDraft is asked for only when it decides something, so a run without
    SKIP_DRAFTS sends gh exactly what it sent before the option existed.
    """
    return "number,labels,headRefOid,updatedAt,baseRefName" + (",isDraft" if skips_drafts(env) else "")


def wants_new(selector: str, env: Mapping[str, str]) -> bool:
    """True when this run only reviews PRs created after startup."""
    return selector == "new" or (
        selector in ("assignee", "author") and pr_truthy(env.get("PR_NEW"))
    )


def order_snapshots(snapshots: List[PRSnapshot], env: Mapping[str, str]) -> List[PRSnapshot]:
    """The candidates this run walks, minus PR_EXCLUDE and drafts, in walking order.

    Left alone by default: gh lists newest-created first, and PR_IDS keeps the
    operator's own order. OLDEST_FIRST sorts by PR number ascending. GitHub
    hands out a repo's numbers in creation order, so that is creation order,
    and it needs no extra field that a PR object could arrive without. It is
    never updatedAt, which every claudebox comment moves.

    Under SKIP_DRAFTS a draft is left out, every cycle, and named in the log
    each time, so a PR that is missing from the reviews says why. Only a PR gh
    reported as a draft is skipped: a missing isDraft reads as ready.
    """
    excluded = excluded_prs(env)
    kept = [s for s in snapshots if s.number not in excluded]
    if skips_drafts(env):
        drafts = [s for s in kept if s.draft]
        if drafts:
            log("Skipping draft PRs: " + " ".join(f"#{s.number}" for s in drafts) + ".")
            kept = [s for s in kept if not s.draft]
    if pr_truthy(env.get("OLDEST_FIRST")):
        return sorted(kept, key=lambda s: s.number)
    return kept


def pr_modes(payload: Any, plan_label: str) -> List[PRSnapshot]:
    """Turn gh --json number,labels,headRefOid,updatedAt,baseRefName[,isDraft] output into snapshots.

    Accepts an array (gh pr list) or a single object (gh pr view). A PR carrying
    plan_label is plan mode; everything else is code mode, so an operator who
    never labels anything sees exactly the pre-modes behavior.
    """
    entries = payload if isinstance(payload, list) else [payload]
    out: List[PRSnapshot] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        number = entry.get("number")
        if not isinstance(number, int):
            continue
        labels = entry.get("labels") or []
        is_plan = any(
            isinstance(lbl, dict) and lbl.get("name") == plan_label for lbl in labels
        )
        out.append(PRSnapshot(
            number=number,
            mode="plan" if is_plan else "code",
            head_oid=entry.get("headRefOid") or "",
            updated_at=entry.get("updatedAt") or "",
            draft=entry.get("isDraft") is True,
            base_ref=entry.get("baseRefName") or "",
        ))
    return out


def _stderr_tail(result) -> List[str]:
    """The last few lines of gh's own stderr, ready to log.

    capture_output means gh no longer writes into the container log itself, and
    without this a rate limit, a 401 and a malformed --search query are the same
    generic WARN. Truncated for the reason the usage-limit line is: gh's stderr
    is not a stream that can be assumed credential-free.
    """
    text = getattr(result, "stderr", "") or ""
    return [f"  {line[:400]}" for line in text.splitlines()[-5:] if line.strip()]


def _assigned_to(entry: dict, login: str) -> bool:
    """True when this PR object lists `login` among its assignees.

    Case-insensitive, because GitHub logins are and the search-backed
    --assignee this replaced matched that way.
    """
    target = (login or "").lower()
    for a in entry.get("assignees") or []:
        if isinstance(a, dict) and (a.get("login") or "").lower() == target:
            return True
    return False


def _authored_by(entry: dict, login: str) -> bool:
    """True when this PR object's author is `login`, case-insensitively.

    gh reports an app's login with an `app/` prefix (`app/dependabot`), and
    that is the spelling PR_AUTHOR has to use to match one. A deleted account
    comes back as a null author and matches nobody.
    """
    author = entry.get("author")
    if not isinstance(author, dict):
        return False
    return (author.get("login") or "").lower() == (login or "").lower()


def _read_json(result) -> Any:
    if result.returncode != 0:
        return None
    text = (result.stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def enumerate_candidate_prs(
    selector: str,
    env: Mapping[str, str],
    run: Callable[..., Any] = subprocess.run,
    since: str = "",
) -> List[PRSnapshot]:
    """One PRSnapshot per candidate PR.

    since is the "new" selector's baseline: the moment the supervisor started,
    as an ISO-8601 UTC string. It is captured once by main and held fixed, so
    the window does not slide forward each cycle. Ignored by every other
    selector.
    """
    repo = env["GITHUB_REPOSITORY"]
    plan_label = env.get("PLAN_LABEL") or "plan"

    def gh_run(argv):
        try:
            return run(
                argv, capture_output=True, text=True, check=False
            )
        except OSError as exc:
            # A gh that cannot be spawned at all -- EAGAIN against
            # --pids-limit, ENOMEM against --memory, a gh that is not on PATH.
            # The shell's `|| true` treated that as an empty result, and an
            # empty cycle costs one log line where a traceback out of PID 1
            # restarts the container and loses the session map.
            return subprocess.CompletedProcess(argv, 1, "", f"could not run gh: {exc}")

    if selector == "ids":
        out: List[PRSnapshot] = []
        # Filtered before the lookups as well as after, so an excluded PR
        # costs no gh request.
        excluded = excluded_prs(env)
        for number in parse_pr_ids(env.get("PR_IDS", "")):
            if number in excluded:
                continue
            argv = [
                "gh", "pr", "view", str(number), "-R", repo, "--json",
                _stage_one_fields(env),
            ]
            result = gh_run(argv)
            got = pr_modes(_read_json(result) or [], plan_label)
            if got:
                out.extend(got)
            else:
                log(f"WARN: could not read labels for PR #{number}; skipping it this cycle.")
                for line in _stderr_tail(result):
                    log(line)
        return order_snapshots(out, env)

    base = ["gh", "pr", "list", "-R", repo]
    if selector == "all":
        argv = base + [
            "--state", "open", "--limit", "100", "--json",
            _stage_one_fields(env),
        ]
    elif selector in ("assignee", "author"):
        # Deliberately NOT `--assignee`/`--author`: both filters are
        # search-backed, and GitHub's issue/PR search returns nothing for a
        # fine-grained / privilege-minimized token, so the selector silently
        # saw no PRs. List open PRs the non-search way and match the login
        # below. PR_NEW's cutoff is matched below too, off createdAt, for the
        # same reason.
        fields = _stage_one_fields(env) + "," + (
            "assignees" if selector == "assignee" else "author")
        if wants_new(selector, env):
            if not since:
                raise ConfigError(
                    f"PR_NEW with PR_{selector.upper()} needs a baseline timestamp.")
            fields += ",createdAt"
        argv = base + ["--state", "open", "--limit", "100", "--json", fields]
    elif selector == "search":
        argv = base + [
            "--search", env["PR_SEARCH"], "--limit", "100", "--json",
            _stage_one_fields(env),
        ]
    elif selector == "new":
        # A search arm with a fixed query. main always passes since; an empty
        # one is a wiring bug, and `created:>` with nothing after it matches
        # every open PR -- the opposite of what "new" means -- so refuse it
        # rather than send it.
        if not since:
            raise ConfigError("the 'new' selector needs a baseline timestamp.")
        argv = base + [
            "--search", f"is:open created:>{since}", "--limit", "100",
            "--json", _stage_one_fields(env),
        ]
    else:
        raise ConfigError(f"unknown PR selector '{selector}'.")

    result = gh_run(argv)
    payload = _read_json(result)
    if selector in ("assignee", "author") and isinstance(payload, list):
        if selector == "assignee":
            matches, login = _assigned_to, env["PR_ASSIGNEE"]
        else:
            matches, login = _authored_by, env["PR_AUTHOR"]
        payload = [e for e in payload if isinstance(e, dict) and matches(e, login)]
        if wants_new(selector, env):
            # Both sides are GitHub's second-resolution UTC form, so string
            # order is time order. Strictly after, matching `created:>`.
            payload = [e for e in payload
                       if isinstance(e.get("createdAt"), str) and e["createdAt"] > since]
    if payload is None:
        # Deliberate departure from the shell, which logged the same
        # "No candidate PRs" line whether gh failed or there simply were none.
        log(f"WARN: `gh pr list` failed or returned nothing usable for selector '{selector}'.")
        for line in _stderr_tail(result):
            log(line)
        return []
    return order_snapshots(pr_modes(payload, plan_label), env)


def _is_inline_wrapper(review: Mapping[str, Any]) -> bool:
    """True for the bodiless review GitHub creates around an inline comment.

    Every inline comment and every thread reply belongs to a review, and one
    posted on its own gets a COMMENTED review with an empty body made for it.
    That body cannot carry the marker, so counting it would read each inline
    finding claudebox posts as a human event and re-review the PR forever. The
    comment inside it is in the inline lookup, which does test the marker. A
    bodiless approval or change request is a different state and still counts.
    """
    return review.get("state") == "COMMENTED" and not (review.get("body") or "").strip()


def _fetch_activity(number: int, env: Mapping[str, str],
                    run: Callable[..., Any], extra_fields: str = ""):
    """(view, inline) for one PR, or None when either call fails.

    `gh pr view` carries conversation comments and review submissions; inline
    diff comments are not in the reviews field, so they come from the REST
    endpoint. Neither asks for statusCheckRollup, which the
    privilege-minimized token cannot fetch.
    """
    repo = env["GITHUB_REPOSITORY"]

    def gh_run(argv):
        try:
            return run(argv, capture_output=True, text=True, check=False)
        except OSError as exc:
            return subprocess.CompletedProcess(argv, 1, "", f"could not run gh: {exc}")

    view = _read_json(gh_run([
        "gh", "pr", "view", str(number), "-R", repo,
        "--json", "comments,reviews" + extra_fields,
    ]))
    if not isinstance(view, dict):
        return None

    # Capped, not paginated. All this extracts is one max(), and claudebox's
    # own comment moves updatedAt, so every PR it reviews buys this lookup on
    # the following poll -- at a 60s interval an uncapped walk of a long-lived
    # PR's inline comments is several REST calls per PR per minute. Newest
    # first, one page: enough to find the newest unsigned comment in any
    # realistic case, and the failure it avoids is a rate limit, which degrades
    # to an empty candidate list and a reviewer that reviews nothing at all.
    # The page is 100 because personas post their findings inline now, so
    # claudebox's own comments fill this window: a round of five personas
    # answering a human reply must not push that reply off the page. A comment
    # claudebox posts during a group is among the newest, so the "No findings"
    # check, which compares id sets, always sees it.
    inline = _read_json(gh_run([
        "gh", "api",
        f"repos/{repo}/pulls/{number}/comments"
        "?sort=created&direction=desc&per_page=100",
    ]))
    if not isinstance(inline, list):
        return None
    return view, inline


def _entries(view: Mapping[str, Any], inline: List[Any]):
    """Every comment as (id, timestamp, body, commit).

    The commit is the one a comment records: an inline comment's
    original_commit_id (the commit it was posted on, where commit_id follows
    the line to later commits), a review's commit, and for a conversation
    comment only the head the supervisor's comment names. Ids carry a prefix
    per kind, since the three kinds number independently.
    """
    out = []
    for c in view.get("comments") or []:
        if isinstance(c, dict):
            out.append((f"c:{c.get('id')}", c.get("createdAt"), c.get("body"),
                        signals.no_findings_head(c.get("body"))))
    for r in view.get("reviews") or []:
        if isinstance(r, dict) and not _is_inline_wrapper(r):
            commit = r.get("commit")
            out.append((f"r:{r.get('id')}", r.get("submittedAt"), r.get("body"),
                        commit.get("oid") if isinstance(commit, dict) else None))
    for c in inline:
        if isinstance(c, dict):
            out.append((f"i:{c.get('id')}", c.get("created_at"), c.get("body"),
                        c.get("original_commit_id") or c.get("commit_id")))
    return out


def pr_signal(snapshot: PRSnapshot, env: Mapping[str, str],
              run: Callable[..., Any] = subprocess.run):
    """This PR's fingerprint, or None when GitHub could not be read.

    Two calls, made only for a PR whose updatedAt moved (see _fetch_activity).

    None is the fail-open value and the caller reviews the PR on it. That is
    the opposite of the ids selector's mode lookup, which skips on failure --
    there a wrong mode posts comments that cannot be taken back, and here the
    mode is already known from stage one, so the worst case is one redundant
    pass.
    """
    fetched = _fetch_activity(snapshot.number, env, run)
    if fetched is None:
        return None
    entries = _entries(*fetched)
    said = [(stamp, body, sha) for _i, stamp, body, sha in entries]
    own_head, own_since = signals.covered_head(said, snapshot.mode)
    return signals.Signal(
        head_oid=snapshot.head_oid,
        mode=snapshot.mode,
        newest_human=signals.newest_unsigned(
            (stamp, body) for _i, stamp, body, _sha in entries),
        own_head=own_head,
        own_head_since=own_since,
        own_finished=signals.finished_head((stamp, body) for stamp, body, _sha in said),
        base_ref=snapshot.base_ref,
    )


@dataclass(frozen=True)
class OwnComments:
    """What the "No findings" check reads about a PR, at one moment."""

    head_oid: str
    # Every comment, review and inline comment, signed or not. A persona that
    # forgot its signature has still posted, and so has a human mid-round;
    # either way "No findings" would read wrong beside it.
    comment_ids: FrozenSet[str]
    # True when the supervisor's comment for this mode already names this head, so a repeat
    # round nobody prompted (gate off, a session rotation) does not post again.
    posted_for_head: bool
    # True when a human has commented since that comment, so the next round
    # answers them and its result is worth saying again.
    human_since: bool = False
    # The signed ones among comment_ids that answer inside a thread. A signed
    # comment anywhere else may be a finding.
    reply_ids: FrozenSet[str] = frozenset()


def own_comments(number: int, env: Mapping[str, str], mode: str = "code",
                 run: Callable[..., Any] = subprocess.run):
    """OwnComments for this PR, or None when GitHub could not be read.

    The supervisor takes one before a group and one after it: a new id in the
    second means somebody posted. None never reads as "nothing posted"; the
    caller posts nothing on it. Only a supervisor comment from a round in `mode`
    counts as posted: a plan round's would keep a code round from saying it was
    done, and a restart takes nothing else for it (signals.finished_head).
    """
    fetched = _fetch_activity(number, env, run, ",headRefOid")
    if fetched is None:
        return None
    head = fetched[0].get("headRefOid")
    if not isinstance(head, str) or not head:
        return None
    entries = _entries(*fetched)
    said = [(stamp, body) for _i, stamp, body, _sha in entries]
    spoke = signals.supervisor_spoke(said, head, mode)
    return OwnComments(
        head_oid=head,
        comment_ids=frozenset(i for i, *_rest in entries),
        posted_for_head=bool(spoke),
        # The same second counts as since, as it does for the restart hold.
        human_since=bool(spoke) and signals.newest_unsigned(said) >= spoke,
        reply_ids=frozenset(
            f"i:{c.get('id')}" for c in fetched[1]
            if isinstance(c, dict) and c.get("in_reply_to_id")
            and signals.is_own(c.get("body"))),
    )


def post_no_findings(number: int, head_oid: str, env: Mapping[str, str],
                     new: bool = False, mode: str = "code",
                     run: Callable[..., Any] = subprocess.run) -> bool:
    """Post the supervisor's comment. True when gh accepted it.

    `new` picks "No new findings" over "No findings".
    """
    body = signals.no_new_findings_body if new else signals.no_findings_body
    argv = ["gh", "pr", "comment", str(number), "-R", env["GITHUB_REPOSITORY"],
            "--body", body(head_oid, mode)]
    try:
        result = run(argv, capture_output=True, text=True, check=False)
    except OSError as exc:
        log(f"WARN: could not run gh to post on PR #{number}: {exc}")
        return False
    if result.returncode != 0:
        for line in _stderr_tail(result):
            log(line)
        return False
    return True
