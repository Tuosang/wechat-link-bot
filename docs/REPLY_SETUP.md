# wxbot 主动回复 · 设置指南

`wxbot reply --text "..."` 子命令把一段文字发到 **当前已打开的微信聊天**。

> ⚠️ **重要前提**：wxbot 不会自动找聊天。是你先在手机上打开正确的聊天，再在 Mac 上跑 `wxbot reply`。
> "找到正确的聊天再发"是个独立的、更难的问题，见 `REPLY_DESIGN.md`。

---

## 0. 共同前置条件

- 手机通过 USB 连 Mac，`adb devices` 能看到。
- `adb reverse tcp:9876 tcp:9876` 已建（捕获链路也用这个）。
- orchestrator 仓库已 `uv sync`，能跑 `python -m wxbot --help`。

---

## 1. 方法 A：剪贴板 + 长按粘贴（默认，零 sideload）

### 1.1 一次性坐标校准

每台手机都要做一次。Z Flip5 (1080×2640) 的默认值是 **猜的**，不一定对。

1. 在手机上打开任意微信聊天。
2. 截屏，把图传到 Mac（或 `adb exec-out screencap -p > /tmp/screen.png`）。
3. 在图像编辑器里读三个像素坐标（左上为 0,0，单位是设备物理像素）：
   - `input_field_xy`：聊天输入框的中心（你点哪儿能开始打字）。
   - `send_button_xy`：聊天右下"发送"按钮的中心。
   - `paste_button_offset`：先长按一下输入框，看"粘贴"菜单出现在输入框上方多远——
     `[菜单_x - 输入框_x, 菜单_y - 输入框_y]`。OneUI 一般是 `[0, -150]` 上下。
4. 把这三个值写到 `orchestrator/config.yaml`：

   ```yaml
   reply:
     method: "clipboard"
     input_field_xy: [540, 2100]
     paste_button_offset: [0, -150]
     send_button_xy: [1000, 2100]
     gesture_delay_ms: 350
   ```

### 1.2 剪贴板同步问题（必读）

`pbcopy` 把文字写到 **Mac 的剪贴板**，但 Android 默认 **不会自动同步**。
所以单纯跑 `wxbot reply --text "你好"` 会让手机粘贴 **手机当前剪贴板的旧内容**，
不是你刚 `pbcopy` 的"你好"。三种解法（任选其一）：

1. **Apple 通用剪贴板（最方便）**
   - 你的 Mac 和 iPhone 同 iCloud 账号，启用通用剪贴板，
   - `pbcopy` → iPhone → 用 iPhone 的"Allow Paste from Mac" → 再手动从 iPhone 同步到安卓（这条链就断了，pass）。

2. **scrcpy 桥**
   - 装 `scrcpy`，`scrcpy --shortcut-mod=lalt` 投屏到 Mac。
   - `wxbot reply --text "..."` 之前你先在 scrcpy 窗口里 **Ctrl-V**（scrcpy 自动把 Mac 剪贴板写到 Android）。
   - 然后 wxbot 触发的"长按 → 粘贴 → 发送"才会粘贴到正确内容。

3. **ADB Clipboard helper APK**（如 [Clipper](https://github.com/majido/clipper)）
   - sideload 后用 `adb shell am broadcast -a clipper.set -e text "<text>"` 同步剪贴板。
   - 这种情况建议直接用 **方法 B（ADBKeyBoard）**，更直接。

> 实测建议：方法 A 适合"你已经在手机上自己复制好了内容，让 wxbot 帮你按粘贴+发送"。
> 想要 wxbot 决定文本内容、自动发送，请用方法 B。

### 1.3 测试

打开一个 **测试聊天**（建议先用文件传输助手），然后：

```bash
cd orchestrator
PYTHONPATH=src .venv/bin/python -m wxbot reply --text "wxbot reply 测试" --method clipboard
```

观察手机：应该看到 长按出菜单 → 点粘贴 → 点发送 三个动作。

---

## 2. 方法 B：ADBKeyBoard IME（推荐，支持中文 Unicode）

### 2.1 一次性安装

```bash
# 1. 下载 ADBKeyBoard.apk
curl -L -o /tmp/ADBKeyboard.apk https://github.com/senzhk/ADBKeyBoard/raw/master/ADBKeyboard.apk

# 2. 装到手机
adb install /tmp/ADBKeyboard.apk

# 3. 启用为可用输入法（系统级）
adb shell ime enable com.android.adbkeyboard/.AdbIME

# 4. 设为默认输入法
adb shell ime set com.android.adbkeyboard/.AdbIME

# 5. 验证
adb shell ime list -s | grep adbkeyboard
```

> ⚠️ 设为默认后你 **手动** 打字会用 ADBKeyBoard（界面很简陋）。
> 用完想换回原输入法：
> ```bash
> adb shell ime set com.iflytek.inputmethod/.FlyIME   # 或你原来的
> ```
> 也可以从设置 → 通用管理 → 语言和输入法 → 默认键盘 切回。

### 2.2 测试

```bash
adb shell am broadcast -a ADB_INPUT_TEXT --es msg "中文测试 hello"
```

如果手机当前有焦点输入框（如打开了任意聊天），文字会出现在里面。

### 2.3 在 wxbot 里用

`config.yaml`：

```yaml
reply:
  method: "adbkeyboard"
  input_field_xy: [540, 2100]
  send_button_xy: [1000, 2100]
  gesture_delay_ms: 350
  paste_button_offset: [0, -150]   # 没用到，但 schema 要求保留
```

跑：

```bash
PYTHONPATH=src .venv/bin/python -m wxbot reply --text "你好，这是 wxbot 自动发的" --method adbkeyboard
```

流程：
1. 点击输入框（让它获取焦点）
2. `am broadcast` 把文字喂给 ADBKeyBoard IME
3. 点击发送

---

## 3. 已知限制

- **不会自动找聊天**。MVP 假设你先打开了对的聊天。
- **不会确认是否真的发出去**。wxbot 没读屏，只发动作。出错你得自己看手机。
- **坐标会因机型/分辨率/折叠态变化**。Z Flip5 内屏 vs 外屏的坐标不一样，需要分别校准。
  当前 schema 只支持一组坐标——切到内屏前请先改 config。
- **微信偶发会把"长按"识别为"语音"**。如果你长按到的是 "按住说话" 区域，方法 A 会失败。
  这通常是 `input_field_xy.y` 太靠下；往上挪 50-100 px 试试。
- **方法 B 期间默认 IME 是 ADBKeyBoard**。你手动打字会很难受，建议用完切回。

---

## 4. 故障排查

| 现象 | 可能原因 | 处理 |
| --- | --- | --- |
| 长按后没出菜单 | `input_field_xy` 不对 / 长按时长不够 | 重校坐标；或把 `gesture_delay_ms` 调到 500+ |
| 粘贴菜单出来了但点不到 | `paste_button_offset` 不对 | 截屏看菜单实际位置，重写偏移 |
| 发送了但内容是旧的 | 剪贴板没同步（方法 A） | 走 scrcpy Ctrl-V 流程，或换方法 B |
| ADBKeyBoard 广播无效 | IME 没设为默认 | `adb shell ime set com.android.adbkeyboard/.AdbIME` |
| 中文乱码（方法 A） | `input` 没传 utf-8 | 这个我们处理了；如果还乱码请 issue |
