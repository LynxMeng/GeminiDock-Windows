# Security and privacy

Report issues privately using GitHub’s **Report a vulnerability** feature when enabled. If unavailable, ask the maintainer for a private reporting channel without disclosing sensitive details. Provide a version, a synthetic example and a redacted reason code. Never attach account files, credentials, profile directories, screenshots of chats, prompts, logs or panel URLs.

The panel listens on a random loopback port with a per-run key and checks the request origin. It opens a separate Chrome or Edge profile under %LOCALAPPDATA%\GeminiDock-Win\panel-browser with a loopback debugging port (18768). Use a trusted local machine. Other local programs may be able to control that browser. Do not use it for unrelated browsing. Close the browser completely to stop debugging.

Only the user can verify which Google account is displayed. Actions initiated through CLI and MCP can transmit text and files independently of the panel. Keep confidential material out of test data. A response marked maybe_sent must be reconciled with the original conversation before any resubmission.

## 中文说明

请通过仓库私密漏洞报告渠道反馈安全问题。若未启用，可先向维护者询问私密联系渠道。不要公开账号配置、浏览器目录、提示词、日志或面板地址。

专用浏览器的本机调试端口为 18768。同机程序可能控制这个浏览器，请仅在可信电脑上使用，避免在其中处理其他事务。资料保存在 %LOCALAPPDATA%\GeminiDock-Win\panel-browser。关闭面板后还要退出专用浏览器。账号由本人核对。CLI 与 MCP 可以独立发送文字或附件。遇到 maybe_sent 时请先查看原对话。
