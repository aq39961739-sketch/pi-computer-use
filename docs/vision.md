# Vision 接入契约

`src/gui.py` 以脚本运行时 `from vision import Vision`；在所有回调定义后、构建 ACTIONS 和命令表前创建进程单例 `vision = Vision(sys.modules[__name__])`。仅适用于同一串行常驻服务；不跨重启保存图像、UIA 引用或 ID。GUI 提供 `check()`（取消可抛 BaseException）、`progress(message)`、`sleep(seconds)`、`confirm(label)`（拒绝应抛异常或返回 False；正常返回 None 即允许）。**确认由 gui 的动作策略统一调用，Vision 不重复弹窗**。先确认，再调用 `vision.run` 做最后校验；不要在校验后等待确认。

## 接入位置

1. `capture(args)` 刚执行 `img, origin, win = grab_region(args)` 后保存 `raw = img.copy()`；返回前执行 `res.update(vision.register(raw, origin, win, img.size))`。raw 未缩放且无网格。增加 `frame_id, scale_x, scale_y, expires_in_ms`。句柄默认 30 秒，最多 12 帧，约 3200 万源像素预算（至少保留最新一帧）。
2. 命令表加 `"elements": vision.elements, "zoom": vision.zoom`；ACTIONS 加 `"click_ref": vision.click_ref, "fill_ref": vision.fill_ref`。都接受单个 dict，返回 dict。`click_ref` 验证后走 `gui._click_at`；`fill_ref` 仅使用 UIA ValuePattern.SetValue，不走剪贴板、模拟输入或回显文本。确认策略请覆盖两者。
3. `cmd_act.run_steps()` 普通动作处将 `res = call_step(kind, payload, label)` 改为 `res = vision.run(kind, payload, lambda p: call_step(kind, p, label))`。`run` 复制 payload，去除 expect，映射后去除 frame_id；**请用原始 payload 判断**，含 frame_id/ref 时跳过 app 相对坐标、shift_anchor、自动重试。建议直接在 run_steps 里为这类步骤使用 `lambda p: ACTIONS[kind](p)`，不要绕过 GUI 的确认/取消策略。若在操作级接受 frame_id，请只向相应坐标步骤传递。失败抛异常，校验失败不派发，expect 超时发生在派发后，禁止自动重放。复合分支和 scroll_to 不走此包装。

## 请求示例（JSON）

```json
{"type":"click","frame_id":"f_…","x":120,"y":60,"expect":{"text":"已保存","timeout_ms":3000}}
```

`move/click/scroll` 要求 x,y；`drag` 要求 from_x,from_y,to_x,to_y。坐标为返回图像左上角起的显示像素，右/下界不含。各轴独立 `origin + floor(coord * raw_size / image_size)`，允许负屏幕原点。宿主须启用每显示器 DPI 感知，截图、UIA、Win32、鼠标统一物理像素，不能再乘 DPI。拒绝过期、显示器布局/DPI 改变、屏幕空洞、目标窗口 PID/矩形变化、命中非目标顶层窗口、全图或目标附近显著变化。窗口截图优先绑定 HWND；无窗口时按注册时可见窗口 Z 序和矩形推断，无法识别的无标题窗口可能被拒绝。拖动仅检查两端。非原子检查，无法保证检查后界面不变。

```json
{"frame_id":"f_…","region":[50,20,200,100],"factor":2}
```

`zoom` 从缓存的未标注原图裁剪，不重新截图。region 为父图显示像素 `[x,y,width,height]`，factor 为相对父图显示大小的倍率（默认 2，1–8）。返回 `ok:true, data`（无前缀的 PNG Base64）、`mimeType:"image/png"`，不落盘；另含新 frame_id、原过期时间剩余量、origin、image_width/height、area_width/height、scale、scale_x/y。新图坐标可继续操作或放大。

```json
{"window":"记事本","limit":150,"max_depth":8}
```

`elements` 默认前台窗口，接受标题或 HWND。返回 `{ok,hwnd,elements,truncated,skipped}`，扁平树节点 `{ref,parent,depth,role,name,automation_id,rect,enabled}`，parent 为父 ref 或 null，rect 为物理屏幕 xywh。最多 500 节点、20 层；进程最多保留 1000 refs。需安装 `uiautomation`。ref 同样默认 30 秒，操作前重新检查元素属性、可用性、窗口和中心点遮挡。

```json
{"type":"click_ref","ref":"e_…"}
{"type":"fill_ref","ref":"e_…","text":"新内容","expect":{"changed":true,"region":[-900,50,400,200]}}
```

`expect` 非空对象，组合条件同时满足：`text` / `not_text` OCR 子串，`window` 可见未最小化的标题匹配，`changed` 布尔值对比操作前画面。可选 `region` 为物理屏幕 xywh，默认整个虚拟桌面；`timeout_ms` 默认 2000，范围 0–30000，0 仅检查一次。成功附 `verified:true`。`changed:false` 仅表示某次采样无明显变化，不保证持续稳定。轮询调用 gui.check/progress/sleep；底层阻塞的 UIA/OCR 调用本身不能被轮询中断。
