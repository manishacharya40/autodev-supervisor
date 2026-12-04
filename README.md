# AutoDev Supervisor

AutoDev Supervisor is a standalone Windows product in development. This first
prototype exercises concurrent project routing and durable review state with
synthetic projects. It requires Python 3.11 or later and uses the standard
library.

## Run the prototype

The [Windows release guide](docs/windows-release.md) documents the installer,
dashboard, standing policy, project transfer, and held acceptance tests.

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

In the dashboard, open **Worker models** on a project. Pick a task or
**Project default**, add available models, then move them up or down to set
priority. An empty task ranking inherits the project default. A correction
inherits the ranking of the task it corrects. Rankings affect subsequent
worker launches and do not change the approved task plan.

Enable **Allow downloaded Ollama models as fallback** to use a verified local
model when no hosted free model is ready. Rankings apply within hosted or
local models. AutoDev rechecks hosted availability at the next worker launch
and lets an active local run finish. It uses the machine's loopback Ollama endpoint,
verifies that a model has downloaded weights and advertises tools and a
64K context, and excludes cloud entries. Configure Ollama in local-only mode
with a 64K context (`OLLAMA_NO_CLOUD=1` and `OLLAMA_CONTEXT_LENGTH=65536`)
before relying on it for unattended work. First validate the chosen model on
a representative task on the target machine. Local inference still depends on
available memory and the task deadline.

In **Add a project**, choose whether to create a ChatGPT Project or use an
existing one. Create new Projects in ChatGPT Classic. Open its first review
chat and use **Use open ChatGPT Project** to fill both URLs.

Use **Backup chats** on the project card to select up to five existing chats
in the same ChatGPT Project. Name them `backup-1` through `backup-5`, open each
one in ChatGPT Classic, and choose **Use open chat** in its slot. When a backup
is needed, the dashboard opens a notification naming the chat. Open it in
Classic. AutoDev verifies its exact URL and continues without another click
unless the previous send was blocked. It advances in slot order after
detecting a conversation limit and verifying the receiving chat's handover
acknowledgment. Unsent work continues on the new chat. An overdue review gets a
new request for the same evidence unless the original verified receipt arrives
before activation. When the last chat fills, create another chat in the same
Project and add it under **Backup chats** to resume.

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

The build includes the verified native Windows review adapter, OpenCode
worker, local dashboard, bounded standing-plan dispatch, code publication,
and a versioned Windows installer. The combined multi-project, code-change
and clean-install paths still need Windows acceptance.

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

Keep the installed ChatGPT app visible with the sandbox conversation selected
while running the inspect command. PowerShell may remain in the foreground. The probe returns `"submitted"` if it can read and verify the exact
active conversation URL through Windows accessibility. Inspect does not fill
or send a prompt. A `"blocked"` result means the application or the exact URL
could not be verified. Display name matching cannot authorize a send.

Queue an already-published task by its immutable evidence SHA. Watch starts
the submission and receipt loop. Keep one native ChatGPT window visible.
Changing conversations automatically still requires the native window in the
foreground and a single visible navigation link with the exact target URL.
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

For an authorized read-only sandbox job, set `publish_readonly` to `true` in
both the project and job configuration. Use a dedicated GitHub development
branch and a clean checkout. On OpenCode success AutoDev creates and pushes
an evidence-only commit, verifies the published commit, and queues it for
the review watcher. It stops if project files changed. The evidence contains
the trusted objective and worker execution metadata. Raw worker logs stay in
the local state directory and no independent test execution is claimed.
To authorize publication of the final response as well, set
`publish_worker_answer` to `true` in both the project and job. AutoDev
captures only text from the successful attempt's final completed step,
redacts recognized secret formats, and checks the saved answer against
the worker checkpoint before adding it to the evidence manifest. This
option is intended for tasks whose answers are approved for the destination.
Rerunning the same batch after an interrupted handoff resumes the saved
publication.

The Windows run of `AUTODEV-OPENCODE-005` published OpenCode's answer,
`autodev-sandbox`. The review confirmed it matched the README title, and
the launcher verified the resulting GitHub receipt. Independent GitHub
readback verified the byte sizes and SHA-256 hashes of all nine files
listed in the manifest. The review withheld full compliance acceptance
because the evidence did not prove the worker's complete execution history.
[Evidence commit](https://github.com/manishacharya40/autodev-sandbox/commit/c258f6de442a157f025ce6e8614a168045ab3668) · [Review receipt](https://github.com/manishacharya40/autodev-sandbox/issues/1#issuecomment-7338461638)

## Local control center

See the [OpenHands assessment](docs/openhands-assessment.md) for verified
integration boundaries and priorities for continuous operation.

Run `python -m autodev.dashboard --config pilot.local.json` from the AutoDev
directory and open `http://127.0.0.1:8787`. The dashboard shows every
configured project, separate worker and supervisor states, review counts,
provider waits, model switches, recorded worker time, and recent review activity from checkpoints. A worker
checkpoint reports a recorded state, with no claim of live process status.

Register the sandbox projects with the pilot's `init` command. Project and
global Start, Pause, Resume, and Stop controls change the stored scheduling
mode. Pause allows an active worker to finish and blocks new work. Stop
blocks scheduling and requests termination of an owned pilot worker.
Starting again does not clear interrupted checkpoints. Global Resume leaves
stopped projects stopped. Run the review watcher or worker batch separately.
The dashboard controls do not change a Canvas-managed process.

### Connect an OpenHands worker session

Add a `canvas` object to the configured pilot project. Set the Agent Server
API origin, Canvas frontend origin, and the conversation's UUID. For example:

```json
{
  "server": "http://127.0.0.1:8001",
  "frontend": "http://127.0.0.1:8000",
  "conversation_id": "00000000-0000-0000-0000-000000000001",
  "session_key_env": "AUTODEV_CANVAS_SANDBOX_ONE"
}
```

Use actual local origins and a conversation scoped to that sandbox project.
If configured, provide the API key in the named process environment
variable. The dashboard sends it only to the loopback Agent Server,
does not follow redirects, and does not expose it in the browser.
Project Details shows the verified execution status and links to the worker
session in Canvas. A Canvas outage does not stop the AutoDev review queue.

The read adapter passed a live contract check against a temporary Agent
Server 1.65.0 on Linux. It identified two distinct, idle conversations
from separate workspaces and rejected an unknown conversation and an unset
credential reference. The test made no model calls and did not run OpenCode.

Still pending are embedded Canvas worker views, GitHub health and test
telemetry, roadmap and defect tracking, and the Change Supervisor form.
Keep these in the three-project acceptance checklist and add verified data
sources before showing those fields.

### Read-only Windows conversation check

From an extracted pilot package, `Inspect-Chat.cmd "<private-conversation-url>"`
checks whether the signed-in native app exposes that exact conversation URL.
Keep one installed ChatGPT window visible, with the sandbox chat selected.
The check reads no project config, writes no project state, and sends no message.
The native route comparison accepts URL query strings, fragments, and a
trailing slash as presentation details. It requires the configured private
conversation UUID and exact project path.


A read-only inline Windows check matched one visible native conversation
to its private browser URL after normalizing the address. The operator then
reported receiving `AUTODEV OK` from the packaged `feb0814` one-shot send
on the code laptop. This verifies one selected conversation and one live
desktop send. The live receipt result is recorded below. Automatic
conversation switching still needs separate acceptance.

The sender verifies the exact visible conversation through UI Automation.
It uses the ATM Pro launcher's native
window-wide composer and Send lookups, because the active route and the
controls can be exposed separately in the native accessibility tree. It
checks the exact route and control identities before submission. It can start
with PowerShell in front when the correct chat is already selected.

Run `Test-Chat.cmd` with only the dedicated AutoDev test conversation selected
to try one harmless send. Paste that conversation's URL when prompted.
The test sends no GitHub instructions and uses no project configuration.
Look for `AUTODEV OK` in the test chat to confirm delivery.

A sandbox test package can include a `sandbox-review.json` fixture and
`Run-Sandbox-Review.cmd`. This launcher checks the pinned preflight comment,
clones the sandbox with the locally signed-in GitHub CLI, verifies the pinned
evidence, and submits and verifies one review receipt. Select the dedicated
test chat before running it and confirm that choice once. The launcher saves
its checkout and receipt state in `sandbox-review-state`. Rerunning a submitted
or uncertain review resumes receipt checking without another submission.

A fixture with a read-only `objective` runs OpenCode before review. It
uses a separate `sandbox-workflow-state` directory and requires a verified
free OpenCode model. The same launcher publishes and verifies the resulting
evidence before it sends the review. If AutoDev cannot locate OpenCode or
verify free-model eligibility, the workflow stops with a diagnostic.
An OpenCode free-limit message puts the affected model on cooldown. The
launcher tries each remaining eligible free model before waiting. An
independently confirmed account-wide limit still pauses that profile. The
sandbox retries up to three times after a sweep exhausts the ready models
and keeps its checkpoint between launches.
The first Windows run of `AUTODEV-OPENCODE-004` exhausted its retries on
one model. After the failover update, the Windows launcher tried three
distinct free models. `opencode/seaglass-alpha-free` completed the task.
AutoDev published and verified the evidence commit, sent the review, and
verified GitHub receipt `7338238900`. ChatGPT withheld technical acceptance
because the evidence recorded the successful exit and unchanged checkout
while omitting the worker's actual answer.
[Evidence commit](https://github.com/manishacharya40/autodev-sandbox/commit/7a7d8c1b0201f9692f144d1837e83b3f20e3cf67) · [Review receipt](https://github.com/manishacharya40/autodev-sandbox/issues/1#issuecomment-7338238900)

In the Windows sandbox run, the operator confirmed the launcher sent the
review. ChatGPT published GitHub comment `7336644726` for
`AUTODEV-SANDBOX-001`. Its verdict was `withhold`. GitHub readback confirmed
that the pinned manifest contains eight entries and declares eight files.
The ninth item in the commit is the manifest itself. The review prompt now
states this convention. The operator confirmed that the Windows launcher
printed `Verified GitHub receipt 7336644726`, completing one live
evidence-to-ChatGPT-to-GitHub-to-AutoDev round trip.
