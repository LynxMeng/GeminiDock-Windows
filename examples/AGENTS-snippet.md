## GeminiDock-Windows

- 仅在用户授权向 Gemini 发送内容时使用 geminidock-win 的 dispatch。不要发送凭据或未授权的项目文件。
- 任务仍在运行时，用 status 查询同一个 task_id。不得因等待超时自动重发。
- 原生身份无法核验时停止。退出码 13 不允许自动切换为网页版。若 maybe_sent 为真，先核对原对话。
- 只有原任务明确支持追问且绑定仍有效时，才可使用 followup。
