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
        │  HTTP Range 探测 / yt-dlp 直接 HTTP 下载
        ▼
MP4 文件
```

对本示例而言，详情接口直接返回的是 MP4 文件 URL（不是 m3u8、不是 DASH 清单，也没有看到 DRM 或分片密钥流程）。因此不需要为这条链路使用浏览器的媒体嗅探、kmedia 私有播放器或复杂解密；`yt-dlp` 的通用 HTTP 下载器即可处理。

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

下面的路径都相对于 `https://v.sjtu.edu.cn/jy-application-resourcemanage`，均为带登录态的只读 `GET`。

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

## 4. 实测结果

验证环境：2026-12-22，Windows，已登录的 Microsoft Edge 会话（仅读取当前页面对应的 `v.sjtu.edu.cn` sessionStorage），Python 3.11，`yt-dlp 2026.12.12`。所有带鉴权的调用只读；直链只读取了 Range 头部/首 1 MiB，**没有下载完整视频**。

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

## 5. 下载实现选择

经验上这个直链可以：

- 直接用 `requests`/`curl` 加 `Range` 下载或分段；
- 或交给 `yt-dlp` 的 generic HTTP 下载器，利用其断点续传、重试和进度显示。

本仓库采用后者，因为当前 URL 是单一 MP4，`yt-dlp` 无需 ffmpeg 即可直接下载，并且能复用成熟的重试/续传/大小检查。实际实现里：

- 下载请求带正常 `Referer` 和浏览器式 `User-Agent`（CDN 在当前实测中接受）。
- 每次运行都重新调用详情 API，不缓存带 `key` 的直链。
- 先发 `Range: bytes=0-0` 的探测请求，确认 HTTP 206/`video/mp4` 并拿到总字节数；不读取响应体。
- 传给 `yt-dlp` 的 URL 不当日志输出；错误信息会先把带 `key` 的查询值和 JWT 替换成 `<redacted>`。
- 下载结束后比对文件大小与探测到的总字节数；已存在且大小一致的文件跳过，大小不一致时不擅自覆盖，需用户显式 `--force`。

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
- 实测只做了只读 API 查询、Range 探测和 yt-dlp 的 1 MiB 部分下载；没有完整下载任何视频。
- 不要公开传播课程录像；学校政策或课程许可可能另有要求。

## 8. 限制与后续可能变化

- **登录态必须有效**：JWT 会过期，且可能需要和浏览器会话上下文匹配；工具只支持从环境变量/文件接收 JWT，不自动读取浏览器存储，不处理扫码登录。
- **仅覆盖已实测的资源管理点播路径**：`v.sjtu.edu.cn/jy-application-resourcemanage` 的录播。直播走 `v1/vod_live`、`v1/course_vod_videoinfos` 等另一组接口（可在上游 helper 中看到），本仓库未实现也未实测。
- **Canvas 集成入口**：页面代码/上游项目显示 Canvas LTI 启动后会通过 `/lms/launch-context` 等把 Canvas 课程映射到教学班 ID；本次只从分享链接解出 `teclId`，未实现这条自动发现链路。
- **播放类型**：本次两个样本的详情接口均返回 `https://live.sjtu.edu.cn/...mp4?key=...`，但若 SJTU 以后切到 HLS/DASH 或改变字段名，当前逻辑会需要更新；届时可考虑 ffmpeg，并查看前端 bundle / 上游项目的新实现。
- 前端 bundle 的文件 hash（如 `index.66e600fd.js`、`1154.e826378b.js`）可能随发布变化；找模块时可先看入口 HTML 中引用的新文件名，再按代码片段搜索。

## 9. 复现调研的方法（不依赖本仓库脚本）

1. 在已登录且能播放的浏览器地址栏打开示例链接。
2. 开发者工具 Network 过滤 `subject_vod_list_new` 和 `course_vod_urls_new`，分别查看请求头/参数/响应。列表里的 `id` 填到详情的 `courseId`。
3. 复制详情响应 `courseVodViewList[0].url`，在 Network 或命令行只发 `Range: bytes=0-0`，观察 206、`video/mp4`、`Content-Range`。
4. 用 `yt-dlp "<该直链>" -o "test.%(ext)s"` 下载；若只想小流量验证，可在 yt-dlp 的请求头里加 `Range: bytes=0-1048575`（本次用 Python API 的 `http_headers` 测过），或直接使用本仓库 `--dry-run`。
