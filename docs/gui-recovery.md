# Dashboard recovery and support

The dashboard describes a recognized blocker in plain language. **What happened?** opens the explanation and an available recovery action. Use **Get help** for a service-level problem.

The diagnostic report contains the release, source revision, and allowlisted status codes. Preview it before copying, saving, or sending. To send from AutoDev, open a dedicated support conversation in ChatGPT Classic, enter its URL, and choose **Send report to ChatGPT**. AutoDev checks the exact open chat before sending. The support conversation is separate from project supervisors and reserved backups.

## Follow-up work

- Move the startup error and rollback controls into a recovery window launched separately from the dashboard. Provide default remedies for startup failures and a local report for the launcher state.
- Use a user-authorized support integration to open the relevant repository and workspace read-only first. Link the support case to the resulting fix and its test results. Use the established GitHub permissions for publishing.
- Configure a GitHub release repository and an update verification key. Install only an approved release whose signed metadata and artifact digest match. Stage each version alongside the current version and apply it at an idle checkpoint. Use the existing startup probe and rollback if health verification fails. Keep the project database and checkpoints in the shared data directory during the restart.
- Verify Windows startup recovery, a real ChatGPT Classic support send, interrupted downloads, failed verification, rollback, and resumption of an existing task before enabling automatic updates for users.
