# Issue 12: bounded doorbell prototype and measured evidence

Measured locally on 2026-12-21, using Windows PowerShell 5.1, Python 3.13.9,
GitHub CLI 2.104.0, Git 2.54.0.windows.1 and **codex-cli 0.160.0**.
No Codex configuration was edited.

## Findings: resume is not an interrupt or an Orca wake API

The installed CLI help establishes these forms:

```text
codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]
codex exec resume --last [PROMPT]
```

`--last` selects the latest recorded session in the current working directory;
`--all` disables cwd filtering. An explicit session UUID avoids accidentally
selecting a different task when another session becomes newest. The prototype
therefore pins a UUID; it does **not** use `--last` for live dispatch.

Actual results:

1. `codex exec resume --last --ephemeral --json <no-tool safety prompt>` in this
   task worktree exited **1** with `thread-store conflict: ... already has an
   active writer`. The existing owner was not interrupted. `--ephemeral` did not
   bypass that ownership check.
2. A new, isolated, no-tool probe was created in a task-owned temporary directory:
   `codex exec --sandbox read-only --model gpt-6.2-sol -c
   'model_reasoning_effort="low"' --json --skip-git-repo-check -C <probe-dir>
   <seed-prompt>`. It replied `PROBE_SEEDED`, exit **0**.
3. From that directory, `codex exec --sandbox read-only --model gpt-6.2-sol -c
   'model_reasoning_effort="low"' resume --last --json --skip-git-repo-check
   <continuity-prompt>` recalled a marker present **only in the preceding user
   turn**, replying `DOORBELL_CEDAR_4729 RESUMED`, exit **0**.
4. The sample's actual Windows command builder (PowerShell npm wrapper, pinned
   UUID, model, low effort, read-only sandbox and output file) was exercised
   against the same safe probe. With `--skip-git-repo-check` added only because
   this probe directory is outside Git, it returned
   `DOORBELL_CEDAR_4729 EXPLICIT_ID_OK`, exit **0**.

All successful probes used thread
`01a29757-2530-7550-83c9-67d748ebe892`. Filtering only its own rollout's safe
`turn_context` fields confirmed `model=gpt-6.2-sol`, `effort=low` and the isolated
probe cwd. No unrelated conversation contents or credential files were read.

A failed exploratory form placed `--sandbox` *after* `resume` and exited **2**:
that subcommand does not accept it there. The working form puts parent exec
options **before** `resume`, as the sample does. The first Windows wrapper lookup
also failed because Python executable lookup does not discover `.ps1` directly;
the implementation now resolves `codex` and uses its existing sibling `.ps1`.
The isolated wrapper probe without `--skip-git-repo-check` exited **1** before
execution; adding the probe-only flag fixed it. No model fallback was used.

**Conclusion:** CLI continuation with a new instruction works for a released
session. This is not proof that a script can inject instructions into an Orca UI
session that still owns the writer. It may stay queued until that writer is
normally released. No process is terminated and no writer-lock file is removed.
Whether an idle-but-open Orca UI releases its writer was not tested.

## Cache evidence: cumulative and per-turn counters are different

`--json` emitted these `turn.completed.usage` counters; the owned rollout's
`token_count.info.total_token_usage` matched them. In this installed version,
these are **session-cumulative**, not the last request alone:

| Probe | Cumulative input | Cumulative cached input | Ratio |
| --- | ---: | ---: | ---: |
| Seed | 38,313 | 25,242 | 65.8836% |
| `--last` continuation | 76,728 | 63,322 | 82.5279% |
| Explicit UUID / sample builder | 115,245 | 101,402 | 87.9882% |

The same owned rollout's `last_token_usage` supplies the actual per-turn values:

| Probe | Last-turn input | Last-turn cached input | Ratio |
| --- | ---: | ---: | ---: |
| Seed | 38,313 | 25,242 | 65.8836% |
| `--last` continuation | 38,415 | 38,080 | 99.1279% |
| Explicit UUID / sample builder | 38,517 | 38,080 | 98.8654% |

All three report `cache_write_input_tokens=0`. These are CLI/provider-reported
usage observations for tiny prompts, **not** an independent measurement of
billing, cache retention, or production tasks. They do not establish the issue's
88-94% background claim or prove that resuming always improves caching. There
was no controlled fresh-session comparison, long coding workload, or test after
cache expiry. The script stores raw counters as `session_usage` to avoid
misrepresenting cumulative counts as per-task usage.

## Running the sample safely

There are no new package dependencies. Use Python 3.9+ and existing authenticated
`gh` / Codex installations. The repository is intentionally pinned to
`Gdi01d/orca-codex-sample`; it will not operate another repository.

Choose **one private, task-owned state directory outside Git** and a known idle
session UUID belonging to this isolated worktree. All doorbell invocations for
this repository/session must share that directory. Do not use the probe UUID
above as a production target.

```powershell
# Creates a baseline only: old labeled issues are NOT dispatched.
python scripts/chief_cat_doorbell.py --state-dir C:\Temp\chief-cat-sample --init --session <idle-session-uuid>

# Default thereafter: read-only discovery preview, no queue update or external write.
python scripts/chief_cat_doorbell.py --state-dir C:\Temp\chief-cat-sample

# Explicit opt-in: one poll and at most one actual task. This DOES post a report.
python scripts/chief_cat_doorbell.py --state-dir C:\Temp\chief-cat-sample --run

# Optional bounded polling, not a service installation.
python scripts/chief_cat_doorbell.py --state-dir C:\Temp\chief-cat-sample --run --polls 3 --interval 30
```

The default sandbox is `read-only`: useful for a first review/analysis task.
To allow local edits, choose `--sandbox workspace-write` **at initialization**
only after reviewing the intended task scope and worktree; there is no automatic
permission upgrade. Initialization refuses to overwrite existing state. Codex
always receives `gpt-6.2-sol` and `model_reasoning_effort="low"`, with no fallback.
Model-unavailable, authentication, rate-limit and other non-busy failures stop
without retry; the operator must handle them without changing authentication.

A `chief-cat` label is a **bell, not authorization**. The prototype requires an
owner-authored, nonempty issue body and an owner dispatch comment mentioning a bot and naming `codex-worker`.
The agent must still read the whole issue/comments and follow AGENTS.md; the
prompt prohibits edits when writable scope is missing. Collaborator delegation
is deliberately not implemented. The script takes a baseline of all currently
open labeled issues, then enqueues newly observed open labeled issues (ordered
by issue number), including an older issue labeled after the baseline if it was
not already seen. Closed/removed-label queued tasks stop for reconciliation.
Pagination prevents silently dropping items after the first 100 results.

The default preview does not change `state.json`; it may create/open the local
OS lock file. It never runs Codex or posts a comment.

## Queue, concurrency and recovery contract

- An OS-held file lock excludes other sample instances using the **same state
  directory**. Exiting/crashing releases the lock; file existence alone is not a
  busy signal. This is single-machine/single-state coordination, not a
  cross-machine or multiple-independent-state-directory guarantee.
- Newly discovered issue numbers enter `seen` and a FIFO queue before dispatch.
  The trigger identity is `repository + issue + owner-comment ID`, with the
  specification/trigger hash, author, model and workspace persisted. The spec
  hash is checked again before any resumed attempt.
- `queued -> running` is saved via replace-before-launch. Codex's own writer
  ownership check is the final concurrency guard. A pre-turn `thread-store
  conflict ... active writer` puts the item back in `queued`, sends no report,
  and consumes no task attempt; a subsequent bounded poll tries again. Other
  failures are never classified as safe-to-replay busy events.
- The sample never sends cancellation or kills the body. One synchronous task
  executes at a time; later issues wait. At most one actual task runs per poll.
  The number of polls and interval are validated (1..100 and 1..3600 seconds).
- A crash with `running` leaves effects unknown. Restart **stops** rather than
  replaying work or opening duplicate PRs. The operator/coordinator must compare
  actual files, branch, commits, PRs and issue comments, then reconcile the
  private state before resuming; no automatic task recovery is claimed.
- Results and their report hash are local. Before external reporting, the script
  saves timestamp, target, content SHA-256, marker, pending status and attempt.
  It checks existing comments first. A matching receipt completes recovery
  without resending. An attempted send with no confirmed receipt stops as
  unknown (including timeout); there is **no blind resend** or automatic retry.
- Completion comments contain only a fixed status, numeric CLI exit code,
  pinned model/effort and local report SHA-256. Generated prose, issue titles,
  shell output and credential values are never copied to GitHub. The local
  report needs human inspection; CLI exit zero is **not acceptance**. The worker
  prompt prohibits its own GitHub comments, push, merge and deployment.

Safety instructions inside prompts are not a security sandbox for network
writes. This is a reviewed local prototype, not a safe executor for arbitrary
untrusted issues. Real deployment would need separately reviewed authorization,
worktree lifecycle, outbound policy and operator recovery; none was installed.

## Validation and rollback

```text
python -m unittest discover -s tests -v
Ran 20 tests ... OK; exit 0
```

The tests cover FIFO/de-duplication, owner authorization, spec edits, OS locking,
pagination, pre-turn busy vs. post-start failure, durable state before launch,
no replay after unknown execution, report preflight/receipt reconciliation,
no resend after an uncertain comment, model-failure no-retry, pinned CLI options,
static safe reporting, baseline and immutable dry-run state.

A live initialization and preview against GitHub both exited **0**:

```text
Baseline saved: 0 existing issue(s); none dispatched
Dry run (no state mutation or external write): []
state.json SHA-256 before and after:
C7B15B90B04D72DD3A54DE3FA80B9E237B57A9A3F8677F588FF6476CF810A1F8
```

There was no prior test suite/application in the checked-out repository.
The successful CLI probes and initial writer conflict are real; the script's
full issue-to-Codex-to-comment path uses mocked services in tests. No real new
labeled task was created or executed by the automation, and no resident process
was installed. Local-edit task execution, destructive tasks, cross-machine
coordination, real comment-timeout recovery, long-running polling, provider
cache billing and production deployment were **not verified**. PR checks and
human review are separate from these tests and must not be implied complete.

Final local checks: `git diff --check` exited **0**. A path-scoped scan of
exactly the four changed files exited **0**, with no private-key blocks,
GitHub/API/AWS token patterns, credential URLs, proxy subscription links,
secret assignments, sensitive filenames or forbidden bot mentions found.
This pattern scan is not a guarantee against every possible secret format.

Three-pass self-review: (1) facts and cache numbers checked against owned probe
logs and real test outputs; (2) model/low/sandbox/resume options checked against
CLI 0.160.0 help and the actual command-builder probe; (3) adversarial replay,
missing authorization, stale specification and uncertain-send paths exercised
in tests, with live-integration limitations stated above. Human PR review is
still separate and pending.

Rollback point for repository changes: commit `346bf9e` (the clean task base).
The sample changes no system, auth, Codex config or deployment settings. Stop
starting the bounded command; retain its private state for reconciliation and
apply an owner-reviewed revert if the sample has been merged later. The current
PR must remain unmerged. Do not delete state while execution/report effects are
unknown. No live task or service was installed by this implementation.
