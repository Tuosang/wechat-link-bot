# wxbot 主动回复 · 设计文档

目标：让 wxbot 不只是"读"（捕获通知 → 抓正文 → 写 Obsidian），还能"回"——
往任意微信聊天发文字。

本文档比较三个方案，明确当前 MVP（方案 A 已实现，方案 B 已封装）做了什么、
没做什么，以及未来要把"全自动找聊天发消息"做出来需要的改动清单。

> 本仓库 **不会** 自动实现方案 C；它是一个独立的、需要用户授权 + 较大 APK 改动的项目。

---

## 三个方案速览

| 方案 | 中文支持 | 自动找聊天 | 用户准备 | 可靠性 | 实现状态 |
| --- | --- | --- | --- | --- | --- |
| A · 剪贴板 + 长按粘贴 | ✓（看剪贴板） | ✗ | 校准坐标 | 中 | **已实现** |
| B · ADBKeyBoard IME | ✓ | ✗ | sideload + 设默认 IME | 高 | **已实现**（脚本封装） |
| C · APK Accessibility | ✓ | ✓（理论上） | 授无障碍权限 + APK 改动 | 高（一旦做好） | **未实现**，本文档描述 |

三个方案都 **不能完全替代用户**：
- A/B 都假设用户自己开好聊天。
- C 能自动找聊天，但 Accessibility 服务需要在每次系统升级 / 微信版本变动后重新调试节点定位。

---

## 方案 A · 剪贴板 + 长按粘贴

### 流程
```
Mac wxbot reply
  → pbcopy 写 Mac 剪贴板
  → ADB long-press input_field_xy
  → 等 350ms（让粘贴菜单弹出）
  → ADB tap (input_xy + paste_button_offset)
  → 等 350ms
  → ADB tap send_button_xy
```

### 优点
- 零 sideload。
- 代码量最小。
- 出错容易调（每一步可独立 ADB 复现）。

### 致命弱点：剪贴板不同步
- macOS 和 Android 是两个剪贴板，`pbcopy` 不会传到手机。
- 需要 scrcpy 或 Apple Universal Clipboard 链路。
- 大部分时候只适用于"用户自己已经在手机上复制好内容"的场景。

### 实现位置
- `orchestrator/src/wxbot/reply.py:set_clipboard_mac` / `paste_and_send_via_adb`
- `orchestrator/src/wxbot/main.py:reply_cmd`
- `orchestrator/config.example.yaml::reply:`

### 局限
- 微信"按住说话"区域和文字输入框 Y 坐标接近，长按打偏会触发录音。
- 不同 Android 皮肤的"粘贴"菜单位置不同，每台手机要手动校准。

---

## 方案 B · ADBKeyBoard IME

### 流程
```
Mac wxbot reply --method adbkeyboard
  → ADB tap input_field_xy（聚焦输入框）
  → ADB shell am broadcast -a ADB_INPUT_TEXT --es msg <text>
    （ADBKeyBoard IME 收到广播，注入文字到当前焦点字段）
  → 等 350ms
  → ADB tap send_button_xy
```

### 优点
- 完整支持中文 / Unicode（`adb shell input text` 不行，这是 Android 内置限制）。
- 不依赖剪贴板。
- 文本内容由 wxbot 决定，更灵活。

### 准备成本
- sideload `ADBKeyBoard.apk`（一次）。
- `adb shell ime set com.android.adbkeyboard/.AdbIME`（一次）。
- 用完想正常打字得切回原 IME。

### 实现位置
- `orchestrator/src/wxbot/reply.py:send_via_adbkeyboard`
- 共享相同的 CLI / config schema。

### 局限
- ADBKeyBoard 长期未维护（最近一次 commit 已多年），但功能稳定。
- 设为默认 IME 后用户自己打字体验差，要切换。

### 推荐路径
**这是当前 MVP 的推荐使用方式。** 一次设置好 ADBKeyBoard，长期受益。

---

## 方案 C · APK 端 Accessibility Service（未实现）

### 为什么需要

A/B 都不能解决"找到正确的聊天"这件事。要全自动：

```
"给 X 群发 wxbot 已经处理完今天的链接了" 
→ 自动滑到 X 群 → 点开 → 输入文字 → 点发送
```

只有 Accessibility Service（无障碍服务）能可靠拿到 WeChat UI 的视图树，
按文字 / resource id 找到对应控件并模拟点击。**纯 ADB 做不到**：
- `dumpsys window` 只给窗口框架，看不到 RecyclerView 里的群名。
- UIAutomator dump 慢且不稳定。
- 截屏 + OCR 找群名能 work，但群多了滑动开销大、误差大。

### 高层设计

1. **APK 加 AccessibilityService**
   - 监听 `WINDOW_STATE_CHANGED` / `WINDOW_CONTENT_CHANGED` 事件。
   - 拿到 WeChat 的 `AccessibilityNodeInfo` 树。
   - 暴露一组方法：
     - `findChat(name: String): Boolean`：从主列表找到含某个文字的项，返回是否找到。
     - `tapChat(name: String)`：找到并点击。
     - `findInputField(): NodeInfo?`：定位当前聊天的输入框。
     - `setInputText(text: String)`：通过 `AccessibilityAction.ACTION_SET_TEXT`。
     - `tapSendButton()`：找带 "发送" 文字 / 特定 contentDescription 的按钮。

2. **WS 协议加 `send_message` request**
   - Mac → APK：`{ cmd: "send_message", args: { chat: "X 群", text: "..." } }`。
   - APK → Mac：成功 / 失败 + 失败原因（找不到聊天 / 找不到输入框 / 微信前台未运行）。

3. **用户授权流程**
   - 首次跑：APK 弹引导页 → 系统设置 → "无障碍" → 启用 wxbot。
   - 之后系统升级有时会自动关闭，APK 需要状态检查 + 通知提示。

### APK 改动清单（文件级）

```
apk/app/src/main/
├── kotlin/com/yanxu/wxbot/bridge/svc/
│   ├── WeChatA11yService.kt           NEW: AccessibilityService 实现
│   ├── BridgeService.kt               改：dispatch send_message 请求到 a11y
│   └── NotifyService.kt               不改
├── kotlin/com/yanxu/wxbot/bridge/wechat/
│   ├── WeChatNodeFinder.kt            NEW: AccessibilityNodeInfo 探索器
│   │                                       (按文字/resource id 找控件)
│   ├── WeChatActions.kt               NEW: tapChat / setText / send 等高层动作
│   └── WeChatSelectors.kt             NEW: 把"输入框"等概念映射到具体的
│                                          resource_id / class / contentDescription
│                                          （针对当前微信版本的常量）
├── kotlin/com/yanxu/wxbot/bridge/net/
│   └── Envelope.kt                    改：加 SendMessageRequest schema
├── res/xml/
│   └── a11y_service.xml               NEW: AccessibilityService config
│                                          (event types, package filter, capabilities)
├── res/values/
│   └── strings.xml                    改：a11y 描述、引导文案
└── AndroidManifest.xml                改：声明 a11y service + 权限
```

Mac 端：
```
orchestrator/src/wxbot/
├── reply.py                           改：加 send_via_accessibility(adb, server, ...)
└── main.py                            改：reply 命令 --method accessibility 分支
docs/PROTOCOL.md                       改：新增 send_message 请求帧
```

### 实施成本估计
- APK 改动 ~600 行 Kotlin（含 selector 常量 + 单测）。
- 每次微信大版本升级可能需要重新调 selector（半小时-2 小时）。
- 用户首次授权 + 调通：30-60 分钟。

### 风险
1. **微信反检测**：WeChat 可能识别 a11y 自动化并封号。社区里有反例（普通使用没事），
   但官方未公开声明。建议小号或文件传输助手测。
2. **节点路径变化**：每次微信更新都可能挪 layout，selector 失效。
3. **后台限制**：Android 14+ 对后台 a11y service 加了节流，可能需要前台。

### 推荐时机
等方案 B 已经在日常用、能确认"自动发文字"的需求是高频的之后再做。
不要为了"看起来 cool"做。

---

## 当前 MVP 的边界

✅ 已实现：
- `wxbot reply --text "..." --method clipboard|adbkeyboard`
- `config.yaml` 里 `reply` 段（坐标 + 方法）
- 单元测试覆盖命令序列正确性

✅ 已记录：
- `docs/REPLY_SETUP.md` 详细设置 + 故障排查
- 本设计文档

⛔ 没做（也没打算偷偷做）：
- 自动找聊天（任何方案）
- 发送结果回执（要么靠用户看手机，要么需要方案 C）
- 多设备坐标自动检测（一台机一组坐标）
- APK 端任何代码改动

⛔ 测试边界：
- 单元测试验证的是"adb 命令序列正确"，**不是** "微信里真发出去了"。
- 真发的部分必须用户在自己手机上测——AI 测不了。
