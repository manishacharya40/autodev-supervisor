# OpenHands and AutoDev Supervisor

## Recommendation

Keep AutoDev as the Windows product and the authority for project policy, review routing, and next-task dispatch. Keep OpenCode as the default developer. Evaluate OpenHands Agent Canvas as an optional worker console and its Agent Server as an optional execution adapter. Use modular boundaries and a persistent event-driven workflow from OpenHands without making Canvas, Docker, or a paid model prerequisites for AutoDev.

The upstream repositories are active and MIT-licensed. At inspection, the latest published releases were Agent Canvas v1.47.0 and Software Agent SDK v1.65.0. The Canvas source lives in the OpenHands repository. The SDK and automation service are separate projects. [Canvas release](https://github.com/OpenHands/OpenHands/releases/tag/v1.47.0) · [SDK release](https://github.com/OpenHands/software-agent-sdk/releases/tag/v1.65.0) · [Automation source](https://github.com/OpenHands/automation)

## What OpenHands provides

| Area | Upstream capability | Application to AutoDev |
| --- | --- | --- |
| Control center | Canvas displays conversation and automation state across backends. The Agent Server or an ACP CLI runs the work. | Keep AutoDev's all-project dashboard. Offer a link to the underlying worker session for detailed investigation. Record actual events and timestamps for independent worker, supervisor, GitHub, and quota status. |
| OpenCode execution | Local or self-hosted Canvas backends can launch OpenCode through ACP. The documented launcher can download OpenCode through `npx` on first use. | Test the ACP adapter with a pinned OpenCode executable and explicit zero-cost model selection. Preserve the direct CLI adapter and quota policy until equivalent behavior is demonstrated. |
| Routine automation | The automation service supports schedules, event triggers, and run history. The Software Factory example separates triage, development, review, and a deterministic watchdog. | Apply the same separation of responsibilities in AutoDev. Use local completion and review events for immediate handoffs. Keep periodic checks for recovery and missed events. |
| Workspaces and credentials | Canvas can use local backends, remote backends, or container-backed workspaces. Workspace isolation and credential handling belong to those backends. | Isolate each checkout and state directory. Evaluate container isolation separately. Apply existing project-specific credentials and shared provider quotas. |
| Review and quality checks | OpenHands can run PR-review automations and offers an experimental Critic. | Keep ChatGPT as the independent AutoDev supervisor. Use deterministic checks for manifests, test records, policy and receipt identity before assigning follow-up work. |
| Desktop and extensions | The upstream desktop installer is a preview. Canvas Apps is beta and runs trusted app JavaScript in the Canvas browser context. | Keep the Windows installer and dashboard under AutoDev's control. Use the existing status adapter and session link first. Assess an embedded view after the supported interface stabilizes or an isolated integration is verified. |

[Architecture](https://docs.openhands.dev/openhands/usage/agent-canvas/architecture) · [OpenCode and ACP](https://docs.openhands.dev/openhands/usage/agent-canvas/acp-agents) · [Event automations](https://docs.openhands.dev/openhands/usage/automations/event-automations) · [Software Factory](https://docs.openhands.dev/openhands/usage/use-cases/software-factory) · [Critic](https://docs.openhands.dev/openhands/usage/agent-canvas/critic) · [Canvas Apps](https://docs.openhands.dev/openhands/usage/agent-canvas/canvas-extensions) · [Desktop installer](https://docs.openhands.dev/openhands/usage/agent-canvas/setup)

## AutoDev priorities

1. Connect successful OpenCode completion to evidence publication, pinned verification, and immediate review enqueue. Persist each checkpoint and use the project and task ID to deduplicate retries.
2. Use authenticated supervisor decisions and standing policy to select the next approved task. When a result is rejected, allow bounded corrections within scope. When the reason or authorization is unresolved, preserve the evidence and show the exact blocker.
3. Drain ready jobs up to configured worker and desktop limits. Keep the desktop send serialized, run GitHub receipt retrieval independently, and keep unrelated eligible projects moving while one project waits for a response. Track queue age, last progress, retry time, and which shared dependency is unavailable.
4. Add a deterministic watchdog over worker heartbeats, publication state and supervisor receipts. Recover known safe failures within retry limits and reconcile ambiguous sends without duplicate submissions. Leave intentional Stop and Pause in effect.
5. Validate three separate projects on Windows, including a delayed receipt, a shared provider cooldown, a failed publication, a worker crash, and a conversation handover. Measure the time between eligible work becoming ready and the next action. No eligible work should sit behind an artificial sleep or another project's slow receipt. A displayed wait must identify an active dependency, resource limit, authorization decision, or completion state.
6. Trial OpenCode through ACP against the same acceptance cases, including free-model-only selection, shared quota accounting, preserved working changes after failure and process shutdown. Add it as an optional execution route after it passes.

## Verification boundaries

The OpenHands dispatcher claims eligible rows subject to capacity before
starting work. The SDK event store assigns durable identity and rejects
duplicate events. AutoDev's read-only publisher builds on its existing
SQLite reservations. It stores the evidence commit before push, so a
restart between push and enqueue preserves the original commit.
[Dispatcher source](https://github.com/OpenHands/automation/blob/add596b601cb7f4f8c0fb0b9e4c43d51b29fa209/openhands/automation/dispatcher.py) · [Event store source](https://github.com/OpenHands/software-agent-sdk/blob/f57204b8af4e881de493d813cb6a389ab9609e57/openhands-sdk/openhands/sdk/conversation/event_store.py)

The OpenHands watchdog checks actual execution before marking a run stale.
AutoDev now refreshes worker checkpoints every five seconds while the worker
is running. An independent recovery watchdog still needs implementation.
[Watchdog source](https://github.com/OpenHands/automation/blob/add596b601cb7f4f8c0fb0b9e4c43d51b29fa209/openhands/automation/watchdog.py)

- The live Windows sandbox verified one ChatGPT send and one authenticated GitHub review receipt. It used synthetic evidence and a single selected conversation.
- The live Linux Agent Server contract verified two independent workspace conversation reads and rejection of unavailable conversation or credential references. It made no model calls. The existing AutoDev Canvas adapter is read-only.
- The review loop allows ready submissions while GitHub receipt retrieval is pending. A regression test uses two queued projects and a deliberately blocked receipt poll.
- The read-only evidence pipeline passed a live Windows sandbox round trip after free-model failover. ChatGPT withheld technical acceptance because the bundle omitted the worker's answer. Code-change publication, OpenCode over ACP, three-project Windows scheduling, next-task dispatch, and the Windows installer require further implementation or acceptance. [Review receipt](https://github.com/manishacharya40/autodev-sandbox/issues/1#issuecomment-7338238900)
