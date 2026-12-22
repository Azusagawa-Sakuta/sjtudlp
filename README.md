# sjtudlp

把上海交通大学资源管理平台（`v.sjtu.edu.cn`）的课堂录像保存为 MP4 的小工具，以及一份对 `play-center` 下载链路的调研记录。

> 仅用于下载**你有权访问**的课程录像，供个人学习使用。请遵守学校规定和课程版权要求，不要传播录像、签名直链或登录凭据。本项目不绕过登录或 DRM：它使用你浏览器中已有的有效登录态，调用网页自己使用的只读接口。

## 结论

`play-center` 分享链接里的长串不是视频地址，而是用前端公开密钥做 AES-CBC 编码的路由查询参数。解码后只得到 `teclId=8333&target=video`。真正下载链路是：

1. 从已登录网页的 `sessionStorage` 取得资源管理系统的 JWT。
2. 带 `jwt-token` 请求头调用录播列表和录播详情 API。
3. 详情接口 `courseVodViewList[].url` 返回 `https://live.sjtu.edu.cn/.../*.mp4?key=...` 的**带签名直链**，实测 `Content-Type: video/mp4` 且支持 Range。
4. 默认把直链切分成 Range 分片，用全局连接池并发下载；只有服务器不支持 Range 时才回退到 `yt-dlp` 单连接。**当前这条链路不需要抓 m3u8、合并音视频或逆向 kmedia 播放器。**

详细证据、接口字段和实测数据见 [docs/research.md](docs/research.md)。

## 快速开始

需要 Python 3.10+。在仓库根目录安装依赖：

```powershell
python -m pip install -r requirements.txt
```

### 1. 取得视频 JWT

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

   JWT 会过期；如果工具提示认证失败，重新打开/刷新录像页面，再复制一次即可。`SJTU_JWT` 的优先级高于默认文件；也可用 `--jwt-file 路径` 指定文件。

### 2. 查看有哪些录像

```powershell
python sjtudlp.py list "<PLAY_CENTER_URL>"
```

例如（把尖括号部分替换为你自己的完整播放页链接）：

```powershell
python sjtudlp.py list "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?..."
```

`list` 默认按上课时间升序排列，`courseId` 是接口使用的录像 ID。也可以直接使用教学班数字 ID，例如 `python sjtudlp.py list 8333`。

### 3. 下载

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

`--pick` 使用 `list` 左侧的序号，支持 `1`、`1,3-5`、`latest`、`all`。默认保存到 `downloads/<课程名>/`，文件名形如 `2026-12-16_1945_291838_view1_教师1.mp4`；用 `--out 目录` 可改输出根目录。已存在且大小一致的文件会跳过；对已完成的文件加 `--force` 可重新下载（会覆盖）。

`--view` 的编号（来自网页前端）：`1=教师1`、`2=教师2`、`3=学生1`、`4=学生2`、`5=PPT`、`6=电子白板`、`7=合成通道`。不同录像可用的视角可能不同；`all` 只下载实际存在的视角。每个视角是一个独立 MP4，本工具不做拼接或转码。

### 并发下载

默认 `--jobs 32` 是**全局**连接上限，不是每个文件 32 路。所有选中的录像/视角共用同一个线程池：

- 详情和探测请求并发执行；录播详情 API 对突发请求会限流（实测 16 个并发详情请求触发 `status=500 请求过于频繁`），所以 API 侧只有 3 路、间隔限速并自动退避重试。大流量在 CDN 直链侧并发。
- 每个文件按 `--chunk-mib`（默认 8 MiB）切分为 Range 分片，任务按文件轮转排队；同一视频的多个分片、多个视频的分片会同时处于下载中。
- 每个文件先创建稀疏的 `<目标>.mp4.part` 和 `<目标>.mp4.part.state.json`（记录已完成的字节区间，不保存直链）。中断或部分失败后重新运行同一命令，只补缺失区间；旧版 yt-dlp 留下的连续 `.part` 也可复用。结束时核对大小，改为最终 `.mp4`，并删除状态文件。
- 遇到 401/403/410 会尝试重新请求详情，换用新签名直链；网络错误、500/429 会退避重试。默认一条分片最多尝试 8 次，失败时已完成的区间仍保留供下次续传。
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

退出码：`0` 成功，`1` 的一般请求/下载错误，`2` 缺少 JWT、JWT 过期或被拒绝，`130` 用户中断。默认由内置的并发 Range 下载器完成；服务器不支持 Range 或没有返回文件大小时才回退 `yt-dlp` 单连接。程序下载完成后会核对服务器报告的总大小。

## 调研速览

- 前端配置 `BASE_URL` 为 `/jy-application-resourcemanage`，完整 API 根地址是 `https://v.sjtu.edu.cn/jy-application-resourcemanage`。
- 登录态 JWT 保存在 `sessionStorage` 的 `jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN`；请求头名字是 `jwt-token`。未登录请求会被拒绝（HTTP 401/重定向到授权页）。
- 录播列表：`GET /v1/subject_vod_list_new?page.pageIndex=1&page.pageSize=1000&teclIds=<教学班ID>&...`。
- 录播详情：`GET /v1/course_vod_urls_new?courseId=<录像ID>`。
- 2026-12-22 的只读实测：示例链接解出教学班 `8333`，列表返回 39 条录像；录像 `291838` 的 `courseVodViewList` 有两个视角（1=教师1、5=PPT），直链在 `live.sjtu.edu.cn/mnt/record.../*.mp4`，`Range: bytes=0-0` 返回 `206`、`video/mp4`。
- 2026-12-23 经用户授权做全量并发测试：用 `--pick all --view 1 --jobs 32` 将 39 个教师视角下载到 `F:\sjtudlp-downloads\数学史\`，共 **39 个 MP4、33,378,319,754 字节（31.09 GiB）**，约 19 分 44 秒完成。39 个文件大小均与重新探测的服务器长度一致，MP4 `ftyp`/`mvhd` 可解析，结束后无 `.part`/状态文件残留。详见 [docs/research.md](docs/research.md) 的 4.1。
- 直链里的 `key` 是临时签名，不应缓存、提交或分享；工具每次运行都会重新请求详情接口获取新直链。

更完整的技术说明、上游项目参考和限制见 [docs/research.md](docs/research.md)。

## 测试

```powershell
python -m unittest discover -s tests -v
```

测试完全离线（25 项），覆盖示例链接解密、JWT 检查、序号/视角解析、分页与排序、响应过滤、文件名和敏感信息脱敏，以及本地 Range 服务上的并发、旧 `.part` 续传、状态恢复、瞬态错误重试、直链刷新、API 限流退避等行为。

## 文件

- [sjtudlp.py](sjtudlp.py)：命令行实现
- [requirements.txt](requirements.txt)：Python 依赖
- [tests/test_sjtudlp.py](tests/test_sjtudlp.py)：离线单元测试
- [tests/test_concurrency.py](tests/test_concurrency.py)：并发下载与恢复测试（本地 Range HTTP 服务）
- [docs/research.md](docs/research.md)：调研记录

## 限制

- 面向 `v.sjtu.edu.cn` 资源管理平台的 `play-center` / `play-video` 录像。直播、Canvas 中其他形态的视频（例如 LTI `jy-application-canvas-sjtu`、旧版接口）未在本次实测范围内。
- 需要有效的视频 JWT 和对应的课程访问权限；不提供登录、验证码或权限绕过。
- SJTU 前端或 API 更新后，解密参数、字段名或 `viewNum` 含义可能变化，需要按 [docs/research.md](docs/research.md) 的方法重新核对。
- 仅下载原始 MP4 分片，不做转码或视角合成；并发上限由 `--jobs` 控制，实际速度取决于网络和 SJTU CDN。
