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

## Live acceptance gate

Use three unrelated sandbox repositories and private ChatGPT conversations.
Verify exact destination binding even with duplicate display names. Verify
GitHub receipt permissions and match each receipt against published evidence.
Measure the review queue and determine whether reviews can safely remain in
flight after a desktop interaction completes. Test session loss, an uncertain
send, and a handover with a stale response. Require three correctly routed live
reviews before enabling dispatch.

This build has no live ChatGPT, GitHub or OpenCode adapter, desktop UI, installer,
resource scheduler, or free-model management. Windows and real concurrent
worker execution require separate acceptance. Run the first live test in a
sandbox with accounts and conversation bindings authorized for that purpose.
