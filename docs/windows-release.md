# AutoDev Supervisor Windows release candidate

## Installer and runtime

The x64 Windows installer installs per user and includes an embeddable Python
3.13 runtime. It adds desktop and Start menu shortcuts for the local control
center. Git, the GitHub CLI, OpenCode, and ChatGPT Classic are separate
prerequisites. The installation requires no new model subscription.

1. Download the approved installer from the project's GitHub Releases page,
   check its SHA-256 with `Get-FileHash`, and run the installer.
2. Open the test conversation in ChatGPT Classic. In **AutoDev Supervisor**,
   select **Link ChatGPT chat → Use open chat**. You can also paste a private
   conversation URL and select **Link by URL**.
3. Review the automatic results under **Installation checks**. AutoDev runs
   an isolated OpenCode task and verifies the matching ChatGPT review receipt
   when the build includes a dedicated GitHub sandbox. It checks Telegram
   and Ollama when configured. GitHub and ChatGPT retain their own sign-in
   and approval prompts.

The eight-hour endurance run is a release acceptance test. Moving to a new
laptop uses the automatic installation checks.

The installer offers **Start AutoDev when I sign in**. It opens the dashboard
after Windows sign-in and uses the saved review and worker state. Projects
you paused or stopped keep that setting.

The default installation is under `%LOCALAPPDATA%\AutoDevSupervisor`.
Application versions live in `versions` and state lives separately in
`data`. Before opening project data for a newly selected release, the launcher
runs an isolated startup probe with a temporary SQLite database and a local
dashboard. A failed probe restores the previous installed release when
available, preserving project data and recording the rejected version in
`failed-startup.txt`. The launcher refuses to change releases while AutoDev
is running. The Start menu rollback command also selects the previous version
after AutoDev closes. Uninstall removes the installed application while
retaining project state.

This probe covers the bundled interpreter, imports, SQLite and dashboard.
Project-specific failures after startup still require separate diagnosis.
The launcher uses Windows PowerShell under the machine's execution policy.
Installed Windows execution of this update flow remains an acceptance check.
The launcher reports the selected release and identifies probe launch errors,
timeouts, and nonzero exits. If Windows cannot start the probe, the release
pointer is preserved for diagnosis.

The installer can be reproduced with NSIS and the pinned upstream Python
runtime. The build verifies its SHA-256 against the expected digest.

```powershell
python installer\build.py --release 0.1.0-rc15 --output AutoDev-Setup-0.1.0-rc15.exe --first-run-sandbox path\to\sandbox.json
```

Use a clean source checkout. The [installation verification
section](reliability-acceptance.md#installation-and-first-run-verification)
describes the sandbox file and pinned fixture.

The candidate executable is unsigned. Native installation, update, rollback,
and removal have separate Windows acceptance criteria below.
The [reliability audit and AT-01–AT-30 register](reliability-acceptance.md)
is the final acceptance checklist for autonomous recovery.

### Publish an approved release

Verify the final endurance report, then record the Windows clean-install,
upgrade, rollback, and first-run review results. Tag the exact installer
source commit and publish the verified .exe, its SHA-256, the supported
Windows architecture, and the installation and rollback instructions in
the AutoDev repository. Keep test data, credentials, private conversation
links, and project databases out of published release assets.

## Project setup and standing policy

Create the GitHub repository and open the supervisor conversation inside its
ChatGPT Project in ChatGPT Classic. In AutoDev, select **Add project**, enter
the repository's URL, and select **Save project**. AutoDev links the open
chat, finds OpenCode, and creates a dedicated review issue using the identity
verified during first-run setup. AutoDev looks for a matching Git checkout in
the usual project folders. If it finds one, it uses its current development
branch. Otherwise it prepares a checkout under **Desktop → AutoDev Projects**
and creates the development branch when needed. An empty repository receives
an initial README commit. Each dashboard card shows its checkout folder.

Use **Advanced settings** if you need to choose among local checkouts, set a
specific branch, or add an approved standing plan. The approved plan field
accepts a task array or an object with the plan and its permissions. Select a
saved project template to load its plan and rules. GitHub CLI and ChatGPT
Classic use their own sign-ins.

When you add a project, AutoDev briefs the linked supervisor and asks it to
return any existing plan through the private GitHub review issue. Choose
**Approve and start** once you have reviewed the returned tasks. If you supply
an already approved plan while adding the project, AutoDev briefs the chat
and starts immediately. If setup needs attention, use the action shown on the
project card. Use **Pause**, **Resume**, or **Start** to control the project
after setup. Backup chats receive the workflow and the current project
record when they are selected for handover.

Open **Details and settings** for project tools such as model preferences
and backup chats. AutoDev automatically tries compatible installed Ollama
models when its free hosted pool is unavailable, unless you disable fallback
in the project's model preferences. **Settings** includes worker limits for
simultaneous jobs, free RAM, and free disk space.

Use **Preview plan** to see each task's file scope, test commands, criteria,
and pass or rejection path. The preview flags unapproved edits, missing
code checks, and tasks that the plan never reaches. The project card displays
automatic waits and the next retry time when AutoDev has scheduled one.

Select **Check code task** in the plan preview to verify the local checkout,
GitHub repository, branch, approved files and test commands. AutoDev repeats
the readiness check before a fresh code task starts. If a check fails, the
dashboard explains what needs attention and the scheduler rechecks it after
you fix the issue. Approved tests run after the worker edits the files.

Use **Save as template** on a configured project, then select the template
under **Add project**. Review the copied plan and rules and supply the new
repository, checkout, chat and receipt settings. The template keeps the worker
model preferences with the plan.

The approved plan is optional. The first entry starts the plan and each
verified receipt selects the next configured entry. A rejection can route to
a later pre-approved correction. A withhold stops that project's plan and
records the blocker. An approved plan cannot silently be replaced in an
existing state database.

New plans may include `acceptance_criteria` on each task. A project can opt
into `allow_dynamic_readonly_corrections` before its standing policy is
bound. This permits up to two authenticated corrective objectives per
read-only task when there is no predefined rejection path. A separate
`allow_dynamic_code_corrections` opt-in permits up to two authenticated
corrections to a code task within the same exact approved file list and
with the original approved test commands. Predefined rejection tasks can
also inherit a draft when they have the same file scope. Enable this
before binding the standing policy.

If a worker exits with a failure or prepublication evidence is incomplete,
AutoDev records eligible draft file hashes and modes along with the Git
baseline and stop generation. A correction receives a new task ID. The
original task stays in history. AutoDev checks the draft again immediately
before launching the correction and keeps the original files in place.
Staged, changed, out-of-scope or unverified drafts require reconciliation.
A completed or possibly published revision follows the existing publication
recovery flow. No automatic draft carry is attempted for a timeout or crash
with unresolved process ownership. Draft checkpoints do not transfer
unpublished file contents to another laptop.

When a code worker exits successfully after creating a verified in-scope
draft and emits no final text, AutoDev tries one separate read-only report
pass with the same approved free model. It verifies that the draft has
not changed before accepting the follow-up report. Publication still runs
the approved checks and requires a real code diff. If the follow-up
produces no usable report, the task remains incomplete.

The optional project `required_source_paths` list checks named source files
against Git's tracked tree before launch.

The optional top-level `receipt_timeout_seconds` setting defaults to
180 seconds. Overdue requests are flagged for reconciliation and the
same receipt is still accepted. Ambiguous messages cannot be resent
automatically. Verified pre-send blocks get three automatic retries,
at cumulative backoff intervals of 5, 10 and 20 seconds.

```json
[
  {"task_id": "README-1", "objective": "Report the heading from README.md.", "on_pass": "LICENSE-1", "on_reject": "README-CORRECT"},
  {"task_id": "README-CORRECT", "objective": "Read README.md and report the exact heading text.", "on_pass": "LICENSE-1"},
  {"task_id": "LICENSE-1", "objective": "Report the first line of LICENSE."}
]
```

For a task that may publish code, list exact `publish_paths` in that task
and approve those same paths in the project's code publication policy.
Provide checks as command argument arrays. AutoDev checks the file scope
before and after running the commands, builds an immutable code commit and
evidence commit, and uses a normal fast-forward push. A staged user change,
an out-of-scope path, a failed check, or an unexpected branch change stops
publication. Live code publication still requires Windows acceptance.

Set worker limits in **Resources**. Each project has independent state.
The supervisor checks memory and storage floors at worker admission and
keeps ChatGPT desktop submissions serialized while receipt polling continues
independently.

The worker activity clock advances on new OpenCode text or successful tool
activity. If a running worker's heartbeat is still current and no new
activity is observed for two minutes, AutoDev surfaces the stall and can
notify you. Expected waits and paused projects use their own status.

Open **Details → Saved local edits** to download a recovery ZIP for a code
task. AutoDev checks for an approved draft during the run and before
publishing. The ZIP stores changed approved files and a manifest recording
the baseline and deletions. Compare the saved copy with the checkout before
restoring files.

Each project's details show worker and scheduler activity alongside review
receipts. The history identifies when a worker actually started, why work
waited, the next scheduled retry, and any pause or stop requested by the
operator. The database records these events across restarts. If SQLite
is temporarily unavailable, the scheduler saves pending history in local
state and replays it on a later event. The standing worker and review rules
still decide when a task can run or advance.

Open **Details → Download run report** to save a Markdown summary of the
project's reviews, corrections, waits and blockers. GitHub links point to
the receipt comments AutoDev recorded for that project.

An unexpected project scheduler exit gets up to three restart attempts
with delays of 2, 4 and 8 seconds. Restarts check the existing task checkpoint.
They stop at a known blocker, when ownership is unclear, or when the operator
has stopped the service.

## Handover and backups

Save backup chats with **Backup chats**. When the dashboard or Telegram asks
for a handover, open the named chat in ChatGPT Classic. AutoDev sends the
handover and waits for the verified acknowledgment. GitHub may ask for
approval before posting a receipt.

When phone alerts are enabled, AutoDev also alerts you about intervention
needed for blocked reviews, missing checkouts, publication failures,
exhausted corrections, and persistent resource or service problems. The
dashboard shows the blocker and the available action. Alerts require a
running AutoDev instance and a reachable notification service.
If Telegram is unreachable, AutoDev keeps processing work and records the
delivery problem under **Phone alerts**. It retries when the connection
failed before delivery and retains uncertain sends for inspection to avoid
duplicate alerts.
AutoDev also sends a completion notice for a finished standing plan and
warns when a running project has one unused backup chat left.

Use **Change supervisor** with an existing conversation inside the same
ChatGPT project. AutoDev sends a hash-bound project record containing
requirements, decisions, the approved plan, and GitHub review references.
The receiving supervisor must post a matching acknowledgment through the
registered GitHub connector before future reviews switch to the new route.
The app preserves prior verdicts and rejects stale and untrusted responses.
Creating a new ChatGPT conversation, detecting a context limit automatically,
and retrieving all historical ChatGPT messages remain platform limitations.

Export includes the project configuration, a SQLite backup, worker
checkpoints, model cooldowns, and handover records. It excludes raw worker
logs and environment overrides. Restore into an empty installation, sign in
to the same services, then restore a missing checkout from GitHub. GitHub
provides published commits. Unpublished worktree edits and unpublished Git
objects still need the original checkout. Imported backups contain private
project details and should be kept with the project's other private records.

## Held Windows acceptance

The following requests are prepared for a later Windows session. No checks
in this section have been run against the existing ATM Pro installation.

| Check | Acceptance evidence |
| --- | --- |
| Clean install and setup | Install per user. Launch from the shortcut with the bundled runtime. Verify tool detection, guided sign-in, and GitHub and ChatGPT connectivity from the GUI. |
| Three concurrent projects | Three disposable repositories, worktrees and verified conversations. Start three approved plans, observe worker overlap within the configured limit, and match each receipt to its own project and pinned evidence commit. |
| Independent failure and progress | Withhold one review, disconnect one worker or provider, and verify another project can publish and advance. Record cause, next retry and actual worker overlap. |
| Standing dispatch and code publishing | Record a pass and an approved correction sequence. Verify allowed file changes, test status, diffs, GitHub commit and successor dispatch. Reject an unlisted change without pushing it. |
| Recovery and controls | Verify Pause, Resume, Stop and restart separately. Interrupt the publisher before and after a push and verify recovery without a duplicate receipt. Test a clean read-only crash and a dirty interrupted task that requires reconciliation. |
| Handover | Keep an old conversation and an already-created replacement within the same ChatGPT project. Verify transfer, genuine acknowledgment, preserved approvals, and rejection of the old generation. |
| Transfer, update and rollback | Export verified state, import on a clean machine, restore a published checkout, and resume from saved history. Install a second version and roll back while checking that state stays intact. |

Linux tests and simulations do not establish Windows installer behavior,
live multi-chat selection, provider availability, or actual acceptance of
code changes.
