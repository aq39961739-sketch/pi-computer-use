# pi-computer-use

给 [Pi](https://pi.dev) 的 Windows 桌面操作扩展 —— 类似 ChatGPT 的 computer use，
但完全跑在你自己机器上，不依赖云端桌面。

一次工具调用就能执行一整批桌面动作并返回最新截图，所以"点击、输入、看一眼"
只花一个来回，而不是五次。

- **批量动作**：`computer_act` 在一条调用里按顺序执行一组步骤（点击、输入、按键、
  滚动、拖拽、窗口、等待……），最后返回结果截图。
- **坐标网格**：截图自带带刻度的像素网格，模型直接读坐标，不用猜。
- **按文字点击**：`click_text` 用 Windows OCR 定位文字（原生控件优先走 UIA）并点击
  其中心，不用做像素换算。
- **读屏**：`computer_ocr` 返回文字及其屏幕坐标，不消耗图片 token。
- **智能等待**：`wait_idle` 等画面稳定，`wait_for` 等文字出现或消失。
- **循环、分支、重试**：`loop`、`if`、`repeat`、`scroll_to` 和
  `continue_on_error` 让一整串流程在一次调用里跑完。
- **可见的操作指示**：屏幕四周的青紫渐变细边框、顶部"Pi 正在操作"胶囊、
  高亮系统光标 —— 操作时你能一眼看出是 AI 在动，但这些指示不会出现在
  AI 自己的截图里。
- **安全确认**：点击含危险词（删除 / 清空 / 提交 / 支付 / 分配 / 批量……）的
  文字前会先问你；危险快捷键会被拦截。
- **操作日志**：每批操作写入 `actions.log`（JSONL），方便追溯。
- **快**：每个会话只启动一个常驻 Python 进程，一次调用约 10ms 开销，
  而不是每次 300ms 的进程启动。

## 运行要求

- Windows 10 / 11
- [Pi](https://pi.dev)（本扩展要挂载的编码助手）
- Python 3.10+ 及以下库：

```bash
pip install pyautogui pillow numpy winsdk uiautomation
```

OCR 使用 Windows 内置识别引擎（`Windows.Media.Ocr`），开箱支持中英文。

## 安装

从 GitHub 安装（推荐）：

```bash
pi install git:github.com/aq39961739-sketch/pi-computer-use
```

或者克隆后本地加载：

```bash
git clone https://github.com/aq39961739-sketch/pi-computer-use
pi -e ./pi-computer-use
```

也可以放进 Pi 的全局扩展目录：

```bash
cp -r pi-computer-use ~/.pi/agent/extensions/
```

装好后在 Pi 里输入 `/computer status` 检查后端是否就绪。

## 使用方法

直接跟 Pi 说你要做什么，比如：

> 帮我把桌面上的数据整理一下：打开记事本，把"本周待办"三条记下来，然后保存成 to-do.txt

Pi 会发起类似 `computer_act` 的调用：

```json
{
  "steps": [
    { "type": "window", "action": "focus", "target": "记事本" },
    { "type": "wait_idle", "stable_ms": 300 },
    { "type": "type", "text": "1. 写周报\n2. 交报销\n3. 约客户", "press_enter": true },
    { "type": "key", "keys": "ctrl+s" },
    { "type": "wait_for", "text": "保存" }
  ],
  "grid": true,
  "max_dim": 1400
}
```

拿回的就是截图，以及一张"图片坐标 → 屏幕坐标"的换算说明。

### 工具

| 工具 | 作用 |
|---|---|
| `computer_act` | 执行一批步骤，返回一张截图（可带网格，可选 OCR 文本） |
| `computer_screenshot` | 查看全屏 / 指定窗口 / 指定区域 |
| `computer_ocr` | 读取屏幕文字及屏幕坐标（不消耗图片 token） |
| `computer_window` | 列出所有顶层窗口 |

### `computer_act` 支持的步骤

| 步骤 | 示例 |
|---|---|
| click | `{"type":"click","x":400,"y":300,"clicks":2}` |
| click_text | `{"type":"click_text","text":"提交","index":0,"within":[0,0,800,600]}` |
| move / drag / scroll | `{"type":"scroll","direction":"down","amount":5,"x":600,"y":400}` |
| type | `{"type":"type","text":"你好","press_enter":true}` |
| key | `{"type":"key","keys":"ctrl+s"}` 或 `["ctrl+a","delete"]` |
| window | `{"type":"window","action":"maximize","target":"记事本"}` |
| wait | `{"type":"wait","ms":300}` |
| wait_for | `{"type":"wait_for","text":"加载完成","timeout_ms":3000}` |
| wait_idle | `{"type":"wait_idle","stable_ms":300}` |
| loop | `{"type":"loop","items":["A","B"],"steps":[{"type":"click_text","text":"{item}"}]}` |
| if | `{"type":"if","condition":{"if_text":"确定"},"then":[...],"else":[...]}` |
| repeat | `{"type":"repeat","count":3,"steps":[...]}` |
| scroll_to | `{"type":"scroll_to","text":"下一页","direction":"down"}` |

批量选项：`continue_on_error`、`retries`、`grid`、`grid_step`、`ocr`、
`max_dim`、`window`、`region`、`overlay`。

### 命令

| 命令 | 作用 |
|---|---|
| `/computer status` | 检查后端、屏幕尺寸、DPI、窗口数 |
| `/computer screenshot` | 保存一张带网格的截图并提示路径 |
| `/computer log` | 显示最近 20 条操作日志 |

## 配置

`~/.pi/agent/computer-use/settings.json`：

```json
{
  "confirmText": ["删除", "清空", "提交", "发送", "支付", "分配", "批量"],
  "dangerKeys": ["alt+f4", "ctrl+w"],
  "overlay": {
    "enabled": true,
    "border": true,
    "borderColor": "#22d3ee",
    "borderColor2": "#a78bfa",
    "cursor": true,
    "cursorColor": "#22d3ee",
    "label": "Pi 正在操作",
    "durationMs": 4000
  }
}
```

| 键 | 含义 |
|---|---|
| `confirmText` | 点击的文字含其中任一词时，会先向你确认 |
| `dangerKeys` | 需要确认的按键组合 |
| `overlay.enabled` | 是否显示操作指示（边框 / 光标高亮） |
| `overlay.borderColor` / `borderColor2` | 屏幕边框的渐变色 |
| `overlay.cursorColor` | 光标描边颜色 |
| `overlay.label` | 顶部胶囊里的文字 |
| `overlay.durationMs` | 操作结束后指示保留多久 |

想只覆盖部分 overlay 设置，把对应的键放在顶层即可。

## 工作原理

```
Pi (TypeScript 扩展)  ──  stdin/stdout 上的 JSON 行  ──  Python 常驻进程
  computer_act                                           gui.py
  computer_screenshot                                     ├─ pyautogui     (输入)
  computer_ocr                                            ├─ Pillow        (截图、网格)
  computer_window                                         ├─ winsdk OCR    (文字 + 坐标)
                                                          ├─ uiautomation  (原生控件)
                                                          └─ overlay.py    (操作指示)
```

- 扩展每个会话只启动一次 `gui.py --serve`，并保持它存活。
- 动作在常驻进程里执行，一批步骤结束时统一回传一张截图。
- `overlay.py` 用分层窗口（`UpdateLayeredWindow`，逐像素 alpha）绘制指示：
  鼠标可穿透（`WS_EX_TRANSPARENT`）且被截图排除
  （`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`），所以不会干扰
  AI 自己看到的画面。
- 光标高亮在指示显示期间通过 `SetSystemCursor` 替换系统箭头，结束后恢复
  你原来的光标方案。
- 每批操作都追加写入 `actions.log`（JSONL），便于追溯。

## 安全须知

- 所有操作都以你的用户权限跑在真实桌面上，没有沙箱。
- 点击危险词会先确认；但普通的坐标点击不会确认，请留意 AI 正在做什么。
- 把 `confirmText` 换成你自己语言/你应用里的动词。
- 只在自己可控的机器上安装。

## 已知限制

- 仅支持 Windows（依赖 `user32`、`winsdk`、`uiautomation`）。
- 高 DPI 多屏：坐标是主屏桌面物理像素；混合 DPI 的多显示器环境可能需要
  调整 `max_dim` 或 `region`。
- 失焦就隐藏的应用，会回退为截全屏；但这类对焦点敏感的应用仍然最容易出错。

## 许可证

MIT
