# CLAUDE.md · wechat-link-bot 项目协作公约

> 本文件是 **Agent 上下文**：未来任何 Claude Code / Codex / Cursor 会话接手本项目时的唯一事实来源。
> 不要复述 README 里已有的内容；本文档专注 **决策、约束、已知问题** —— 那些读代码读不出来的事。

最近一次大改：2026-04-25（从空仓库到端到端跑通的"创世日"）。

---

## 项目背景

监控用户的微信通知，对群聊/私聊里出现的 URL 和公众号文章卡片自动捕获、抓正文、生成摘要、写入 Obsidian 知识库。

完整链路：
```
WeChat 推送通知 → APK NotificationListener → WS 推到 Mac orchestrator
  → 决策引擎过滤(全捕获模式: 任何聊天有 URL/卡片就处理)
  → Sogou 反查或正则提 URL → curl 抓 mp.weixin 正文(WeChat UA + shell=True)
  → Anthropic Claude Opus 通过用户私有代理摘要
  → 写 Markdown 到 X_Lab_Library/_Message_Bot/<YY-MM-DD>/<标题>.md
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

---

## 关键文件地图

```
/Users/yanxu/wechat-link-bot/
├── README.md                     用户面向：架构图 + 安装步骤
├── CLAUDE.md                     本文件（Agent 上下文）
├── docs/PROTOCOL.md              APK ↔ Mac WS 协议契约
├── apk/                          Android Kotlin 项目
│   └── app/src/main/kotlin/com/yanxu/wxbot/bridge/
│       ├── MainActivity.kt       设置界面 (host/port/token)
│       ├── svc/NotifyService.kt  NotificationListenerService
│       ├── svc/ClipboardWatcher.kt
│       ├── svc/BridgeService.kt  前台 service + WS 生命周期
│       ├── net/WsClient.kt       OkHttp 长连，1/2/5/10/30s 退避
│       ├── net/Envelope.kt       JSON 帧 schema
│       └── store/PendingIntentCache.kt   LRU 50 条
├── orchestrator/                 Mac Python (uv 项目)
│   ├── config.yaml               实时配置（capture_mode, my_names, ...）
│   ├── .env                      凭证（gitignored，含 Anthropic AUTH_TOKEN）
│   └── src/wxbot/
│       ├── main.py               入口 + 触发器接线
│       ├── ws_server.py          WS 服务，单客户端最新胜
│       ├── decision.py           群/@/去重/前向/反向窗口
│       ├── adb.py                screencap/tap/swipe wrapper
│       ├── obsidian_writer.py    抓正文 + Opus 摘要 + 写 Markdown
│       ├── hermes_bridge.py      JSONL audit + 路由到 obsidian_writer
│       ├── vision/sogou.py       搜狗微信反查（含 JS 跳转解析）
│       ├── vision/ocr.py         EasyOCR 懒加载（cv2 没装时不加载）
│       └── vision/card.py        OpenCV 卡片识别（同上）
└── scripts/
    ├── install_apk.sh            ./gradlew assembleDebug + adb install
    ├── run_orchestrator.sh       source .env + uv sync + python -m wxbot
    └── refresh_doc.py            **重要**：当 mp.weixin 反爬挡住时手动闭环

外部资源：
~/Workspaces/X_Lab_Library/_Message_Bot/<YY-MM-DD>/   每日捕获产出
~/Documents/wxbot-inbox/inbox.jsonl                    所有触发的 audit log
~/.claude/projects/-Users-yanxu/<session-id>.jsonl     这次对话的完整记录
```

---

## 当前运行状态（2026-04-25 23:30）

- ✅ orchestrator 在跑（PID 不固定，看 `lsof -i :9876`）
- ✅ 三星 Galaxy Z Flip5 (SM-F731U / Android 13) APK 已装、已授通知权限
- ✅ adb reverse tcp:9876 tcp:9876 已建立（手机配 `127.0.0.1:9876` 走 USB 隧道）
- ✅ 凭证（Anthropic 代理）写在 `.env`，自动从 run_orchestrator.sh 加载
- ✅ Obsidian 写入到 X_Lab_Library/_Message_Bot/，summary 用 Opus

启动命令（标准）：
```bash
cd /Users/yanxu/wechat-link-bot/orchestrator
set -a && source .env && set +a && PYTHONPATH=src .venv/bin/python -m wxbot --config config.yaml
```

---

## 已知问题 / 局限

1. **mp.weixin 反爬偶发**：某些公众号文章的签名 URL 持续返回 32KB 错误页（看似永久限流单 URL）。检测到后写 `status: pending-manual` 的 skeleton；用 `scripts/refresh_doc.py <md路径>` + 手动复制 canonical 链可闭环。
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

### P1 — 影响日常使用
- [x] **refresh_doc.py 集成到 wxbot CLI** ✅ 2026-04-26
      - `python -m wxbot refresh <path>` 走 `obsidian_writer.refresh_article`
      - 复用 `_render_markdown` 单一渲染源（不再有重复 markdown 模板）
      - 保留 `created` / `captured_at` / `## 我的笔记` 段
      - `scripts/refresh_doc.py` 仍存在但变成同 API 的薄壳
- [x] **Inner-Library 路由** ✅ 2026-04-26
      - 配置：`hermes.inner_obsidian_vault` / `inner_obsidian_subfolder` / `sensitive_keywords`
      - 命中（group/sender/message_text/title/url 任一含关键词）走 Inner-Library，否则 X_Lab_Library
      - inner_vault 未配置但命中关键词 → fallback 到 public + WARNING（不静默丢）
      - 默认敏感词：HR / 合同 / 客户 / 内部 / 私（可在 config.yaml 覆盖）
- [x] **去重跨天** ✅ 2026-04-26
      - `wxbot/dedup.py` 模块：`~/Documents/wxbot-inbox/dedup.jsonl` 持久化
      - URL key：mp.weixin 折叠到 `/s/<token>`，其他 URL 去掉 fragment
      - 默认 24h 窗；命中时跳过 Obsidian 写入（**审计 JSONL 仍写**，不漏）
      - skeleton/error 文件不占 dedup 名额（下次转发会重试）

### P2 — 新场景
- [ ] **图片消息处理**：`uv sync` 装 OCR，ADB 自动 tap 卡片 → 截图 → OCR → Sogou
- [ ] **语音消息转写**：`[语音]` → ADB tap → 长按 → 转文字 → 抓
- [ ] **小红书 / 抖音卡片**：xhslink 短链已能抓但摘要质量差，需要专门 fetch 路径

### P3 — 架构升级
- [ ] **本地小模型分流**：简单消息走 Haiku，复杂走 Opus（成本优化，目前全 Opus）
- [ ] **Windows 端口移植**：当前只在 macOS 跑（curl shell=True 行为依赖 /bin/sh）
- [ ] **多设备支持**：现在 WS server 是 latest-client-wins，要改成多客户端并行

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
