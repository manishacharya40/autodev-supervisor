# AutoDev Supervisor

AutoDev Supervisor is a standalone Windows product in development. This first
prototype exercises concurrent project routing and durable review state with
synthetic projects. It requires Python 3.11 or later and uses the standard
library.

## Run the prototype

```text
python -m autodev.sandbox
python -m unittest discover -s tests -v
```

The simulation uses a temporary SQLite database and three concurrent completion
producers. All three conversations have the same display name. A simulated
desktop submits requests one at a time. The demo rejects a misrouted receipt
and accepts the three matching receipts out of order. The output contains
events written by the router and identifies the run as a simulation.

## How routing works

- Each request binds the project, task, repository, immutable evidence commit,
  private conversation URL, supervisor generation and expected receipt source.
- The queue reserves each send before invoking the adapter. A host-local OS
  lock on the shared routing database serializes desktop submissions. An
  uncertain request blocks later reviews for that project while other projects
  can proceed. A confirmed pre-send block can be requeued explicitly.
- A handover requires an idle project's replacement conversation within the same
  project URL, a verified snapshot digest and a matching challenge
  acknowledgment. Activation changes the supervisor generation and routes any
  newly queued work to the replacement. Late receipts from the old generation
  are rejected.
- The adapter must verify the actual destination before submitting. A separate
  receipt reader must authenticate the source and extract the routing envelope.
  The prototype's API is an internal trust boundary. It does not authenticate
  model output strings as proof of source. The completion producer must provide
  evidence already verified by the publishing pipeline.

The prototype borrows reservation, checkpoint, and lock behavior from the ATM
Pro audit of commit `0a9acdab41cf73326b8cdf2e7186014af12c2d12`. It shares no
source files, credentials, checkout, processes or state with that installation.

## OpenCode model selection

The model discovery, zero-cost eligibility, cooldown, and checkpoint routines
come from `tools/supervisor_bridge/model_failover.py` at ATM Pro source commit
`0a9acdab41cf73326b8cdf2e7186014af12c2d12`, Git blob
`c3622be08d661e44058f3c42b59134640981d455`. The original module is preserved.

The AutoDev model-pool adapter requires a refreshed verbose model catalog and
rejects paid or unverified candidates. Persisted model health is shared by
projects configured with the same provider and credential profile. A confirmed
account quota holds selections on that profile until its recorded retry time,
while other profiles can proceed. A generic throttling message is insufficient
to establish account-wide quota. Live provider-specific quota classification
and the worker launch loop still need integration. The tests use fixtures and
make no provider calls.

## Live acceptance gate

Use three unrelated sandbox repositories and private ChatGPT conversations.
Verify exact destination binding even with duplicate display names. Verify
GitHub receipt permissions and match each receipt against published evidence.
Measure the review queue and determine whether reviews can safely remain in
flight after a desktop interaction completes. Test session loss, an uncertain
send, and a handover with a stale response. Require three correctly routed live
reviews before enabling dispatch.

The build includes a candidate native Windows adapter, a constrained OpenCode
launcher, and a terminal operator interface. The actual ChatGPT desktop and
real OpenCode providers still need acceptance. A dashboard, installer,
release updater, and autonomous publication and next-task assignment are
outside this pilot build.

## GitHub evidence and receipts

`autodev.github` reuses the ATM Pro pinned-commit evidence pattern with
project-specific repositories, branches, evidence roots and receipt issues.
It verifies that the evidence commit is published on the configured branch,
then compares the actual Git blob sizes and SHA-256 hashes against the
committed manifest. The matched file set must include the instruction,
status, code revision, implementation summary, test results, changed files
and limitations. The GitHub CLI adapter makes GET requests only.

To verify an existing published fixture in an authorized sandbox, sign in
using the normal GitHub CLI flow and run from the AutoDev checkout:

```text
python -m autodev.verify --repository OWNER/REPO --branch development --checkout LOCAL_CLONE --evidence-root exchange --task TASK-ID --commit EVIDENCE_SHA
```

The live review adapter must verify the active ChatGPT conversation before
using the generated prompt. Receipts are bound to the exact routed request
and accepted only from the configured GitHub issue, author and GitHub App.
The conversation URL stays local. GitHub provenance verifies the connector
identity. It does not prove which chat received a prompt, so destination
verification is still a separate requirement.

Tests use real local Git objects and simulated GitHub responses. They do not
call a live GitHub service or send ChatGPT messages.


## Windows pilot setup

Use an isolated sandbox repository, GitHub receipt issue, and ChatGPT
conversation. Do not point the pilot at a repository or checkout controlled
by another supervisor. Install Python 3.11+, Git, GitHub CLI, and OpenCode
using their normal setup. Sign in to GitHub and ChatGPT through their normal
flows. Copy `pilot.example.json` to `pilot.local.json` and replace all example
values. Use independent checkouts and conversations when adding projects.
The GitHub receipt issue, author ID, and application ID must be the values
observed in an authorized test on that configuration. A credential profile
is a trusted local label for the account actually in use. Assigning a
different label alone cannot create an independent OpenCode account or quota.

Run these commands from the extracted AutoDev directory:

```powershell
.\AutoDev.cmd --config pilot.local.json init
.\AutoDev.cmd --config pilot.local.json status
.\AutoDev.cmd --config pilot.local.json inspect-chat sandbox-one
```

Switch to the installed ChatGPT app within five seconds of the inspect
command. The probe returns `"submitted"` if it can read and verify the exact
active conversation URL through Windows accessibility. Inspect does not fill
or send a prompt. A `"blocked"` result means the application or the exact URL
could not be verified. Display name matching cannot authorize a send.

Queue an already-published task by its immutable evidence SHA. Watch starts
the submission and receipt loop. Keep the native ChatGPT window in the
foreground. The candidate adapter can select a different conversation only
when the exact target URL is exposed by one visible native navigation link.
It verifies the active document URL again before filling or sending. A
verified pre-send block can be requeued explicitly.
An uncertain send remains reserved and is only reconciled by its receipt.

```powershell
.\AutoDev.cmd --config pilot.local.json queue sandbox-one TASK-ID EVIDENCE-SHA
.\AutoDev.cmd --config pilot.local.json watch
```

For a local worker-only exercise, create a JSON file containing an array of
operator-approved jobs. Each job has `project_id`, `task_id`, and `objective`.
Run `AutoDev.cmd --config pilot.local.json work jobs.json --max-workers 3`.
The batch runs only distinct registered projects and clean Git worktrees,
uses explicitly selected verified free models, and preserves checkpoints and
logs across model switches. OpenCode tool permissions are restricted in the
pilot. Use only disposable, trusted sandbox worktrees and configuration.
The pilot does not commit or push worker changes. This is not an OS security
sandbox. Use Ctrl+C to stop the review loop. Pausing a project prevents new
review submissions and excludes it from newly prepared worker batches.

## Read-only control-center preview

With a pilot config, run `python -m autodev.dashboard --config pilot.local.json`
from the AutoDev directory. Open `http://127.0.0.1:8787`. It shows every
configured project, separate worker and supervisor states, review counts,
provider waits, and recent review activity from local checkpoints. A
checkpoint shows when a worker state was recorded. Process liveness and
GitHub connectivity are not inferred from the checkpoint. The page
does not start, pause, or change any process or send any message.

The next UI increment adds authenticated project controls and a project
details worker panel using OpenHands Agent Canvas. Keep GitHub connectivity,
test results, task duration, roadmap progress, model switching, outstanding
defects, verified handovers, and global controls in the acceptance checklist.
Give those fields real data sources before showing them.
