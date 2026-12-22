# sjtudlp

**语言 / Language:** [中文](#中文) · [English](#english)

<a id="中文"></a>
## 中文

把上海交通大学资源管理平台（`v.sjtu.edu.cn`）的课堂录像保存为 MP4、下载平台自带 AI 语音转写的小工具，以及一份对 `play-center` 下载链路的调研记录。

> 仅用于下载**你有权访问**的课程录像，供个人学习使用。请遵守学校规定和课程版权要求，不要传播录像、签名直链或登录凭据。本项目不绕过登录或 DRM：它使用你浏览器中已有的有效登录态，调用网页自己使用的只读接口。

### 工作原理

`play-center` 分享链接里的长串不是视频地址，而是用前端公开密钥做 AES-CBC 编码的路由查询参数。解码后只得到 `teclId=8333&target=video`。实际下载链路是：

1. 从已登录网页的 `sessionStorage` 取得资源管理系统的 JWT。
2. 带 `jwt-token` 请求头调用录播列表和录播详情 API。
3. 详情接口 `courseVodViewList[].url` 返回 `https://live.sjtu.edu.cn/.../*.mp4?key=...` 的**带签名直链**；实测 `Content-Type: video/mp4` 且支持 Range。
4. 默认把直链切分为 Range 分片，用全局连接池并发下载；只有服务器不支持 Range 时才回退到 `yt-dlp` 单连接。**当前这条链路不需要抓 m3u8、合并音视频或逆向 kmedia 播放器。**

详细证据、接口字段和实测数据见 [docs/research.md](docs/research.md)。

### 快速开始

需要 Python 3.10+。在仓库根目录安装依赖：

```powershell
python -m pip install -r requirements.txt
```

#### 1. 取得视频 JWT

1. 在浏览器里登录交大 Canvas / 统一身份认证，打开一个能正常播放的 `v.sjtu.edu.cn` 课堂录像页面。
2. 按 `F12` 打开浏览器开发者工具，在 **Console（控制台）** 运行：

   ```javascript
   copy(sessionStorage.getItem('jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN'))
   ```

   也可以直接在 Application（应用程序）→ Session Storage → `https://v.sjtu.edu.cn` 中找到同名键并复制值。若页面未登录或视频未加载完，可能得到空值。
3. 用下面任一方式把 JWT 交给工具。它是你的登录凭据，**不要提交到 Git 或发给别人**。

   ```powershell
   # 方式 A：放当前 PowerShell 会话的环境变量（不落盘）
   $env:SJTU_JWT = Get-Clipboard
   ```

   ```powershell
   # 方式 B：写入仓库已忽略的 .sjtudlp\jwt.txt
   New-Item -ItemType Directory -Force .sjtudlp | Out-Null
   Set-Content -NoNewline -Encoding ascii .sjtudlp\jwt.txt (Get-Clipboard)
   ```

   在 Linux/macOS/WSL 中也可以 `export SJTU_JWT='<粘贴 JWT>'`。JWT 会过期；如果工具提示认证失败，重新打开/刷新录像页面，再复制一次即可。`SJTU_JWT` 的优先级高于默认文件；也可用 `--jwt-file 路径` 指定文件。

#### 2. 查看有哪些录像

```powershell
python sjtudlp.py list "<PLAY_CENTER_URL>"
```

例如（把尖括号部分替换为你自己的完整播放页链接）：

```powershell
python sjtudlp.py list "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?..."
```

`list` 默认按上课时间升序排列，`courseId` 是接口使用的录像 ID。也可以直接使用教学班数字 ID，例如 `python sjtudlp.py list 8333`。

#### 3. 下载

```powershell
# 最新一节的教师主视角（视角 1）
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick latest --view 1

# 某一节的两个视角：教师（1）和 PPT（5）
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick 39 --view 1,5

# 下载第 1 到 3 节的全部可用视角
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick 1-3 --view all

# 只检查解析和直链，不写入文件
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick latest --view all --dry-run
```

`--pick` 使用 `list` 左侧的序号，支持 `1`、`1,3-5`、`latest`、`all`。默认保存到 `downloads/<课程名>/`，文件名形如 `2026-12-16_1945_291838_view1_教师1.mp4`；用 `--out 目录` 可改输出根目录。已存在且大小一致的文件会跳过；`--force` 可忽略旧进度并重新下载。

`--view` 的编号（来自网页前端）：`1=教师1`、`2=教师2`、`3=学生1`、`4=学生2`、`5=PPT`、`6=电子白板`、`7=合成通道`。不同录像可用的视角可能不同；`all` 只下载实际存在的视角。每个视角是一个独立 MP4，本工具不做拼接或转码。

#### 4. 下载平台自带 AI 语音转写

播放页右侧的“语音”标签来自平台的 AI 语音转写接口。`transcript` 子命令可以批量下载并导出为文本、SRT 和 JSON：

```powershell
# 最新一节的 AI 转写，默认是网页“语音”标签使用的优化版
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick latest

# 批量下载 39 节并生成 transcripts/all.txt
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick all --combine --out transcripts

# 请求未优化的原始转写（useOriginal=true），文件名带 _transcript_original
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick 1 --original
```

对应接口是 `POST /v1/course/ai/translate/detail`，请求体为 `{"courseId": <录像ID>, "useOriginal": false}`。默认 `useOriginal=false` 取得优化版（与网页显示一致），`--original` 则传 `true`。`--pick` 的编号规则与 `download` 相同。

每节输出 4 个文件到 `<out>/<课程名>/`：

- `<stamp>_<courseId>_transcript.txt`：纯文本，一段一行。
- `<stamp>_<courseId>_transcript.timed.txt`：带 `[HH:MM:SS]` 起始时间。
- `<stamp>_<courseId>_transcript.srt`：SRT 字幕。
- `<stamp>_<courseId>_transcript.json`：结构化分段（`start_ms`、`end_ms`、`text`，接口返回了译文时还包括 `translations`）。

`--original` 的文件名使用 `_transcript_original` 后缀，默认输出目录为 `transcripts/`。`--combine` 会把本次选中的转写按顺序写到 `<out>/all.txt`。转写由平台 AI 自动生成，可能有同音字/人名/数字错误，请作为参考并结合原视频核对。

### 并发下载

默认 `--jobs 32` 是**全局**连接上限，不是每个文件 32 路。所有选中的录像/视角共用同一个线程池：

- 详情和探测请求并发执行；录播详情 API 对突发请求会限流（实测 16 个并发详情请求触发 `status=500 请求过于频繁`），所以 API 侧只有 3 路、间隔限速并自动退避重试。大流量在 CDN 直链侧并发。
- 每个文件按 `--chunk-mib`（默认 8 MiB）切分为 Range 分片，任务按文件轮转排队；同一视频的多个分片、多个视频的分片会同时处于下载中。
- 每个文件先创建稀疏的 `<目标>.mp4.part` 和 `<目标>.mp4.part.state.json`（记录已完成的字节区间，不保存直链）。中断或部分失败后重新运行同一命令，只补缺失区间；旧版 yt-dlp 留下的连续 `.part` 也可复用。结束时核对大小，改为最终 `.mp4`，并删除状态文件。
- 遇到 401/403/410 会自动重新请求详情，换用新签名直链；网络错误、429、5xx 会退避重试。默认一条分片最多尝试 8 次，失败时已完成的区间仍保留供下次续传。
- `--jobs 64` 或更高可以继续加连接，但 SJTU CDN 或线路可能先成为瓶颈；本机早期短测在 16–64 路之间没有线性加速，39 集完整测试在 32 路下平均 26.9 MiB/s。可按网络情况调整，`--jobs 1` 可强制串行。
- Windows 上普通 `truncate` 扩展 800 MiB 会同步填零耗时数十秒；实现通过 NTFS 稀疏标志和原生 `SetEndOfFile` 避免了这个预处理瓶颈。

### 其他选项

| 命令/选项 | 作用 |
| --- | --- |
| `list ... --json` | 输出不含 URL/用户信息的 JSON 元数据 |
| `download ... --dry-run` | 只解析、检查直链和文件大小，不写文件 |
| `download ... --jobs N` | 全局并发 Range 连接数（默认 `32`；`1` 为串行） |
| `download ... --chunk-mib N` | 每个 Range 分片大小，单位 MiB（默认 `8`） |
| `download ... --jwt-file 文件` | 指定包含 JWT 的文件 |
| `download ... --out 目录` | 指定输出根目录 |
| `download ... --force` | 忽略旧进度并重新下载，完成后覆盖目标文件 |
| `transcript ... --pick ...` | 下载所选录像的内置 AI 语音转写 |
| `transcript ... --original` | 请求未优化版本（`useOriginal=true`）；默认 `false` |
| `transcript ... --out 目录` | 转写输出根目录（默认 `transcripts`） |
| `transcript ... --combine` | 将本次选中转写合并到 `<out>/all.txt` |

退出码：`0` 成功，`1` 的一般请求/下载错误，`2` 缺少 JWT、JWT 过期或被拒绝，`130` 用户中断。默认由内置的并发 Range 下载器完成；服务器不支持 Range 或没有返回文件大小时才回退 `yt-dlp` 单连接。程序下载完成后会核对服务器报告的总大小。

### 调研与验证速览

- 前端配置 `BASE_URL` 为 `/jy-application-resourcemanage`，完整 API 根地址是 `https://v.sjtu.edu.cn/jy-application-resourcemanage`。
- 登录态 JWT 保存在 `sessionStorage` 的 `jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN`；请求头名字是 `jwt-token`。未登录请求会被拒绝（HTTP 401/重定向到授权页）。
- 录播列表：`GET /v1/subject_vod_list_new?page.pageIndex=1&page.pageSize=1000&teclIds=<教学班ID>&...`。
- 录播详情：`GET /v1/course_vod_urls_new?courseId=<录像ID>`。
- 内置 AI 语音转写：`POST /v1/course/ai/translate/detail`，请求体 `{"courseId": <录像ID>, "useOriginal": false}`；响应含 `afterAssemblyList`、`originalList`、`beforeAssemblyList` 及多语言翻译字段。
- 示例链接解出教学班 `8333`，列表返回 39 条录像；每节课的详情返回教师（1）和 PPT（5）两个独立 MP4 直链。
- 2026-12-23 经用户授权做全量并发测试：用 `--pick all --view 1 --jobs 32` 将 39 个教师视角下载到 `F:\sjtudlp-downloads\数学史\`，共 **39 个 MP4、33,378,319,754 字节（31.09 GiB）**，约 19 分 44 秒完成。39 个文件大小均与重新探测的服务器长度一致，MP4 `ftyp`/`mvhd` 可解析，结束后无 `.part`/状态文件残留。视频文件不包含在本仓库中，详见 [docs/research.md](docs/research.md) 的 4.1。
- 同一天通过 `transcript` 对应接口成功下载了教学班 8333 的 **39/39 份内置 AI 转写**，`afterAssemblyList` 共 6,156 段、434,522 个源语言文字字符；输出保存在仓库外的 `F:\sjtudlp-transcripts\official\`，未提交。
- 直链里的 `key` 是临时签名，不应缓存、提交或分享；工具每次运行都会重新请求详情接口获取新直链。

### 测试

```powershell
python -m unittest discover -s tests -v
```

测试完全离线（34 项），覆盖示例链接解密、JWT 检查、序号/视角解析、分页与排序、响应过滤、文件名和敏感信息脱敏，本地 Range 服务上的并发、旧 `.part` 续传、状态恢复、瞬态错误重试、直链刷新、API 限流退避，以及内置转写的规范化、回退选择、四种格式渲染和 CLI 输出。

### 文件

- [sjtudlp.py](sjtudlp.py)：命令行实现
- [requirements.txt](requirements.txt)：Python 依赖
- [tests/test_sjtudlp.py](tests/test_sjtudlp.py)：离线单元测试
- [tests/test_concurrency.py](tests/test_concurrency.py)：并发下载与恢复测试（本地 Range HTTP 服务）
- [tests/test_transcript.py](tests/test_transcript.py)：内置 AI 转写下载、规范化与导出测试
- [docs/research.md](docs/research.md)：调研记录
- [LICENSE](LICENSE)：MIT License

### 限制

- 面向 `v.sjtu.edu.cn` 资源管理平台的 `play-center` / `play-video` 录像。直播、Canvas 中其他形态的视频（例如 LTI `jy-application-canvas-sjtu`、旧版接口）未在本次实测范围内。
- 需要有效的视频 JWT 和对应的课程访问权限；不提供登录、验证码或权限绕过。
- SJTU 前端或 API 更新后，解密参数、字段名或 `viewNum` 含义可能变化，需要按 [docs/research.md](docs/research.md) 的方法重新核对。
- 仅下载原始 MP4，不做转码或视角合成；并发上限由 `--jobs` 控制，实际速度取决于网络和 SJTU CDN。
- 内置 AI 转写不是人工校对稿；接口还返回 `sensitiveWords` 等字段，本工具的导出只保留时间、源语言文本和可用的翻译字段。若某节尚未生成转写，`transcript` 会对该节报错并继续处理其他选中项。

---

<a id="english"></a>
## English

A small command-line tool for saving classroom recordings from Shanghai Jiao Tong University's Resource Management platform (`v.sjtu.edu.cn`) as MP4 and downloading the platform's built-in AI speech transcripts, together with research notes on the `play-center` delivery flow.

> Use this only to download recordings you are **authorized to access**, and only for personal study. Follow your institution's rules and course copyright requirements. Do not redistribute recordings, signed media URLs, or login credentials. This project does not bypass authentication or DRM: it uses a valid session you already have and calls the same read-only APIs as the web frontend.

### How it works

The long opaque string in a `play-center` share link is not a video address. It is a route query encoded with AES-CBC using a key embedded in the public frontend bundle. Decoding it yields `teclId=8333&target=video`. The real download flow is:

1. Read the resource-management JWT from `sessionStorage` of a logged-in page.
2. Call the recording-list and recording-detail APIs with the `jwt-token` request header.
3. The detail response's `courseVodViewList[].url` contains a **signed direct URL** such as `https://live.sjtu.edu.cn/.../*.mp4?key=...`. In testing it returned `Content-Type: video/mp4` and supported byte ranges.
4. Split the URL into Range chunks and download them concurrently through a global worker pool. Fall back to a single `yt-dlp` connection only when the server does not support Range. **This path needs no m3u8 capture, audio/video muxing, or reverse engineering of the kmedia player.**

See [docs/research.md](docs/research.md) for the full evidence, API fields, and measurements (written in Chinese).

### Quick start

Requires Python 3.10+. Install dependencies in the repository root:

```powershell
python -m pip install -r requirements.txt
```

#### 1. Obtain the video JWT

1. Log in through SJTU Canvas / the unified identity service and open a playable `v.sjtu.edu.cn` classroom recording page in your browser.
2. Press `F12` to open DevTools and run this in the **Console**:

   ```javascript
   copy(sessionStorage.getItem('jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN'))
   ```

   Alternatively, open Application → Session Storage → `https://v.sjtu.edu.cn` and copy the value of the same key. It can be empty if the page is not logged in or the video has not loaded yet.
3. Pass the JWT to the tool using one of the options below. It is a login credential: **never commit it to Git or share it**.

   ```powershell
   # Option A: current PowerShell session only (not written to disk)
   $env:SJTU_JWT = Get-Clipboard
   ```

   ```powershell
   # Option B: save it in the git-ignored .sjtudlp\jwt.txt
   New-Item -ItemType Directory -Force .sjtudlp | Out-Null
   Set-Content -NoNewline -Encoding ascii .sjtudlp\jwt.txt (Get-Clipboard)
   ```

   On Linux, macOS, or WSL you can also use `export SJTU_JWT='<pasted JWT>'`. The JWT expires; if authentication fails, refresh or reopen the recording page and copy a new one. `SJTU_JWT` takes precedence over the default file. You can also pass `--jwt-file PATH`.

#### 2. List available recordings

```powershell
python sjtudlp.py list "<PLAY_CENTER_URL>"
```

For example (replace the placeholder with your full playback-page URL):

```powershell
python sjtudlp.py list "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?..."
```

`list` sorts recordings by class start time (oldest first). `courseId` is the recording ID used by the API. You can also pass the numeric teaching-class ID directly, for example `python sjtudlp.py list 8333`.

#### 3. Download

```powershell
# The latest recording's main teacher view (view 1)
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick latest --view 1

# Two views of one recording: teacher (1) and slides (5)
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick 39 --view 1,5

# All available views for recordings 1 through 3
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick 1-3 --view all

# Check link decoding, probes, and the download plan without writing files
python sjtudlp.py download "<PLAY_CENTER_URL>" --pick latest --view all --dry-run
```

`--pick` uses the numbers printed by `list` and accepts `1`, `1,3-5`, `latest`, or `all`. Files are saved by default under `downloads/<course>/`, named like `2026-12-16_1945_291838_view1_教师1.mp4`. Use `--out DIR` to change the output root. Existing files with the expected size are skipped; `--force` resets the saved progress and downloads again.

View numbers come from the web frontend: `1=教师1 (Teacher 1)`, `2=教师2`, `3=学生1`, `4=学生2`, `5=PPT`, `6=电子白板 (Whiteboard)`, `7=合成通道 (Composite)`. Available views may differ between recordings; `all` downloads only views that actually exist. Each view is a separate MP4; this tool does not merge views or transcode.

#### 4. Download the built-in AI transcript

The “语音” tab on the playback page is powered by the platform's AI speech transcript API. The `transcript` subcommand downloads it and exports plain text, SRT subtitles, and JSON:

```powershell
# Latest recording, using the optimized variant shown on the playback page
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick latest

# All 39 recordings, plus transcripts/all.txt
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick all --combine --out transcripts

# Request the unoptimized source transcript (useOriginal=true)
python sjtudlp.py transcript "<PLAY_CENTER_URL>" --pick 1 --original
```

The endpoint is `POST /v1/course/ai/translate/detail` with JSON body `{"courseId": <RECORDING_ID>, "useOriginal": false}`. The default `useOriginal=false` returns the optimized variant that matches the page; `--original` sends `true`. `--pick` follows the same numbering rules as `download`.

Each recording produces four files under `<out>/<course>/`:

- `<stamp>_<courseId>_transcript.txt`: plain source-language text, one segment per line.
- `<stamp>_<courseId>_transcript.timed.txt`: the same text with `[HH:MM:SS]` start times.
- `<stamp>_<courseId>_transcript.srt`: SRT subtitles.
- `<stamp>_<courseId>_transcript.json`: structured segments (`start_ms`, `end_ms`, `text`, and `translations` when returned by the API).

With `--original`, filenames use the `_transcript_original` suffix instead. The default output root is `transcripts/`. `--combine` writes this run's successful transcripts in order to `<out>/all.txt`. The transcript is generated by the platform's AI and can contain homophone, name, or number errors; treat it as a reference and check the recording when accuracy matters.

### Concurrent downloads

`--jobs 32` (the default) is a **global** connection limit shared by every selected recording and view, not a per-file limit.

- Detail and probe requests run concurrently. The recording-detail API rate-limits bursts (16 simultaneous detail requests produced `status=500 request too frequent` in testing), so API calls are capped at 3 in flight, paced, and retried with backoff. Video traffic uses the separate Range connection pool.
- Each file is split into Range chunks of `--chunk-mib` MiB (default 8), and chunks are interleaved across files. Multiple videos and multiple chunks of the same video are therefore in flight together.
- For each file, a sparse `<target>.mp4.part` file and `<target>.mp4.part.state.json` record the completed byte intervals (never the signed URL). After an interruption or partial failure, rerunning the same command fetches only missing intervals. A contiguous `.part` prefix left by the earlier yt-dlp-based version is also reused. The completed file is checked for size, renamed to `.mp4`, and its state file removed.
- HTTP 401/403/410 triggers a fresh detail request for an updated signed URL. Network errors and HTTP 429/5xx are retried with exponential backoff, up to 8 attempts per chunk by default. Completed chunks stay saved if another chunk fails.
- `--jobs 64` or higher is accepted, but the SJTU CDN or your network path may become the bottleneck. Short local tests did not scale linearly between 16 and 64 connections; a full 39-file test with 32 connections averaged 26.9 MiB/s over its 19m44s wall time. `--jobs 1` forces serial chunk downloads.
- On Windows, a plain `truncate` to extend a `.part` file by 800 MiB zero-fills synchronously and takes tens of seconds per file. The downloader avoids this by making NTFS files sparse and extending them with the native `SetEndOfFile` call.

### Options

| Command / option | Purpose |
| --- | --- |
| `list ... --json` | Print JSON metadata without URLs or user information |
| `download ... --dry-run` | Decode, probe, and plan without writing files |
| `download ... --jobs N` | Global number of concurrent Range connections (default `32`; `1` is serial) |
| `download ... --chunk-mib N` | Range chunk size in MiB (default `8`) |
| `download ... --jwt-file FILE` | Read the JWT from FILE |
| `download ... --out DIR` | Set the output root directory |
| `download ... --force` | Ignore old progress and overwrite an existing final file when complete |
| `transcript ... --pick ...` | Download the built-in AI transcript for selected recordings |
| `transcript ... --original` | Request the unoptimized variant (`useOriginal=true`; default `false`) |
| `transcript ... --out DIR` | Transcript output root (default `transcripts`) |
| `transcript ... --combine` | Merge this run's selected transcripts into `<out>/all.txt` |

Exit codes: `0` success; `1` general request/download error; `2` missing, expired, or rejected JWT; `130` interrupted by the user. The built-in concurrent Range downloader is the default. It falls back to a single yt-dlp connection only when Range is unsupported or the server returns no file size. The final file size is checked against the server-reported size.

### Research and validation highlights

- The frontend config sets `BASE_URL` to `/jy-application-resourcemanage`, so the API root is `https://v.sjtu.edu.cn/jy-application-resourcemanage`.
- The login JWT is stored in `sessionStorage` under `jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN` and sent as the `jwt-token` header. Unauthenticated API requests are rejected (HTTP 401 or a redirect to the authorization page).
- Recording list: `GET /v1/subject_vod_list_new?page.pageIndex=1&page.pageSize=1000&teclIds=<TEACHING_CLASS_ID>&...`.
- Recording detail: `GET /v1/course_vod_urls_new?courseId=<RECORDING_ID>`.
- Built-in AI transcript: `POST /v1/course/ai/translate/detail` with `{"courseId": <RECORDING_ID>, "useOriginal": false}`. The response contains `afterAssemblyList`, `originalList`, `beforeAssemblyList`, and multilingual translation fields.
- The sample link decodes to teaching class `8333`, whose list contains 39 recordings. Each recording's detail response contains two separate MP4 views: teacher (`viewNum=1`) and slides (`viewNum=5`).
- On 2026-12-23, with explicit user authorization, a full concurrent test ran `--pick all --view 1 --jobs 32` and downloaded all 39 teacher views to `F:\sjtudlp-downloads\数学史\`: **39 MP4 files, 33,378,319,754 bytes (31.09 GiB)**, in 19m44s. All 39 sizes matched freshly probed server lengths, all had parseable MP4 `ftyp`/`mvhd` structures, and no `.part` or state files remained. The videos are not included in this repository. See section 4.1 of [docs/research.md](docs/research.md) for details.
- The same day, the endpoint behind `transcript` returned **39/39 built-in AI transcripts** for teaching class 8333: 6,156 `afterAssemblyList` segments and 434,522 source-language characters. The files were saved outside the repository under `F:\sjtudlp-transcripts\official\`.
- The `key` in a direct URL is a time-limited signature. Do not cache, commit, or share it. The tool fetches fresh detail URLs on every run.

### Tests

```powershell
python -m unittest discover -s tests -v
```

The 34 offline tests cover share-link decoding, JWT checks, selection parsing, pagination/sorting, response validation, filename safety and redaction, a local Range HTTP server for concurrency, legacy `.part` prefix reuse, saved-state resume, transient-error retries, signed-URL refresh, API throttling/backoff, and transcript normalization, fallback selection, four output formats, and CLI export behavior.

### Repository layout

- [sjtudlp.py](sjtudlp.py): command-line implementation
- [requirements.txt](requirements.txt): Python dependencies
- [tests/test_sjtudlp.py](tests/test_sjtudlp.py): offline unit tests
- [tests/test_concurrency.py](tests/test_concurrency.py): concurrent download and recovery tests with a local Range server
- [tests/test_transcript.py](tests/test_transcript.py): built-in AI transcript download, normalization, and export tests
- [docs/research.md](docs/research.md): research notes (Chinese)
- [LICENSE](LICENSE): MIT License

### Limitations

- Targets recordings on the `v.sjtu.edu.cn` resource-management `play-center` / `play-video` pages. Live streams and other video systems that may appear in Canvas (for example the LTI `jy-application-canvas-sjtu` endpoints or legacy APIs) were not tested here.
- Requires a valid video JWT with access to the corresponding course. It does not provide login automation, CAPTCHA solving, or permission bypasses.
- If SJTU changes its frontend or APIs, the query encoding, field names, or `viewNum` meanings may change. Use [docs/research.md](docs/research.md) as a guide for re-checking them.
- Downloads raw MP4 files only: no transcoding or view compositing. Concurrency is controlled by `--jobs`, and actual speed depends on your network and the SJTU CDN.
- The built-in AI transcript is not a human-reviewed version. The API also returns fields such as `sensitiveWords`; this tool's exports keep only timing, source text, and available translations. If a recording has no generated transcript, `transcript` reports that item as failed and continues with the rest.
