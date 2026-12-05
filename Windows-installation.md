# Install AutoDev Supervisor on Windows

RC18 supports Windows x64 and includes Python. Install Git, GitHub CLI, OpenCode, and ChatGPT Classic separately and sign in to GitHub and ChatGPT as needed.

1. Download the installer and compare its SHA-256 with [SHA256SUMS.txt](SHA256SUMS.txt). In PowerShell, use `Get-FileHash .\AutoDev-Setup-0.1.0-rc18.exe`.
2. Run the installer, then open **AutoDev Supervisor** from Start.
3. Open a test conversation in ChatGPT Classic. Select **Link ChatGPT chat → Use open chat** and leave that conversation visible while **Installation checks** runs.
4. After OpenCode and ChatGPT review pass, add your project and link its supervisor and backup chats. Pair Telegram under **Phone alerts** and configure Ollama under **Worker models** if you want those features.

This candidate uses the private AutoDev verification sandbox for the first-run GitHub review. Sign in with an account that has access to that sandbox if you want to run the bundled review check.

To upgrade, close AutoDev's launcher window and run the newer installer in the same folder. AutoDev stores project data separately from application versions. On startup it checks the selected release and can restore the prior version if the new one fails its startup check.

If you need to manually return to the previous installed version, close the launcher window, then select **Roll back version** from Start and reopen AutoDev Supervisor.

See the [RC18 GitHub release](https://github.com/manishacharya40/autodev-supervisor/releases/tag/v0.1.0-rc18) for the verification status of this candidate.
