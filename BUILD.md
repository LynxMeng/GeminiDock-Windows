# Build and validate GeminiDock-Windows

Use Python 3.12 with UTF-8 input. From a clean checkout run the following tests in an isolated development environment. Node.js enables the JavaScript unit check. The tests use synthetic inputs. Windows-only tests can be skipped on Linux.

~~~sh
python -B -m unittest discover -s tests -p "test_*.py" -v
~~~

For a separate browser integration test install Playwright for Python and Chromium, then run **python -B tests/panel_browser.py**. This uses a disposable Chromium profile with a synthetic loopback fixture. The old standalone tests/test_e2e.py assumes an overridable production origin. That assumption no longer holds. The CLI refuses its local origin. Do not relax that check to run it.

## Windows x64

Install NSIS 3.11 for the optional installer. The build script downloads only the files in packaging/DEPENDENCIES.json and verifies their pinned SHA-256 values. For an offline build put those two files into build-deps and omit --download. The staging directory must not exist yet.

~~~powershell
$compiler = Join-Path ${env:ProgramFiles(x86)} 'NSIS\makensis.exe'
python -B packaging/build.py --deps build-deps --stage package-stage --out dist --download --makensis $compiler
~~~

Omit the last two arguments for the portable ZIP alone. The portable build also works on Linux. The installer requires a Unicode NSIS compiler. Both outputs are unsigned. Check license notices inside runtime before distribution.

## Continuous integration

Pushes and pull requests run the Linux regression suite and build the Windows packages. The manual workflow can also run the opt-in upgrade and removal tests on a fresh GitHub-hosted Windows runner. Never run those lifecycle tests in a personal profile. The workflow uploads build artifacts only. Publishing a GitHub pre-release is a separate maintainer action.

## 中文说明

使用 Python 3.12 在源码根目录执行上方命令。便携版无需 NSIS。安装版需要 NSIS 3.11。离线构建请按依赖清单备齐两个文件，去掉 --download 参数。每次构建使用不存在的暂存目录。CI 只生成构建附件，不会自动公开发布。
