#!/usr/bin/env python3
"""Download authorized SJTU classroom recordings from play-center links.

The tool uses the same read-only web APIs as the SJTU resource-management
frontend and delegates the actual transfer to yt-dlp.  It never stores the
account JWT or the signed media URLs in the repository.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import requests


__version__ = "0.1.0"

API_BASE = "https://v.sjtu.edu.cn/jy-application-resourcemanage"
UI_URL = "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)
JWT_ENV = "SJTU_JWT"
DEFAULT_JWT_FILE = Path(".sjtudlp") / "jwt.txt"
DEFAULT_OUT_DIR = Path("downloads")

# These values are embedded in the public play-center frontend bundle.  They
# protect the route query from shoulder-surfing, not the video or the account.
QUERY_AES_KEY = b"jy-resource-qry1"
QUERY_AES_IV = b"jy-query-iv-0001"
ENCRYPTED_QUERY_PREFIX = "__encrypted_query__:"

# View names shown by the play-center page.
VIEW_LABELS = {
    1: "教师1",
    2: "教师2",
    3: "学生1",
    4: "学生2",
    5: "PPT",
    6: "电子白板",
    7: "合成通道",
}

# Status values the frontend treats as an invalid/rejected token.
AUTH_FAILURE_STATUS = {401, 403, 10013, 10014, 10015, 203100, 203103}
PAGE_SIZE = 1000
MAX_PAGES = 1000


class SjtuError(Exception):
    """An error that can be shown to the user without a traceback."""


class AuthError(SjtuError):
    """The supplied JWT is missing, expired, or was rejected."""


class LinkError(SjtuError):
    """The supplied play-center link could not be decoded."""


class DownloadError(SjtuError):
    """A stream could not be probed or downloaded."""


@dataclass(frozen=True)
class ShareTarget:
    tecl_id: int
    course_id: int | None = None


@dataclass(frozen=True)
class StreamProbe:
    status: int
    content_type: str
    size: int | None
    accepts_ranges: bool


def _to_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def decrypt_query_blob(blob: str) -> str:
    """Decode a URL-escaped encrypted route query into ``key=value&...``."""

    try:
        from Crypto.Cipher import AES
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise SjtuError(
            "缺少 pycryptodome，无法解析加密链接。请先运行 "
            "`python -m pip install -r requirements.txt`。"
        ) from exc

    raw = unquote(blob.strip())
    if not raw:
        raise LinkError("链接中没有可解析的查询参数。")
    try:
        ciphertext = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise LinkError("这个链接的加密查询参数不是有效的 Base64。") from exc
    if not ciphertext or len(ciphertext) % AES.block_size:
        raise LinkError("这个链接的加密查询参数长度不正确。")

    try:
        padded = AES.new(QUERY_AES_KEY, AES.MODE_CBC, QUERY_AES_IV).decrypt(ciphertext)
    except ValueError as exc:
        raise LinkError("无法解密这个链接的查询参数。") from exc
    pad = padded[-1]
    if pad < 1 or pad > AES.block_size or padded[-pad:] != bytes([pad]) * pad:
        raise LinkError("这个链接的查询参数解密失败，链接可能不完整或被改动。")
    try:
        plaintext = padded[:-pad].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LinkError("这个链接的查询参数不是有效的文本。") from exc
    if not plaintext.startswith(ENCRYPTED_QUERY_PREFIX):
        raise LinkError("这个链接不是已知的 SJTU play-center 加密链接。")
    return plaintext[len(ENCRYPTED_QUERY_PREFIX) :]


def parse_share_target(value: str) -> ShareTarget:
    """Accept a classroom ID or a v.sjtu.edu.cn play-center/play-video link."""

    text = value.strip()
    if not text:
        raise LinkError("请输入视频页面链接或教学班数字 ID。")
    if text.isdigit():
        tecl_id = int(text)
        if tecl_id <= 0:
            raise LinkError("教学班 ID 必须是正整数。")
        return ShareTarget(tecl_id=tecl_id)

    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https"):
        raise LinkError("请输入完整的 http(s) 链接，或直接输入教学班数字 ID。")
    host = (parsed.hostname or "").lower()
    if host != "v.sjtu.edu.cn":
        raise LinkError(
            "只支持 v.sjtu.edu.cn 的 play-center/play-video 页面链接；"
            "当前链接的域名不是 v.sjtu.edu.cn。"
        )

    route = parsed.fragment or parsed.path
    if "?" not in route:
        raise LinkError(
            "链接里没有找到路由查询参数。请使用带有 #/play-center?... 的完整链接，"
            "或者直接提供教学班数字 ID。"
        )
    _, raw_query = route.split("?", 1)
    params = dict(parse_qsl(raw_query, keep_blank_values=True))
    if "teclId" not in params:
        decrypted = decrypt_query_blob(raw_query)
        params = dict(parse_qsl(decrypted, keep_blank_values=True))

    tecl_id = _to_int(params.get("teclId"))
    if tecl_id is None or tecl_id <= 0:
        raise LinkError("链接里没有有效的 teclId；它可能不是课堂录像页面。")
    course_id = _to_int(params.get("courseId"))
    if course_id is not None and course_id <= 0:
        course_id = None
    return ShareTarget(tecl_id=tecl_id, course_id=course_id)


def redact_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Remove credentials and signed-URL query values from a log message."""

    cleaned = str(text)
    for secret in sorted((s for s in extra_secrets if s), key=len, reverse=True):
        if len(secret) >= 6:
            cleaned = cleaned.replace(secret, "<redacted>")
    cleaned = re.sub(
        r"([?&](?:key|token|access_token|jwt[_-]?token|signature|sig|"
        r"auth_key|auth|expires|policy|ossaccesskeyid)=)[^&\s\"'<>]+",
        r"\1<redacted>",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
        "<redacted-jwt>",
        cleaned,
    )
    return cleaned


def load_jwt(jwt_file: str | os.PathLike[str] | None = None) -> str:
    """Read the token from SJTU_JWT, falling back to an ignored local file."""

    from_env = os.environ.get(JWT_ENV, "").strip()
    if from_env:
        return from_env

    path = Path(jwt_file) if jwt_file is not None else DEFAULT_JWT_FILE
    try:
        token = path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        token = ""
    except OSError as exc:
        raise AuthError(f"无法读取 JWT 文件 {path}：{exc.strerror or exc}") from exc
    if token:
        return token

    raise AuthError(
        f"没有找到视频 JWT。请按 README 在已登录的网页中取得 JWT，然后设置 "
        f"环境变量 {JWT_ENV}，或写入 {DEFAULT_JWT_FILE}（该路径已被 .gitignore 忽略）。"
    )


def validate_jwt(token: str) -> int | None:
    """Check the basic JWT shape/expiry without logging or transmitting it."""

    parts = token.split(".")
    if len(parts) != 3:
        raise AuthError("JWT 格式不正确。请重新从已登录的 play-center 页面复制。")
    try:
        payload_part = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_part))
    except (ValueError, binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthError("JWT 内容无法解析。请重新从已登录的 play-center 页面复制。") from exc
    if not isinstance(payload, dict):
        raise AuthError("JWT 内容格式不正确。")
    exp = _to_int(payload.get("exp"))
    if exp is not None and exp <= int(time.time()) + 30:
        raise AuthError(
            "JWT 已过期。请在浏览器中刷新或重新打开课堂录像页面，再复制新的 JWT。"
        )
    return exp


class ResourceClient:
    """Read-only client for the endpoints used by the play-center frontend."""

    def __init__(self, jwt: str, *, timeout: float = 30.0) -> None:
        self.jwt = jwt
        self.timeout = timeout
        self.session = requests.Session()

    def get_json(
        self, path: str, params: list[tuple[str, str]] | dict[str, str]
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": UI_URL,
            "User-Agent": USER_AGENT,
            "jwt-token": self.jwt,
        }
        try:
            response = self.session.get(
                API_BASE + path,
                params=params,
                headers=headers,
                timeout=self.timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise SjtuError(
                "连接交大视频服务失败。请检查网络或代理设置后重试。"
            ) from exc

        if response.status_code in (401, 403) or 300 <= response.status_code < 400:
            raise AuthError(
                f"视频服务拒绝了当前登录态（HTTP {response.status_code}）。"
                "请在浏览器中重新打开录像页面并更新 JWT。"
            )
        if response.status_code >= 400:
            raise SjtuError(f"视频服务返回 HTTP {response.status_code}。")
        try:
            payload = response.json()
        except ValueError as exc:
            raise AuthError(
                "视频服务返回的不是 JSON，登录态可能已失效或请求被重定向。"
                "请在浏览器中重新打开录像页面并更新 JWT。"
            ) from exc
        if not isinstance(payload, dict):
            raise SjtuError("视频服务返回了无法识别的数据。")

        status = _to_int(payload.get("status"))
        if status in AUTH_FAILURE_STATUS:
            raise AuthError(
                "视频 JWT 已被拒绝或已过期。请在浏览器中刷新录像页面，"
                "重新取得 JWT 后再试。"
            )
        if status != 200:
            message = payload.get("message") or payload.get("msg") or payload.get("desc")
            message = redact_text(str(message or "未知错误"))[:200]
            raise SjtuError(f"视频服务返回 status={status}：{message}")
        return payload

    def list_recordings(self, tecl_id: int) -> list[dict[str, Any]]:
        """Fetch every VOD record for a teaching class and sort oldest first."""

        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page_index in range(1, MAX_PAGES + 1):
            payload = self.get_json(
                "/v1/subject_vod_list_new",
                [
                    ("page.pageIndex", str(page_index)),
                    ("page.pageSize", str(PAGE_SIZE)),
                    ("teclIds", str(tecl_id)),
                    ("page.orders[0].asc", "false"),
                    ("page.orders[0].field", "courBeginTime"),
                    ("schoolOpenStatusFlag", "false"),
                ],
            )
            data = payload.get("data")
            if not isinstance(data, dict):
                raise SjtuError("录像列表响应缺少 data。视频服务接口可能已变更。")
            batch = data.get("records")
            if batch is None:
                batch = []
            if not isinstance(batch, list):
                raise SjtuError("录像列表响应格式不正确。")

            before = len(records)
            for record in batch:
                if not isinstance(record, dict) or record.get("id") is None:
                    continue
                key = str(record.get("id"))
                if key not in seen:
                    seen.add(key)
                    records.append(record)

            row_count = _to_int(data.get("rowCount"))
            if not batch:
                break
            if row_count is not None:
                if len(records) >= row_count:
                    break
            elif len(batch) < PAGE_SIZE:
                break
            if len(records) == before:
                break

        records.sort(key=_recording_sort_key)
        return records

    def fetch_views(self, course_id: int | str) -> list[dict[str, Any]]:
        """Return playable views (each has a signed, short-lived MP4 URL)."""

        payload = self.get_json(
            "/v1/course_vod_urls_new", [("courseId", str(course_id))]
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise SjtuError("录像详情响应缺少 data。该录像可能暂不可播放。")
        raw_views = data.get("courseVodViewList")
        if raw_views is None:
            raw_views = []
        if not isinstance(raw_views, list):
            raise SjtuError("录像详情中的 courseVodViewList 格式不正确。")

        views: list[dict[str, Any]] = []
        for item in raw_views:
            if not isinstance(item, dict):
                continue
            view_num = _to_int(item.get("viewNum"))
            url = item.get("url")
            if view_num is None or view_num <= 0:
                continue
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            views.append(
                {
                    "viewNum": view_num,
                    "url": url,
                    "vodTime": _to_int(item.get("vodTime")),
                    "message": item.get("message"),
                }
            )
        views.sort(key=lambda view: view["viewNum"])
        return views


def _recording_sort_key(record: dict[str, Any]) -> tuple[str, int]:
    start = str(record.get("courBeginTime") or "")
    course_id = _to_int(record.get("id")) or 0
    return start, course_id


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def recording_duration(record: dict[str, Any]) -> int | None:
    start = _parse_datetime(record.get("courBeginTime"))
    end = _parse_datetime(record.get("courEndTime"))
    if start is None or end is None:
        return None
    try:
        seconds = int((end - start).total_seconds())
    except TypeError:
        return None
    return seconds if seconds > 0 else None


def format_duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def public_recording(record: dict[str, Any], pick: int) -> dict[str, Any]:
    """A deliberately small, shareable view of a record (no URLs or user data)."""

    return {
        "pick": pick,
        "courseId": _to_int(record.get("id")),
        "subject": record.get("subjName") or record.get("courName") or "",
        "start": record.get("courBeginTime"),
        "end": record.get("courEndTime"),
        "durationSeconds": recording_duration(record),
        "vodDisplayStatus": _to_int(record.get("vodDisplayStatus")),
    }


def parse_pick_spec(spec: str, count: int) -> list[int]:
    """Turn ``latest``, ``all``, ``1,3-5`` into sorted 1-based UI indices."""

    if count <= 0:
        return []
    text = spec.strip().lower()
    if not text:
        raise SjtuError("--pick 不能为空。请指定序号，例如 1、3-5、latest 或 all。")
    if text == "all":
        return list(range(1, count + 1))

    picks: set[int] = set()
    for token in re.split(r"[,\s，]+", text):
        if not token:
            continue
        if token == "latest":
            picks.add(count)
            continue
        match = re.fullmatch(r"(\d+)-(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                raise SjtuError(f"序号区间 {token} 的起点大于终点。")
            if start < 1 or end > count:
                raise SjtuError(f"序号区间 {token} 超出范围；当前共有 {count} 条录像。")
            picks.update(range(start, end + 1))
            continue
        if re.fullmatch(r"\d+", token):
            pick = int(token)
            if pick < 1 or pick > count:
                raise SjtuError(f"序号 {pick} 超出范围；当前共有 {count} 条录像。")
            picks.add(pick)
            continue
        raise SjtuError(
            f"无法识别 --pick 项 {token!r}。可用：1、3-5、1,4,7、latest、all。"
        )
    if not picks:
        raise SjtuError("--pick 没有指定任何录像。")
    return sorted(picks)


def parse_view_spec(spec: str) -> list[int] | None:
    """Return sorted positive view numbers, or None for all views."""

    text = spec.strip().lower()
    if text == "all":
        return None
    views: set[int] = set()
    for token in re.split(r"[,\s，]+", text):
        if not token:
            continue
        if not re.fullmatch(r"\d+", token):
            raise SjtuError(
                f"无法识别 --view 项 {token!r}。请使用视角编号（如 1 或 1,5）或 all。"
            )
        view_num = int(token)
        if view_num <= 0:
            raise SjtuError("视角编号必须是正整数。")
        views.add(view_num)
    if not views:
        raise SjtuError("--view 不能为空。")
    return sorted(views)


def view_label(view_num: int) -> str:
    return VIEW_LABELS.get(view_num, f"视角{view_num}")


def safe_filename(text: str, *, max_length: int = 80) -> str:
    """Make a readable, Windows-safe filename component."""

    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f%]', "_", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    reserved = {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if cleaned.split(".", 1)[0].upper() in reserved:
        cleaned = "_" + cleaned
    cleaned = cleaned[:max_length].rstrip(" .")
    return cleaned or "未命名"


def build_output_path(
    out_dir: Path, record: dict[str, Any], view_num: int
) -> Path:
    subject_raw = record.get("subjName") or record.get("courName") or "SJTU课程"
    subject = safe_filename(str(subject_raw), max_length=60)
    course_id = _to_int(record.get("id")) or 0
    start = _parse_datetime(record.get("courBeginTime"))
    stamp = start.strftime("%Y-%m-%d_%H%M") if start else "unknown-time"
    label = safe_filename(view_label(view_num), max_length=24)
    filename = f"{stamp}_{course_id}_view{view_num}_{label}.mp4"
    return Path(out_dir) / subject / filename


def human_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "未知大小"
    value = float(max(0, num_bytes))
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(num_bytes)} B"


def probe_stream(url: str, *, timeout: float = 30.0) -> StreamProbe:
    """Check a signed stream with a one-byte Range request; never read it all."""

    headers = {
        "Referer": UI_URL,
        "User-Agent": USER_AGENT,
        "Range": "bytes=0-0",
        "Accept-Encoding": "identity",
    }
    try:
        with requests.get(
            url, headers=headers, timeout=timeout, stream=True, allow_redirects=True
        ) as response:
            status = response.status_code
            if status in (401, 403, 410):
                raise DownloadError(
                    f"视频直链被拒绝（HTTP {status}），它可能已过期。请重新运行命令，"
                    "程序会获取新的直链。"
                )
            if status not in (200, 206):
                raise DownloadError(f"检查视频直链失败（HTTP {status}）。")

            content_type = (response.headers.get("content-type") or "").split(";", 1)[
                0
            ].strip().lower()
            if content_type.startswith(("text/", "application/json")):
                raise DownloadError(
                    f"视频直链返回了 {content_type or '文本'} 而不是视频；"
                    "直链可能已过期或触发了访问限制。"
                )

            accept_ranges = "bytes" in (
                response.headers.get("accept-ranges") or ""
            ).lower()
            size: int | None = None
            content_range = response.headers.get("content-range") or ""
            range_match = re.match(r"bytes\s+\d+-\d+/(\d+)\s*$", content_range)
            if status == 206 and range_match:
                size = int(range_match.group(1))
                accept_ranges = True
            else:
                length = _to_int(response.headers.get("content-length"))
                if length is not None and length >= 0:
                    size = length
            return StreamProbe(
                status=status,
                content_type=content_type or "未知",
                size=size,
                accepts_ranges=accept_ranges,
            )
    except requests.RequestException as exc:
        raise DownloadError("检查视频直链时网络出错。") from exc


class _YdlLogger:
    """Keep yt-dlp output quiet and avoid echoing signed URLs or JWTs."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self.secrets = secrets
        self.errors: list[str] = []

    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        self.errors.append(redact_text(message, self.secrets))


def _make_progress_hook(expected_size: int | None):
    state = {"bucket": -1}

    def report(downloaded: int, total: int | None) -> None:
        if not total or total <= 0:
            return
        percent = max(0, min(100, int(downloaded * 100 / total)))
        bucket = percent // 10
        if bucket > state["bucket"]:
            state["bucket"] = bucket
            print(
                f"  下载 {percent:3d}%  {human_size(downloaded)} / {human_size(total)}",
                file=sys.stderr,
                flush=True,
            )

    def hook(data: dict[str, Any]) -> None:
        if data.get("status") != "downloading":
            return
        downloaded = _to_int(data.get("downloaded_bytes")) or 0
        total = (
            _to_int(data.get("total_bytes"))
            or _to_int(data.get("total_bytes_estimate"))
            or expected_size
        )
        report(downloaded, total)

    return hook


def download_via_ytdlp(
    url: str, target: Path, expected_size: int | None, *, force: bool = False
) -> None:
    """Download one direct MP4 with yt-dlp's resumable HTTP downloader."""

    try:
        import yt_dlp
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise SjtuError(
            "缺少 yt-dlp。请先运行 `python -m pip install -r requirements.txt`。"
        ) from exc

    target = Path(target)
    if target.exists() and not force:
        actual = target.stat().st_size
        if expected_size is not None and actual != expected_size:
            raise DownloadError(
                f"目标文件已存在但大小不符（本地 {human_size(actual)}，"
                f"服务器 {human_size(expected_size)}），没有覆盖它。"
                "确认文件无误后，可加 --force 重新下载。"
            )
        print(f"已存在，跳过：{target}")
        return
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)

    logger = _YdlLogger((url,))
    options = {
        # The exact target contains no yt-dlp fields, but % is escaped so a
        # literal percent sign in a directory can never become a template.
        "outtmpl": str(target.resolve()).replace("%", "%%"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": logger,
        "overwrites": force,
        "continuedl": True,
        "retries": 10,
        "fragment_retries": 10,
        "socket_timeout": 30,
        "http_headers": {"Referer": UI_URL, "User-Agent": USER_AGENT},
        "progress_hooks": [_make_progress_hook(expected_size)],
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            result = ydl.download([url])
    except Exception as exc:
        detail = redact_text(str(exc), (url,))
        raise DownloadError(f"yt-dlp 下载失败：{detail}") from exc

    if result != 0 or not target.is_file():
        detail = logger.errors[-1] if logger.errors else "yt-dlp 没有生成目标文件"
        raise DownloadError(f"yt-dlp 下载未完成：{detail}")
    actual = target.stat().st_size
    if actual == 0:
        raise DownloadError("下载得到的文件为空。")
    if expected_size is not None and actual != expected_size:
        raise DownloadError(
            f"下载文件大小不符：本地 {human_size(actual)}，服务器 {human_size(expected_size)}。"
            "可重新运行同一命令以续传。"
        )
    print(f"完成：{target}（{human_size(actual)}）")


def _display_width(text: str) -> int:
    return sum(
        2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text
    )


def _ljust(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def print_listing(tecl_id: int, records: list[dict[str, Any]]) -> None:
    if not records:
        print(f"教学班 {tecl_id}：没有找到可点播的课堂录像。")
        return

    rows: list[list[str]] = []
    width = _display_width("课程")
    for pick, record in enumerate(records, start=1):
        subject = str(record.get("subjName") or record.get("courName") or "")
        width = max(width, _display_width(subject))
        start = str(record.get("courBeginTime") or "")
        rows.append(
            [
                str(pick),
                str(record.get("id") or ""),
                start[:16] if start else "-",
                format_duration(recording_duration(record)),
                subject,
            ]
        )

    print(f"教学班 {tecl_id}：共 {len(records)} 条录像（按上课时间升序）")
    print(
        "  #  "
        + _ljust("courseId", 8)
        + "  "
        + _ljust("开始时间", 16)
        + "  "
        + _ljust("时长", 8)
        + "  "
        + _ljust("课程", width)
    )
    for pick, course_id, start, duration, subject in rows:
        print(
            f"{pick:>3}  {_ljust(course_id, 8)}  {_ljust(start, 16)}  "
            f"{_ljust(duration, 8)}  {subject}"
        )
    print()
    print(
        "视角（--view）：1=教师1  2=教师2  3=学生1  4=学生2  "
        "5=PPT  6=电子白板  7=合成通道"
    )
    print("示例：python sjtudlp.py download <链接或教学班ID> --pick latest --view 1")


def _handle_download(args: argparse.Namespace, client: ResourceClient) -> int:
    share = parse_share_target(args.target)
    records = client.list_recordings(share.tecl_id)
    if not records:
        raise SjtuError(f"教学班 {share.tecl_id} 没有找到可点播的录像。")
    picks = parse_pick_spec(args.pick, len(records))
    requested_views = parse_view_spec(args.view)

    failures = 0
    for pick in picks:
        record = records[pick - 1]
        course_id = _to_int(record.get("id"))
        subject = str(record.get("subjName") or record.get("courName") or "")
        start = str(record.get("courBeginTime") or "")
        tag = f"#{pick} courseId={course_id}"
        try:
            available = client.fetch_views(course_id or "")
        except SjtuError as exc:
            print(f"[失败] {tag}：{exc}", file=sys.stderr)
            failures += 1
            continue

        by_view = {view["viewNum"]: view for view in available}
        if requested_views is None:
            selected = list(available)
        else:
            missing = [num for num in requested_views if num not in by_view]
            if missing:
                available_text = ", ".join(str(num) for num in sorted(by_view)) or "无"
                print(
                    f"[失败] {tag}：没有视角 {missing}；这条录像可用视角：{available_text}。",
                    file=sys.stderr,
                )
                failures += len(missing)
            selected = [by_view[num] for num in requested_views if num in by_view]
        if not selected:
            continue

        for view in selected:
            view_num = view["viewNum"]
            label = f"视角{view_num}/{view_label(view_num)}"
            try:
                probe = probe_stream(view["url"])
                target = build_output_path(args.out, record, view_num)
                print(
                    f"[{tag}] {subject} {start} · {label} · {human_size(probe.size)}"
                )
                if not probe.accepts_ranges:
                    print(
                        "  提示：服务器没有确认支持 Range；可以下载，但断点续传可能不可用。",
                        file=sys.stderr,
                    )
                if args.dry_run:
                    print(
                        f"  dry-run：将保存到 {target}；"
                        f"HTTP {probe.status}，{probe.content_type}，"
                        f"Range={'支持' if probe.accepts_ranges else '未知'}。"
                    )
                    continue
                download_via_ytdlp(
                    view["url"], target, probe.size, force=args.force
                )
            except SjtuError as exc:
                print(f"[失败] {tag} {label}：{exc}", file=sys.stderr)
                failures += 1

    if failures:
        print(f"本次有 {failures} 项失败。", file=sys.stderr)
        return 1
    print("全部完成。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sjtudlp.py",
        description=(
            "下载你有权访问的 SJTU v.sjtu.edu.cn 课堂录像。"
            "凭据从环境变量 SJTU_JWT 或 .sjtudlp/jwt.txt 读取。"
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser(
        "list", help="列出教学班可点播的课堂录像"
    )
    list_parser.add_argument(
        "target", help="play-center/play-video 链接，或教学班数字 ID（例如 8333）"
    )
    list_parser.add_argument("--json", action="store_true", help="输出不含直链的 JSON")
    list_parser.add_argument(
        "--jwt-file",
        type=Path,
        default=DEFAULT_JWT_FILE,
        help="JWT 文件路径（默认 .sjtudlp/jwt.txt；环境变量 SJTU_JWT 优先）",
    )
    list_parser.set_defaults(func=_handle_list)

    download_parser = subparsers.add_parser(
        "download", help="按序号下载选中的课堂录像"
    )
    download_parser.add_argument(
        "target", help="play-center/play-video 链接，或教学班数字 ID（例如 8333）"
    )
    download_parser.add_argument(
        "--pick",
        required=True,
        help="要下载的录像序号，例如 1、3-5、1,4,7、latest 或 all",
    )
    download_parser.add_argument(
        "--view",
        default="1",
        help="视角编号，默认 1（教师1）；可写 1,5 或 all；5 是 PPT",
    )
    download_parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="输出根目录（默认 downloads）",
    )
    download_parser.add_argument(
        "--force", action="store_true", help="覆盖已经存在的目标文件"
    )
    download_parser.add_argument(
        "--dry-run", action="store_true", help="只解析并检查直链，不写入文件"
    )
    download_parser.add_argument(
        "--jwt-file",
        type=Path,
        default=DEFAULT_JWT_FILE,
        help="JWT 文件路径（默认 .sjtudlp/jwt.txt；环境变量 SJTU_JWT 优先）",
    )
    download_parser.set_defaults(func=_handle_download)
    return parser


def _handle_list(args: argparse.Namespace, client: ResourceClient) -> int:
    share = parse_share_target(args.target)
    records = client.list_recordings(share.tecl_id)
    if args.json:
        payload = {
            "teclId": share.tecl_id,
            "count": len(records),
            "recordings": [
                public_recording(record, pick)
                for pick, record in enumerate(records, start=1)
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_listing(share.tecl_id, records)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        jwt = load_jwt(args.jwt_file)
        exp = validate_jwt(jwt)
        if exp is not None and exp - time.time() < 300:
            print(
                "提示：当前 JWT 不到 5 分钟就会过期；如请求失败请刷新页面并更新 JWT。",
                file=sys.stderr,
            )
        client = ResourceClient(jwt)
        return args.func(args, client)
    except AuthError as exc:
        print(f"认证失败：{exc}", file=sys.stderr)
        return 2
    except SjtuError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\n已中断。未完成的 .part 文件会保留，重新运行同一命令通常可续传。",
            file=sys.stderr,
        )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
