# 调研记录：SJTU `play-center` 课堂录像下载链路

调研日期：2026-12-22（Asia/Shanghai）。目标示例：

```
https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?mko2GSKtqO2hOGpVd4s4XORzLF%2F%2F8shnyl6cDnY%2B48rM9P3%2F1BpcXT4DPQ%2BDHj6F
```

## 0. 结论摘要

这个页面不是把视频放进普通 `<video src="某固定地址">`，也没有把单个固定下载链接写在 HTML 里。它的链路是：

```
带密文查询参数的分享链接
        │  前端 AES-CBC（公开密钥/IV）解码
        ▼
teclId=8333 & target=video
        │  用浏览器 sessionStorage 中的 JWT 请求资源管理 API
        ▼
GET /v1/subject_vod_list_new  →  录像列表（id、课程、起止时间……）
        │
        ▼
GET /v1/course_vod_urls_new?courseId=<录像 id>
        │
        ▼
courseVodViewList[]:
  viewNum=1（教师1）→ https://live.sjtu.edu.cn/.../194520.mp4?key=<签名>
  viewNum=5（PPT）  → https://live.sjtu.edu.cn/.../194520.mp4?key=<签名>
        │  HTTP Range 探测 / 全局线程池并发下载 Range 分片（yt-dlp 仅回退）
        ▼
MP4 文件
```

对本示例而言，详情接口直接返回的是 MP4 文件 URL（不是 m3u8、不是 DASH 清单，也没有看到 DRM 或分片密钥流程）。因此不需要为这条链路使用浏览器的媒体嗅探、kmedia 私有播放器或复杂解密；`yt-dlp` 的通用 HTTP 下载器可以直接处理，若服务器支持 Range，还可以把文件切块并发下载。

## 1. 分享链接的密文是什么

### 1.1 前端位置

`https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/` 的入口 HTML 加载：

- `static/js/index.66e600fd.js`
- `static/js/3415.4cf3e90e.js`
- 路由懒加载 chunk（例如本次下载的 `static/js/1154.e826378b.js`）

入口 bundle 的 webpack 模块 `44797` 导出查询参数的 `parse`（`mA`）、`stringify`（`_b`）等函数。关键常量/逻辑为：

```javascript
const key = CryptoJS.enc.Utf8.parse("jy-resource-qry1");
const iv  = CryptoJS.enc.Utf8.parse("jy-query-iv-0001");
const prefix = "__encrypted_query__:";

// 加密后：Base64(AES-CBC-PKCS7(prefix + 明文查询串))，再 encodeURIComponent
// 解密：URL 解码 → Base64 解码 → AES-CBC 解密 → 去前缀 → 当作查询串解析
```

这组密钥是打包进公开前端代码里的，功能是把 URL 的查询参数编码成不透明的长串；**它不是视频 DRM 密钥，也不是账号凭据**。

### 1.2 示例解出的内容

把示例 URL 中 `#/play-center?` 后面那一串先做 URL 解码，得到 64 字节密文（Base64 文本），解密并去前缀后得到：

```
teclId=8333&target=video
```

即：这是教学班 `8333` 的点播页。该链接本身不足以访问视频；后续 API 仍要求登录 JWT。

普通未加密的参数形式（例如 `#/play-center?teclId=8333&target=video`）也被工具接受；如果是纯数字参数则直接视为教学班 ID。

## 2. 登录态、JWT 和 API 根地址

### 2.1 API 根地址

前端运行时读取 `static/config/global-production.json`，其中：

```json
{
  "BASE_URL": "/jy-application-resourcemanage",
  "CLIENT_SIGN": "jy-application-resourcemanage-ui",
  "AJAX": {"withCredentials": true, "timeout": 30000}
}
```

所以页面发出的接口地址以 `https://v.sjtu.edu.cn/jy-application-resourcemanage` 为前缀。入口 bundle 中 `getAppName()` 取路径第一段 `jy-application-resourcemanage-ui`。

### 2.2 JWT 在哪里

入口 bundle 的 token 存储键由“路径第一段 + `_STORAGE_KEY_JWT_TOKEN`”拼成。实际浏览器里：

```javascript
sessionStorage.getItem(
  "jy-application-resourcemanage-ui_STORAGE_KEY_JWT_TOKEN"
)
```

是一个 JWT（本次观察到是 RS256、三层 `.` 分隔的字符串）。前端 `ajax`/`httpRequest` 会把它放进请求头：

```
jwt-token: <JWT>
```

并带浏览器同源上下文（包括 `Referer: https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/` 等）。未带有效登录态直连 API 时，实测得到过 HTTP 401，或带浏览器式 `Origin/Referer` 时 302 重定向到 `/jy-application-resourcemanage/auth/unauthorized`。因此 JWT 是真实的权限检查，不是可直接跳过的参数。

本次没有保存或提交 JWT 到仓库；验证时只在进程内存里使用当前已登录 Edge 会话的 token。

## 3. 实际使用的数据 API

下面的路径都相对于 `https://v.sjtu.edu.cn/jy-application-resourcemanage`，都需要带登录态。录播数据主要用只读 `GET`；内置转写使用 `POST` 传 `courseId` 取回数据，同样只是读取，不修改服务端业务数据。

### 3.1 录像列表

```
GET /v1/subject_vod_list_new
  ?page.pageIndex=1
  &page.pageSize=1000
  &teclIds=<教学班ID>
  &page.orders[0].asc=false
  &page.orders[0].field=courBeginTime
  &schoolOpenStatusFlag=false
```

响应顶层有 `status=200`、`dataOk=true`、`data.records[]`、`data.rowCount` 等。本次教学班 `8333` 的响应 `rowCount=39`；页面把 39 条录像按上课时间从早到晚编号为 01–39。

每条 record 中与下载相关的字段（示例）：

| 字段 | 含义/示例 |
| --- | --- |
| `id` | 录像/课程 ID，用作详情接口的 `courseId`（如 `137179`、`291838`） |
| `teclId` | 教学班 ID（示例 `8333`） |
| `subjName` | 课程名（示例“数学史”） |
| `courBeginTime` / `courEndTime` | 录像起止时间（字符串 `YYYY-MM-DD HH:MM:SS`） |
| `letiNumber`、`week`、`weekNumber` | 节次/周次等展示字段 |
| `vodDisplayStatus` | 点播展示状态（示例 39 条均为 `5`；前端代码把 `3/5/6` 视为可点播类） |

前端 `course_vod_urls_new` 的调用参数就是这里的 `id`（组件代码里通过 `Ee.value = Te.value[e].id` 进入详情）。注意：列表的 `id` 不是 `record.courseId`（后者在本次响应中是 `null`）。

分页：工具按 `rowCount` 继续请求，按 `id` 去重，最后按 `courBeginTime`、`id` 升序排列；`latest` 指排序后的最后一条。

### 3.2 录像详情与直链

```
GET /v1/course_vod_urls_new?courseId=<录像 id>
```

响应 `data` 内与播放相关的结构：

```json
{
  "id": 291838,
  "courName": "数学史",
  "courseVodViewList": [
    {"viewNum": 1, "url": "https://live.sjtu.edu.cn/...mp4?key=...", "vodTime": 2985, "message": "第三方资源"},
    {"viewNum": 5, "url": "https://live.sjtu.edu.cn/...mp4?key=...", "vodTime": 2985, "message": "第三方资源"}
  ]
}
```

`data` 里还有 `userIp` 等与下载无关的字段；工具不会打印或保存整个详情响应。`courseVodViewList[].url` 是带签名查询参数的直接 HTTP(S) 文件 URL；`vodTime` 是该视角的秒数；`message` 可能为 "第三方资源"。工具只接受 `http(s)` 开头的 URL，其他值不处理。

前端 kmedia 播放器使用的视角名称（`viewNum` → 名称）：

| viewNum | 名称 |
| --- | --- |
| 1 | 教师1 |
| 2 | 教师2 |
| 3 | 学生1 |
| 4 | 学生2 |
| 5 | PPT |
| 6 | 电子白板 |
| 7 | 合成通道 |

在页面播放时不同视角可能显示在不同播放区。详情 API 对同一节课返回多个独立 MP4；本工具把它们作为独立文件下载，不把两个画面合成一个视频。

### 3.3 内置 AI 语音转写（`transcript`）

播放页右侧标签有“节次 / 概要 / 语音 / 互动”，其中 **“语音”** 是平台自己的 AI 语音识别结果（页面上方标注“本字幕由 AI 生成，仅供参考”）。对应接口为：

```
POST /v1/course/ai/translate/detail
Content-Type: application/json;charset=utf-8

{"courseId": 137179, "useOriginal": false}
```

前端懒加载 chunk（`6092` / `4618` 旧版及播放页对应 chunk）中，语音面板通过模块 `96885` 的 `fe(courseId, !aiOptimizeFlag)` 调用这个接口（`fe` 即 `translate/detail`）。`useOriginal=false` 是优化后的转写，与 Edge “语音”标签显示的内容一致；`useOriginal=true` 返回未优化版本，两版的段数和个别文字会略有差别（示例 `137179`：`originalList` 分别为 1621 与 1656 条，`afterAssemblyList` 分别为 271 与 276 条）。

响应 `data` 的主要字段：

| 字段 | 含义 |
| --- | --- |
| `afterAssemblyList[]` | 聚合后的段落；每项有 `bg`（开始毫秒）、`ed`（结束毫秒）、`res`（源语言识别文本）以及 `en/es/fr/ra/ru/zh` 翻译字段 |
| `originalList[]` | 更细粒度的原始识别句段；字段同上，部分段带 `docId` |
| `beforeAssemblyList[]` | 聚合前的句段列表 |
| `sensitiveWords[]` | 服务端标出的敏感词；本工具导出时不保存 |

`transcript` 子命令的归一化规则：按 `afterAssemblyList` → `originalList` → `beforeAssemblyList` 的顺序取第一个包含有效文本的列表；每条保留 `start_ms`、`end_ms`、`text`（源语言 `res`），以及存在且非空的翻译字段 `translations`。默认发 `useOriginal=false`，`--original` 发 `true`。默认输出 `<out>/<课程名>/<stamp>_<courseId>_transcript.{txt,timed.txt,srt,json}`（原始版将后缀改为 `_transcript_original`），`--combine` 按选中顺序写 `<out>/all.txt`。

## 4. 实测结果

初始验证环境：2026-12-22，Windows，已登录的 Microsoft Edge 会话（仅读取当前页面对应的 `v.sjtu.edu.cn` sessionStorage），Python 3.11，`yt-dlp 2026.12.12`。初始阶段只发 Range 头部/读取首 1 MiB，未下载完整视频；随后用户明确授权做全量下载测试，结果见 4.1。

| 检查 | 结果 |
| --- | --- |
| 示例链接解密 | `teclId=8333&target=video` |
| 列表 API（带有效 JWT） | HTTP 200，`status=200`，`rowCount=39`，每条 `vodDisplayStatus=5`，无重复 `id` |
| 列表排序 | 升序第 1 条 `137179`（2026-09-16 17:55），第 39 条 `291838`（2026-12-16 19:45），与页面 01–39 顺序一致 |
| 详情 API（录像 291838） | `courseVodViewList` 有 2 个视角：1 教师1、5 PPT；`vodTime=2985` |
| 详情 URL 探测（291838，1=教师1） | `Range: bytes=0-0` → HTTP 206，`Content-Type: video/mp4`，`Accept-Ranges: bytes`，`Content-Range: bytes 0-0/800603522` |
| 详情 URL 探测（291838，5=PPT） | HTTP 206，`video/mp4`，`Content-Range: bytes 0-0/391362306` |
| 详情 URL 探测（137179，1=教师1） | HTTP 206，`video/mp4`，总长 886436796 字节 |
| 详情 URL 探测（137179，5=PPT） | HTTP 206，`video/mp4`，总长 458250528 字节 |
| yt-dlp 解析直链 | 通用 extractor 识别为 `ext=mp4`、`protocol=https`、单一 `mp4` format |
| yt-dlp 实下测试 | 对 137179 的教师1 直链只请求前 1 MiB（`Range: bytes=0-1048575`），产出 1,048,576 字节；文件头为 `ftyp isom`，前 1 MiB 内含 `moov` 盒 |
| 未带 JWT 的 API 探测 | HTTP 401，或 302 → `/jy-application-resourcemanage/auth/unauthorized` |

补充：2026-12-22 的示例页面上，最新一节课（录播 `291838`）的页面列表序号是 39；最早的 `137179` 是 01。工具编号采用这一时间升序。对 `291838` 的 CLI `--dry-run --view all` 显示了 763.5 MiB（教师1）和 373.2 MiB（PPT）两个独立输出。

### 4.1 39 个教师视角的全量并发测试

用户明确允许下载示例教学班中的 39 个视频作为测试，并允许保存到 F 盘。2026-12-23 00:08:05–00:27:49（Asia/Shanghai）执行：

```powershell
python sjtudlp.py download "<示例链接>" --pick all --view 1 --jobs 32 --out F:\sjtudlp-downloads
```

这里按页面列表的 39 条录像各下载 `viewNum=1`（教师1）主视角，不包含另外 39 个 PPT 视角。下载前把之前留在仓库 `downloads` 的 109,050,880 字节连续 `.part` 前缀复制到 F 盘同一目标路径，程序从 12.3% 处续传。结果：

| 检查 | 结果 |
| --- | --- |
| 进程退出 | 退出码 0；日志含 39 次“完成”、1 次“全部完成”和 0 次“[失败]” |
| 最终文件 | 39 个 `.mp4`，路径 `F:\sjtudlp-downloads\数学史\`；与重新请求 API 生成的 39 个预期文件名一一对应，无缺无多 |
| 总字节数 | 33,378,319,754 字节（31.09 GiB），39/39 与随后重新探测到的服务器 `Content-Range` 总长一致 |
| 残留临时文件 | 测试完成后 `.part`、`.part.state.json`、`.tmp` 均为 0 个 |
| MP4 结构 | 39/39 以 `ftyp` box 开头；39/39 找到 `moov`/`mvhd`，可解析时长；33 个文件的 `moov` 在尾部，6 个在头部 |
| 视频时长 | 从 `mvhd` 解析得 2980.8–3308.1 秒（约 49.7–55.1 分钟），与 39 条录像各节时长范围相符 |
| 耗时/平均吞吐 | 进程约 19 分 44 秒（含前 18 秒元数据/探测）；按 33,378,319,754 字节计约 26.9 MiB/s |
| 磁盘 | 下载前 F 盘 NTFS 可用约 470 GiB；完成后约 441 GiB 可用，无磁盘不足或写入失败 |

测试过程中发现并修复了两个只在全量并发时暴露的问题：

1. **Windows 预分配耗时**：第一版对每个 `.part` 直接 `truncate(800 MiB)`，在 NTFS 上同步填零，每个文件约需 10–30 秒，且由于 `prepare` 串行，开始下载 32 路前会先卡近 20 分钟。修复为 `FSCTL_SET_SPARSE` + 原生 `SetFilePointerEx/SetEndOfFile` 后，新 800 MiB `.part` 的创建/扩展约 0.016 秒、初始实际分配 0 字节；并发写入完成后才占盘。已下载的 109 MB 前缀与之前写入的状态不受影响并继续复用。
2. **详情 API 限流**：并发发 16 个详情请求时收到业务 `status=500：请求过于频繁，请稍后再试`。改为 3 路、0.12 秒起间隔的客户端节流并带指数退避；全量运行日志中没有失败分片。下载连接仍为 32 路 Range 并发，不受 API 节流影响。

### 4.2 内置 AI 转写的全量下载验证

2026-12-23 在 Edge 的“语音”标签确认平台自带转写后，用 `useOriginal=false` 对教学班 8333 的 39 条录像逐节调用 `POST /v1/course/ai/translate/detail`：

| 检查 | 结果 |
| --- | --- |
| 覆盖 | 39/39 条录像均返回非空转写；39 个原始 JSON、39 个纯文本、39 个时间文本、39 个 SRT |
| 聚合段落 | `afterAssemblyList` 合计 6,156 段 |
| 源语言文字量 | `res` 合计 434,522 字符（单节约 6,117–15,678 字符） |
| 时间范围 | 每节 `bg`/`ed` 为毫秒，段落递增；第一节优化版约 00:00:18–55:05（`bg=17690` 到 `ed=3305430`） |
| 接口验证 | `transcript` 子命令实网取回 `courseId=291838` 的优化版文本与预先下载的官方转写逐字节一致；`--original` 对 `137179` 取回 276 段原始版 |
| 额外字段 | 原始响应还包含 `en/es/fr/ra/ru/zh` 翻译和 `sensitiveWords`；CLI 的 JSON 仅保留时间、源语言与有效翻译，不保存敏感词列表 |

作为交叉检查，另外用本地开源 FunASR SenseVoiceSmall + FSMN-VAD（RTX 4060 Laptop 8GB，`funasr 1.4.30`）从已下载 MP4 的音轨做了独立转写：39/39、共 34.58 小时音频、8,185 句、435,556 字符，纯 GPU 识别共 961.4 秒（约 129.5 倍实时）。去掉标点空白后与平台转写的平均字符序列相似度约 0.876，说明两者内容大体一致但都存在同音字/专名误识，均只能作为 AI 参考稿。这两套转写保存在仓库外的 `F:\sjtudlp-transcripts\`，不包含在本仓库中。

## 5. 并发下载实现

`yt-dlp` 对单一 HTTP 文件仍是一条连接（`--concurrent-fragments` 只对 DASH/HLS 等分片格式有效），所以 0.2.0 起默认改用内置的 Range 并发下载器，`yt-dlp` 只作为服务器不支持 Range/不返回大小时的顺序回退。实现要点：

- **全局连接池**：`--jobs`（默认 32）是全部录像/视角共享的 Range 请求上限，不是每文件上限。所有文件的待下载分片按文件轮转（round-robin）进入同一个 `ThreadPoolExecutor`，因此多文件之间以及同一文件的分片之间都会并发。
- **分片**：`--chunk-mib`（默认 8 MiB）决定每个 Range 请求的字节数。先对直链发 `Range: bytes=0-0` 的探测，确认 HTTP 206/`video/mp4`，并记录总大小、ETag、Last-Modified；实际分片请求必须返回匹配起止位置的 206 和正确总长，逐块校验响应头。
- **可恢复状态**：每个文件写入 `<目标>.mp4.part`，旁边的 `<目标>.mp4.part.state.json` 记录 `size`、ETag、Last-Modified 和已完成字节区间（半开区间、合并后存放）。每完成一个分片先落盘该区间，因此中断、进程失败或个别分片重试耗尽后，下一次相同命令只补未完成区间。旧版 yt-dlp 留下的连续 `.part` 没有状态文件，也按“已完成的前缀”复用；若 `.part` 已经达到完整大小却没有可用状态，则要求显式 `--force`，避免把稀疏空洞误当完整文件。
- **落盘与 Windows 陷阱**：实测 Windows 上直接 `truncate(800 MiB)` 即使设置了稀疏标志仍会同步填零，耗时约 10–30 秒/文件，39 个文件仅预处理就会卡近 20 分钟。改为对 NTFS 设置 `FSCTL_SET_SPARSE` 后用原生 `SetFilePointerEx + SetEndOfFile` 扩展，800 MiB 仅约 0.016 秒，磁盘分配为 0；写入完成的区间才实际占盘。所有分片写完后 `fsync` 并用 `os.replace` 原子地重命名为最终 `.mp4`，删除状态文件。
- **重试与刷新**：单个分片在连接异常、HTTP 429/5xx 下按指数退避重试（默认 8 次上限）；若中途发现直链返回 401/403/410，带锁的刷新逻辑会只调用一次详情 API，让并发工作线程共享新直链并继续从断点写入。完成后核对文件总大小与服务器值。
- **API 限流**：实测同时发 16 个 `course_vod_urls_new` 详情请求会触发业务 `status=500：请求过于频繁，请稍后再试`。`ResourceClient` 因此用线程本地 `requests.Session`、最多 3 路并发、最小 0.12 秒请求间隔，并对 429/5xx/限流提示做 1、2、4…秒退避重试（最多 6 次）。这只约束小型元数据请求，不影响 Range 下载连接池。
- **隐私**：传给下载器的签名 URL 不写入状态文件、不当日志输出；异常信息先把带 `key` 的查询值和 JWT 替换为 `<redacted>`。已存在且大小一致的最终文件跳过；`--force` 会重置进度，旧最终文件在新下载完成前保持不动。
- **逐视角/重试回退**：服务器不支持 Range 或没给大小时回退 `download_via_ytdlp` 单连接顺序下载。当前实测的 `live.sjtu.edu.cn` MP4 直链均支持 Range，走的是并发路径。

## 6. 与已有开源项目的关系

调研时参考了以下项目（均为第三方项目，引用仅作来源说明）：

- [Okabe-Rintarou-0/SJTU-Canvas-Helper](https://github.com/Okabe-Rintarou-0/SJTU-Canvas-Helper)（MIT）：Rust/Tauri GUI。它的 `src-tauri/src/client/video.rs` 也使用 `v1/subject_vod_list_new`、`v1/course_vod_urls_new` 和 `courseVodViewList[].url`，并用要求的 Referer 访问 `live.sjtu.edu.cn`。它额外处理 Canvas 登录、LTI 启动、旧版接口、直播、多线程 Range 下载、字幕/PPT 等。
- [sugarfolds/lecture-notes-pipeline](https://github.com/sugarfolds/lecture-notes-pipeline)（MIT）：其 `download_canvas_videos.py` 面向另一条 Canvas 内嵌视频链路（`jy-application-canvas-sjtu` 的 `directOnDemandPlay/...`），使用 Canvas token 做 LTI 换取视频 token；这说明 SJTU 存在不同视频系统，不能假设本仓库的资源管理接口适用于所有 Canvas 上看到的视频。
- [Aspirin0000/sjtu-canvas-assistant](https://github.com/Aspirin0000/sjtu-canvas-assistant)（MIT）：其 `video_client.py` 通过 Canvas API 的 `sessionless_launch` 生成 LTI 启动，再换视频 token，调用同为 `directOnDemandPlay` 的接口；与本示例的 `resourcemanage/play-center` 入口不同。

本仓库的定位是：针对你已经拿到的 `v.sjtu.edu.cn` 资源管理 `play-center`/`play-video` 链接，做一个可读、最小化的 Python 复现和验证。若你只有 `oc.sjtu.edu.cn` 课程页而没有现成播放页链接，或需要直播/字幕/PPT 抓图，直接使用功能更完整的 SJTU-Canvas-Helper 更省事。

## 7. 安全与使用边界

- 只使用自己的账号和已有访问权限；不尝试绕过登录、验证码、访问控制或下载权限。
- JWT 是 bearer 凭据：不要发到聊天、issue、截图里；项目默认忽略 `.sjtudlp/`，也不会把 token 写进下载文件或日志。
- 录播直链中的 `key` 是带时效的签名（当前响应长度为 47 的查询值），同样按凭据对待：不要提交、分享或长期缓存。需要再次下载时重新运行工具获取新直链。
- 经用户明确授权后，2026-12-23 做了一次全量测试：把教学班 8333 的 39 条教师视角（`viewNum=1`）下载到 `F:\sjtudlp-downloads`；过程只调用必要的只读 API 和 Range 下载。测试结果见 4.1。
- 不要公开传播课程录像；学校政策或课程许可可能另有要求。

## 8. 限制与后续可能变化

- **登录态必须有效**：JWT 会过期，且可能需要和浏览器会话上下文匹配；工具只支持从环境变量/文件接收 JWT，不自动读取浏览器存储，不处理扫码登录。
- **仅覆盖已实测的资源管理点播路径**：`v.sjtu.edu.cn/jy-application-resourcemanage` 的录播。直播走 `v1/vod_live`、`v1/course_vod_videoinfos` 等另一组接口（可在上游 helper 中看到），本仓库未实现也未实测。
- **Canvas 集成入口**：页面代码/上游项目显示 Canvas LTI 启动后会通过 `/lms/launch-context` 等把 Canvas 课程映射到教学班 ID；本次只从分享链接解出 `teclId`，未实现这条自动发现链路。
- **播放类型**：本次两个样本的详情接口均返回 `https://live.sjtu.edu.cn/...mp4?key=...`，但若 SJTU 以后切到 HLS/DASH 或改变字段名，当前逻辑会需要更新；届时可考虑 ffmpeg，并查看前端 bundle / 上游项目的新实现。
- **内置 AI 转写**：接口/字段或 `useOriginal` 行为可能变化；转写本身是 AI 生成、未经人工校对，且并非每节课都一定有可用结果。`transcript` 在没有文本时会报错并继续处理其他选中项。
- 前端 bundle 的文件 hash（如 `index.66e600fd.js`、`1154.e826378b.js`）可能随发布变化；找模块时可先看入口 HTML 中引用的新文件名，再按代码片段搜索。

## 9. 复现调研的方法（不依赖本仓库脚本）

1. 在已登录且能播放的浏览器地址栏打开示例链接。
2. 开发者工具 Network 过滤 `subject_vod_list_new` 和 `course_vod_urls_new`，分别查看请求头/参数/响应。列表里的 `id` 填到详情的 `courseId`。
3. 复制详情响应 `courseVodViewList[0].url`，在 Network 或命令行只发 `Range: bytes=0-0`，观察 206、`video/mp4`、`Content-Range`。
4. 用 `yt-dlp "<该直链>" -o "test.%(ext)s"` 下载；若只想小流量验证，可在 yt-dlp 的请求头里加 `Range: bytes=0-1048575`（本次用 Python API 的 `http_headers` 测过），或直接使用本仓库 `--dry-run`。要复现并发方案，直接用本仓库的 `download` 子命令即可。
5. 要确认内置转写，在播放页点击右侧“语音”标签，在 Network 里过滤 `translate/detail`，查看 POST 请求体 `{"courseId": <录像ID>, "useOriginal": false}` 和响应中的 `afterAssemblyList[].res` / `bg` / `ed`。也可以直接运行本仓库的 `transcript` 子命令导出为文本和 SRT。
