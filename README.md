# mnemo-plugin

[中文](#%E4%B8%AD%E6%96%87) | [English](#english)

---

## 中文

[mnemo](https://github.com/rzhang-dev-590/mnemo)（自托管的对话引擎，前端可以是内置网页、Telegram 桥或任何 HTTP 客户端）的工具插件服务。mnemo 自己不做文档处理；它在启动时向本服务询问“有哪些工具”，把这些工具交给大模型，模型决定何时调用，生成的文件由 mnemo 交给正在跟随该对话的前端（网页下载、Telegram 里作为文档发出）。

内置工具：

| 工具 | 作用 | 依赖 |
|---|---|---|
| `docx_create` | Markdown → Word（中文字体、公式变成原生 Word 公式、表格、目录） | pandoc |
| `pptx_create` | Markdown → PowerPoint（`##` 分页、章节页、演讲者备注、表格） | pandoc |
| `xlsx_create` | 多工作表 Excel：表头样式、冻结首行、筛选、公式、日期与数字格式、自动列宽 | 无 |
| `pdf_create` | Markdown → PDF（XeLaTeX，中文、公式、代码块、目录） | pandoc + XeLaTeX |
| `latex_create` | 编译完整 `.tex`（xelatex / lualatex / pdflatex），失败时把日志里的错误返回给模型重试，成功时 PDF 与源码一起发出 | TeX Live |
| `image_generate` | 调用 OpenAI 兼容的 `/images/generations`（本地 Stable Diffusion / FLUX 网关等） | 需要你自己有图像后端 |
| `schedule_add` / `schedule_list` / `schedule_remove` | 定时任务：对 bot 说“每天 7:30 给我发晨报，内容是……”，它自己建；说“取消晨报”就删。到点由本服务调用 mnemo 的 `/v1/trigger`，bot 带着记忆、搜索和其它工具完成任务，结果发回创建任务的那个对话（网页、Telegram 都行） | mnemo 开启 API（`MNEMO_URL`、`MNEMO_API_KEY`）+ 数据卷 |
| `dev_exec` | 通过 SSH 在你的开发容器里执行一条命令（编译、跑测试、处理文件），返回退出码和输出；每次调用都写审计日志 | `DEV_SSH_HOST` + 私钥 + paramiko（镜像已带） |

DeepSeek 没有图像生成模型，所以 `image_generate` 只有在设置了 `IMAGE_BASE_URL` 时才出现。缺少依赖的工具不会出现在列表里，原因见 `GET /healthz`。

### 快速开始

和 mnemo 放进同一个 compose 文件（这样 mnemo 能用服务名访问）：

```yaml
services:
  mnemo-plugin:
    image: ghcr.io/rzhang-dev-590/mnemo-plugin:latest      # 不需要 PDF / LaTeX 时用 :latest-slim，体积小得多
    restart: unless-stopped
    environment:
      PLUGIN_TOKEN: ${PLUGIN_TOKEN}
    read_only: true
    tmpfs: ["/tmp:size=512m"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
```

mnemo 的 `.env`：

```
PLUGIN_URLS=http://mnemo-plugin:8090
PLUGIN_TOKEN=<与上面相同，openssl rand -hex 24 生成>
```

重启后给 bot 发 `/plugins` 查看已发现的工具；之后直接说“把这些整理成 Word”“做个 Excel 记账表”“画一张……”。`/plugins reload` 可以在插件更新后重新发现。
也可以单独用本仓库的 `compose.yml` 运行，再把 `PLUGIN_URLS` 指向它的地址。

### 配置（环境变量）

见 [`.env.example`](.env.example)。常用的：`PLUGIN_TOKEN`（必填；不设置服务拒绝启动，除非 `PLUGIN_ALLOW_ANONYMOUS=true`）、`MAX_CONCURRENCY`（同时处理的调用数，默认 2）、`TOOL_TIMEOUT`、`MAX_FILE_MB`（默认 30；mnemo 会丢弃超过 40 MB 的文件）、`DOCX_CJK_FONT`、`PDF_CJK_FONT`、`IMAGE_*`、`MNEMO_URL` / `MNEMO_API_KEY` / `DATA_DIR`（定时任务）。

### 定时任务

需要 mnemo ≥ 带 `POST /v1/trigger` 的版本。mnemo 侧：`.env` 里 `API_ADDR=:8088` 和 `API_KEY=…`（不要把该端口暴露到公网）。本服务侧：

```
MNEMO_URL=http://mnemo:8088
MNEMO_API_KEY=<与 mnemo 的 API_KEY 相同>
DATA_DIR=/data                    # 镜像里默认；compose 里挂一个卷，任务才能在重启后保留
SCHEDULE_TZ=                      # 可选；留空则用 mnemo 的 TZ（每次调用都会带过来）
SCHEDULE_GRACE_MIN=120            # 服务停机错过的任务，在这个窗口内补发，超过就跳过
```

任务存在 `$DATA_DIR/schedules.json`（原子写入）。支持“每天”、“每周几”、“某天一次”，精度到分钟，最多 20 个；mnemo 暂时连不上时指数退避重试，4xx（如密钥错误）不重试并记在 `last_error`（`schedule_list` 可见）。**到点跑的 prompt 是模型当时写下的**，其中可能混入网页里的注入内容，所以建任务后用 `schedule_list` 看一眼完整指令。

### 在开发容器里执行命令（`dev_exec`）

让模型能在你自己的开发容器里编译、运行代码、跑测试。默认关闭，设置 `DEV_SSH_HOST` 后出现：

```
DEV_SSH_HOST=ubuntu-dev-webtop        # 同一个 docker 网络里的主机名
DEV_SSH_USER=abc
DEV_SSH_KEY=/run/secrets/dev_ssh      # 私钥，只读挂进来（compose: ./secrets/dev_ssh:/run/secrets/dev_ssh:ro）
DEV_SSH_ROOT=/workspace/ai            # 默认工作目录；cwd 参数只能在其内部
DEV_SSH_MAX_TIMEOUT=300               # 单条命令上限（秒）
DEV_SSH_MAX_OUTPUT_KB=32
DEV_INBOX=inbox                      # 你发给机器人的文件存到 DEV_SSH_ROOT/inbox/
DEV_UPLOAD_MAX_MB=20                 # 单个文件上限（mnemo 自己最多收 20 MB）
```

- 首次连接时记录开发容器的主机密钥到 `$DATA_DIR/dev_known_hosts`，之后不一致就拒绝连接（容器重建且没挂 host key 卷时，删掉该文件即可）。
- 命令在远端用 `timeout` 包裹，超时会被杀掉；输出合并 stdout/stderr，超过上限截断。
- **接收文件**：开启 `dev_exec` 后，插件同时接收 mnemo 转发的文件（`POST /v1/files`），保存到 `$DEV_SSH_ROOT/$DEV_INBOX/`（文件名会清理，同名不覆盖，自动加 `-1`、`-2`），模型随后可以用 `dev_exec` 处理。上传也会写进审计日志。
- 每次调用追加一行 JSON 到 `$DATA_DIR/dev_exec.log`（时间、chat、目录、命令、退出码、耗时）。
- **安全边界**：`DEV_SSH_ROOT` 只是默认目录，不是沙箱——命令里仍可以 `cd /` 或访问该登录用户能访问的一切。真正的权限边界是 SSH 登录的那个用户：给它的权限（sudo、能写的目录）就是模型能做的事。命令输出也可能含有来自网页或文件的注入文本。

### 自己写工具

**Python**：写一个 `.py` 放进目录，挂载到 `EXTRA_TOOLS_DIR`（compose 里 `./extra_tools:/extra_tools:ro`），重启插件容器，在聊天里发 `/plugins reload`。不需要改本项目，也不需要重新构建镜像。

```python
from mnemo_plugin import tool, Result, File, ToolError

@tool("word_count", "统计文本字数。", {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
})
def word_count(args, ctx):          # ctx.chat / ctx.channel / ctx.config
    n = len(args["text"].split())
    return Result(text=f"{n} 个词")            # 要发文件：Result(text=..., files=[File(name, mime, bytes)])，Result(notify="…") 会立刻原样发给用户（作为通知事件，网页和 Telegram 桥都会显示）
```

参数按 JSON Schema 的常用子集校验（type、required、enum、items、minItems/maxItems、maxLength），出错时模型会看到明确的中文提示。抛出 `ToolError("原因")` 会把原因原样交给模型，让它修正后重试；其他异常只写日志，不泄露给模型。`examples/extra_tools/hello.py` 是一个完整例子（生成 `.ics` 日历事件）。

**接收对话事件**（可选）：插件还可以知道对话里发生了什么——例如沉默跟进要在用户发消息时重置计时。写一个函数用 `@event` 注册即可，事件类型会通过 `GET /v1/tools` 的 `events` 字段告诉 mnemo；mnemo 的运营者还需要在 `PLUGIN_EVENTS` 里放行对应类型（默认全部不发），双方都同意才会收到。

```python
from mnemo_plugin import event

@event("user_message", "turn_done")
def on_event(ev, ctx):     # ev: {"type","chat","channel","at","tz","data":{…}}；ctx.chat / ctx.tz / ctx.config
    ...                     # 要快速返回；耗时的事交给自己的线程。抛出的异常只写日志，不会让 mnemo 看到失败
```
类型有 `user_message`（用户发来了消息，`data.kind`）、`turn_done`（一轮结束，`data.origin`、`data.replied`）、`startup`。消息正文不会发给插件。想主动让 mnemo 说话时，用 `ctx.config.mnemo_url` / `mnemo_api_key` 调用它的 `POST /v1/trigger`（和 `schedule_*` 一样）。

**任何语言**：只需实现下面三个 HTTP 接口，然后把它的地址加进 mnemo 的 `PLUGIN_URLS`（逗号分隔，可以有多个插件服务）。

### 随附的个人工具（`extras/`）

`extras/` 里有三个现成的"个人助理"模块，**不打进镜像**，需要哪个就挂载哪个（和你自己写的工具一样走 `EXTRA_TOOLS_DIR`，网页和 Telegram 通用）：

| 文件 | 工具 | 说明 |
|---|---|---|
| `life.py` | `deadline_*`、`ledger_*` | 截止日期（提前提醒、重复、每日摘要由 mnemo 用自己的口吻发出、可选单向同步到 Nextcloud 日历、每次修改前自动备份）+ 记账（CSV、月报、银行/信用卡账单导入并去重）；续费类事项标记完成时自动记一笔支出 |
| `mail.py` | `mail_list`、`mail_read`、`mail_send`、`mail_confirm`、`mail_drafts`、`mail_discard` | 只读 IMAP（正文标注为不可信内容）+ 带确认码的发信：确认码直接显示给用户（不经过模型），收件人必须在 `MAIL_SEND_ALLOW` 里，有每日上限 |
| `ops.py` | `api_services`、`api_call`、`api_balance`、`usage_report`、`node_status` | 只能访问你配置的固定服务（https、密钥来自环境变量、允许名单、写操作限次并记日志；内置 AbuseIPDB 和 DeepSeek），余额低于阈值时通过 mnemo 提醒一次，mnemo 自身用量（`GET /v1/usage`），Prometheus 机器状态 |

挂载：`./extra_tools` 里放 `life.py` / `mail.py` / `ops.py` 的副本，或在 compose 里额外挂 `./extras:/extra_tools:ro`。每个文件开头的注释列出了它读取的环境变量。后台任务（每日摘要、余额检查）随服务启动，需要 `MNEMO_URL` 和 `MNEMO_API_KEY`。

`OWNER_MODE=shared`（默认）：网页和 Telegram 是同一个人，数据共用；`OWNER_MODE=chat`：每个对话各用各的数据。自己写工具时可以用 `from mnemo_plugin.kit import JsonStore, DailyLimit, trigger, background`（原子写入的 JSON 文件、每日次数、让 mnemo 立刻发一条消息、随服务启停的后台循环）和 `ctx.owner`。

### 协议（v1）

所有 `/v1` 请求带 `Authorization: Bearer <PLUGIN_TOKEN>`。

```
GET  /v1/tools
  → {"tools": [{"name": "word_count", "description": "...", "parameters": {<JSON Schema, type=object>}}],
     "events": ["user_message", "turn_done"]}        # "events" 可选：想收到哪些对话事件，见上

POST /v1/tools/{name}
  ← {"arguments": {...}, "context": {"chat": 123, "channel": "api"}}      # chat：会话号，数字键（Telegram 用户 ID）为正，文字键（网页）为负；channel 目前恒为 "api"
  → 200 {"text": "给模型看的结果", "notify": "（可选）立刻原样发给用户的一句话", "files": [{"name": "a.docx", "mime": "...", "data": "<base64>"}]}
  → 非 200 / 或带 "error"：{"error": "给模型看的原因"}

POST /v1/events                                                               # 可选，只有声明了 "events" 才会收到
  ← {"type": "turn_done", "chat": 123, "channel": "api", "at": "<RFC3339>", "tz": "America/Vancouver", "data": {...}}
  → 2xx（或 404 表示不关心）
```

工具名 `^[a-zA-Z][a-zA-Z0-9_-]{0,63}$`，不能与 mnemo 内置工具（`web_search`、`web_fetch`）重名；多个服务提供同名工具时先发现的生效。`channel` 为 `api` 时文件不会被送达（OpenAI 兼容 API 没有文件通道），mnemo 会告诉模型“已生成但无法发送”。单次最多 8 个文件，单个文件 40 MB 以内。

### 安全

- **模型的输出不可信**（网页内容里的提示注入也可能影响它），所以：Markdown 里的图片被丢弃（否则 pandoc 会读取本地文件或请求任意 URL，可被用来外传数据或访问内网）；YAML 头、原始 TeX/HTML 被禁用；`latex_create` 禁止 shell escape，且 TeX 只能读写工作目录（`openin_any=p`）。测试里有对应用例。
- 令牌用常量时间比较；未授权请求不会触发任何工具。服务不对外暴露端口时（只在 compose 网络内），风险最小；需要暴露请放在反向代理/内网之后。
- 容器以非 root（uid 65532）、只读根文件系统运行；每次调用在独立的临时目录里完成并清理。
- `latex_create` 本质上是在执行模型写的 TeX 源码。以上限制挡住了常见的越权方式，但它不是强沙箱；不信任的场景请用 `:latest-slim`（没有 TeX）。

### 限制

- 文档里**不能插入图片**（刻意如此，见上）。`image_generate` 生成的图片单独发给用户。
- 还不能**读取**用户发来的文件（Word / PDF / Excel 的内容）——这需要 mnemo 先支持接收文件，后续再做。
- Excel 里的公式不在服务端计算，要在 Excel / WPS 打开时才有结果（聊天软件里的内置预览看不到）。
- PowerPoint 使用 pandoc 默认模板，中文字体由 PowerPoint 自动回退；版式朴素。
- 已验证环境：Ubuntu 24.04（pandoc 3.1、TeX Live 2023、Python 3.12）上的 53 项测试。**Dockerfile 与 GitHub Actions 的构建流程没有实际构建过**，首次构建请留意日志；`image_generate` 只对照假后端测过，没连过真实的图像服务。

### 开发

```bash
pip install -e '.[test]' && pytest        # 需要 pandoc、xelatex（缺少时相关测试自动跳过）
PLUGIN_TOKEN=dev python -m mnemo_plugin
```

---

## English

A tool plugin server for [mnemo](https://github.com/rzhang-dev-590/mnemo), the self-hosted conversation engine (its frontends are the built-in web page, the Telegram bridge, or any HTTP client). mnemo does no document work itself: at startup it asks this service which tools exist and offers them to the LLM; the files a tool produces are handed to whichever frontend follows the conversation (downloaded in the web page, sent as documents on Telegram).

Built-in tools:

| Tool | Does | Needs |
|---|---|---|
| `docx_create` | Markdown → Word (CJK font, native Word equations, tables, TOC) | pandoc |
| `pptx_create` | Markdown → PowerPoint (`##` per slide, section slides, speaker notes, tables) | pandoc |
| `xlsx_create` | Multi-sheet Excel: styled header, frozen row, filter, formulas, date/number formats, auto width | nothing |
| `pdf_create` | Markdown → PDF via XeLaTeX (Chinese, math, code blocks, TOC) | pandoc + XeLaTeX |
| `latex_create` | Compile a full `.tex` (xelatex / lualatex / pdflatex); on failure the log's errors go back to the model to retry; PDF and source are sent together | TeX Live |
| `image_generate` | Any OpenAI-compatible `/images/generations` backend (local Stable Diffusion / FLUX gateway, …) | an image backend of your own |

DeepSeek has no image model, so `image_generate` appears only when `IMAGE_BASE_URL` is set. A tool whose dependency is missing is not offered; `GET /healthz` says why.

### Quick start

Add it to mnemo's compose file so mnemo can reach it by service name:

```yaml
services:
  mnemo-plugin:
    image: ghcr.io/rzhang-dev-590/mnemo-plugin:latest      # :latest-slim is much smaller but has no PDF / LaTeX
    restart: unless-stopped
    environment:
      PLUGIN_TOKEN: ${PLUGIN_TOKEN}
    read_only: true
    tmpfs: ["/tmp:size=512m"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
```

In mnemo's `.env`:

```
PLUGIN_URLS=http://mnemo-plugin:8090
PLUGIN_TOKEN=<same value; openssl rand -hex 24>
```

Restart, then send `/plugins` to the bot to see the discovered tools, and ask for what you want ("turn these notes into a Word file", "make an Excel budget"). `/plugins reload` re-discovers after an update. This repo's `compose.yml` also runs the plugin stand-alone; point `PLUGIN_URLS` at its address.

### Configuration

See [`.env.example`](.env.example). Main ones: `PLUGIN_TOKEN` (required; the server refuses to start without it unless `PLUGIN_ALLOW_ANONYMOUS=true`), `MAX_CONCURRENCY` (default 2), `TOOL_TIMEOUT`, `MAX_FILE_MB` (default 30; mnemo drops files over 40 MB), `DOCX_CJK_FONT`, `PDF_CJK_FONT`, `IMAGE_*`.

### Scheduled tasks

Needs a mnemo build with `POST /v1/trigger`. On mnemo set `API_ADDR=:8088` and `API_KEY=…` (never expose that port to the internet). Here:

```
MNEMO_URL=http://mnemo:8088
MNEMO_API_KEY=<same as mnemo's API_KEY>
DATA_DIR=/data                    # default in the image; mount a volume or tasks vanish on recreate
SCHEDULE_TZ=                      # optional; empty = mnemo's TZ (sent with every call)
SCHEDULE_GRACE_MIN=120            # a task missed while this server was down is still run within this window, else skipped
```

Tasks live in `$DATA_DIR/schedules.json` (atomic writes). Daily, weekly (chosen weekdays) or one-off, minute precision, at most 20. If mnemo is unreachable the call is retried with exponential backoff; 4xx (e.g. wrong key) is not retried and shows up as `last_error` in `schedule_list`. **The prompt that runs is whatever the model wrote at creation time** and may contain text injected from a web page, so check the full instruction with `schedule_list` after creating a task.

### Running commands in a dev container (`dev_exec`)

Lets the model build, run code and run tests in your own development container. Off by default; it appears once `DEV_SSH_HOST` is set:

```
DEV_SSH_HOST=ubuntu-dev-webtop        # host name on a shared docker network
DEV_SSH_USER=abc
DEV_SSH_KEY=/run/secrets/dev_ssh      # private key, mounted read-only (compose: ./secrets/dev_ssh:/run/secrets/dev_ssh:ro)
DEV_SSH_ROOT=/workspace/ai            # default working directory; the cwd argument must stay inside it
DEV_SSH_MAX_TIMEOUT=300               # upper bound for one command, seconds
DEV_SSH_MAX_OUTPUT_KB=32
DEV_INBOX=inbox                       # files you send to the bot are stored in DEV_SSH_ROOT/inbox/
DEV_UPLOAD_MAX_MB=20                  # largest accepted file (mnemo itself takes at most 20 MB)
```

- The dev container's host key is recorded at first use in `$DATA_DIR/dev_known_hosts`; a later mismatch is refused (delete the file if you recreated the container without persisting its host keys).
- Commands run under `timeout` on the remote side; stdout and stderr are merged and capped.
- **Receiving files**: with `dev_exec` enabled the plugin also accepts files forwarded by mnemo (`POST /v1/files`) and stores them in `$DEV_SSH_ROOT/$DEV_INBOX/` (names are sanitised, an existing file is never overwritten: `-1`, `-2` is appended). The model can then work on them with `dev_exec`. Uploads are audited too.
- Every call appends one JSON line to `$DATA_DIR/dev_exec.log` (time, chat, directory, command, exit code, duration).
- **Security boundary**: `DEV_SSH_ROOT` is only the default directory, not a sandbox: a command can still `cd /` or touch anything the login user can. The real boundary is that user's permissions (sudo, writable directories). Command output may also contain text injected from web pages or files.

### Writing your own tools

**Python**: drop a `.py` file into a directory mounted at `EXTRA_TOOLS_DIR` (compose: `./extra_tools:/extra_tools:ro`), restart the plugin container, send `/plugins reload`. No change to this project and no image rebuild.

```python
from mnemo_plugin import tool, Result, File, ToolError

@tool("word_count", "Count the words in a text.", {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
})
def word_count(args, ctx):          # ctx.chat / ctx.channel / ctx.config
    return Result(text=f"{len(args['text'].split())} words")   # files: Result(text=..., files=[File(name, mime, bytes)])
```

Arguments are validated against a common JSON-Schema subset (type, required, enum, items, minItems/maxItems, maxLength) with clear messages for the model. Raising `ToolError("reason")` hands the reason to the model so it can fix the call; any other exception is logged and never shown to the model. `examples/extra_tools/hello.py` is a complete example (`.ics` calendar events).

**Receiving conversation events** (optional): a plugin can also learn what happens in the conversation, e.g. an idle follow-up needs to reset its timer when the user writes. Register a function with `@event`; the types are announced to mnemo in the `events` field of `GET /v1/tools`, and mnemo's operator must also allow them in `PLUGIN_EVENTS` (nothing is sent by default). Both sides have to agree.

```python
from mnemo_plugin import event

@event("user_message", "turn_done")
def on_event(ev, ctx):     # ev: {"type","chat","channel","at","tz","data":{…}}; ctx.chat / ctx.tz / ctx.config
    ...                     # return quickly and hand slow work to your own thread; exceptions are logged, mnemo never sees them
```
Types: `user_message` (the user wrote, `data.kind`), `turn_done` (a turn finished, `data.origin`, `data.replied`), `startup`. Message text is never sent. To make mnemo speak first, call its `POST /v1/trigger` with `ctx.config.mnemo_url` / `mnemo_api_key` (the same way `schedule_*` does).

**Any language**: implement the three HTTP endpoints below and add the URL to mnemo's `PLUGIN_URLS` (comma-separated; several plugin servers are fine).

### Bundled personal tools (`extras/`)

`extras/` holds three ready-made "personal assistant" modules. They are **not baked into the image**; mount the ones you want like any of your own tools (`EXTRA_TOOLS_DIR`). They work from the web page and from Telegram alike.

| File | Tools | What it does |
|---|---|---|
| `life.py` | `deadline_*`, `ledger_*` | Deadlines (reminders N days ahead, repeats, a daily digest that mnemo delivers in its own voice, optional one-way Nextcloud calendar mirror, automatic backup before every change) and a ledger (CSV, monthly reports, bank/credit-card statement import with de-duplication). Marking a renewal done records its amount as an expense |
| `mail.py` | `mail_list`, `mail_read`, `mail_send`, `mail_confirm`, `mail_drafts`, `mail_discard` | Read-only IMAP (message text is labelled untrusted) and sending with a confirmation code shown to the user directly, not through the model; recipients must match `MAIL_SEND_ALLOW`; daily limit |
| `ops.py` | `api_services`, `api_call`, `api_balance`, `usage_report`, `node_status` | Fixed external services only (https, key from the environment, allow-list, writes limited per day and logged; AbuseIPDB and DeepSeek built in), a one-time alert through mnemo when a balance drops below a threshold, mnemo's own usage (`GET /v1/usage`), Prometheus host status |

Mount: put copies of `life.py` / `mail.py` / `ops.py` in `./extra_tools`, or mount `./extras:/extra_tools:ro`. The comment at the top of each file lists the environment variables it reads. Background jobs (daily digest, balance check) start with the server and need `MNEMO_URL` and `MNEMO_API_KEY`.

`OWNER_MODE=shared` (default): the web page and Telegram are the same person and share data; `OWNER_MODE=chat`: each conversation keeps its own. For your own tools: `from mnemo_plugin.kit import JsonStore, DailyLimit, trigger, background` (atomically written JSON, per-day counters, make mnemo send a message now, background loops started and stopped with the server) and `ctx.owner`.

### Protocol (v1)

Every `/v1` request carries `Authorization: Bearer <PLUGIN_TOKEN>`.

```
GET  /v1/tools
  → {"tools": [{"name": "word_count", "description": "...", "parameters": {<JSON Schema, type=object>}}],
     "events": ["user_message", "turn_done"]}        # "events" is optional: which conversation events you want, see above

POST /v1/tools/{name}
  ← {"arguments": {...}, "context": {"chat": 123, "channel": "api"}}      # chat: the conversation number, positive for a numeric key (a Telegram user ID), negative for a text key (the web page); channel is always "api" now
  → 200 {"text": "result for the model", "notify": "(optional) a line sent to the user at once, verbatim", "files": [{"name": "a.docx", "mime": "...", "data": "<base64>"}]}
  → non-200, or a body with "error": {"error": "reason for the model"}

POST /v1/events                                                               # optional; only sent if you declared "events"
  ← {"type": "turn_done", "chat": 123, "channel": "api", "at": "<RFC3339>", "tz": "America/Vancouver", "data": {...}}
  → any 2xx (or 404 = not interested)
```

Tool names match `^[a-zA-Z][a-zA-Z0-9_-]{0,63}$` and must not collide with mnemo's built-ins (`web_search`, `web_fetch`); if two servers offer the same name, the first one discovered wins. On the `api` channel files cannot be delivered (the OpenAI-compatible API has no file channel), and mnemo tells the model so. At most 8 files per call, 40 MB each.

### Security

- **Model output is untrusted** (prompt injection from a web page can steer it). So: Markdown images are dropped (otherwise pandoc would read local files or request arbitrary URLs: a way to exfiltrate data or reach internal services); YAML headers and raw TeX/HTML are disabled; `latex_create` runs without shell escape and TeX may only read and write the working directory (`openin_any=p`). Tests cover each.
- The token is compared in constant time; an unauthorised request triggers nothing. Keep the port inside the compose network, or behind a reverse proxy / LAN, rather than on the internet.
- The container runs as non-root (uid 65532) on a read-only filesystem; every call works in its own temp directory, removed afterwards.
- `latex_create` executes TeX written by the model. The limits above block the common escapes but this is not a hard sandbox; where that matters, use `:latest-slim` (no TeX).

### Limitations

- **No images inside documents** (deliberate, see above). Images from `image_generate` are sent on their own.
- It cannot yet **read** files the user sends (Word / PDF / Excel); that needs mnemo to accept incoming files first.
- Excel formulas are not evaluated on the server; they calculate when opened in Excel / WPS (a chat app's built-in preview shows blanks).
- PowerPoint uses pandoc's default template: plain layout, CJK font left to PowerPoint's fallback.
- Verified: 53 tests on Ubuntu 24.04 (pandoc 3.1, TeX Live 2023, Python 3.12). **The Dockerfile and the GitHub Actions build have not actually been run**; watch the first build's log. `image_generate` was tested against a fake backend only, not a real image service.

### Development

```bash
pip install -e '.[test]' && pytest        # needs pandoc and xelatex (those tests skip when missing)
PLUGIN_TOKEN=dev python -m mnemo_plugin
```
