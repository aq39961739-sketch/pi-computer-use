# 用户中断与 Overlay

```python
from interrupt import Monitor

monitor = Monitor(events.put)  # events 为线程安全队列
monitor.start()
try:
    run_gui()
finally:
    monitor.stop()
```

`start()` 等待独立线程安装 `WH_KEYBOARD_LL` 和 `WH_MOUSE_LL`，失败会回滚并抛出异常。`stop()` 通知退出并等待卸载；从回调调用时不自等待。可重复启停。回调在消息泵线程上执行，应立即返回，不直接操作 GUI 或等待主线程，避免 Windows 因超时移除钩子。

- 未标记注入的鼠标移动、点击、滚轮及普通键盘按下发 `pause`，再次活动刷新 10 秒静置期限。键盘抬起仅更新修饰键。Esc 单键或组合键都发 `stop`，倒计时中也可取消。物理活动暂停与面板接管分开处理，后者不会自动恢复。输入始终传给后续钩子。
- 同批输入合并，`stop` 优先。但 Ctrl、Alt 先按下可能已发出 `pause`，因此 GUI 在暂停状态也应接受 `stop`。运行状态过滤由 GUI 负责。
- 忽略 Windows 标记的 injected 和 lower-integrity injected 事件；无法区分伪装成硬件且未标记的输入。不记录按键内容。

## Overlay 标准输入

UTF-8，每行一个 JSON 对象，写完 flush。原 `show`、`hide`、`quit` 和样式字段保留。例：

```jsonl
{"cmd":"show","ms":4000,"cfg":{"intent":"打开设置","target":[250,180,100,40],"cursor":true}}
{"cmd":"intent","text":"点击确定"}
{"cmd":"target","rect":[250,180,100,40]}
{"cmd":"click","x":300,"y":200}
{"cmd":"target","rect":null}
{"cmd":"hide"}
{"cmd":"quit"}
```

- 也可一次传 `cfg.intent`、`cfg.target`、`cfg.click`（如 `[300,200]`）。再次 `show` 更新计时和配置；三个增量命令仅在显示期间生效，不延长计时。空意图恢复 `label`，`label:""` 隐藏胶囊。
- 坐标为屏幕物理像素整数，目标为 `[左,上,宽,高]`，`null` 清除。描边沿用主屏画布，即使 `border:false` 仍可显示。`cursor:false` 关闭透明追踪圈，不修改系统指针。点击波纹由调用方发消息触发，在给定位置持续约 450 ms，新点击替换旧波纹。

测试：`python -B tests/test_interrupt.py -v`。模拟 Win32、窗口和鼠标位置，不实际操作桌面。
