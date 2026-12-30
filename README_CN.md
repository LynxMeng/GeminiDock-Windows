# GeminiDock-Windows

**0.8.1-preview** · Windows x64 · [English](README.md) · [MIT 许可证](LICENSE)

在本地中文面板写问题，到专用浏览器核对 Gemini 账号，确认后发送一次。收到回答后可以复制文字，也可以把整轮问答保存为 Markdown。便携版内置 Python，无需管理员权限。

![网页版问答面板，使用虚构会议记录演示](docs/images/web.png)

## 第一次使用

1. 进入仓库的 **Releases**，找到 **v0.8.1-preview**。下载 **GeminiDock-Windows-Portable-x64.zip**，将整个压缩包解压到新的本地文件夹。GitHub 自动生成的 Source code 包仅供开发。
2. 双击 **Start.cmd** 并保留命令窗口。系统默认浏览器会打开面板。网页问答还需要 Chrome 或 Edge，并能访问 Gemini。
3. 写好问题，点击「打开 Gemini 网页版」。需要登录时请在 Google 官方页面操作。核对账号，保持新对话空白。
4. 回到面板勾选确认，点击「发送一次」。收到回答后可复制或下载 Markdown。每次提交使用一个新对话。

也可选择 **GeminiDock-Windows-Setup-x64.exe** 安装到当前用户目录。PATH 和 MCP 注册均可选。安装后从开始菜单搜索 **GeminiDock-Windows**。兼容旧版的安装目录和菜单分组仍保留 Enhanced 名称。两种构建均未签名，请对照发布页的 SHA-256 清单核验。

## 当前能力

| 功能 | 验证范围 |
| --- | --- |
| 网页问答 | 已在真实 Chromium 与本机模拟网页上验证单次提交、回答归属和导出。尚未验证真实 Google 账号的登录及云端送达。 |
| 桌面版手动整理 | 复制问题，在 Gemini Desktop 手动发送，再粘贴回答保存。直接打开 **Desktop.html** 也能使用手动模式。 |
| 桌面版自动调用 | 二进制账号记录无法与窗口可靠绑定时，发送前返回退出码 13。程序不会改用网页面板重试。 |
| CLI 与 MCP | 已验证命令入口、stdio 初始化和工具发现。真实智能体任务和桌面目录授权尚未验收。 |

![桌面版手动整理，使用虚构待办清单演示](docs/images/manual.png)

## 命令行与智能体

在解压目录打开 PowerShell。以下命令不会发送模型请求。

~~~powershell
.\geminidock.cmd version
.\geminidock.cmd doctor --skip-check
.\geminidock.cmd status --all --json
~~~

保留 **geminidock.cmd** 和 **gemini-app-run.cmd** 两个入口。MCP 注册名为 **geminidock-win**，工具为 **dispatch**、**followup** 和 **status**。可参考 [Codex 配置](examples/codex-config.toml) 和 [Cursor 配置](examples/cursor-mcp.json)，将解释器和脚本路径都改成本机绝对路径。命令行和 MCP 的授权流程独立，面板勾选仅对本轮面板操作有效。

## 隐私与退出

- 网页面板只发送你填写的文字，不上传项目目录。内容会发送给 Google，可能消耗账号额度。CLI 或 MCP 可另行发送任务书与附件。
- 在可信电脑上使用，勿分享面板地址。送达状态不明确时先检查原对话，避免重复发送。
- 关闭命令窗口可停止面板。彻底退出专用浏览器可结束调试连接。退出浏览器不会自动注销账号或删除浏览器资料。
- 详见[安全说明](SECURITY.md)、[构建与测试](BUILD.md)、[版本记录](CHANGELOG.md)及[第三方许可](THIRD_PARTY.md)。

本项目基于 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock) 和 [MineRPi/geminidock-win](https://github.com/MineRPi/geminidock-win)，由社区独立维护，与 Google 无隶属关系。
