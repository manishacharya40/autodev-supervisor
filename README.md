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

This build has no live ChatGPT transport, OpenCode worker launcher, desktop UI,
installer, or resource scheduler. The GitHub reader has been tested with fixtures. Windows and real concurrent
worker execution require separate acceptance. Run the first live test in a
sandbox with accounts and conversation bindings authorized for that purpose.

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
