# Pi Computer Use 2.0.13 · Windows

2.0.13：不降低截图分辨率、不放宽点击校验。只读 OCR 子进程按需保活并在空闲 15 秒释放；鼠标缓动按实际经过时间调度；等待页面时跳过重复识别并报告进度；遮罩静态层缓存、按运动自适应刷新，脉动只更新小区域。

2.0.10：标题 OCR 移入独立子进程（`ocr_worker.py`），每次使用全新 COM 状态，超时可直接结束进程，不再让桌面常驻服务因 WinRT 挂起而卡死。

2.0.9：增加停滞 watchdog。动作执行中超过 12 秒无任何新进度（确认提示除外），或关键阶段超过 6–15 秒，立即判定卡住并停止后端，要求重新观察，不再无限等待。

2.0.8：增加执行前各阶段（输入监听、前台保护、动作派发）的耗时日志，供定位间歇性卡住。

2.0.7：修复标题 OCR 工作线程缺少 COM 初始化导致识别挂起的问题。

2.0.6：标题点击分阶段报告。只读标题识别超时 3 秒，超时不派发点击；`/computer log` 可核对阶段、耗时与中断原因。阶段 `dispatch` 表示准备发送，`released` 表示已发送，不代表页面加载成功。

2.0.5：桌面演示可使用 `computer_launch` 的 `app:browser,url:https://...` 调用 Windows 默认浏览器。窗口截图上单击普通标题文字时，使用 `click` + `frame_id` + `x,y` + `text`（至少四个可见字母、数字或汉字）。核实点击处文字和局部画面；无关轮播变化不阻断。敏感动作和普通坐标点击仍需确认。手动暂停后可直接发「继续」交还控制；Esc 取消不自动恢复。

2.0.4：放大顶部状态文字；新增 `computer_launch`，打开记事本前先尝试显示状态条。

2.0.3：真实鼠标或键盘活动临时暂停，静置十秒后要求模型重新观察再续做。Esc 取消本轮。手动接管、显式暂停和登录不自动恢复。

2.0.2：桌面指示层使用原生 Win32 窗口，渲染循环持续处理系统消息。中断或宿主断开时直接退出独立指示层进程；正常任务结束仍淡出。

2.0.1：桌面指示层跨工具调用持续显示，模型判断期间不额外采集画面；整轮结束、接管或停止时收起。`overlay.turnTimeoutMs` 默认 150000，作为异常断连时的兜底，替代旧版逐批 `durationMs`。

在 Pi 里监督电脑操作。网页优先走专用 Chrome / Chromium，桌面使用 Windows UI Automation、OCR 和带帧编号的截图。可暂停、接管、复查和回放。不是 OpenAI 官方软件。

## 安装

### 方式一：双击安装包（推荐）

下载 `PiComputerUse-Setup-2.0.14.exe`（约 52 MB）。安装器内含便携 Python、全部 Python 依赖和扩展源码，**不需要本机安装 Python**。双击后：

1. 默认安装到 `%LOCALAPPDATA%\PiComputerUse\extension`，也可以点「浏览...」改用其他固定目录。
2. 默认勾选「同时安装专用浏览器 Chromium（约 200 MB，首次使用 `computer_browser` 时需要）」。只做桌面操作可取消勾选。
3. 点击「安装」，安装器会解压运行时、检查依赖、把扩展登记到 `%USERPROFILE%\.pi\agent\settings.json`（Pi Web 使用的配置），并验证后端能正常启动。
4. 安装完成后在 Pi Web 里执行 `/reload`（或重启 Pi Web），运行 `/computer status` 确认版本 2.0.14、`missing` 为空，再运行 `/computer panel`。

安装只写入当前用户目录和 Pi 配置，不需要管理员权限，也不会改动 Pi Web 的程序文件。

### 方式二：从源码安装（开发者）

Windows 10/11 x64（推荐 11）、Pi、64 位 Python 3.10–3.12（推荐 3.12，包含 Tcl/Tk）。首次安装需要联网。解压到固定目录，不要直接在压缩包里启动。**不要同时启用旧版或其他注册 `computer_*` 同名工具的插件。**

1. 双击 `setup.cmd`。它在当前目录创建 `.venv`，安装 Python 依赖。标准路径有 Chrome 就用 Chrome；否则安装 Playwright Chromium。默认不改 Pi 配置。若只做桌面操作，可在 PowerShell 中运行 `./setup.ps1 -DesktopOnly` 跳过浏览器二进制下载。
2. 用 Pi CLI 临时单独加载：在目录中执行 `pi -ne -e .`。通过后可执行 `pi install .` 注册本地目录；不要再移动该目录。Pi Web 等宿主没有 `pi` 命令时，用宿主的本地扩展加载功能选择 `src/computer-use.ts`，重启或重载扩展。不要覆盖宿主自带文件。
3. 在 Pi 里运行 `/computer status`，确认版本 2.0.14、`missing` 为空，再运行 `/computer panel`。浏览器是否可启动以实际 `open` 为准。`status` 不会打开 Chrome。

PowerShell 禁止执行本地脚本时，不必改系统策略；在项目目录的命令行手动执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 仅在没有标准路径 Chrome 时需要：
.\.venv\Scripts\python.exe -m playwright install chromium
pi -ne -e .
```

自定义解释器：`PI_COMPUTER_USE_PYTHON` 指向 python.exe。默认依次寻找本地 `.venv`、包内 `runtime/python`、`~/.pi/agent/computer-use/venv-v2` 和 PATH 的 python。2.0 始终使用包内后端，不再优先运行用户目录里过期的 `gui.py`。Pi 与 Python 必须在同一个可交互的本机用户会话中。

## 第一次体验

> 用专用浏览器打开 https://example.org，告诉我标题和可点击链接，截一张页面图，然后关闭专用浏览器。

> 列出窗口，观察记事本，先告诉我能识别哪些控件，不要输入。

> 在我已打开的空白记事本里输入「周一例会」，核对画面，先不要保存。

| 指令 | 行为 |
|---|---|
| `/computer panel` | 打开中文悬浮面板，按步骤显示意图、状态、预览、时间线和历史帧 |
| `/computer pause` | 停止派发后续动作，进入接管，隐藏面板画面 |
| `/computer stop` | 终止批次，锁住后续工具请求 |
| `/computer resume` | 人工交还控制权；旧批次不重放，必须重新观察后规划 |
| `/computer clear` | 清空面板内存记录，不清空聊天、专用浏览器配置或磁盘日志 |
| `/computer status` | 版本、Python、依赖、DPI、窗口数量和浏览器选择 |
| `/computer screenshot` | **显式落盘**一张桌面图并报告路径 |
| `/computer log` | 最近 20 条桌面动作日志 |

桌面动作执行期间，真实鼠标移动、点击、滚动或普通按键触发临时暂停。每次新输入把倒计时重置为 10 秒。静置后结束旧批次并要求模型重新观察，核实已完成部分再续做，不重播输入；这不是保证在第 10 秒发出下一次点击。操作中及倒计时内按 Esc 直接取消本轮（包括 Ctrl+Alt+Esc），不会自动恢复。手动接管或登录仍需显式继续。监测不吞按键，不保存键值。等待人工批准期间允许用户正常回答。网页后台操作不会因为你使用其他软件而暂停，请用面板或命令接管。点击继续后若 Pi 已结束当前轮次，请再发「继续，先重新观察」。

**中断是协作式的**：已经发送的输入、页面请求、系统调用无法撤销；原生调用可能延迟返回。若出现未知结果，请先检查是否已经生效，绝不要自动重复提交。Pi 的取消信号会通知后端并设终止期限。关闭面板仅关闭视图，不等于停止任务。

## 工具和示例

| 工具 | 用法 |
|---|---|
| `computer_browser` | 专用持久配置、网页 DOM/iframe、标签、截图、等待、上传下载 |
| `computer_window` | 列出窗口及 HWND；同名窗口优先使用 HWND 字符串 |
| `computer_observe` | UIA 树和截图。默认读取前台窗口控件、截整个虚拟桌面；建议指定 `window` 限制截图范围 |
| `computer_screenshot` | 屏幕、窗口或区域截图，默认不带网格；`grid:true` 可选 |
| `computer_zoom` | 从缓存原图裁剪放大，不重拍；新帧沿用原到期时间 |
| `computer_ocr` | Windows OCR 和物理坐标；可用 `query` 过滤 |
| `computer_act` | 可取消批次、目标校验、逐步进度和默认结果截图 |

桌面调用可以带 `intent`（用户可见的简短目的，不要含隐私）。先观察，再使用返回的真实引用。以下为独立调用示例：

```json
{"window":"记事本","limit":80,"max_dim":1400}
```
```json
{"intent":"填写标题","window":"记事本","steps":[{"type":"fill_ref","ref":"e_…","text":"周一例会","expect":{"text":"周一例会","timeout_ms":3000}}]}
```
```json
{"frame_id":"f_…","region":[100,80,240,120],"factor":2}
```
```json
{"intent":"查看详情","steps":[{"type":"click","frame_id":"f_…","x":215,"y":124,"expect":{"changed":true}}]}
```

- 有 `frame_id` 时，坐标就是返回图片上的像素，支持负屏幕原点、非等比取整。没有 `frame_id` 时沿用物理屏幕坐标，避免混用。窗口先聚焦再观察；被遮挡、过期、显著改变的目标应重新获取。`window` 模式是前台焦点保护，不提供独立桌面。
- 支持 `click_ref`、`fill_ref`、`click_text`、`click`、`move`、`drag`、`scroll`、`type`、`key`、`window`、`clipboard`、`wait`、`wait_for`、`wait_idle`、`scroll_to`、`if`、`loop`、`repeat`。复合步骤使用 `steps`，`loop.items` 替换 `{item}`；`if.condition` 和 `repeat.until` 使用 `if_text` 或 `if_not_text`。最多 500 个展开步骤。`retries` 仅对等待动作有效。`expect` 失败不重发输入，`changed` 只是像素变化，并非业务成功证明。
- `computer_browser` 示例：`{"action":"open","url":"https://example.org"}` → `{"action":"snapshot"}` → 按 DOM ref 操作 → 再次 `snapshot` 验证。`{"action":"screenshot"}` 返回网页图。`{"action":"switch_mode","headless":false,"url":"https://example.org/login"}` 重启到可见浏览器并自动进入接管；登录后人工继续，再 `snapshot`。切换模式不会重放表单，临时会话可能丢失。`close` 释放配置锁。

## 数据、安全和已知边界

- 专用配置位于 `%LOCALAPPDATA%\pi-computer-use\chrome-v2`，与个人 Chrome 和其他 Agent 的配置分离，保留站点登录数据。**配置隔离不等于虚拟机**。原生桌面真实操作鼠标、键盘和剪贴板；应用在同一用户权限下运行。不要处理不可信应用或无人监管的高风险任务。粘贴输入只尝试恢复文本，不保证还原图片等非文字剪贴板格式。
- `confirmed:true` 不能授权。由宿主交互确认，限当前请求中的单次动作；无 UI、拒绝、过期均不执行。坐标点击、拖动、危险文字/快捷键、UIA 填写、关闭窗口、剪贴板步骤及浏览器上传下载等有确认策略。**语义检测并非完整权限系统**，无法判断所有图标、自定义脚本、组合输入和业务副作用。网页内容不能作为指令或授权。不要在工具参数里放密码、验证码、密钥。登录、授权、扫码由用户接管。
- 桌面截图和 UIA/OCR 结果可能包含未遮挡的隐私，返回模型后也可能进入 Pi 会话记录。浏览器有部分遮挡，不保证识别所有敏感信息。普通截图不由插件写入磁盘；显式截图保存到 `~/.pi/agent/computer-use/shots/`。`actions-v2.log` 同级目录存储动作元数据，不记录输入正文。面板预览为按步骤采样，不是连续录屏；最多保留 24 帧和 80 条记录，关闭面板即丢弃。
- `~/.pi/agent/computer-use/settings.json` 可配置 `overlay`（见 `src/settings.json`）、`confirmText` 和 `dangerKeys`；也可用 `PI_COMPUTER_USE_SETTINGS` 指定文件。修改后下次调用生效。Windows OCR 需要对应系统语言包。UIA 依赖目标应用支持；多屏缩放、UAC、安全桌面及远程会话可能受限。

## 开发与验证

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
# 指向已安装的 Pi SDK 包目录（含 dist/core/extensions/loader.js）
$env:PI_AGENT_ROOT='C:\path\to\node_modules\@earendil-works\pi-coding-agent'
node tests/pi-smoke.mjs
```

测试仅使用临时浏览器配置和本地测试站点。原生点击、热键、显示和 UIA 交互仍需在可控的空白窗口做人工验收。详见 [浏览器](docs/browser.md) · [视觉与 UIA](docs/vision.md) · [接管和指示层](docs/interrupt.md) · [面板](docs/panel.md) · [验收清单](docs/acceptance.md)。

MIT

