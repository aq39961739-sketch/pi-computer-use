# pi-computer-use

ChatGPT-style computer use for [Pi](https://pi.dev) on Windows.

One tool call runs a whole batch of desktop actions and returns a fresh
screenshot, so "click, type, look" costs a single round-trip instead of five.
Built for Pi, runs entirely on your own machine — no cloud desktop.

- **Batch actions**: `computer_act` executes an array of steps (click, type,
  key, scroll, drag, window, wait…) in one call and returns the resulting
  screenshot.
- **Coordinate grid**: screenshots carry a labeled pixel grid, so the model
  reads coordinates instead of guessing.
- **Text-based clicking**: `click_text` locates text with Windows OCR (UIA
  first for native controls) and clicks its center — no pixel math.
- **Read the screen**: `computer_ocr` returns text with screen coordinates
  without spending image tokens.
- **Smart waits**: `wait_idle` waits until the screen stops changing;
  `wait_for` waits for text to appear or disappear.
- **Loops, branches, retries**: `loop`, `if`, `repeat`, `scroll_to` and
  `continue_on_error` handle multi-step flows in one call.
- **Visible activity indicator**: a soft gradient frame around the screen, a
  pill reading "Pi 正在操作", and a highlighted system cursor that follow the
  agent while it drives — visible to you, excluded from the agent's own
  screenshots.
- **Safety**: clicks on destructive text (删除/清空/提交/支付/分配/批量…) are
  confirmed with you first; dangerous shortcuts are blocked.
- **Action log**: every batch is written to `actions.log` (JSONL) for audit.
- **Fast**: one persistent Python daemon per session; a call costs ~10 ms of
  overhead instead of ~300 ms of process startup.

## Requirements

- Windows 10/11
- [Pi](https://pi.dev) (the coding agent this extension plugs into)
- Python 3.10+ with:

```bash
pip install pyautogui pillow numpy winsdk uiautomation
```

OCR uses the Windows built-in recognizer (`Windows.Media.Ocr`); Chinese and
English are supported out of the box.

## Install

From GitHub (recommended):

```bash
pi install git:github.com/aq39961739-sketch/pi-computer-use
```

Or clone and load locally:

```bash
git clone https://github.com/aq39961739-sketch/pi-computer-use
pi -e ./pi-computer-use
```

Or install into Pi's global extensions directory:

```bash
cp -r pi-computer-use ~/.pi/agent/extensions/
```

Then run `/computer status` inside Pi to check the backend.

## Usage

Just ask Pi to do something on your desktop:

> 打开巨量Max，看现在消耗最高的账户是哪个

Pi will call `computer_act` with a batch such as:

```json
{
  "steps": [
    { "type": "window", "action": "focus", "target": "巨量Max" },
    { "type": "wait_idle", "stable_ms": 300 },
    { "type": "click_text", "text": "消耗", "index": 0 }
  ],
  "grid": true,
  "max_dim": 1400
}
```

and gets back the screenshot + a note mapping image pixels to screen pixels.

### Tools

| Tool | What it does |
|---|---|
| `computer_act` | Run a batch of steps, then return one screenshot (with grid, optional OCR) |
| `computer_screenshot` | Look at the screen / a window / a region |
| `computer_ocr` | Read text with screen coordinates (no image tokens) |
| `computer_window` | List top-level windows |

### Steps for `computer_act`

| Step | Example |
|---|---|
| click | `{"type":"click","x":400,"y":300,"clicks":2}` |
| click_text | `{"type":"click_text","text":"提交","index":0,"within":[0,0,800,600]}` |
| move / drag / scroll | `{"type":"scroll","direction":"down","amount":5,"x":600,"y":400}` |
| type | `{"type":"type","text":"你好","press_enter":true}` |
| key | `{"type":"key","keys":"ctrl+s"}` or `["ctrl+a","delete"]` |
| window | `{"type":"window","action":"maximize","target":"巨量Max"}` |
| wait | `{"type":"wait","ms":300}` |
| wait_for | `{"type":"wait_for","text":"加载完成","timeout_ms":3000}` |
| wait_idle | `{"type":"wait_idle","stable_ms":300}` |
| loop | `{"type":"loop","items":["A","B"],"steps":[{"type":"click_text","text":"{item}"}]}` |
| if | `{"type":"if","condition":{"if_text":"确定"},"then":[...],"else":[...]}` |
| repeat | `{"type":"repeat","count":3,"steps":[...]}` |
| scroll_to | `{"type":"scroll_to","text":"下一页","direction":"down"}` |

Batch options: `continue_on_error`, `retries`, `grid`, `grid_step`, `ocr`,
`max_dim`, `window`, `region`, `overlay`.

### Commands

| Command | Effect |
|---|---|
| `/computer status` | Check backend, screen size, DPI, window count |
| `/computer screenshot` | Save a screenshot (with grid) and notify the path |
| `/computer log` | Show the last 20 logged actions |

## Configuration

`~/.pi/agent/computer-use/settings.json`:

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

| Key | Meaning |
|---|---|
| `confirmText` | Clicking text containing any of these asks you before acting |
| `dangerKeys` | Key combinations that need confirmation |
| `overlay.enabled` | Turn the activity frame / cursor highlight on or off |
| `overlay.borderColor` / `borderColor2` | Gradient of the screen frame |
| `overlay.cursorColor` | Color of the cursor outline |
| `overlay.label` | Text in the top pill |
| `overlay.durationMs` | How long the indicator stays after an action |

Position `overlay` keys at the top level (next to `confirmText`) if you want
to override just part of it.

## How it works

```
Pi (TypeScript extension)  ──  JSON lines over stdin/stdout  ──  Python daemon
  computer_act                                                  gui.py
  computer_screenshot                                            ├─ pyautogui   (input)
  computer_ocr                                                   ├─ Pillow      (screenshots, grid)
  computer_window                                                ├─ winsdk OCR  (text + coords)
                                                                 ├─ uiautomation (native controls)
                                                                 └─ overlay.py  (visual indicator)
```

- The extension spawns `gui.py --serve` once per session and keeps it alive.
- Actions run in the daemon; one screenshot comes back at the end of a batch.
- `overlay.py` draws a layered window (`UpdateLayeredWindow`, per-pixel alpha)
  that is click-through (`WS_EX_TRANSPARENT`) and excluded from screenshots
  (`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`), so it never interferes
  with the agent's own view.
- Cursor highlighting uses `SetSystemCursor` for the duration of the overlay
  and restores your cursor scheme afterwards.
- Every batch is appended to `actions.log` (JSONL) for audit.

## Security

- Everything runs with your user privileges on your real desktop — no sandbox.
- Destructive text clicks are confirmed before execution; there is no
  confirmation for plain coordinate clicks, so review what the agent is doing.
- Keep `confirmText` in your own language and add the verbs in your app.
- Only install this on machines you control.

## Limitations

- Windows only (uses `user32`, `winsdk`, `uiautomation`).
- Per-monitor DPI: coordinates are physical pixels of the primary monitor's
  desktop; mixed-DPI multi-monitor setups may need `max_dim`/region tweaks.
- Apps that hide when unfocused are handled by falling back to full-screen
  capture, but focus-sensitive apps remain the most brittle case.

## License

MIT
