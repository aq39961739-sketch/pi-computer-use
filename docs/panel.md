# Pi 悬浮控制台

Windows 10/11，Python 3.10+，标准库 tkinter 与 Pillow 9.1+。在项目根目录运行 `python src/panel.py`，或在 `src` 下运行 `python panel.py`。宿主启动时请使用独立管道并隐藏控制台窗口（Node `windowsHide: true`）。面板不启动执行器，不读取桌面，不注入输入。

## 管道约定

stdin / stdout 均为 UTF-8 JSON Lines，每行一个对象，末尾写 `\n`。stdout 只发送控制事件；请持续读取并处理管道背压。示例输入：

```jsonl
{"state":"idle"}
{"state":"running","intent":"整理下载目录","step":"1/3","message":"检查文件列表"}
{"state":"confirming","step":"2/3","message":"请在主窗口确认是否移动文件"}
{"state":"paused"}
{"state":"running","step":"3/3","message":"核对结果"}
{"state":"stopped","message":"本次执行结束"}
{"state":"clear"}
{"state":"exit"}
```

- 每行必填 `state`。`intent`、`step`、`message` 可为字符串；同一状态下省略保留，传空串清空。`step` 含 `2/5` 等分数时显示确定进度，否则运行时显示动态进度。`confirming` 仅提示，授权仍由宿主处理。
- `running` / `confirming` 可附带 `image`：单行标准 Base64 JPEG 或 PNG，不加 data URI 前缀。每行上限 12 MiB，原图最多 2000 万像素。建议宿主先缩小再发送。无效行忽略，坏图不替换已有画面。
- `clear` 清除图片、时间线与任务文字，不改变控制状态。`exit` 或 stdin EOF 静默退出。若要看到最终状态，请保持管道打开。

| 操作 | stdout | 宿主职责 |
| --- | --- | --- |
| 暂停 / 接管 | `{"control":"pause"}` | 立即暂停自动输入和截图，回送 `paused` |
| 继续 | `{"control":"resume"}` | 恢复后发送 `running` 或 `confirming` |
| 停止 | `{"control":"stop"}` | 中断任务并回送 `stopped` 或 `idle` |
| 右上角关闭 | `{"control":"close"}` | 面板自行退出，宿主决定任务如何处理 |

暂停与接管使用同一协议，接管在本地另有标记。两者均立即隐藏预览、禁用回放、丢弃传入图像，不解码或保存；在点击继续前忽略迟到的运行更新。`paused` 由宿主主动发起时，也会隐藏画面，宿主可直接发 `running` 恢复。`idle` / `stopped` 结束接管，允许回放之前的记录。**宿主必须自行停止采集**，面板无法阻止另一个进程截图。

## 显示与隐私

拖动标题栏移动窗口；左右箭头逐帧回放，点「最新」返回最新帧。最多保留 24 张 800×450 以内的 RGB 缩略图和 80 条时间线记录，滚轮查看历史；旧帧淘汰时回放位置移到最早保留帧。记录仅驻内存，不写文件。点击「清除记录」仅清面板，不通知宿主；跨任务不应保留记录时由宿主发送 `clear`。

Windows 启动时请求 DPI 感知，按屏幕缩放；使用置顶工具窗口和 `WS_EX_NOACTIVATE` 减少抢焦点。通过 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 请求排除截屏，完整支持需 Windows 10 2004+ 且采集方式支持。界面显示请求结果，不保证所有录制工具都遵守。

无桌面测试：`python -B -m unittest discover -s tests -p test_panel.py -v`。测试仅使用内存图像和模拟管道，不创建 Tk 窗口。
