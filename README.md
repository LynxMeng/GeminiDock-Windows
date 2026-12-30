# GeminiDock-Windows

**0.8.1-preview** · Windows x64 · [简体中文](README_CN.md) · [MIT](LICENSE)

Write a question in a local panel, review the account in a dedicated Gemini browser window, and save the current answer as Markdown. The panel is in Simplified Chinese. The portable build includes Python and runs without an administrator account.

![Web panel with a sample meeting note in Chinese](docs/images/web.png)

## Get started

1. In **Releases**, open **v0.8.1-preview**. Download **GeminiDock-Windows-Portable-x64.zip**, not GitHub’s automatically generated source archive. Extract the entire ZIP to a new folder.
2. Double-click **Start.cmd** and keep its console open. Your default browser opens the local panel. The web workflow also requires Chrome or Edge and access to Gemini.
3. Type a question and click **打开 Gemini 网页版**. Sign in on Google’s page if needed. Check the account and leave the new chat empty.
4. Return to the panel, select the confirmation box and click **发送一次**. Copy the result or use **保存问答为 Markdown**. Each submission starts a new conversation.

The optional **GeminiDock-Windows-Setup-x64.exe** installs for the current user. PATH changes and host registration are optional. Both builds are unsigned. Compare files with the SHA-256 list attached to the release before use.

## What works in this preview

| Feature | Scope |
| --- | --- |
| Web panel | Sends the entered text once after confirmation. Matches a new reply to the submitted text. Tested in Chromium with a local fixture. Live Gemini sign-in and delivery remain unverified. |
| Desktop worksheet | Copy a question, send it yourself in Gemini Desktop, then paste the answer back for export. Open **Desktop.html** directly for this mode. |
| Native automation | When the binary account record cannot be bound to the active window, dispatch stops with exit 13 before sending. There is no automatic retry through the web panel. |
| CLI and MCP | The original commands and stdio tool names remain available. Initialization and tool discovery have been tested. Live agent tasks and desktop folder authorization remain unverified. |

![Manual worksheet with a fictional task list](docs/images/manual.png)

## CLI and MCP

From the extracted folder in PowerShell, these commands do not submit a prompt.

~~~powershell
.\geminidock.cmd version
.\geminidock.cmd doctor --skip-check
.\geminidock.cmd status --all --json
~~~

Both **geminidock.cmd** and **gemini-app-run.cmd** invoke the bundled interpreter. The **geminidock-win** server exposes **dispatch**, **followup** and **status**. See the [Codex](examples/codex-config.toml) and [Cursor](examples/cursor-mcp.json) examples. Change both paths to absolute paths on your computer. The CLI and MCP have their own permission flow. The panel’s checkbox only applies to that panel.

## Data and safety

- The web panel uses a loopback address and a separate browser profile. It never uploads a project directory. Text goes to Google when you submit it and may consume account quota. Other interfaces can transmit briefs and attachments.
- Keep the dedicated browser private. Do not share the panel URL. If a response is uncertain, check the existing conversation before trying again.
- Stop the panel by closing its console. Quit the dedicated browser separately to close its debug connection. Signing out and deleting its profile are separate actions.
- See [Security](SECURITY.md), [build and test instructions](BUILD.md), [release notes](CHANGELOG.md) and [third-party notices](THIRD_PARTY.md).

Based on [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) and [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win). This community project is independent of Google.
