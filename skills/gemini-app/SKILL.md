---
name: gemini-app
description: Check a local GeminiDock-Windows installation and manage an explicitly requested Gemini task.
---

# GeminiDock-Windows

Use the installed geminidock command or geminidock-win MCP server only for tasks the user wants to send to Gemini. Explain the selected provider and files when they are not already clear. Do not send credentials or unsolicited project files.

1. Check the installation with geminidock doctor --skip-check. Tool discovery does not verify the account.
2. Use dispatch only for an authorized task. For a running task, use status with its task ID. Never resubmit because a result has not arrived yet.
3. If native identity is uncertain, exit 13 requires stopping. Do not select another account or retry via the web. If maybe_sent is true, check the existing conversation before considering another request.
4. Use followup only when the original result explicitly reports support. Do not treat a conversation ID or a folder path as proof of account identity.
