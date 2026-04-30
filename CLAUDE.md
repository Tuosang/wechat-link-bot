# CLAUDE.md · wechat-link-bot 项目协作公约

> 本文件是 **Agent 上下文**：未来任何 Claude Code / Codex / Cursor 会话接手本项目时的唯一事实来源。
> 不要复述 README 里已有的内容；本文档专注 **决策、约束、已知问题** —— 那些读代码读不出来的事。

最近一次大改：2026-04-28（reply 路径**整体迁移到 Mac AppleScript**：Android a11y 路径因新版微信加固报废，ADBKeyBoard 路径不稳，最终通过 Mac WeChat 4.x 的 ⌘V+Enter 走通端到端）。

历史：2026-04-26（多源 fetcher + 24h dedup + 敏感路由 + 主动回复 + MessagingStyle 解析全部上线）。

---

## 项目背景

监控用户的微信通知，对群聊/私聊里出现的 URL 和公众号文章卡片自动捕获、抓正文、生成摘要、写入 Obsidian 知识库。

完整链路：
```
WeChat 推送通知 (含 NotificationCompat.MessagingStyle 拆出每条原文)
  → APK NotificationListener → WS 推到 Mac orchestrator
  → 决策引擎过滤(全捕获模式: 任何聊天有 URL/卡片就处理；messages 非空时逐条展开)
  → fetchers/ 路由到 mp_weixin / youtube / douyin / xhs (无匹配走 generic article)
     - mp.weixin: curl + WeChat UA + shell=True
     - YouTube: oembed + youtube-transcript-api
     - 抖音 / 小红书: RENDER_DATA / __INITIAL_STATE__ 抽 JSON
  → 24h URL-key dedup（命中跳过 Obsidian 写入，但审计 JSONL 仍写）
  → Anthropic Claude Opus 通过用户私有代理摘要
  → 敏感关键词命中 → Inner-Library；否则 → X_Lab_Library
  → 写 Markdown 到 <vault>/_Message_Bot/<YY-MM-DD>/<标题>.md
```

---

## 关键架构决策（不要随便改）

### 1. 抓取链路：curl + WeChat UA + shell=True
- mp.weixin 对桌面 Chrome UA 反爬；用 **WeChat 内置浏览器 UA** 后直接给完整 700KB 文章
- 直接 `subprocess.run([curl, ...])` 在 Python 3.14 上挂死；**必须用 `shell=True`**（实测 5-15 秒 vs 卡 120s+）
- 见 `obsidian_writer._fetch_via_curl` —— 修改前先看注释里说明的真实原因

### 2. capture_mode: "all"（写死在 config.yaml）
- 全捕获：任意聊天 + 任意发送者 + 任意时刻有 URL/卡片就处理
- **不需要 @ 触发**
- target_groups 字段保留但被忽略（仅作为切回 filtered 模式的快捷参考）

### 3. 摘要模型：Opus（per user 2026-04-25）
- 用户的 Anthropic 代理 key 只允许 `bedrock-claude-opus` + `bedrock-claude-haiku`
- Opus 摘要质量明显更好、5 个完整 bullet
- max_tokens=1500（Opus 比 Sonnet/Haiku 输出更长）

### 4. Frontmatter 字段命名（用户在 2026-04-25 亲自调整后定稿）
```yaml
tags: [clipping, wechat-mp, ...]
source: <mp.weixin 链接>
created: YYYY-MM-DD
updated: YYYY-MM-DD
原作者: 微信公众号｜<account_name>     # 注意是全角竖线 ｜
群聊或个人: 【群聊】<群名> 或 【个人】<联系人>
分享人: <发送者>
captured_at: ISO 8601 with timezone
captured_via: wxbot
status: read | pending-summary | pending-manual | error
```
**不要**用早期版本的 `信息分享源头` / `Sender` / `owner: kevin`。

### 5. 输出路径：`<vault>/_Message_Bot/<YY-MM-DD>/<标题>.md`
- 日期用 YY-MM-DD（2位年），跟用户其他 vault 的"开发日志｜YYMMDD"一致
- 标题来自通知文本里的 `[链接] <title>` 提取，不是 mp.weixin 原文 `h1`
- 重名自动加 `-2` `-3` 后缀

### 6. URL key 规范化（dedup 用，2026-04-26）
- mp.weixin 折叠到 `/s/<token>`（剥掉一切签名 query），同一文章不同分享链接判同一篇
- 其他 host 只去 `#fragment`，保留 query（短链跳转的 `?from=` 经常是有用区分）
- 实现在 `wxbot/dedup.py::_url_key`；改动会直接影响"什么算重复"，慎改
- 持久化到 `~/Documents/wxbot-inbox/dedup.jsonl`（追加写，启动时全量加载）

### 7. Reply 路径锁定 `mac_applescript`（2026-04-28）

**今日整体迁移**。`config.yaml::reply.method = "mac_applescript"`。其他三种全部失效或不稳：

| 方法 | 状态 | 原因 |
|---|---|---|
| `accessibility` | ❌ 死路 | 新版微信给 ChattingMainUI 加固，a11y 服务 BFS 整个 root 只能拿到 2 个节点，看不见输入框/发送按钮（`dumpTreeSnapshot` 实测 visited=2）。同样的现象在 `uiautomator dump` 上也复现 —— FLAG_SECURE 类机制屏蔽 |
| `adbkeyboard` | ⚠️ 不稳 | 第一次注入 OK，第二次起 ADB_INPUT_TEXT 广播 `result=0` 但文字不进输入框（IME 切换后 InputConnection 没立刻 bind），需要进一步 debug |
| `clipboard` | ⚠️ 几乎不可用 | macOS↔Android 剪贴板不会自动同步，需要 scrcpy/Universal Clipboard |
| **`mac_applescript`** | ✅ **当前生产路径** | 完全绕过手机自动化，Mac 端直接驱动 Mac WeChat |

**Mac AppleScript 路径的两个硬性前提**：
1. **Mac 上必须登录 bot 的微信账号**（用户的 Mac 上确认是 bot 账号；`exists process "WeChat"` 必须 true）
2. **目标聊天必须是 Mac WeChat 当前激活的那个**（reply_mac.py 不会自己导航 —— 见下条）

**reply_mac.py 的 ⌘F bug（已 fix）**：旧版 `_APPLESCRIPT` 用 `⌘F → 输入名字 → Enter` 来"搜聊天"。这在微信 Mac 3.x 是 inline 联系人搜索，**4.x 改成打开独立的"搜一搜"窗口**（搜公众号文章/视频，不是聊天）。结果所有 ⌘V 落到搜一搜里，消息根本没发。已删掉 ⌘F 全部步骤，新流程：`activate WeChat → 等 0.4s → pbcopy → ⌘V → Enter`。**前提就是聊天已激活**。

**后果 / 局限**：
- bot 收到任何 whitelist_chat 的消息后，对应聊天会自动 bubble 到 Mac WeChat 联系人列表顶部并保持选中状态，所以"链接进来 → 触发 reply → 聊天还是激活的"这条路径在用户连续使用时是稳定的
- 但如果用户中途**点了别的聊天**或**切到搜一搜窗口** → reply 会发到错误目标。需要文档化"使用过程中不要切聊天"的约束
- WeChat for Mac 没有 AppleScript dictionary，UI hierarchy（`entire contents of window 1`）也是空的，**没法程序化点联系人**。要导航需要靠绝对坐标点击或键盘快捷键序列，4.x 的快捷键还在摸索（⌘1/⌘2 是侧栏切换，没找到"按名字打开聊天"的官方 binding）

### 8. APK 重装后必须重绑 NotificationListenerService（2026-04-28）

`./scripts/install_apk.sh` 跑完后，dumpsys 看 NotifyService 还显示 bound，但 Android 不会再把通知派发给它（实测：WeChat 通知 11:01 到达系统但 NotifyService 56 分钟无活动）。**必须**：

```bash
adb shell cmd notification disallow_listener com.yanxu.wxbot.bridge/.svc.NotifyService
adb shell cmd notification allow_listener com.yanxu.wxbot.bridge/.svc.NotifyService
```

未来要把这两行直接加到 `install_apk.sh` 末尾。否则用户会看到"消息没回 + 没日志 + 一切看起来正常"的最坑爹状态。

### 9. EXTRA_MESSAGES 优先于 EXTRA_TEXT（2026-04-26）
- WeChat 把 N 条新消息合并到一个 notification 时，`EXTRA_TEXT` 只剩聚合摘要 `[N条]X: latest...`，前 N-1 条原文丢失
- APK 端 `NotifyService.kt` 读 `NotificationCompat.MessagingStyle.extractMessagingStyleFromNotification(...)`，把每条独立 message 序列化进 envelope 的 `messages: [{text, time_ms, sender}]`
- Mac 端 `decision.py`：`messages` 非空 → 逐条展开；为空 → 回退老的 EXTRA_TEXT 路径
- **任何对决策 / 触发器的改动必须保留这个 fallback**（旧 APK 永远不会推 messages）

---

## 关键文件地图

```
/Users/yanxu/wechat-link-bot/
├── README.md                     用户面向：feature 列表 + 安装 + CLI
├── CLAUDE.md                     本文件（Agent 上下文）
├── docs/
│   ├── PROTOCOL.md               APK ↔ Mac WS 协议契约（含 messages[]）
│   ├── REPLY_DESIGN.md           主动回复方案权衡（clipboard vs ADBKeyBoard）
│   └── REPLY_SETUP.md            坐标校准 + ADBKeyBoard sideload 步骤
├── apk/                          Android Kotlin 项目
│   └── app/src/main/kotlin/com/yanxu/wxbot/bridge/
│       ├── MainActivity.kt       设置界面 (host/port/token)
│       ├── svc/NotifyService.kt  NotificationListenerService（含 MessagingStyle 解析）
│       ├── svc/ClipboardWatcher.kt
│       ├── svc/BridgeService.kt  前台 service + WS 生命周期
│       ├── net/WsClient.kt       OkHttp 长连，1/2/5/10/30s 退避
│       ├── net/Envelope.kt       JSON 帧 schema（含 messages 数组）
│       └── store/PendingIntentCache.kt   LRU 50 条
├── orchestrator/                 Mac Python (uv 项目)
│   ├── config.yaml               实时配置（capture_mode, my_names, hermes, reply, ...）
│   ├── config.example.yaml       脱敏模板
│   ├── .env                      凭证（gitignored，含 Anthropic AUTH_TOKEN）
│   ├── src/wxbot/
│   │   ├── main.py               Click CLI（无子命令=跑 orchestrator；refresh / refresh-all-pending / reply）
│   │   ├── __main__.py           `python -m wxbot` 入口
│   │   ├── config.py             dataclass 化的 config + 验证
│   │   ├── ws_server.py          WS 服务，单客户端最新胜
│   │   ├── decision.py           群/@/dedup 触发；messages[] 非空时逐条展开
│   │   ├── adb.py                screencap/tap/swipe/input wrapper
│   │   ├── obsidian_writer.py    fetch + Opus 摘要 + 写 Markdown + refresh_article API
│   │   ├── hermes_bridge.py      JSONL audit + dedup gate + 路由到 inner/public vault
│   │   ├── dedup.py              24h URL-key 去重（jsonl 持久化）
│   │   ├── reply.py              clipboard / ADBKeyBoard 通道；调 send_to_current_chat
│   │   ├── card_pipeline.py      open_chat → 截图 → OCR → Sogou 全流程
│   │   ├── fetchers/             多源抓取路由
│   │   │   ├── __init__.py       fetch_for_url(url) 路由器
│   │   │   ├── mp_weixin.py      curl + WeChat UA + shell=True（从 obsidian_writer 抽出）
│   │   │   ├── youtube.py        oembed + youtube-transcript-api
│   │   │   ├── douyin.py         短链 follow + RENDER_DATA
│   │   │   └── xhs.py            短链 follow + __INITIAL_STATE__
│   │   └── vision/
│   │       ├── sogou.py          搜狗微信反查（含 JS 跳转解析）
│   │       ├── ocr.py            EasyOCR 懒加载（cv2 没装时不加载）
│   │       └── card.py           OpenCV 卡片识别（同上）
│   └── tests/                    pytest（不依赖 cv2/anthropic）
│       ├── test_decision_messages.py     messages[] 展开行为
│       ├── test_dedup.py                 URL key 规范化 + 24h 窗
│       ├── test_fetchers.py              路由器 + 单源 mock
│       ├── test_obsidian_writer_routing.py  inner/public vault 选择
│       ├── test_refresh_all_pending.py   批量 refresh CLI
│       ├── test_reply.py                 clipboard / adbkeyboard 通道
│       └── test_routing.py               敏感关键词匹配
└── scripts/
    ├── install_apk.sh            ./gradlew assembleDebug + adb install
    ├── run_orchestrator.sh       source .env + uv sync + python -m wxbot
    ├── refresh_doc.py            老接口的薄壳（=> wxbot refresh）
    ├── diagnose_notifications.py 扫 inbox.jsonl 报告合并通知频率/丢失估计
    └── smoke_test.sh             一键环境健康检查（pytest + import + CLI；--with-network 加 oembed 探测）

外部资源：
~/Workspaces/X_Lab_Library/_Message_Bot/<YY-MM-DD>/   公共 vault 的每日捕获产出
~/Workspaces/Inner-Library/03-AI日报/<YY-MM-DD>/      敏感关键词命中时走这里
~/Documents/wxbot-inbox/inbox.jsonl                    所有触发的 audit log
~/Documents/wxbot-inbox/dedup.jsonl                    24h dedup 持久化
~/.claude/projects/-Users-yanxu/<session-id>.jsonl     这次对话的完整记录
```

---

## 当前运行状态（2026-04-26）

- ✅ orchestrator 在跑（PID 不固定，看 `lsof -i :9876`）
- ✅ 三星 Galaxy Z Flip5 (SM-F731U / Android 13) APK 已装、已授通知权限
- ✅ adb reverse tcp:9876 tcp:9876 已建立（手机配 `127.0.0.1:9876` 走 USB 隧道）
- ✅ 凭证（Anthropic 代理）写在 `.env`，自动从 run_orchestrator.sh 加载
- ✅ Obsidian 写入到 X_Lab_Library/_Message_Bot/，summary 用 Opus
- ✅ Inner-Library 路由就位（`hermes.sensitive_keywords` 命中走 Inner-Library）
- ✅ 24h URL dedup 上线（`~/Documents/wxbot-inbox/dedup.jsonl`）
- ✅ 多源 fetcher：mp.weixin / YouTube / 抖音 / 小红书（`fetchers/__init__.py` 路由）
- ✅ MessagingStyle 解析：合并通知里的每条原文都能展开（APK + Mac 端都已部署）
- ✅ CLI 子命令：`wxbot refresh` / `refresh-all-pending` / `reply --text` 全部可用
- ✅ 主动回复（生产）：**`mac_applescript` 路径**已端到端验证通（Opus 摘要 → Mac WeChat ⌘V+Enter）。clipboard / ADBKeyBoard / accessibility 都改为弃用（保留代码但默认不走）

启动命令（标准）：
```bash
cd /Users/yanxu/wechat-link-bot/orchestrator
set -a && source .env && set +a && PYTHONPATH=src .venv/bin/python -m wxbot --config config.yaml
```

**auto_reply 全自动场景的启动顺序**（用户展开 Z Flip5 + 解锁过一次 + USB 接 Mac，之后不用碰手机）：

```bash
# 1. orchestrator 后台跑
cd /Users/yanxu/wechat-link-bot/orchestrator
set -a && source .env && set +a
PYTHONPATH=src .venv/bin/python -m wxbot --config config.yaml &

# 2. 先解锁一次手机（人在场，就一次）

# 3. scrcpy 后台 hold wake-lock，让屏幕一直 ON、wxbot 任何时候都能驱动 ChattingMainUI
./scripts/keep_phone_awake.sh &
```

scrcpy 跑着之后：
- 任意时刻有人发卡片/链接到白名单聊天 → wxbot 入库 + Opus 短摘要 → 入 `auto_reply_queue.jsonl`
- 后台 flush loop（每 30 s）自检 `_ensure_chat_active` → 真正 ChattingMainUI 焦点时才发
- 用户什么都不做，bot 自动把回话发到原聊天

---

## 已知问题 / 局限

1. **mp.weixin 反爬偶发**：某些公众号文章的签名 URL 持续返回 32KB 错误页（看似永久限流单 URL）。检测到后写 `status: pending-manual` 的 skeleton；同时 auto_reply 会发一条 fallback 短回话告诉用户"已捕到《xxx》卡片，但 mp.weixin 限流抓不到正文"。手动闭环：复制 canonical 链替换 frontmatter `source:` 后跑 `wxbot refresh <path>` 或 `wxbot refresh-all-pending`。**根治需要 APK 加 WebView 渲染或 Accessibility Service**（Task 待办）。
2. **图片消息不处理**：通知文本是 `[图片]`，没有 URL 或卡片标题 → 静默跳过。未来要做需要装 OCR (`uv sync` 拉 cv2/easyocr ~1.5GB) + ADB 自动化。
3. **私聊检测启发式**：靠 `_split_sender` 解析失败判断为私聊。如果联系人名字里含冒号会误判。MVP 可用。
4. **WeChat 通知合并的两个层次**（2026-04-26 重新评估）：
   - **Listener 调用层**：每次微信调 `notify()`，NotificationListenerService 都被调一次。这层不丢。**不要回退到 dumpsys 轮询**。
   - **消息内容层**：当 N 条消息合并到一个 `key` 下，`EXTRA_TEXT` 只保留聚合摘要 `[N条]X: latest...`，前 N-1 条原文丢失。这层**会丢**——除非读 `EXTRA_MESSAGES`（NotificationCompat.MessagingStyle）。
   - **现状**：APK 端 `NotifyService.kt` 已经抽 `EXTRA_MESSAGES`（2026-04-26 起）；`NotificationPostedData` 加 `messages: List<{text, time_ms, sender}>` 字段；Mac 端 `decision.py` 在 `messages` 非空时逐条展开 trigger。**老 APK 需要重建+重装**才会把 messages 推上来：`./scripts/install_apk.sh`。
   - **诊断**：`python3 scripts/diagnose_notifications.py` 会扫 inbox.jsonl 报告合并 `[N条]` 的频率和估计丢失数。
5. **Python 3.14 + subprocess 卡住**：见 obsidian_writer 注释。任何新加的外部命令都用 `shell=True`。

---

## 未来开发线索（按优先级）

### P1 — ✅ 全部已完成（2026-04-26）
- [x] **refresh_doc.py 集成到 wxbot CLI** —— `wxbot refresh <path>` / `refresh-all-pending [VAULT]`，走 `obsidian_writer.refresh_article`，单一渲染源（`_render_markdown`），保留 `created` / `captured_at` / `## 我的笔记`
- [x] **Inner-Library 路由** —— `hermes.inner_obsidian_vault` / `sensitive_keywords` 命中（group/sender/text/title/url 任一含关键词）走 Inner-Library；inner_vault 未配置但命中 → fallback 到 public + WARNING
- [x] **24h 跨天去重** —— `wxbot/dedup.py` + `dedup.jsonl`；mp.weixin 折叠到 `/s/<token>`；命中跳过 Obsidian 写入但**审计 JSONL 仍写**；skeleton/error 不占 dedup 名额
- [x] **多源 fetcher** —— mp.weixin / YouTube / 抖音 / 小红书全部独立模块，`fetchers/__init__.py` 路由
- [x] **MessagingStyle 解析** —— APK 端读 `EXTRA_MESSAGES` 把每条原文独立推上来，Mac 端 `decision.py` 逐条展开

### P2 — 新场景（按用户反馈优先级，2026-04-28 user 提）
- [ ] **私聊任意消息触发 reply**：当前 trigger 只在有 URL/卡片时触发。要扩展到"私聊（chat_type=私聊）任意消息进来都 reply 一句"。无 URL 时回 "收到 ✓" 或 Opus 一句话上下文回应。需要扩 `auto_reply.whitelist_chats` 配置（当前只有 "Kevin Yan"）
- [ ] **群聊 @Bot 触发 reply（±60s 上下文）**：检测到 `my_names`（已配 ["Bot","Kevin","凯文"]）出现在群消息 → 攒 ±60s 同群消息作为上下文 → Opus 一句话回。需要 per-chat rolling buffer（新增 `chat_buffer.py`）。延迟 60s 收集后向消息 user 已确认可接受
- [ ] **Sogou 0 结果 / 模糊匹配 fallback**：当前两种失败都让流程死掉（不写 Obsidian、不 reply）：(a) Sogou 完全找不到（如 Z Potentials 这种小公众号没被索引），(b) Sogou 返回相近但不是同一篇（标题相似度 < 阈值）。修法：写 `status: pending-manual` skeleton + 发 fallback reply "已捕到《XX》卡片但找不到正文链接（Sogou no_result / title_mismatch），请补 URL 后我再处理"。让用户至少有回执
- [ ] **图片消息处理**：`uv sync` 装 OCR，ADB 自动 tap 卡片 → 截图 → OCR → Sogou（cv2/easyocr ~1.5GB）
- [ ] **语音消息转写**：`[语音]` → ADB tap → 长按 → 转文字 → 抓
- [ ] **小红书 / 抖音 fetch 健壮化**：现在是 best-effort 抽 RENDER_DATA / __INITIAL_STATE__，页面结构改了就崩；考虑 playwright fallback 走 JS 渲染
- [ ] **抖音 / 小红书摘要质量**：JSON 抽出来的字段（caption / 标签）信息密度低，Opus 摘要不出彩；可能要单独 prompt 模板
- [ ] **`wxbot reply --to <chat>` 自动选聊天**：现在 mac_applescript 假设目标聊天已激活。要做"按名字开聊"还得等微信暴露稳定的 UI 层级或者 keyboard binding

### P3 — 架构升级
- [ ] **本地小模型分流**：简单消息走 Haiku，复杂走 Opus（成本优化，目前全 Opus）
- [ ] **Windows 端口移植**：当前只在 macOS 跑（curl shell=True 行为依赖 /bin/sh；reply 走 pbcopy）
- [ ] **多设备支持**：现在 WS server 是 latest-client-wins，要改成多客户端并行
- [ ] **dedup.jsonl 自动 compact**：append-only 不会自动清理过期记录，跑久了会臃肿

---

## Agent 行为约束

### 允许
- 在 `orchestrator/src/wxbot/`、`apk/app/src/`、`scripts/`、`docs/` 下随意改
- 改 `config.yaml` 但保留 `capture_mode: all` 锁定状态
- 调用 `obsidian_writer.dispatch` 等公有 API 在测试脚本里验证

### 禁止
- 改 `.env` 里的凭证（用户自己管）
- 在 `target_groups` 模式（`filtered`）和 wildcard（`all`）之间无故切换 —— 用户已锁定 `all`
- 把摘要模型从 Opus 换成其他模型（用户已确认要 Opus）
- 用 `subprocess.run([curl, ...])` 直接 exec —— 必须 `shell=True`
- 把 frontmatter 改回早期 `信息分享源头` / `Sender` / `owner: kevin` 命名

### 必做
- 改 obsidian_writer 之前先读 `obsidian_writer.py:_fetch_via_curl` 注释（解释了为什么 shell=True）
- 用户的 Anthropic 凭证只允许 Opus + Haiku，**不能用 Sonnet**（会 401）
- 任何向 Mac 端发起的 fetch 都要预期 mp.weixin 反爬，写入路径必须有 fallback（看 obsidian_writer.write_article 流程）

---

## 用户偏好（从对话里观察到的）

- **沟通风格**：直接，要点优先，短回答 > 长回答；不喜欢冗余的"做了什么 + 接下来要做什么"重复
- **决策风格**：快，倾向"先做出来再迭代"。MVP 优先，技术债先承认再处理
- **测试习惯**：改完代码他会立刻发实测请求验证；如果出错会直接问"哪里出问题了"，不会自己排查
- **安全意识**：明确说过不要把 ANTHROPIC_AUTH_TOKEN 暴露在响应里（已照做）
- **Vault 偏好**：通用内容写 X_Lab_Library/_Message_Bot/，敏感的写 Inner-Library/03-AI日报/
- **重要**：他的 Mac 同时管理多个 Obsidian vault，X_Lab_Library 有 Stop hook 自动 commit + push 到团队仓库 —— 写入要小心
