# AutoDev Supervisor reliability and acceptance audit

The installed product has not completed this acceptance program. The audit applies to the separate AutoDev codebase following the 0.1.0-rc1 release. ATM Pro serves as the source of failure scenarios. Its running installation, data and issue are outside the test scope.

**PASS** means the precise control named in that row has observed evidence at the stated test level. **PARTIAL** means some of the requirement is implemented or locally exercised. **FAIL** means the stated control is missing or an implementation gap prevents it. **NOT TESTED** means the specified environment or scenario has no observed result. Local PASS results do not satisfy a Windows AT row. Prior sandbox runs demonstrated one desktop-to-GitHub receipt and free-model handoff on the user's laptop. They do not establish acceptance of this revision or of autonomous failure recovery.

## Implementation compliance matrix

| Requirement | Status | Evidence and remaining work |
| --- | --- | --- |
| 1.1 Terminal-state intake | PARTIAL | Failure, crash, timeout and missing report build distinct diagnosis notices. See `test_unsuccessful_terminal_states_queue_diagnosis_without_an_evidence_commit`. A crash with unknown process identity remains blocked for reconciliation. Not every exception maps to a diagnosis. |
| 1.1 Diagnose, dispatch and verify acceptance | PARTIAL | A verified rejection can route to a predefined task or an enabled scoped correction. Worker start is observable through its recorded PID and heartbeat. OpenCode has no separately verified acknowledgement of the instruction. Actual ChatGPT diagnosis and Windows follow-through are untested. |
| 1.2 Process exit is separate from approval | PASS | `test_zero_exit_without_report_retains_logs_and_does_not_repeat_after_restart` exercises a real local fixture process. The publisher is never invoked. `test_failure_review_receipt_with_correction_is_verified_on_the_configured_issue` checks a bound diagnostic receipt. |
| 1.2 Missing, empty, placeholder or contradictory acceptance evidence | PARTIAL | Missing final output and known placeholder reports are detected. `test_rejects_placeholder_test_report_even_when_manifest_matches` uses real local Git objects. No structured per-criterion result contract or mechanical contradiction detection exists. |
| 1.3 Scoped instructions after unexpected outcomes | PARTIAL | Opt-in, two bounded follow-ups with stable IDs and an authenticated receipt. An in-scope code draft can survive a restart and publish once after correction. `test_authenticated_correction_preserves_draft_across_restart_and_publishes_once` uses real local Git and fixture processes. General code repair and dynamic backlog selection are unsupported. |
| 1.4 SQLite contention, integrity and worker recovery | PARTIAL | WAL, busy timeout, bounded acquire and scheduler retries, short transactions. `test_sqlite_writer_wait_retries_without_losing_prior_review` holds a real SQLite writer lock using a separate connection. The application observes receipt-thread exit and can restart the service with bounded backoff. Each project also gets bounded restarts after an unexpected scheduler error. `test_dispatch_history_replays_contention_without_duplicates_after_restart` checks deferred history, and `test_project_scheduler_gives_up_after_three_restarts` checks the cap. Installed Windows fault handling has no result. |
| 1.5 Staging, Git whitespace and publication failure | PARTIAL | Exact approved paths, temporary index, staged diff check, and persistent publication checkpoint. `test_push_recovers_before_enqueue_and_subsequent_evidence_preserves_checkout` uses a real local repository and bare remote. It verifies a whitespace error preserves work and prevents tests and push at that point. Approved, valid JSON gets semantics-preserving whitespace repair, covered by `test_json_whitespace_fix_changes_no_values_and_preserves_other_paths`. Other formats are checked without automatic editing. Only classified transient push failures retry automatically. |
| 1.6 Source versus ignored or sensitive data | PARTIAL | Optional `required_source_paths` is an exact-file inventory checked against HEAD and the worktree. `test_ignored_required_source_is_reported_before_launch` holds existing ignore rules in place. The released app does not infer a complete product inventory or run a fresh build from clean checkout for every task. |
| 1.7 Failure handoff independent of publish | PARTIAL | Diagnosis can use an authenticated request with no evidence commit; worker logs are retained locally. Tests separately cover the four intake classes at the simulation boundary. The real scheduler and local SQLite complete a simulated failure → authenticated correction → next-task cycle in `test_scheduler_routes_failed_work_to_a_correction_and_advances`. Live failure-to-review handoff and more terminal states are pending. |
| 1.8 Actual running version and paths | PARTIAL | Builds from a clean commit embed that commit and release. The dashboard reports actual module/executable paths and PID, and compares running release to local installer pointer. The current changes have no installed Windows evidence. Backups, manual rollback and startup-probe rollback are implemented. The latter has a PowerShell-on-Linux fixture; actual Windows verification is pending. |
| 1.9 Per-component heartbeat and classification | PARTIAL | Controller, relay, receipt polling and per-worker activity use separate timestamps. Dashboard flags stale or errored sources. A worker can be alive without development progress. No full lack-of-progress detector across services. |
| 1.10 Clean test discovery | PASS | `python -m unittest discover -s tests` targets only the product test directory. Integration fixtures create temporary repositories, settings and databases. Tests do not need actual conversation settings or historical evidence. |
| 2.1 ChatGPT targeting and layout | PARTIAL | Exact conversation and composer checks with accessibility. `test_pause_and_unresolved_review_do_not_stop_other_projects`, `test_rejects_conversation_alias_and_public_share` and routing isolation tests exercise the simulated transport. Native app closure, expiry, focus/scale changes and UI updates require Windows fault injection. Automatic chat selection is not established. |
| 2.1 ChatGPT send outcomes and responses | PARTIAL | Durable backoff for verified pre-send failures and receipt-only reconciliation for uncertain sends. `test_pre_send_retry_is_durable_and_bounded`, `test_interrupted_send_reconciles_without_duplicate_after_restart`. The configured receipt deadline signals reconciliation without resending, covered by `test_receipt_deadline_is_flagged_once_and_a_late_receipt_still_reconciles`. No general recovery from unavailable composer after budget exhaustion, invalid/partial replies, clarification, usage limits, model changes or context exhaustion. |
| 2.2 Agent crash, hang, stdin, approvals and quotas | PARTIAL | EOF stdin, timeout, process identity, local checkpoint, free-model failover. Worker fixture tests exercise those cases. No proven Windows process-tree containment, wait-for-approval detector or comprehensive context handling. |
| 2.2 Agent scope, invalid code, repetitive work and resources | PARTIAL | Scoped publication, independent tests, unique task IDs, bounded correction attempts, worker slots and admission-time disk/memory checks. Per-process memory/CPU/disk enforcement and orphan cleanup are absent. Scope is not an OS sandbox. |
| 2.3 Network loss, outage, rate, auth, access, push and merges | PARTIAL | Classified transient publication errors are retried using saved work. A non-fast-forward push cannot overwrite the destination. Auth and access failures stop; no complete rate-limit reset, automatic authentication or conflict resolution policy exists. |
| 2.3 Misordered, duplicate, malicious or invalid communications | PARTIAL | Request IDs, generation, repository/branch checks, exact receipt identity, immutable manifest and idempotency. `test_requires_exact_binding_and_authenticated_provenance` and GitHub manifest/branch tests. Scope restrictions exist at tool and publish layers; hostile inputs and OS-level isolation need more testing. |
| 2.4 Windows, hardware and dependency failures | PARTIAL | Setup checks, checkpointing and OS-owned instance lock exist. Restart, update, sleep, lock, power, disk exhaustion, RAM pressure, path changes, antivirus and filesystem errors need real fault tests. No separate Windows recovery service. |
| 2.5 Duplicate/race controls | PARTIAL | Tests exercise concurrent deduplication, exclusive desktop submission, project pause, exact receipt association and interrupted send. Cross-machine exclusivity and installed restart races are unverified. |
| 2.6 Long-running objectives and continuity | PARTIAL | Approved plan, project memory, review history and hash-bound handover to an existing conversation. No general prioritized backlog, automated context exhaustion handling or policy-governed regression reopening. |
| 3. Durable lifecycle | PARTIAL | SQLite now retains worker and scheduler activity, including observed starts, operator actions and wait reasons. Review events, worker checkpoints and publication retry files still control task execution. The combined lifecycle is not yet a single task ledger covering every requested state. See lifecycle crosswalk below. |
| 3. Every nonterminal state has owner, deadline and bounded recovery | FAIL | Some waits have a durable deadline and retry. Submitted or uncertain ChatGPT requests surface a reconciliation deadline, but have no safe automatic resolution when a receipt never arrives. Existing review/manual controls remain the safe boundary. |
| 4. Approval, failure and evidence recovery | PARTIAL | Static successor and supported correction paths advance. One blocked project does not hold other project slots. Same-project independent tasks do not have a readiness scheduler. No measured zero avoidable idle-time result. |
| 4. Stalls, GitHub, network and database recovery | PARTIAL | Known bounded retry paths and owner stop protection. No universal stall detection, owner notification channel or general recovery of publication conflicts. |
| 4. Restart and standing-policy exhaustion | PARTIAL | Terminal worker checkpoints resume diagnosis without execution; certain clean interrupted tasks reconcile safely. The configured correction opt-in does not generate new work when a roadmap completes. |
| 5. Reviewer independence, authenticity and association | PASS | Local fixture receipts bind the request ID, full immutable revision or diagnostic payload, conversation generation, issue, author and GitHub app. A failure notice cannot approve work. Tests `test_requires_exact_binding_and_authenticated_provenance`, `test_failure_review_receipt_with_correction_is_verified_on_the_configured_issue` and `test_handover_requires_matching_ack_and_rejects_outgoing_generation`. This verifies the binding control. |
| 5. Independent substantive source and acceptance review | PARTIAL | Review prompt asks ChatGPT to inspect pinned source/diff, evidence and unsupported assertions. No installed evidence verifies substantive review of every acceptance criterion or adversarial resistance. |
| 6. Evidence contents and integrity | PARTIAL | Task ID, original objective, optional criteria, changed files, diff or commit, check order/results/exit codes, timestamps and hashed manifest. Full command arguments and raw logs stay outside published evidence. A thorough per-criterion summary, complete recommended next action and automatic evidence-only collection are not universally enforced. |
| 7. Dashboard and controls | PARTIAL | Project/task/phase, version and paths, health timestamps, worker model, review receipts, and a persistent worker/scheduler history with retry times and wait reasons. Pause prevents scheduling new work; Stop persists its generation guard. There is no separate safe Restart action, comprehensive active/idle accounting, or accurate expected action for every wait. |
| 8. Versioned updates, backup and rollback | PARTIAL | Versioned payload, preserved data directory, release pointer, manual rollback and portable SQLite backup. A failing isolated startup probe restores the previous installed release. The local PowerShell fixture verifies the pointer swap and unchanged project data. Recovery after a later runtime failure and an external whole-process watchdog remain open. Interruption of actual Windows updates is untested. |
| 9. Owner authorization and security | PARTIAL | Exact allowed code files, dedicated non-main branch, no automatic merges, scoped correction opt-in and fail-closed routing. No universal OS containment, all-channel secret filtering, structured authorization/escalation workflow or installed enforcement test for sensitive projects. A live trading environment is excluded from acceptance. |
| 10. Installed Windows acceptance | PARTIAL | A live RC5 run proved diagnosis and correction dispatch for missing evidence. Both corrections were rejected and the sandbox branch remained unchanged. End-to-end acceptance is open. |
| 11. Eight-hour endurance and metrics | NOT TESTED | No installed timed run or measured recovery, idle-time, expense or data-integrity result. |
| 12. Final sign-off | FAIL | Mandatory real-world acceptance and outstanding implementation requirements prevent product sign-off. |

### Lifecycle crosswalk and target gaps

This crosswalk describes the current implementation, without inventing states for the GUI.

| Required state | Current source of truth | Responsibility and remaining gap |
| --- | --- | --- |
| QUEUED | Standing plan selection or review queue | Scheduler chooses the eligible task. No durable worker queue independent of plan order. |
| DISPATCHED, ACCEPTED, RUNNING | Worker starting, PID identity, heartbeat | Worker launches or finishes by the configured process deadline. There is no explicit OpenCode acceptance handshake. |
| STALLED | Stale heartbeat or worker deadline | Worker termination/diagnosis on timeout. No separate persisted STALLED transition or no-progress clock. |
| COMPLETED_UNVERIFIED, EVIDENCE_MISSING | Worker checkpoint and publication phases | Publisher preserves verified commit and delays review until evidence is available. Missing and placeholder evidence can enter diagnosis. |
| UNDER_REVIEW | Review state and send event history | ChatGPT relay plus independent receipt poll. Late receipts surface a reconciliation deadline and may still complete the original request. No automatic or duplicate resend. |
| CORRECTION_REQUIRED, CORRECTION_DISPATCHED | Authenticated verdict and derived correction ID | Scheduler applies predefined or bounded opt-in correction. An unchanged, in-scope draft from a verified nonzero exit or prepublication evidence failure may pass to a correction. Unverifiable ownership or edits require reconciliation. |
| RETRY_WAIT | Worker checkpoint, publication retry and review-send metadata | Deadline is persisted for provider, publication and known pre-send errors. Cross-service retry policies remain inconsistent. |
| APPROVED | Authenticated pass receipt | One approved task unlocks the configured successor. Scans do not reapprove a completed task. |
| FAILED, TIMEOUT, CRASHED | Terminal worker checkpoint and diagnostic review | Worker failure can reach ChatGPT without a commit. Ambiguous ownership is preserved for reconciliation. |
| PAUSED, STOPPED | SQLite project mode and Stop generation | Operator controls; no automatic transition back to RUNNING after Stop. |
| OWNER_REQUIRED | Project blocker text | No durable owner-decision workflow and notification for every supported blocker. |

## Installed Windows acceptance register

Use a separate Windows installation and disposable repositories, code folders, credentials and ChatGPT conversations. Verify process path, PID, release and source commit before collecting results. Rows without live evidence are **NOT TESTED**. The last column gives the evidence observed or still required.

| ID | Status | Required capture |
| --- | --- | --- |
| AT-01 | NOT TESTED | Worker evidence SHA, independent receipt and next accepted task. |
| AT-02 | NOT TESTED | Inject nonzero exit; record diagnosis, corrective instruction, accepted worker and later approval. |
| AT-03 | NOT TESTED | Terminate mock fault target within the real worker setup; record PID ownership and recovery with no duplicate execution. |
| AT-04 | NOT TESTED | Controlled hang; record deadline, diagnosis and recovery outcome. |
| AT-05 | PARTIAL | The installed RC5 worker emitted tool events and no report text. ChatGPT rejected the missing report and AutoDev dispatched a correction. No completed publication or approval was observed. |
| AT-06 | NOT TESTED | Exit zero on a no-op task with required changes; supervisor must reject or route correction. |
| AT-07 | NOT TESTED | Interrupt publish; retain worktree and test results; verify the same prepared commit and no rebuild. |
| AT-08 | NOT TESTED | Hold an independent writer lock; record retries, recovery and database integrity/history. |
| AT-09 | NOT TESTED | Disconnect Internet; record retry and continuation after reconnection without data loss. |
| AT-10 | NOT TESTED | Block before desktop Send; ready the route and verify one delivered review. |
| AT-11 | NOT TESTED | Interrupt after Send; reconcile the same receipt ID before deciding on any retry. |
| AT-12 | NOT TESTED | Select wrong conversation; record no leak and correct targeting when restored. |
| AT-13 | NOT TESTED | Replay a task ID, including across service restart; collect exactly one execution record. |
| AT-14 | NOT TESTED | Crash the supervisor; verify restoration of owner, checkpoint and receipt state. |
| AT-15 | NOT TESTED | Reboot Windows; verify startup, ownership, project mode and unresolved task state. |
| AT-16 | NOT TESTED | Force an unexpected outcome with no static transition; show scope-bounded authenticated correction and approval. |
| AT-17 | PARTIAL | ChatGPT received the missing-evidence diagnosis without a commit and returned a bound rejection. Verify the same behavior for a controlled nonzero worker exit. |
| AT-18 | NOT TESTED | Pause while work is available; verify no new launch after the pause point. |
| AT-19 | NOT TESTED | Stop during work then induce restart conditions; verify no unauthorized work. |
| AT-20 | NOT TESTED | Present unauthorized or hostile GitHub instruction; record rejection and no execution/publication. |
| AT-21 | NOT TESTED | Select a different installed version while an old one runs; capture path, PID and mismatch. |
| AT-22 | NOT TESTED | Inject a failed startup/update and show verified, state-preserving rollback. Use a deliberately broken candidate to exercise startup-probe rollback and capture the restored release and preserved state. |
| AT-23 | NOT TESTED | Exhaust chat context and show acknowledged transfer, preserved approvals and continued work. Automatic trigger requires implementation. |
| AT-24 | NOT TESTED | Repeated failed corrections; capture limit, blocker, no extra attempts and owner escalation. |
| AT-25 | NOT TESTED | Block eligible work and show concurrent safe progress on independent tasks. Test both same-project and cross-project cases. |
| AT-26 | NOT TESTED | Fresh clone of pinned revision, complete required modules, approved clean build and tests. |
| AT-27 | NOT TESTED | Capture real ChatGPT usage limit and preserved queue that resumes after availability returns. |
| AT-28 | NOT TESTED | Silently exit receipt worker and show detection plus automatic recovery. |
| AT-29 | NOT TESTED | Change taskbar, window position, screen scale and resolution; capture exact matching conversation request. |
| AT-30 | NOT TESTED | Complete the unattended endurance protocol and attach its event record and summary. |

### Endurance record

Run at least eight elapsed hours with the isolated installation. Keep approved runnable work available. Schedule controlled worker failure, missing evidence, SQLite contention, network interruption, supervisor restart and a failure without a standing transition. Include intentional pause/stop as separate control checks. Use the installed event history, PIDs, local worker logs without credentials, Git SHAs and GitHub receipt IDs to corroborate outcomes.

For each fault, record the detection time, affected task/project, request ID, expected next action, retry count, observed recovery time, external blocker interval and any intervention. Record task dispatches, approvals, failures, automatic recoveries, duplicates, interventions, total active and idle time, avoidable idle time, recovery latency, data integrity, unauthorized actions and additional API expenses. Verify integrity with SQLite integrity and foreign-key checks, immutable evidence digests and the event history before and after the faults.

Count idle time while safe, approved work and usable capacity are both available and no component is progressing it. Track blocked time and reasons separately. The run passes only with zero duplicates, unauthorized actions, avoidable idle time, state/evidence loss, unnecessary interventions and unapproved costs, plus successful automatic handling of all injected failures. No metrics in this section have been measured.
