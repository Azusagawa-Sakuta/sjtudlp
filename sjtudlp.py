#!/usr/bin/env python3
"""Download authorized SJTU classroom recordings and their built-in transcripts.

The tool uses the same read-only web APIs as the SJTU resource-management
frontend: concurrent Range requests for MP4 media and export helpers for the
platform's built-in AI transcript. It never stores the account JWT or the
signed media URLs in the repository.
"""

from __future__ import annotations

import argparse
import base64
import binascii
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import requests


__version__ = "0.3.0"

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
DEFAULT_TRANSCRIPT_OUT_DIR = Path("transcripts")
TRANSCRIPT_ENDPOINT = "/v1/course/ai/translate/detail"
TRANSCRIPT_TRANSLATION_FIELDS = ("en", "zh", "es", "fr", "ru", "ra")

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

# Concurrent Range downloader defaults.  These are a global connection cap,
# shared by every selected recording and view, not a per-file cap.
DEFAULT_JOBS = 32
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
RANGE_BLOCK_SIZE = 512 * 1024
MAX_CHUNK_ATTEMPTS = 8
MAX_URL_REFRESHES = 5
RETRY_BASE_DELAY = 0.5
RETRY_MAX_DELAY = 8.0
STATE_VERSION = 1

# The resource-management API rate-limits bursts (observed when opening 16
# detail requests at once). Keep metadata calls modest and retry transient
# throttling; large video transfers use the separate Range downloader.
API_CONCURRENCY = 3
API_MIN_INTERVAL = 0.12
API_MAX_ATTEMPTS = 6
API_RETRY_BASE_DELAY = 1.0
API_TRANSIENT_STATUS = {429, 500, 502, 503, 504}
API_TRANSIENT_HTTP = {429, 500, 502, 503, 504}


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
    etag: str | None = None
    last_modified: str | None = None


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


class _TransientApiError(Exception):
    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


class ResourceClient:
    """Read-only client for the endpoints used by the play-center frontend."""

    def __init__(self, jwt: str, *, timeout: float = 30.0) -> None:
        self.jwt = jwt
        self.timeout = timeout
        self._local = threading.local()
        self._api_slots = threading.BoundedSemaphore(API_CONCURRENCY)
        self._pace_lock = threading.Lock()
        self._next_request_at = 0.0

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session

    def _pace_api(self) -> None:
        with self._pace_lock:
            wait = self._next_request_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_request_at = time.monotonic() + API_MIN_INTERVAL

    def _request_json_once(
        self,
        path: str,
        params: list[tuple[str, str]] | dict[str, str],
        headers: dict[str, str],
        *,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._api_slots:
            try:
                if method == "GET":
                    response = self._session().get(
                        API_BASE + path,
                        params=params,
                        headers=headers,
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
                elif method == "POST":
                    response = self._session().post(
                        API_BASE + path,
                        headers=headers,
                        json=json_body,
                        timeout=self.timeout,
                        allow_redirects=False,
                    )
                else:  # pragma: no cover - internal misuse
                    raise ValueError(f"unsupported method: {method}")
            except requests.RequestException as exc:
                raise _TransientApiError(
                    f"网络连接失败（{type(exc).__name__}）"
                ) from exc

            if response.status_code in (401, 403) or 300 <= response.status_code < 400:
                raise AuthError(
                    f"视频服务拒绝了当前登录态（HTTP {response.status_code}）。"
                    "请在浏览器中重新打开录像页面并更新 JWT。"
                )
            if response.status_code in API_TRANSIENT_HTTP:
                raise _TransientApiError(
                    f"HTTP {response.status_code}",
                    response.headers.get("retry-after"),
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
        if status == 200:
            return payload

        message = str(
            payload.get("message") or payload.get("msg") or payload.get("desc") or "未知错误"
        )
        message = redact_text(message)[:200]
        lower_message = message.lower()
        throttled = any(
            hint in lower_message
            for hint in ("频繁", "稍后", "繁忙", "rate limit", "too many", "timeout")
        )
        if status in API_TRANSIENT_STATUS or throttled:
            raise _TransientApiError(f"status={status}：{message}")
        raise SjtuError(f"视频服务返回 status={status}：{message}")

    def get_json(
        self, path: str, params: list[tuple[str, str]] | dict[str, str]
    ) -> dict[str, Any]:
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": UI_URL,
            "User-Agent": USER_AGENT,
            "jwt-token": self.jwt,
        }
        for attempt in range(1, API_MAX_ATTEMPTS + 1):
            self._pace_api()
            try:
                return self._request_json_once(path, params, headers)
            except _TransientApiError as exc:
                if attempt >= API_MAX_ATTEMPTS:
                    raise SjtuError(
                        f"视频服务暂时不可用：{exc.message}（已重试 {attempt} 次）"
                    ) from exc
                delay = min(
                    30.0, API_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                )
                if exc.retry_after:
                    try:
                        delay = min(30.0, max(0.0, float(exc.retry_after)))
                    except ValueError:
                        pass
                time.sleep(delay)
        raise AssertionError("unreachable")

    def post_json(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        """POST a JSON body to a read-style frontend endpoint, with retries."""

        headers = {
            "Accept": "application/json, text/plain, */*",
            "Referer": UI_URL,
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json;charset=utf-8",
            "jwt-token": self.jwt,
        }
        for attempt in range(1, API_MAX_ATTEMPTS + 1):
            self._pace_api()
            try:
                return self._request_json_once(
                    path, {}, headers=headers, method="POST", json_body=json_body
                )
            except _TransientApiError as exc:
                if attempt >= API_MAX_ATTEMPTS:
                    raise SjtuError(
                        f"视频服务暂时不可用：{exc.message}（已重试 {attempt} 次）"
                    ) from exc
                delay = min(
                    30.0, API_RETRY_BASE_DELAY * (2 ** (attempt - 1))
                )
                if exc.retry_after:
                    try:
                        delay = min(30.0, max(0.0, float(exc.retry_after)))
                    except ValueError:
                        pass
                time.sleep(delay)
        raise AssertionError("unreachable")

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

    def fetch_transcript(
        self, course_id: int | str, *, use_original: bool = False
    ) -> dict[str, Any]:
        """Fetch the built-in AI speech transcript for one recording."""

        numeric_id = _to_int(course_id)
        body = {
            "courseId": numeric_id if numeric_id is not None else course_id,
            "useOriginal": bool(use_original),
        }
        payload = self.post_json(TRANSCRIPT_ENDPOINT, body)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise SjtuError(
                "语音转写响应缺少 data；这条录像可能没有可用的 AI 转写。"
            )
        segments, source_list = extract_transcript_segments(data)
        return {
            "segments": segments,
            "source_list": source_list,
            "use_original": bool(use_original),
            "available_lists": [
                key
                for key in ("afterAssemblyList", "originalList", "beforeAssemblyList")
                if isinstance(data.get(key), list)
            ],
        }


def normalize_transcript_segments(entries: Any) -> list[dict[str, Any]]:
    """Normalize the source-language fields from a translate/detail list."""

    if not isinstance(entries, list):
        return []
    segments: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        text = entry.get("res")
        if not isinstance(text, str):
            text = entry.get("text")
        if not isinstance(text, str):
            continue
        text = text.strip()
        if not text:
            continue
        start_ms = _to_int(entry.get("bg"))
        end_ms = _to_int(entry.get("ed"))
        if (
            start_ms is None
            or end_ms is None
            or start_ms < 0
            or end_ms <= start_ms
        ):
            continue
        item: dict[str, Any] = {
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": text,
        }
        translations: dict[str, str] = {}
        for language in TRANSCRIPT_TRANSLATION_FIELDS:
            value = entry.get(language)
            if isinstance(value, str) and value.strip():
                translations[language] = value.strip()
        if translations:
            item["translations"] = translations
        segments.append(item)
    segments.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    return segments


def extract_transcript_segments(
    data: dict[str, Any],
) -> tuple[list[dict[str, Any]], str]:
    """Pick the grouped source transcript, falling back to the raw sentence list."""

    if not isinstance(data, dict):
        raise SjtuError("语音转写数据格式不正确。")
    for key in ("afterAssemblyList", "originalList", "beforeAssemblyList"):
        segments = normalize_transcript_segments(data.get(key))
        if segments:
            return segments, key
    raise SjtuError(
        "这条录像没有可用的 AI 语音转写；可能尚未生成，或当前账号看不到转写。"
    )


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


def _atomic_write_text(path: Path, text: str) -> None:
    temp_path = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(temp_path, path)
    except OSError as exc:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise SjtuError(
            f"写入文件失败：{path}（{exc.strerror or type(exc).__name__}）"
        ) from exc


def format_transcript_clock(ms: int) -> str:
    total_seconds = max(0, int(ms // 1000))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_transcript_srt_time(ms: int) -> str:
    value = max(0, int(ms))
    hours, remainder = divmod(value, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def build_transcript_paths(
    out_dir: Path, record: dict[str, Any], *, use_original: bool = False
) -> dict[str, Path]:
    subject_raw = record.get("subjName") or record.get("courName") or "SJTU课程"
    subject = safe_filename(str(subject_raw), max_length=60)
    course_id = _to_int(record.get("id")) or 0
    start = _parse_datetime(record.get("courBeginTime"))
    stamp = start.strftime("%Y-%m-%d_%H%M") if start else "unknown-time"
    suffix = "_transcript_original" if use_original else "_transcript"
    base = f"{stamp}_{course_id}{suffix}"
    directory = Path(out_dir) / subject
    return {
        "plain": directory / f"{base}.txt",
        "timed": directory / f"{base}.timed.txt",
        "srt": directory / f"{base}.srt",
        "json": directory / f"{base}.json",
    }


def render_transcript_files(
    record: dict[str, Any], transcript: dict[str, Any], *, use_original: bool
) -> dict[str, str]:
    """Build plain, timestamped, SRT, and JSON representations of a transcript."""

    segments = transcript.get("segments") or []
    if not isinstance(segments, list) or not segments:
        raise SjtuError("语音转写没有任何可导出的文本段落。")
    plain = "\n".join(segment["text"] for segment in segments) + "\n"

    subject = str(record.get("subjName") or record.get("courName") or "")
    start = str(record.get("courBeginTime") or "")
    timed_lines = [f"{subject} {start}".strip(), ""]
    for segment in segments:
        timed_lines.append(
            f"[{format_transcript_clock(segment['start_ms'])}] {segment['text']}"
        )
    timed = "\n".join(timed_lines) + "\n"

    srt_lines: list[str] = []
    for index, segment in enumerate(segments, start=1):
        srt_lines.extend(
            [
                str(index),
                f"{format_transcript_srt_time(segment['start_ms'])} --> "
                f"{format_transcript_srt_time(segment['end_ms'])}",
                segment["text"],
                "",
            ]
        )
    srt = "\n".join(srt_lines)

    payload = {
        "courseId": _to_int(record.get("id")),
        "subject": subject,
        "start": record.get("courBeginTime"),
        "end": record.get("courEndTime"),
        "source": "v.sjtu.edu.cn built-in AI speech transcript",
        "endpoint": TRANSCRIPT_ENDPOINT,
        "useOriginal": bool(use_original),
        "sourceList": transcript.get("source_list"),
        "segmentCount": len(segments),
        "charCount": sum(len(segment["text"]) for segment in segments),
        "segments": segments,
    }
    return {
        "plain": plain,
        "timed": timed,
        "srt": srt,
        "json": json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    }


def write_transcript_files(
    out_dir: Path, record: dict[str, Any], transcript: dict[str, Any], *, use_original: bool
) -> dict[str, Path]:
    paths = build_transcript_paths(out_dir, record, use_original=use_original)
    rendered = render_transcript_files(record, transcript, use_original=use_original)
    for kind in ("plain", "timed", "srt", "json"):
        _atomic_write_text(paths[kind], rendered[kind])
    return paths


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
                etag=response.headers.get("etag"),
                last_modified=response.headers.get("last-modified"),
            )
    except requests.RequestException as exc:
        raise DownloadError("检查视频直链时网络出错。") from exc


def normalize_intervals(intervals: Any, size: int) -> list[tuple[int, int]]:
    """Validate and merge half-open byte intervals within ``[0, size)``."""

    if not isinstance(intervals, list) or size <= 0:
        return []
    valid: list[tuple[int, int]] = []
    for pair in intervals:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        start, end = _to_int(pair[0]), _to_int(pair[1])
        if start is None or end is None:
            continue
        if start < 0 or end <= start or end > size:
            continue
        valid.append((start, end))
    valid.sort()
    merged: list[tuple[int, int]] = []
    for start, end in valid:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def pending_ranges(
    completed: list[tuple[int, int]], size: int, chunk_size: int
) -> list[tuple[int, int]]:
    """Split the gaps of ``completed`` into bounded, half-open Range jobs."""

    if size <= 0:
        return []
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    pending: list[tuple[int, int]] = []

    def add_gap(start: int, end: int) -> None:
        for pos in range(start, end, chunk_size):
            pending.append((pos, min(pos + chunk_size, end)))

    cursor = 0
    for start, end in normalize_intervals(completed, size):
        if start > cursor:
            add_gap(cursor, start)
        cursor = max(cursor, end)
    if cursor < size:
        add_gap(cursor, size)
    return pending


def interleave_pending(
    jobs: list["RangeDownloadJob"],
) -> list[tuple["RangeDownloadJob", int, int]]:
    """Round-robin chunks from every file so all files get workers early."""

    queues = [deque(job.pending) for job in jobs]
    tasks: list[tuple[RangeDownloadJob, int, int]] = []
    while any(queues):
        for job, queue in zip(jobs, queues):
            if queue:
                start, end = queue.popleft()
                tasks.append((job, start, end))
    return tasks


def _read_state_file(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    temp_path = path.with_name(path.name + ".tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    except OSError as exc:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise DownloadError(
            f"写入下载进度文件失败：{exc.strerror or type(exc).__name__}"
        ) from exc


def _set_sparse_os_handle(os_handle: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        device_io_control = kernel32.DeviceIoControl
        device_io_control.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        device_io_control.restype = wintypes.BOOL
        returned = wintypes.DWORD()
        return bool(
            device_io_control(
                os_handle,
                0x000900C4,  # FSCTL_SET_SPARSE
                None,
                0,
                None,
                0,
                ctypes.byref(returned),
                None,
            )
        )
    except (AttributeError, OSError, ValueError):
        return False


def _allocate_part_file(path: Path, size: int, *, preserve_existing: bool) -> None:
    """Create/extend the progress file without eagerly zero-filling gigabytes.

    Python's ``FileIO.truncate`` on Windows zero-fills the extension even
    after FSCTL_SET_SPARSE, which took roughly 10-30 seconds for an 800 MiB
    file. The native SetEndOfFile path on a sparse handle is instant and
    leaves the unread range as holes; every byte is overwritten by the
    worker before the file is finalized.
    """

    if os.name != "nt":
        mode = "r+b" if preserve_existing else "wb"
        with path.open(mode) as handle:
            handle.truncate(size)
        return

    # Create/truncate to an empty file first when starting fresh.
    if not preserve_existing:
        with path.open("wb"):
            pass

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    set_pointer = kernel32.SetFilePointerEx
    set_pointer.argtypes = [
        wintypes.HANDLE,
        ctypes.c_longlong,
        ctypes.POINTER(ctypes.c_longlong),
        wintypes.DWORD,
    ]
    set_pointer.restype = wintypes.BOOL
    set_end = kernel32.SetEndOfFile
    set_end.argtypes = [wintypes.HANDLE]
    set_end.restype = wintypes.BOOL

    import msvcrt

    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        os_handle = msvcrt.get_osfhandle(fd)
        _set_sparse_os_handle(os_handle)
        if not set_pointer(os_handle, size, None, 0):
            raise OSError(ctypes.get_last_error(), "SetFilePointerEx failed")
        if not set_end(os_handle):
            raise OSError(ctypes.get_last_error(), "SetEndOfFile failed")
    finally:
        os.close(fd)


class RangeDownloadJob:
    """One MP4 file split into concurrently downloadable byte ranges.

    ``.part`` is preallocated to the final size and ``.part.state.json`` holds
    the completed byte intervals.  Progress is therefore preserved after an
    interruption or a failed chunk, and a legacy contiguous yt-dlp ``.part``
    file is treated as a completed prefix that can be resumed concurrently.
    """

    def __init__(
        self,
        *,
        tag: str,
        subject: str,
        start_time: str,
        label: str,
        view_num: int,
        url: str,
        target: Path,
        size: int,
        etag: str | None,
        last_modified: str | None,
        chunk_size: int,
        refresh_callback: Any = None,
        print_lock: threading.Lock | None = None,
    ) -> None:
        self.tag = tag
        self.subject = subject
        self.start_time = start_time
        self.label = label
        self.view_num = view_num
        self.url = url
        self.target = Path(target)
        self.part_path = self.target.with_name(self.target.name + ".part")
        self.state_path = self.target.with_name(
            self.target.name + ".part.state.json"
        )
        self.size = size
        self.etag = etag
        self.last_modified = last_modified
        self.chunk_size = chunk_size
        self.refresh_callback = refresh_callback
        self.print_lock = print_lock or threading.Lock()
        self.lock = threading.RLock()
        self.refresh_lock = threading.Lock()
        self.completed: list[tuple[int, int]] = []
        self.pending: list[tuple[int, int]] = []
        self.bytes_done = 0
        self.error: str | None = None
        self.refresh_count = 0
        self._last_progress_bucket = 10

    def _state_matches(self, state: Any) -> bool:
        if not isinstance(state, dict):
            return False
        return (
            state.get("version") == STATE_VERSION
            and _to_int(state.get("size")) == self.size
            and state.get("etag") == self.etag
            and state.get("last_modified") == self.last_modified
        )

    def _write_state_locked(self) -> None:
        _write_json_atomic(
            self.state_path,
            {
                "version": STATE_VERSION,
                "size": self.size,
                "etag": self.etag,
                "last_modified": self.last_modified,
                "completed": [list(pair) for pair in self.completed],
            },
        )

    def prepare(self, *, force: bool = False, dry_run: bool = False) -> None:
        if self.size <= 0:
            raise DownloadError("服务器没有返回有效的文件大小，无法分片下载。")
        if self.chunk_size <= 0:
            raise DownloadError("分片大小必须大于 0。")
        if self.part_path.exists() and not self.part_path.is_file():
            raise DownloadError(f".part 路径不是普通文件：{self.part_path}")

        part_exists = self.part_path.is_file()
        part_size = self.part_path.stat().st_size if part_exists else 0
        state = None if force else _read_state_file(self.state_path)
        matched = False
        completed: list[tuple[int, int]] = []

        if not force and state is not None and self._state_matches(state):
            intervals = normalize_intervals(state.get("completed"), self.size)
            completed_end = intervals[-1][1] if intervals else 0
            if part_exists and part_size >= completed_end:
                completed = intervals
                matched = True

        if not matched and not force and part_exists:
            if 0 < part_size < self.size:
                # yt-dlp and the previous version leave a contiguous prefix.
                completed = [(0, part_size)]
            elif part_size == self.size:
                raise DownloadError(
                    "发现大小完整但没有可用进度记录的 .part 文件，无法安全判断内容；"
                    "请使用 --force 重新下载。"
                )
            elif part_size > self.size:
                raise DownloadError(
                    "现有的 .part 文件比服务器文件还大，可能已经损坏；请使用 --force 重新下载。"
                )

        self.completed = completed
        self.pending = pending_ranges(completed, self.size, self.chunk_size)
        self.bytes_done = sum(end - start for start, end in completed)
        self._last_progress_bucket = min(10, self.bytes_done * 10 // self.size)

        if dry_run:
            return

        self.target.parent.mkdir(parents=True, exist_ok=True)
        # Persist the interval state before extending .part: if interrupted in
        # between, the next run still knows which bytes are valid.
        self._write_state_locked()
        try:
            _allocate_part_file(
                self.part_path,
                self.size,
                preserve_existing=part_exists and not force,
            )
        except OSError as exc:
            raise DownloadError(
                f"无法创建或扩展 .part 文件：{exc.strerror or type(exc).__name__}"
            ) from exc

    def has_error(self) -> bool:
        return self.error is not None

    def set_error(self, message: str) -> None:
        with self.lock:
            if self.error is None:
                self.error = message

    def current_url(self) -> str:
        return self.url

    def refresh_url(self, failed_url: str) -> str:
        """Refresh a signed URL once even if many workers see it expire."""

        with self.refresh_lock:
            if self.url != failed_url:
                return self.url
            if self.refresh_callback is None:
                raise DownloadError("视频直链已失效，且无法自动刷新；请重新运行命令。")
            try:
                fresh = self.refresh_callback()
            except SjtuError as exc:
                raise DownloadError(f"刷新视频直链失败：{exc}") from exc
            if not isinstance(fresh, str) or not fresh.startswith(
                ("http://", "https://")
            ):
                raise DownloadError("刷新视频直链失败：没有取得新的有效链接。")
            self.url = fresh
            self.refresh_count += 1
            return fresh

    def mark_complete(self, start: int, end: int) -> None:
        progress_line: str | None = None
        with self.lock:
            self.completed = normalize_intervals(
                [*self.completed, (start, end)], self.size
            )
            self.bytes_done = sum(
                interval_end - interval_start
                for interval_start, interval_end in self.completed
            )
            self._write_state_locked()
            bucket = 10 if self.bytes_done >= self.size else self.bytes_done * 10 // self.size
            if bucket > self._last_progress_bucket:
                self._last_progress_bucket = bucket
                percent = min(100, int(self.bytes_done * 100 / self.size))
                progress_line = (
                    f"  进度 [{self.tag} {self.label}] {percent:3d}%  "
                    f"{human_size(self.bytes_done)} / {human_size(self.size)}"
                )
        if progress_line:
            with self.print_lock:
                print(progress_line, file=sys.stderr, flush=True)

    def is_complete(self) -> bool:
        with self.lock:
            return self.error is None and self.completed == [(0, self.size)]

    def finalize(self) -> None:
        with self.lock:
            if self.error is not None:
                raise DownloadError(self.error)
            if self.completed != [(0, self.size)]:
                raise DownloadError("仍有分段尚未完成，暂时不能合并为最终文件。")
        try:
            actual_size = self.part_path.stat().st_size
            if actual_size != self.size:
                raise DownloadError(
                    f".part 文件大小不符（本地 {actual_size}，服务器 {self.size}）。"
                )
            with self.part_path.open("r+b") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(self.part_path, self.target)
        except DownloadError:
            raise
        except OSError as exc:
            raise DownloadError(
                f"完成合并时移动文件失败：{exc.strerror or type(exc).__name__}"
            ) from exc
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        print(f"完成：{self.target}（{human_size(self.size)}）", flush=True)


_DOWNLOAD_THREAD_LOCAL = threading.local()


def _download_session() -> requests.Session:
    session = getattr(_DOWNLOAD_THREAD_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        _DOWNLOAD_THREAD_LOCAL.session = session
    return session


def _retry_delay(failures: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            seconds = -1.0
        if seconds >= 0:
            return min(30.0, seconds)
    return min(RETRY_MAX_DELAY, RETRY_BASE_DELAY * (2 ** max(0, failures - 1)))


def download_range_chunk(
    job: RangeDownloadJob, start: int, end: int, stop_event: threading.Event
) -> None:
    """Stream one half-open byte range ``[start, end)`` into ``.part``."""

    if end <= start or stop_event.is_set() or job.has_error():
        return
    try:
        with job.part_path.open("r+b") as handle:
            pos = start
            failures = 0
            refreshes = 0
            while pos < end:
                if stop_event.is_set() or job.has_error():
                    return
                url = job.current_url()
                try:
                    with _download_session().get(
                        url,
                        headers={
                            "Referer": UI_URL,
                            "User-Agent": USER_AGENT,
                            "Range": f"bytes={pos}-{end - 1}",
                            "Accept-Encoding": "identity",
                        },
                        timeout=(15, 60),
                        stream=True,
                        allow_redirects=True,
                    ) as response:
                        status = response.status_code
                        if status in (401, 403, 410):
                            refreshes += 1
                            if refreshes > MAX_URL_REFRESHES:
                                raise DownloadError(
                                    f"分段请求持续被拒绝（HTTP {status}），刷新直链后仍无法下载。"
                                )
                            job.refresh_url(url)
                            continue
                        if status == 429 or 500 <= status < 600:
                            failures += 1
                            if failures >= MAX_CHUNK_ATTEMPTS:
                                raise DownloadError(
                                    f"分段请求连续遇到 HTTP {status}，重试 {MAX_CHUNK_ATTEMPTS} 次仍失败。"
                                )
                            if stop_event.wait(
                                _retry_delay(failures, response.headers.get("retry-after"))
                            ):
                                return
                            continue
                        if status != 206:
                            raise DownloadError(
                                f"分段请求返回 HTTP {status}（预期 206），服务器可能不再支持 Range。"
                            )

                        content_type = (
                            response.headers.get("content-type") or ""
                        ).split(";", 1)[0].strip().lower()
                        if content_type.startswith(("text/", "application/json")):
                            raise DownloadError(
                                "分段接口返回了网页/JSON 而不是视频，直链可能已过期。"
                            )
                        content_range = response.headers.get("content-range") or ""
                        match = re.fullmatch(
                            r"bytes\s+(\d+)-(\d+)/(\d+)\s*", content_range, re.I
                        )
                        if not match:
                            raise DownloadError("分段响应缺少有效的 Content-Range。")
                        cr_start, cr_end, cr_total = (
                            int(match.group(1)),
                            int(match.group(2)),
                            int(match.group(3)),
                        )
                        if cr_total != job.size:
                            raise DownloadError(
                                "服务器上的文件大小与探测时不一致，请重新运行以获取新的直链。"
                            )
                        if cr_start != pos or cr_end < cr_start or cr_end >= end:
                            raise DownloadError("服务器返回了错误的分段字节范围。")

                        for block in response.iter_content(
                            chunk_size=RANGE_BLOCK_SIZE
                        ):
                            if stop_event.is_set() or job.has_error():
                                return
                            if not block:
                                continue
                            if pos + len(block) - 1 > cr_end:
                                raise DownloadError("服务器返回了超出请求分段范围的数据。")
                            handle.seek(pos)
                            handle.write(block)
                            pos += len(block)

                        if pos <= cr_end:
                            failures += 1
                            if failures >= MAX_CHUNK_ATTEMPTS:
                                raise DownloadError(
                                    "分段响应多次提前结束，无法取得完整的字节范围。"
                                )
                            if stop_event.wait(_retry_delay(failures, None)):
                                return
                            continue
                        # A full 206 response (or a shorter permitted range)
                        # completed; loop if the server returned less than asked.
                        failures = 0
                except requests.RequestException as exc:
                    failures += 1
                    if failures >= MAX_CHUNK_ATTEMPTS:
                        raise DownloadError(
                            f"分段下载网络错误（{type(exc).__name__}），"
                            f"重试 {MAX_CHUNK_ATTEMPTS} 次仍失败。"
                        ) from exc
                    if stop_event.wait(_retry_delay(failures, None)):
                        return
            handle.flush()
        job.mark_complete(start, end)
    except SjtuError as exc:
        job.set_error(str(exc))
    except OSError as exc:
        job.set_error(
            f"写入分段文件失败：{exc.strerror or type(exc).__name__}"
        )
    except Exception as exc:  # Never leak a signed URL through a traceback.
        job.set_error(f"分段下载异常：{type(exc).__name__}")


def run_concurrent_range_jobs(
    jobs: list[RangeDownloadJob], *, workers: int, stop_event: threading.Event
) -> None:
    """Run all pending chunks from all jobs in one global worker pool."""

    tasks = interleave_pending(jobs)
    if not tasks:
        return
    worker_count = max(1, min(workers, len(tasks)))
    executor = ThreadPoolExecutor(
        max_workers=worker_count, thread_name_prefix="sjtudlp"
    )
    futures = [
        executor.submit(download_range_chunk, job, start, end, stop_event)
        for job, start, end in tasks
    ]
    try:
        for future in as_completed(futures):
            future.result()
    except BaseException:
        stop_event.set()
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)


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
    workers = max(1, int(args.jobs))
    chunk_size = int(args.chunk_mib) * 1024 * 1024
    failures = 0
    print_lock = threading.Lock()

    def resolve_one(pick: int) -> dict[str, Any]:
        record = records[pick - 1]
        course_id = _to_int(record.get("id"))
        try:
            available = client.fetch_views(course_id if course_id is not None else "")
        except SjtuError as exc:
            return {
                "error": str(exc),
                "views": [],
                "missing": [],
                "available_nums": [],
            }
        by_view = {view["viewNum"]: view for view in available}
        if requested_views is None:
            selected = list(available)
            missing: list[int] = []
        else:
            missing = [num for num in requested_views if num not in by_view]
            selected = [by_view[num] for num in requested_views if num in by_view]
        return {
            "error": None,
            "views": selected,
            "missing": missing,
            "available_nums": sorted(by_view),
        }

    # Fetch details for every selected recording in parallel. Each thread uses
    # its own requests.Session inside ResourceClient; ResourceClient also caps
    # API concurrency and paces requests because this endpoint rate-limits
    # bursts (observed with 16 simultaneous detail requests).
    with ThreadPoolExecutor(
        max_workers=min(API_CONCURRENCY, len(picks)),
        thread_name_prefix="sjtudlp-detail",
    ) as executor:
        resolved = list(executor.map(resolve_one, picks))

    items: list[dict[str, Any]] = []
    for pick, info in zip(picks, resolved):
        record = records[pick - 1]
        course_id = _to_int(record.get("id"))
        subject = str(record.get("subjName") or record.get("courName") or "")
        start = str(record.get("courBeginTime") or "")
        tag = f"#{pick} courseId={course_id}"
        if info["error"]:
            print(f"[失败] {tag}：{info['error']}", file=sys.stderr)
            failures += 1
            continue
        missing = info["missing"]
        if missing:
            available_text = ", ".join(str(num) for num in info["available_nums"]) or "无"
            print(
                f"[失败] {tag}：没有视角 {missing}；这条录像可用视角：{available_text}。",
                file=sys.stderr,
            )
            failures += len(missing)
        if not info["views"]:
            if not missing:
                print(f"[失败] {tag}：接口没有返回可用的播放视角。", file=sys.stderr)
                failures += 1
            continue
        for view in info["views"]:
            view_num = view["viewNum"]
            items.append(
                {
                    "pick": pick,
                    "record": record,
                    "course_id": course_id,
                    "view": view,
                    "view_num": view_num,
                    "tag": tag,
                    "subject": subject,
                    "start": start,
                    "label": f"视角{view_num}/{view_label(view_num)}",
                    "target": build_output_path(args.out, record, view_num),
                }
            )

    # Probe every signed URL in parallel and decide Range vs yt-dlp fallback.
    def probe_one(item: dict[str, Any]) -> tuple[dict[str, Any], StreamProbe | None, str | None]:
        try:
            return item, probe_stream(item["view"]["url"]), None
        except SjtuError as exc:
            return item, None, str(exc)

    probed: list[tuple[dict[str, Any], StreamProbe | None, str | None]] = []
    if items:
        with ThreadPoolExecutor(
            max_workers=min(workers, len(items)),
            thread_name_prefix="sjtudlp-probe",
        ) as executor:
            probed = list(executor.map(probe_one, items))

    range_jobs: list[RangeDownloadJob] = []
    fallback_items: list[tuple[dict[str, Any], StreamProbe]] = []

    for item, probe, error in probed:
        tag = item["tag"]
        label = item["label"]
        subject = item["subject"]
        start = item["start"]
        target: Path = item["target"]
        course_id = item["course_id"]
        view_num = item["view_num"]
        if error is not None or probe is None:
            print(f"[失败] {tag} {label}：{error}", file=sys.stderr)
            failures += 1
            continue

        if target.exists():
            if target.is_dir():
                print(f"[失败] {tag} {label}：目标路径是目录：{target}", file=sys.stderr)
                failures += 1
                continue
            if not args.force:
                actual = target.stat().st_size
                if probe.size is not None and actual != probe.size:
                    print(
                        f"[失败] {tag} {label}：目标文件已存在但大小不符（本地 "
                        f"{human_size(actual)}，服务器 {human_size(probe.size)}），"
                        "没有覆盖它。确认后可加 --force 重新下载。",
                        file=sys.stderr,
                    )
                    failures += 1
                    continue
                print(f"已存在，跳过：{target}")
                continue

        if args.dry_run:
            if probe.accepts_ranges and probe.size and probe.size > 0:
                try:
                    job = RangeDownloadJob(
                        tag=tag,
                        subject=subject,
                        start_time=start,
                        label=label,
                        view_num=view_num,
                        url=item["view"]["url"],
                        target=target,
                        size=probe.size,
                        etag=probe.etag,
                        last_modified=probe.last_modified,
                        chunk_size=chunk_size,
                        refresh_callback=None,
                        print_lock=print_lock,
                    )
                    job.prepare(force=args.force, dry_run=True)
                except SjtuError as exc:
                    print(f"[失败] {tag} {label}：{exc}", file=sys.stderr)
                    failures += 1
                    continue
                print(
                    f"[{tag}] {subject} {start} · {label} · {human_size(probe.size)} · "
                    f"将分 {len(job.pending)} 块 / 全局最多 {workers} 路并发"
                )
                if job.bytes_done:
                    print(
                        f"  dry-run：将保存到 {target}；已有 {human_size(job.bytes_done)} "
                        f"可从现有 .part 续传。"
                    )
                else:
                    print(f"  dry-run：将保存到 {target}；HTTP {probe.status}，{probe.content_type}。")
            else:
                print(f"[{tag}] {subject} {start} · {label} · {human_size(probe.size)}")
                print(
                    f"  dry-run：将保存到 {target}；HTTP {probe.status}，"
                    f"{probe.content_type}，Range=不支持，将回退 yt-dlp 单连接。"
                )
            continue

        if not probe.accepts_ranges or not probe.size or probe.size <= 0:
            print(f"[{tag}] {subject} {start} · {label} · {human_size(probe.size)}")
            print(
                "  提示：服务器没有确认支持 Range 或没有返回文件大小；"
                "回退到 yt-dlp 单连接下载。",
                file=sys.stderr,
            )
            fallback_items.append((item, probe))
            continue

        def refresh_for(
            course_id_value: int | None = course_id, wanted_view: int = view_num
        ) -> str:
            fresh_views = client.fetch_views(
                course_id_value if course_id_value is not None else ""
            )
            for fresh_view in fresh_views:
                if fresh_view["viewNum"] == wanted_view:
                    return fresh_view["url"]
            raise DownloadError(f"刷新直链时没有找到视角 {wanted_view}。")

        try:
            job = RangeDownloadJob(
                tag=tag,
                subject=subject,
                start_time=start,
                label=label,
                view_num=view_num,
                url=item["view"]["url"],
                target=target,
                size=probe.size,
                etag=probe.etag,
                last_modified=probe.last_modified,
                chunk_size=chunk_size,
                refresh_callback=refresh_for,
                print_lock=print_lock,
            )
            job.prepare(force=args.force, dry_run=False)
        except SjtuError as exc:
            print(f"[失败] {tag} {label}：{exc}", file=sys.stderr)
            failures += 1
            continue

        resumed = ""
        if job.bytes_done:
            resumed = f"（续传 {job.bytes_done * 100 / job.size:.1f}%）"
        print(
            f"[{tag}] {subject} {start} · {label} · {human_size(job.size)} · "
            f"{len(job.pending)} 块 / 全局 {workers} 路并发{resumed}"
        )
        range_jobs.append(job)

    if range_jobs:
        stop_event = threading.Event()
        run_concurrent_range_jobs(range_jobs, workers=workers, stop_event=stop_event)
        for job in range_jobs:
            if job.error is not None:
                print(
                    f"[失败] {job.tag} {job.label}：{job.error}",
                    file=sys.stderr,
                )
                failures += 1
                continue
            try:
                job.finalize()
            except SjtuError as exc:
                print(
                    f"[失败] {job.tag} {job.label}：{exc}",
                    file=sys.stderr,
                )
                failures += 1

    # Non-Range responses are rare; yt-dlp handles them as a sequential fallback.
    for item, probe in fallback_items:
        try:
            download_via_ytdlp(
                item["view"]["url"],
                item["target"],
                probe.size,
                force=args.force,
            )
        except SjtuError as exc:
            print(
                f"[失败] {item['tag']} {item['label']}：{exc}", file=sys.stderr
            )
            failures += 1

    if failures:
        print(f"本次有 {failures} 项失败。", file=sys.stderr)
        return 1
    print("全部完成。")
    return 0


def _handle_transcript(args: argparse.Namespace, client: ResourceClient) -> int:
    share = parse_share_target(args.target)
    records = client.list_recordings(share.tecl_id)
    if not records:
        raise SjtuError(f"教学班 {share.tecl_id} 没有找到录像，无法下载语音转写。")
    picks = parse_pick_spec(args.pick, len(records))
    use_original = bool(args.original)
    failures = 0
    exports: list[tuple[int, dict[str, Any], dict[str, Path]]] = []

    for pick in picks:
        record = records[pick - 1]
        course_id = _to_int(record.get("id"))
        subject = str(record.get("subjName") or record.get("courName") or "")
        start = str(record.get("courBeginTime") or "")
        tag = f"#{pick} courseId={course_id}"
        if course_id is None:
            print(f"[失败] {tag}：录像记录缺少有效的 id。", file=sys.stderr)
            failures += 1
            continue
        try:
            transcript = client.fetch_transcript(
                course_id, use_original=use_original
            )
            paths = write_transcript_files(
                args.out, record, transcript, use_original=use_original
            )
        except SjtuError as exc:
            print(f"[失败] {tag}：{exc}", file=sys.stderr)
            failures += 1
            continue
        segments = transcript["segments"]
        chars = sum(len(segment["text"]) for segment in segments)
        variant = "原始转写（useOriginal=true）" if use_original else "优化后的 AI 转写"
        print(
            f"[{tag}] {subject} {start} · {variant} · "
            f"{len(segments)} 段 / {chars} 字符 -> {paths['plain'].parent}"
        )
        exports.append((pick, record, paths))

    if args.combine and exports:
        chunks: list[str] = []
        for pick, record, paths in exports:
            text = paths["plain"].read_text(encoding="utf-8").rstrip()
            chunks.append(
                f"========== #{pick} courseId={record.get('id')} "
                f"{record.get('subjName') or ''} {record.get('courBeginTime') or ''} "
                "==========\n"
                f"{text}\n\n"
            )
        combined_path = Path(args.out) / "all.txt"
        _atomic_write_text(combined_path, "".join(chunks))
        print(f"合并文本：{combined_path}")

    if failures:
        print(f"本次有 {failures} 项失败。", file=sys.stderr)
        return 1
    print("全部完成。")
    return 0


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须是正整数") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sjtudlp.py",
        description=(
            "下载你有权访问的 SJTU v.sjtu.edu.cn 课堂录像与平台自带 AI 语音转写。"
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
        "--jobs",
        type=_positive_int,
        default=DEFAULT_JOBS,
        help=(
            f"全局并发连接数（默认 {DEFAULT_JOBS}）。所有录像和分片共享这个上限；"
            "设为 1 即串行。"
        ),
    )
    download_parser.add_argument(
        "--chunk-mib",
        type=_positive_int,
        default=DEFAULT_CHUNK_SIZE // (1024 * 1024),
        help=(
            f"每个 Range 分片的大小，单位 MiB（默认 "
            f"{DEFAULT_CHUNK_SIZE // (1024 * 1024)}）。仅影响支持 Range 的并发下载。"
        ),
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

    transcript_parser = subparsers.add_parser(
        "transcript", help="下载 v.sjtu.edu.cn 平台自带的 AI 语音转写"
    )
    transcript_parser.add_argument(
        "target", help="play-center/play-video 链接，或教学班数字 ID（例如 8333）"
    )
    transcript_parser.add_argument(
        "--pick",
        required=True,
        help="要下载转写的录像序号，例如 1、3-5、1,4,7、latest 或 all",
    )
    transcript_parser.add_argument(
        "--original",
        action="store_true",
        help="请求未优化的原始转写（useOriginal=true）；默认是优化版（与网页“语音”一致）",
    )
    transcript_parser.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_TRANSCRIPT_OUT_DIR,
        help="输出根目录（默认 transcripts）",
    )
    transcript_parser.add_argument(
        "--combine",
        action="store_true",
        help="将本次成功下载的转写按顺序合并到 <out>/all.txt",
    )
    transcript_parser.add_argument(
        "--jwt-file",
        type=Path,
        default=DEFAULT_JWT_FILE,
        help="JWT 文件路径（默认 .sjtudlp/jwt.txt；环境变量 SJTU_JWT 优先）",
    )
    transcript_parser.set_defaults(func=_handle_transcript)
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
