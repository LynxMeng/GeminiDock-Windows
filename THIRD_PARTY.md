# Attribution and licenses

GeminiDock-Windows retains the [MIT notice](LICENSE) for GeminiDock contributors. The original [GeminiDock](https://github.com/hejingzhouai/geminidock) defined the CLI and MCP design. [MineRPi’s Windows port](https://github.com/MineRPi/geminidock-win) provided the Windows implementation this project builds on. Both projects use the MIT license.

The Windows packages use the two pinned inputs listed in [DEPENDENCIES.json](packaging/DEPENDENCIES.json). The same manifest ships as DEPENDENCIES.json at the root of each binary distribution.

| Component | Version | License and distribution |
| --- | --- | --- |
| [CPython for Windows](https://www.python.org/downloads/release/python-31411/) | 3.14.11 x64 | Python Software Foundation License and bundled component notices, included in runtime/LICENSE.txt. The embedded path configuration is adjusted to load the bundled application and comtypes. |
| [comtypes](https://github.com/enthought/comtypes) | 1.5.1 | MIT. The wheel’s original license is retained at runtime/site-packages/comtypes-1.5.1.dist-info/licenses/LICENSE.txt. |
| [NSIS](https://nsis.sourceforge.io/License) | 3.11 | Installer build tool. NSIS primarily uses the zlib/libpng license with component-specific terms. The compiler is not included. |

Chrome, Microsoft Edge, Gemini Desktop and Google services are provided separately by their respective vendors. Google and Gemini are trademarks of Google LLC. This independent project has no affiliation with Google.

原项目和 Windows 移植版的版权声明保留在 LICENSE。二进制包内附 Python 及 comtypes 许可。浏览器与 Gemini 客户端由用户另行安装。
