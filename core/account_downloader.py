#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Account-level media collection and stable download queue.

The module is GUI-free so it can be tested without a Qt runtime. Platform
clients are best-effort: public pages and extractors may be rate-limited or
require cookies, but queue state, retries, and local file handling stay stable.
"""

import hashlib
import json
import os
import re
import shutil
import time
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlparse, unquote, parse_qs

import requests
from loguru import logger
from PIL import Image

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - browser fallback is optional at import time
    sync_playwright = None

try:
    import yt_dlp
except ImportError:  # pragma: no cover - existing app exits earlier when missing
    yt_dlp = None


ProgressCallback = Optional[Callable[[int, str], None]]
DOUYIN_DOWNLOAD_LOCK = threading.Lock()


def aweme_create_timestamp(aweme: Dict[str, Any]) -> Optional[int]:
    """返回作品发布时间戳（秒）：优先 create_time，缺失时取作品 ID 的高 32 位。"""
    raw = aweme.get("create_time") or aweme.get("createTime")
    try:
        timestamp = int(raw or 0)
    except (TypeError, ValueError):
        timestamp = 0
    if timestamp > 10 ** 12:  # 兼容毫秒时间戳
        timestamp //= 1000
    if timestamp > 0:
        return timestamp

    aweme_id = str(aweme.get("aweme_id") or aweme.get("id") or "")
    if aweme_id.isdigit() and len(aweme_id) >= 15:
        derived = int(aweme_id) >> 32
        if derived > 0:
            return derived
    return None


@dataclass
class RetryOptions:
    max_attempts: int = 3
    sleep_seconds: float = 1.0
    backoff_factor: float = 1.5


@dataclass
class AccountProfile:
    platform: str
    account_id: str
    display_name: str
    account_url: str
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class MediaTask:
    task_id: str
    platform: str
    media_type: str
    title: str
    account_name: str
    source_url: str
    urls: List[str]
    extension: str = ".jpg"
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DownloadSummary:
    total_count: int = 0
    success_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    downloaded_files: List[str] = field(default_factory=list)
    errors: List[Dict[str, str]] = field(default_factory=list)


def sanitize_filename(value: str, default: str = "untitled", max_length: int = 120) -> str:
    value = (value or "").strip()
    value = re.sub(r'[\\/:*?"<>|]+', "_", value)
    value = re.sub(r"\s+", " ", value).strip(" ._")
    if not value:
        value = default
    if value.split('.', 1)[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        value = '_' + value
    return value[:max_length].rstrip(" ._") or default


def detect_platform(url: str) -> str:
    lowered = (url or "").lower()
    if "douyin.com" in lowered or "dy.tt" in lowered:
        return "douyin"
    if "youtube.com" in lowered or "youtu.be" in lowered:
        return "youtube"
    if "twitter.com" in lowered or "x.com" in lowered:
        return "twitter"
    return "unknown"


def _image_url_score(url: str) -> int:
    lowered = urlparse(url).path.lower()
    value = 0
    for token in ("origin", "original", "source", "raw", "large", "download"):
        if token in lowered:
            value += 20
    for token in ("resize", "thumb", "thumbnail", "q75", "720"):
        if token in lowered:
            value -= 10
    if any(token in lowered for token in ("watermark", "new-water", "-water:", "-water-")):
        value -= 1000
    value += min(len(url), 300) // 20
    return value


def rank_image_urls(urls: Iterable[str]) -> List[str]:
    candidates: List[str] = []
    seen = set()
    for url in urls:
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        if url in seen:
            continue
        seen.add(url)
        candidates.append(url)
    return sorted(candidates, key=_image_url_score, reverse=True)


def choose_best_image_url(urls: Iterable[str]) -> Optional[str]:
    candidates = rank_image_urls(urls)
    if not candidates:
        return None
    return candidates[0]


def _extension_from_content_type(content_type: str, fallback: str = ".jpg") -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    mapping = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/bmp": ".bmp",
    }
    return mapping.get(content_type, fallback)


def _is_probably_image_response(content_type: str) -> bool:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    return not content_type or content_type.startswith("image/")


def _candidate_image_extension(url: str, fallback: str) -> str:
    return _extension_from_url(url, fallback=fallback)


def _image_filename(task: MediaTask, extension: str) -> str:
    index = task.metadata.get("index")
    suffix = f"_{index:03d}" if isinstance(index, int) else ""
    return sanitize_filename(task.task_id.replace(":", "_"), default="image") + suffix + extension


def _download_headers(task: MediaTask) -> Dict[str, str]:
    return {
        "User-Agent": _BROWSER_UA,
        "Referer": task.source_url or "https://www.douyin.com/",
    }


def _response_headers(response: Any) -> Dict[str, str]:
    headers = getattr(response, "headers", None)
    return headers if hasattr(headers, "get") else {}


def _remove_partial_file(path: Optional[str]):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            logger.debug(f"Unable to remove partial download {path}")


def _write_response_body(response: Any, target_path: str) -> int:
    written = 0
    with open(target_path, "wb") as file:
        for chunk in response.iter_content(chunk_size=1024 * 128):
            if chunk:
                file.write(chunk)
                written += len(chunk)
    return written


def _create_png_compat_copy(image_path: str) -> Optional[str]:
    root, ext = os.path.splitext(image_path)
    if ext.lower() != ".webp":
        return None

    png_path = _dedupe_path(f"{root}.png")
    try:
        with Image.open(image_path) as image:
            if getattr(image, "is_animated", False):
                image.seek(0)
            frame = image.copy()
            if frame.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                frame = frame.convert("RGBA" if "A" in frame.getbands() else "RGB")
            frame.save(png_path, "PNG")
        return png_path
    except Exception as exc:
        _remove_partial_file(png_path)
        logger.warning(f"Unable to create PNG compatibility copy for {image_path}: {exc}")
        return None


def _extension_from_url(url: str, fallback: str = ".jpg") -> str:
    path = urlparse(url).path
    _, ext = os.path.splitext(path)
    ext = ext.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}:
        return ext
    return fallback


def _collect_urls(value: Any, keys: Iterable[str]) -> List[str]:
    keys = set(keys)
    found: List[str] = []

    def walk(node: Any, parent_key: str = ""):
        if isinstance(node, dict):
            for key, item in node.items():
                walk(item, key)
        elif isinstance(node, list):
            for item in node:
                walk(item, parent_key)
        elif parent_key in keys and isinstance(node, str) and node.startswith("http"):
            found.append(node)

    walk(value)
    return found


def parse_douyin_aweme_images(aweme: Dict[str, Any]) -> List[MediaTask]:
    aweme_id = str(aweme.get("aweme_id") or aweme.get("id") or "")
    desc = sanitize_filename(str(aweme.get("desc") or aweme_id or "douyin_image"))
    author = aweme.get("author") or {}
    account_name = str(author.get("nickname") or author.get("unique_id") or "douyin")

    images = aweme.get("images")
    if not images:
        images = ((aweme.get("image_post_info") or {}).get("images") or [])
    if not images:
        images = aweme.get("image_infos") or aweme.get("image_list") or aweme.get("original_images") or []

    tasks: List[MediaTask] = []
    for index, image in enumerate(images or [], start=1):
        urls = []
        for key in ("watermark_free_download_url_list", "original_url_list", "download_url_list", "url_list", "url_list_oss"):
            value = image.get(key) if isinstance(image, dict) else None
            if isinstance(value, list):
                urls.extend(value)
        originals = aweme.get("original_images") or []
        if isinstance(originals, list) and index <= len(originals):
            urls.extend(_collect_urls(originals[index - 1], ("url", "url_list", "download_url_list", "original_url_list")))
        urls.extend(_collect_urls(image, ("url", "uri")))

        ranked_urls = rank_image_urls(urls)
        if not ranked_urls:
            continue

        task_id = f"douyin:{aweme_id}:image:{index}"
        source_url = f"https://www.douyin.com/note/{aweme_id}" if aweme_id else ""
        tasks.append(MediaTask(
            task_id=task_id,
            platform="douyin",
            media_type="image",
            title=desc,
            account_name=account_name,
            source_url=source_url,
            urls=ranked_urls,
            extension=_extension_from_url(ranked_urls[0]),
            metadata={
                "aweme_id": aweme_id,
                "index": index,
                "create_time": aweme.get("create_time"),
                "width": image.get("width") if isinstance(image, dict) else None,
                "height": image.get("height") if isinstance(image, dict) else None,
            },
        ))
    return tasks


def run_with_retry(operation: Callable[[], Any], options: RetryOptions) -> Any:
    last_error: Optional[Exception] = None
    attempts = max(1, int(options.max_attempts))
    sleep_seconds = max(0.0, float(options.sleep_seconds))

    for attempt in range(1, attempts + 1):
        try:
            return operation()
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                break
            if sleep_seconds:
                time.sleep(sleep_seconds)
                sleep_seconds *= max(1.0, float(options.backoff_factor))

    if last_error:
        raise last_error
    raise RuntimeError("retry operation failed without an exception")


class AccountManifest:
    def __init__(self, path: str):
        self.path = path
        self.data: Dict[str, Any] = {"completed": {}, "failed": {}}
        self.load()

    def load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as file:
                loaded = json.load(file)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except Exception as exc:
            logger.warning(f"Unable to read account manifest {self.path}: {exc}")

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        temporary_path = self.path + '.tmp'
        with open(temporary_path, "w", encoding="utf-8") as file:
            json.dump(self.data, file, ensure_ascii=False, indent=2)
        os.replace(temporary_path, self.path)

    def is_done(self, task_id: str, task: Optional[MediaTask] = None) -> bool:
        record = self.data.get("completed", {}).get(task_id) or {}
        files = record.get("files") or []
        if not files or not all(os.path.isfile(path) and os.path.getsize(path) > 0 for path in files):
            return False
        if task and task.metadata.get('width') and task.metadata.get('height'):
            try:
                with Image.open(files[0]) as image:
                    expected = sorted((int(task.metadata['width']), int(task.metadata['height'])))
                    actual = sorted(image.size)
                    requested = sorted(record.get('requested_size') or (0, 0))
                    saved = sorted(record.get('saved_size') or (0, 0))
                    if all(r >= e for r, e in zip(requested, expected)) and actual == saved:
                        return True
                    return all(a >= e for a, e in zip(actual, expected))
            except (OSError, ValueError, TypeError):
                return False
        return True

    def mark_done(self, task_id: str, files: List[str], task: Optional[MediaTask] = None):
        self.data.setdefault("completed", {})[task_id] = {
            "files": files,
            "completed_at": int(time.time()),
        }
        self.data.setdefault("failed", {}).pop(task_id, None)
        if task:
            record = self.data['completed'][task_id]
            record['requested_size'] = [task.metadata.get('width') or 0, task.metadata.get('height') or 0]
            try:
                with Image.open(files[0]) as image:
                    record['saved_size'] = list(image.size)
            except (OSError, IndexError):
                pass
        self.save()

    def mark_failed(self, task_id: str, error: str):
        self.data.setdefault("failed", {})[task_id] = {
            "error": error,
            "failed_at": int(time.time()),
        }
        self.save()


class AccountBatchDownloader:
    def __init__(
        self,
        output_dir: str,
        manifest: Optional[AccountManifest] = None,
        retry_options: Optional[RetryOptions] = None,
        session: Optional[requests.Session] = None,
        create_png_copy: bool = True,
    ):
        self.output_dir = output_dir
        self.retry_options = retry_options or RetryOptions()
        self.session = session or requests.Session()
        self.create_png_copy = create_png_copy
        os.makedirs(output_dir, exist_ok=True)
        self.manifest = manifest or AccountManifest(os.path.join(output_dir, "account_manifest.json"))

    def download_tasks(
        self,
        tasks: Iterable[MediaTask],
        handler: Optional[Callable[[MediaTask], List[str]]] = None,
        progress_callback: ProgressCallback = None,
    ) -> DownloadSummary:
        task_list = list(tasks)
        summary = DownloadSummary(total_count=len(task_list))
        handler = handler or self.download_image_task

        for index, task in enumerate(task_list, start=1):
            if self.manifest.is_done(task.task_id, task):
                summary.skipped_count += 1
                if progress_callback:
                    progress_callback(int(index / max(1, len(task_list)) * 100), f"Skipped {task.task_id}")
                continue

            def operation():
                return handler(task)

            try:
                files = run_with_retry(operation, self.retry_options)
                self.manifest.mark_done(task.task_id, files, task)
                summary.success_count += 1
                summary.downloaded_files.extend(files)
                if progress_callback:
                    progress_callback(int(index / max(1, len(task_list)) * 100), f"Downloaded {index}/{len(task_list)}")
            except Exception as exc:
                message = str(exc)
                self.manifest.mark_failed(task.task_id, message)
                summary.failed_count += 1
                summary.errors.append({"task_id": task.task_id, "error": message})
                if progress_callback:
                    progress_callback(int(index / max(1, len(task_list)) * 100), f"Failed {task.task_id}: {message}")

        return summary

    def download_image_task(self, task: MediaTask) -> List[str]:
        if not task.urls:
            raise ValueError(f"No download URL for {task.task_id}")

        account_dir = sanitize_filename(task.account_name, default=task.platform, max_length=48)
        base_dir = os.path.join(self.output_dir, task.platform, account_dir)
        post_id = sanitize_filename(str(task.metadata.get('aweme_id') or task.task_id), max_length=32)
        filename_budget = len(_image_filename(task, '.webp')) + len('.part')
        title_budget = max(8, 240 - len(os.path.abspath(base_dir).encode('utf-16-le')) // 2 - filename_budget - len(post_id) - 3)
        title = sanitize_filename(task.title, default='image', max_length=min(64, title_budget))
        title = title.encode('utf-16-le')[:title_budget * 2].decode('utf-16-le', errors='ignore').rstrip(' .')
        post_dir_name = post_id + '_' + title
        target_dir = os.path.join(base_dir, post_dir_name)
        os.makedirs(target_dir, exist_ok=True)

        headers = _download_headers(task)
        last_error: Optional[Exception] = None
        for candidate_url in rank_image_urls(task.urls):
            target_path = None
            try:
                fallback_extension = _candidate_image_extension(candidate_url, task.extension)
                with self.session.get(candidate_url, stream=True, timeout=30, headers=headers) as response:
                    response.raise_for_status()
                    response_headers = _response_headers(response)
                    content_type = response_headers.get("Content-Type") or response_headers.get("content-type") or ""
                    if not _is_probably_image_response(content_type):
                        raise RuntimeError(f"Unexpected content type: {content_type}")

                    extension = _extension_from_content_type(content_type, fallback_extension)
                    filename = _image_filename(task, extension)
                    final_path = os.path.join(target_dir, filename)
                    target_path = final_path + '.part'
                    written = _write_response_body(response, target_path)
                    if written <= 0:
                        raise RuntimeError("Downloaded image is empty")
                    with Image.open(target_path) as image:
                        image.verify()
                    os.replace(target_path, final_path)
                    target_path = None
                downloaded_files = [final_path]
                png_copy = _create_png_compat_copy(final_path) if self.create_png_copy else None
                if png_copy:
                    downloaded_files.append(png_copy)
                return downloaded_files
            except Exception as exc:
                last_error = exc
                _remove_partial_file(target_path)
                logger.warning(f"Image candidate failed for {task.task_id}: {candidate_url} ({exc})")

        if last_error:
            raise RuntimeError(f"All image URLs failed for {task.task_id}: {last_error}") from last_error
        raise RuntimeError(f"All image URLs failed for {task.task_id}")


def _dedupe_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    counter = 2
    while True:
        candidate = f"{root}_{counter}{ext}"
        if not os.path.exists(candidate):
            return candidate
        counter += 1


def profile_from_ytdlp_info(platform: str, info: Dict[str, Any]) -> AccountProfile:
    channel_id = str(info.get("channel_id") or info.get("uploader_id") or info.get("id") or "")
    display_name = str(info.get("channel") or info.get("uploader") or channel_id or platform)

    if platform == "douyin":
        account_url = info.get("uploader_url") or info.get("channel_url")
        if not account_url and channel_id:
            account_url = f"https://www.douyin.com/user/{channel_id}"
    elif platform == "youtube":
        account_url = info.get("channel_url") or info.get("uploader_url")
    else:
        account_url = info.get("uploader_url") or info.get("channel_url") or ""

    return AccountProfile(
        platform=platform,
        account_id=channel_id,
        display_name=display_name,
        account_url=str(account_url or ""),
        metadata=dict(info),
    )


class DouyinBrowserSignedFetcher:
    POST_API_ENDPOINT = "https://www.douyin.com/aweme/v1/web/aweme/post/"

    def __init__(
        self,
        account_url: str,
        browser_executable: Optional[str] = None,
        allow_interactive_login: bool = True,
        progress_callback: ProgressCallback = None,
        login_wait_seconds: int = 180,
        user_data_dir: Optional[str] = None,
    ):
        if sync_playwright is None:
            raise RuntimeError("Playwright is not installed; install requirements before using Douyin browser signing.")

        self.account_url = account_url
        self.browser_executable = browser_executable
        self.allow_interactive_login = allow_interactive_login
        self.progress_callback = progress_callback
        self.login_wait_seconds = login_wait_seconds
        self.user_data_dir = user_data_dir or self._default_user_data_dir()
        self.interactive_login_attempted = False
        self.playwright = sync_playwright().start()
        self.browser = None
        self.context = None
        self.page = None
        self.observed_post_pages = {}
        try:
            self._open_context(headless=True)
        except Exception:
            self.close()
            raise

    def fetch_post_page(self, sec_user_id: str, max_cursor: int, count: int) -> Dict[str, Any]:
        payload = {}
        for attempt in range(3):
            payload = self.observed_post_pages.get((sec_user_id, int(max_cursor))) or self._fetch_signed_post_page(sec_user_id, max_cursor, count)
            if payload.get('aweme_list') or payload.get('not_login_module'):
                break
            if attempt < 2:
                self.page.wait_for_timeout(1500 * (attempt + 1))
        if (
            max_cursor == 0
            and (payload.get("not_login_module") or not payload.get("aweme_list"))
            and self.allow_interactive_login
            and not self.interactive_login_attempted
        ):
            self.interactive_login_attempted = True
            self._notify(8, "抖音限制游客查看更多作品，已打开浏览器窗口，请扫码登录后保持窗口打开")
            if self._wait_for_interactive_login(sec_user_id, count):
                self._notify(10, "抖音登录态已保存，继续抓取账号主页图文")
                payload = self._fetch_signed_post_page(sec_user_id, max_cursor, count)
            else:
                self._notify(10, "未检测到抖音登录态，将继续下载游客态可获取的图文")
        return payload

    def _fetch_signed_post_page(self, sec_user_id: str, max_cursor: int, count: int) -> Dict[str, Any]:
        if self.page is None:
            return {"aweme_list": [], "has_more": False}

        result = self.page.evaluate(
            """
            async ({ endpoint, secUserId, maxCursor, count }) => {
                const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                for (let i = 0; i < 10; i += 1) {
                    if (window.byted_acrawler && window.byted_acrawler.frontierSign) {
                        break;
                    }
                    await wait(500);
                }
                const signer = window.byted_acrawler && window.byted_acrawler.frontierSign;
                if (!signer) {
                    return { ok: false, status: 0, text: "", error: "Douyin browser signer is unavailable" };
                }

                const uaMatch = navigator.userAgent.match(/Chrome\\/([0-9.]+)/);
                const browserVersion = uaMatch ? uaMatch[1] : "126.0.0.0";
                const params = {
                    device_platform: "webapp",
                    aid: "6383",
                    channel: "channel_pc_web",
                    sec_user_id: secUserId,
                    max_cursor: String(maxCursor || 0),
                    locate_query: "false",
                    show_live_replay_strategy: "1",
                    need_time_list: maxCursor ? "0" : "1",
                    time_list_query: "0",
                    whale_cut_token: "",
                    cut_version: "1",
                    count: String(count || 18),
                    publish_video_strategy_type: "2",
                    from_user_page: "1",
                    update_version_code: "170400",
                    pc_client_type: "1",
                    pc_libra_divert: "Windows",
                    support_h265: "0",
                    support_dash: "0",
                    cpu_core_num: String(navigator.hardwareConcurrency || 8),
                    version_code: "170400",
                    version_name: "17.4.0",
                    cookie_enabled: String(navigator.cookieEnabled),
                    screen_width: String(window.screen.width || 1280),
                    screen_height: String(window.screen.height || 900),
                    browser_language: navigator.language || "zh-CN",
                    browser_platform: navigator.platform || "Win32",
                    browser_name: "Chrome",
                    browser_version: browserVersion,
                    browser_online: String(navigator.onLine),
                    engine_name: "Blink",
                    engine_version: browserVersion,
                    os_name: "Windows",
                    os_version: "10",
                    device_memory: String(navigator.deviceMemory || 8),
                    platform: "PC",
                    downlink: "10",
                    effective_type: "4g",
                    round_trip_time: "0",
                };
                const search = new URLSearchParams();
                Object.entries(params).forEach(([key, value]) => search.set(key, value));
                const unsignedUrl = `${endpoint}?${search.toString()}`;
                const signature = signer(unsignedUrl) || {};
                Object.entries(signature).forEach(([key, value]) => {
                    if (value !== undefined && value !== null && value !== "") {
                        search.set(key, String(value));
                    }
                });
                const signedUrl = `${endpoint}?${search.toString()}`;
                const controller = new AbortController();
                const timer = setTimeout(() => controller.abort(), 25000);
                try {
                    const response = await fetch(signedUrl, {
                        credentials: "include",
                        signal: controller.signal,
                        headers: { accept: "application/json, text/plain, */*" },
                    });
                    const text = await response.text();
                    return { ok: response.ok, status: response.status, text, url: signedUrl };
                } catch (error) {
                    return { ok: false, status: 0, text: "", error: String(error && error.message || error) };
                } finally {
                    clearTimeout(timer);
                }
            }
            """,
            {
                "endpoint": self.POST_API_ENDPOINT,
                "secUserId": sec_user_id,
                "maxCursor": int(max_cursor or 0),
                "count": int(count or 18),
            },
        )
        if not result.get("ok"):
            logger.warning(f"Douyin signed account request failed: {result.get('status')} {result.get('error') or ''}")
            return {"aweme_list": [], "has_more": False}

        text = result.get("text") or ""
        if not text:
            return {"aweme_list": [], "has_more": False}
        try:
            return json.loads(text)
        except ValueError as exc:
            raise RuntimeError("Douyin signed account API returned a non-JSON response.") from exc

    def _open_context(self, headless: bool):
        self._close_browser_resources()
        os.makedirs(self.user_data_dir, exist_ok=True)
        executable_path = self.browser_executable or self._find_browser_executable()
        self.context = self.playwright.chromium.launch_persistent_context(
            user_data_dir=self.user_data_dir,
            executable_path=executable_path,
            headless=headless,
            user_agent=_BROWSER_UA,
            viewport={"width": 1280, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        self.context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.observed_post_pages = {}
        self.page.on('response', self._capture_post_response)
        self.page.goto(self.account_url, wait_until="domcontentloaded", timeout=60000)
        try:
            self.page.wait_for_function(
                "window.byted_acrawler && window.byted_acrawler.frontierSign",
                timeout=20000,
            )
        except Exception:
            logger.debug("Douyin browser signer was not ready immediately; fetch will retry in page context.")

    def _capture_post_response(self, response):
        if '/aweme/v1/web/aweme/post/' not in response.url:
            return
        try:
            params = parse_qs(urlparse(response.url).query)
            sec_uid = (params.get('sec_user_id') or [''])[0]
            cursor = int((params.get('max_cursor') or ['0'])[0])
            payload = response.json()
            if sec_uid and payload.get('aweme_list'):
                self.observed_post_pages[(sec_uid, cursor)] = payload
        except Exception:
            pass

    def _wait_for_interactive_login(self, sec_user_id: str, count: int) -> bool:
        try:
            self._open_context(headless=False)
        except Exception as exc:
            logger.warning(f"Unable to open interactive Douyin login browser: {exc}")
            return False

        deadline = time.time() + max(30, self.login_wait_seconds)
        while time.time() < deadline:
            try:
                payload = self._fetch_signed_post_page(sec_user_id, 0, count)
                if payload.get("aweme_list") and not payload.get("not_login_module"):
                    return True
            except Exception as exc:
                logger.debug(f"Waiting for Douyin login failed once: {exc}")
            time.sleep(5)
        logger.warning("Timed out waiting for Douyin interactive login; continuing with visitor-visible posts.")
        return False

    def close(self):
        self._close_browser_resources()
        try:
            self.playwright.stop()
        except Exception:
            pass

    def _close_browser_resources(self):
        self.page = None
        for resource in (self.context, self.browser):
            if resource is None:
                continue
            try:
                resource.close()
            except Exception:
                pass
        self.context = None
        self.browser = None

    def _notify(self, progress: int, message: str):
        if self.progress_callback:
            self.progress_callback(progress, message)

    @staticmethod
    def _find_browser_executable() -> str:
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            shutil.which("chrome"),
            shutil.which("chrome.exe"),
            shutil.which("msedge"),
            shutil.which("msedge.exe"),
        ]
        for candidate in candidates:
            if candidate and os.path.exists(candidate):
                return candidate
        raise RuntimeError("No installed Chrome or Edge browser was found for Douyin browser signing.")

    @staticmethod
    def _default_user_data_dir() -> str:
        base_dir = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base_dir, "DouyinGo", "DouyinBrowserProfile")


class DouyinAccountClient:
    POST_API_ENDPOINT = "https://www.douyin.com/aweme/v1/web/aweme/post/"
    DETAIL_API_ENDPOINT = "https://www.douyin.com/aweme/v1/web/aweme/detail/"

    def __init__(
        self,
        session: Optional[requests.Session] = None,
        signed_fetcher: Optional[Any] = None,
        enable_signed_fetcher: bool = True,
    ):
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": _BROWSER_UA,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.douyin.com/",
        })
        self.signed_fetcher = signed_fetcher
        self.enable_signed_fetcher = enable_signed_fetcher

    def profile_from_url(self, url: str) -> AccountProfile:
        response = self.session.get(url, timeout=20)
        response.raise_for_status()
        page = response.text
        final_url = getattr(response, "url", None) or url
        sec_uid = self._extract_sec_uid_from_url(final_url) or self._extract_sec_uid_from_url(url) or self._search_first(page, [
            r'"sec_uid"\s*:\s*"([^"]+)"',
            r'"secUid"\s*:\s*"([^"]+)"',
            r"/user/([^/?#\"']+)",
        ])
        nickname = self._search_first(page, [
            r'"nickname"\s*:\s*"([^"]+)"',
            r'"name"\s*:\s*"([^"]+)"',
        ]) or "douyin"
        if not sec_uid:
            aweme_id = self._extract_aweme_id(final_url) or self._extract_aweme_id(url) or self._extract_aweme_id(page)
            profile = self._profile_from_share_page(aweme_id) or self._profile_from_aweme_detail(aweme_id)
            if profile:
                return profile
            info = self._extract_with_ytdlp(url)
            if info:
                profile = profile_from_ytdlp_info("douyin", info)
                if profile.account_id and profile.account_url:
                    return profile
            raise RuntimeError("Unable to identify Douyin account. Try a direct works/user link, open it in a browser once, or export fresh cookies.")
        return AccountProfile(
            platform="douyin",
            account_id=sec_uid,
            display_name=nickname,
            account_url=f"https://www.douyin.com/user/{sec_uid}",
        )

    def collect_note_tasks(self, url: str, progress_callback: ProgressCallback = None):
        """Resolve one shared work only; never enumerate the author's other posts."""
        match = re.search(r'https?://[^\s<>"\u3000-\u303f\u4e00-\u9fff]+', url)
        if match:
            url = match.group(0).rstrip('.,;!?)')
        host = (urlparse(url).hostname or '').lower()
        if not (host == 'dy.tt' or host == 'douyin.com' or host.endswith('.douyin.com')
                or host == 'iesdouyin.com' or host.endswith('.iesdouyin.com')):
            raise ValueError('请粘贴有效的抖音作品链接或完整分享文字。')
        aweme_id = self._extract_aweme_id(url)
        if not aweme_id:
            response = self.session.get(url, timeout=20)
            response.raise_for_status()
            aweme_id = self._extract_aweme_id(response.url) or self._extract_aweme_id(response.text)
        if not aweme_id:
            raise RuntimeError('未识别到作品 ID；账号主页请使用“账号图文”模式。')
        profile = self._profile_from_share_page(aweme_id)
        if self.enable_signed_fetcher:
            if progress_callback:
                progress_callback(8, '正在获取桌面网页的高清图片...')
            try:
                aweme = self._note_from_browser(aweme_id, progress_callback, interactive=not bool(profile))
                if aweme:
                    desktop_tasks = parse_douyin_aweme_images(aweme)
                    if desktop_tasks:
                        author = aweme.get('author') or {}
                        sec_uid = str(author.get('sec_uid') or author.get('secUid') or aweme_id)
                        desktop_profile = AccountProfile('douyin', sec_uid, str(author.get('nickname') or 'douyin'),
                                                         f'https://www.douyin.com/user/{sec_uid}')
                        return desktop_profile, desktop_tasks
            except Exception as exc:
                logger.warning(f'Desktop note lookup failed: {type(exc).__name__}; trying mobile share data')
        if profile:
            for aweme in profile.metadata.get('seed_awemes', []):
                if str(aweme.get('aweme_id')) == aweme_id:
                    tasks = parse_douyin_aweme_images(aweme)
                    if tasks:
                        return profile, tasks
        if progress_callback:
            progress_callback(8, '分享页未返回图片，正在用浏览器解析作品...')
        aweme = self._note_from_browser(aweme_id, progress_callback, interactive=True)
        if aweme:
            author = aweme.get('author') or {}
            sec_uid = str(author.get('sec_uid') or author.get('secUid') or aweme_id)
            profile = AccountProfile('douyin', sec_uid, str(author.get('nickname') or 'douyin'),
                                     f'https://www.douyin.com/user/{sec_uid}')
            tasks = parse_douyin_aweme_images(aweme)
            if tasks:
                return profile, tasks
        raise RuntimeError('未获取到图文图片。请检查作品是否公开且仍可访问；如浏览器显示登录或验证，请完成后重试。')

    def _note_from_browser(self, aweme_id: str, progress_callback: ProgressCallback, interactive: bool = False):
        if sync_playwright is None:
            return None
        found = []
        def capture(response):
            if '/aweme/' not in response.url:
                return
            try:
                for item in self._find_awemes(response.json()):
                    if str(item.get('aweme_id')) == aweme_id:
                        found.append(item)
            except Exception:
                pass
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                DouyinBrowserSignedFetcher._default_user_data_dir(),
                executable_path=DouyinBrowserSignedFetcher._find_browser_executable(),
                headless=not interactive, locale='zh-CN', viewport={'width': 1280, 'height': 900})
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.on('response', capture)
                page.goto(f'https://www.douyin.com/note/{aweme_id}', wait_until='domcontentloaded', timeout=60000)
                for _ in range(90 if interactive else 20):
                    if found:
                        return found[0]
                    for item in self._extract_awemes_from_share_page(page.content()):
                        if str(item.get('aweme_id')) == aweme_id:
                            return item
                    page.wait_for_timeout(1000)
                    if page.is_closed():
                        break
            finally:
                context.close()
        return None

    @staticmethod
    def _find_awemes(value):
        found = []
        def walk(node):
            if isinstance(node, dict):
                if node.get('aweme_id') and (node.get('images') or node.get('image_post_info') or node.get('video')):
                    found.append(node)
                    return
                for item in node.values():
                    walk(item)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
        walk(value)
        return found

    def collect_image_tasks(
        self,
        profile: AccountProfile,
        max_pages: int = 10000,
        page_size: int = 18,
        progress_callback: ProgressCallback = None,
        published_within_days: Optional[int] = None,
    ) -> List[MediaTask]:
        if not profile.account_id:
            raise ValueError("Douyin profile has no sec_user_id")

        tasks: List[MediaTask] = []
        seen = set()
        self.collection_complete = False
        self.collection_warning = "账号列表暂不可用，只能下载已获取的图文，未确认全量完成。"
        try:
            tasks.extend(self._collect_tasks_from_post_pages(
                profile.account_id,
                page_size,
                max_pages,
                seen,
                progress_callback,
                fetch_page=self._fetch_post_page,
                published_within_days=published_within_days,
            ))
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            logger.warning(f"Douyin public account collection failed: {type(exc).__name__}; trying browser fallback")
            if progress_callback:
                progress_callback(8, "抖音账号接口受限，正在切换浏览器采集...")

        if not self.collection_complete:
            signed_fetcher = self._get_signed_fetcher(profile, progress_callback)
            if signed_fetcher:
                try:
                    try:
                        tasks.extend(self._collect_tasks_from_post_pages(
                            profile.account_id,
                            page_size,
                            max_pages,
                            seen,
                            progress_callback,
                            fetch_page=signed_fetcher.fetch_post_page,
                            progress_prefix="Signed account page",
                            published_within_days=published_within_days,
                        ))
                    except (requests.RequestException, RuntimeError, ValueError) as exc:
                        logger.warning(f"Douyin browser collection failed: {type(exc).__name__}; keeping shared note")
                finally:
                    try:
                        signed_fetcher.close()
                    except Exception:
                        logger.debug("Unable to close Douyin signed fetcher")

        seed_count = self._append_seed_awemes(profile, tasks, seen, published_within_days)
        if seed_count and progress_callback:
            if len(tasks) == seed_count:
                progress_callback(99, f"Collected {len(tasks)} images from the shared note; account list was unavailable")
            else:
                progress_callback(99, f"Collected {len(tasks)} images including the shared note fallback")

        profile.metadata["collection_complete"] = self.collection_complete
        profile.metadata["collection_warning"] = "" if self.collection_complete else self.collection_warning
        return tasks

    def _append_seed_awemes(
        self,
        profile: AccountProfile,
        tasks: List[MediaTask],
        seen: set,
        published_within_days: Optional[int] = None,
    ) -> int:
        seed_awemes = profile.metadata.get("seed_awemes") or []
        if isinstance(seed_awemes, dict):
            seed_awemes = [seed_awemes]

        cutoff = time.time() - published_within_days * 86400 if published_within_days else None
        added = 0
        for aweme in seed_awemes:
            if not isinstance(aweme, dict):
                continue
            if cutoff:
                timestamp = aweme_create_timestamp(aweme)
                if timestamp is not None and timestamp < cutoff:
                    continue
            for task in parse_douyin_aweme_images(aweme):
                if task.task_id in seen:
                    continue
                seen.add(task.task_id)
                tasks.append(task)
                added += 1
        return added

    def _collect_tasks_from_post_pages(
        self,
        sec_user_id: str,
        page_size: int,
        max_pages: int,
        seen: set,
        progress_callback: ProgressCallback,
        fetch_page: Callable[[str, int, int], Dict[str, Any]],
        progress_prefix: str = "Collected",
        published_within_days: Optional[int] = None,
    ) -> List[MediaTask]:
        tasks: List[MediaTask] = []
        cursor = 0
        has_more = True
        page = 0
        seen_cursors = set()
        cutoff = time.time() - published_within_days * 86400 if published_within_days else None

        while has_more and page < max_pages:
            if cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            page += 1
            try:
                payload = fetch_page(sec_user_id, cursor, page_size)
            except (requests.RequestException, RuntimeError, ValueError):
                if not tasks:
                    raise
                self.collection_complete = False
                self.collection_warning = "翻页请求中断，已保留可下载图片；重试可继续补齐，现有文件会自动跳过。"
                break
            aweme_list = payload.get("aweme_list") or []
            if payload.get("not_login_module"):
                self.collection_warning = "游客只能查看部分作品，请在软件打开的浏览器中登录后重试。"
            page_newest_timestamp = 0
            skipped_by_time = 0
            for aweme in aweme_list:
                timestamp = aweme_create_timestamp(aweme)
                if timestamp:
                    page_newest_timestamp = max(page_newest_timestamp, timestamp)
                if cutoff and timestamp is not None and timestamp < cutoff:
                    skipped_by_time += 1
                    continue
                for task in parse_douyin_aweme_images(aweme):
                    if task.task_id in seen:
                        continue
                    seen.add(task.task_id)
                    tasks.append(task)

            if cutoff and page_newest_timestamp and page_newest_timestamp < cutoff:
                self.collection_complete = True
                self.collection_warning = ""
                if progress_callback:
                    progress_callback(
                        min(39, 8 + page),
                        f"已到达时间阈值（最近 {published_within_days} 天），停止翻页",
                    )
                break
            if cutoff and skipped_by_time and progress_callback:
                progress_callback(
                    min(39, 8 + page),
                    f"第 {page} 页跳过 {skipped_by_time} 篇超出时间阈值的作品",
                )

            next_cursor = int(payload.get("max_cursor") or payload.get("cursor") or 0)
            has_more = bool(payload.get("has_more")) and bool(aweme_list) and next_cursor != cursor
            cursor = next_cursor
            if progress_callback:
                progress_callback(min(39, 8 + page), f"已采集 {len(tasks)} 张图片，第 {page} 页")
            if aweme_list and not payload.get("has_more") and not payload.get("not_login_module"):
                self.collection_complete = True
            if not aweme_list:
                break
            time.sleep(0.3)

        return tasks

    def _fetch_post_page(self, sec_user_id: str, max_cursor: int, count: int) -> Dict[str, Any]:
        params = {
            "device_platform": "webapp",
            "aid": "6383",
            "channel": "channel_pc_web",
            "sec_user_id": sec_user_id,
            "max_cursor": str(max_cursor),
            "count": str(count),
            "publish_video_strategy_type": "2",
            "locate_query": "false",
            "show_live_replay_strategy": "1",
        }
        response = self.session.get(self.POST_API_ENDPOINT, params=params, timeout=20)
        response.raise_for_status()
        if not response.content:
            return {"aweme_list": [], "has_more": False}
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError("Douyin account API returned a non-JSON response; fresh browser cookies may be required.") from exc

    def _get_signed_fetcher(self, profile: AccountProfile, progress_callback: ProgressCallback = None):
        if self.signed_fetcher:
            return self.signed_fetcher
        if not self.enable_signed_fetcher:
            return None
        try:
            self.signed_fetcher = DouyinBrowserSignedFetcher(
                profile.account_url or f"https://www.douyin.com/user/{profile.account_id}",
                progress_callback=progress_callback,
            )
            return self.signed_fetcher
        except Exception as exc:
            logger.warning(f"Unable to start Douyin signed browser fetcher: {exc}")
            return None

    def _profile_from_aweme_detail(self, aweme_id: Optional[str]) -> Optional[AccountProfile]:
        if not aweme_id:
            return None
        params = {
            "device_platform": "webapp",
            "aid": "6383",
            "aweme_id": aweme_id,
        }
        response = self.session.get(self.DETAIL_API_ENDPOINT, params=params, timeout=20)
        response.raise_for_status()
        if not response.content:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None

        author = ((payload.get("aweme_detail") or {}).get("author") or {})
        sec_uid = author.get("sec_uid") or author.get("secUid")
        if not sec_uid:
            return None
        nickname = author.get("nickname") or author.get("unique_id") or "douyin"
        return AccountProfile(
            platform="douyin",
            account_id=str(sec_uid),
            display_name=str(nickname),
            account_url=f"https://www.douyin.com/user/{sec_uid}",
            metadata={"aweme_id": aweme_id, "author": author},
        )

    def _profile_from_share_page(self, aweme_id: Optional[str]) -> Optional[AccountProfile]:
        if not aweme_id:
            return None

        share_urls = [
            f"https://www.iesdouyin.com/share/note/{aweme_id}/",
            f"https://www.iesdouyin.com/share/video/{aweme_id}/",
            f"https://www.douyin.com/share/note/{aweme_id}/",
            f"https://www.douyin.com/share/video/{aweme_id}/",
            f"https://m.douyin.com/share/note/{aweme_id}/",
            f"https://m.douyin.com/share/video/{aweme_id}/",
        ]
        headers = {
            "User-Agent": _MOBILE_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": f"https://www.douyin.com/note/{aweme_id}",
        }

        for share_url in share_urls:
            try:
                response = self.session.get(share_url, timeout=20, headers=headers)
                response.raise_for_status()
            except Exception as exc:
                logger.debug(f"Douyin share page lookup failed for {share_url}: {exc}")
                continue

            page = response.text or ""
            seed_awemes = self._extract_awemes_from_share_page(page)
            author = ((seed_awemes[0] if seed_awemes else {}).get("author") or {})
            sec_uid = self._search_first(page, [
                r'"sec_uid"\s*:\s*"([^"]+)"',
                r'"secUid"\s*:\s*"([^"]+)"',
                r'\\"sec_uid\\"\s*:\s*\\"([^\\"]+)\\"',
                r'\\"secUid\\"\s*:\s*\\"([^\\"]+)\\"',
                r"/user/([^/?#\"'\\]+)",
            ]) or author.get("sec_uid") or author.get("secUid")
            if not sec_uid:
                continue

            nickname = self._search_first(page, [
                r'"nickname"\s*:\s*"([^"]+)"',
                r'"name"\s*:\s*"([^"]+)"',
                r'\\"nickname\\"\s*:\s*\\"([^\\"]+)\\"',
                r'\\"name\\"\s*:\s*\\"([^\\"]+)\\"',
            ]) or author.get("nickname") or author.get("unique_id") or "douyin"
            decoded_sec_uid = self._decode_jsonish_string(str(sec_uid))
            return AccountProfile(
                platform="douyin",
                account_id=decoded_sec_uid,
                display_name=self._decode_jsonish_string(str(nickname)),
                account_url=f"https://www.douyin.com/user/{decoded_sec_uid}",
                metadata={"aweme_id": aweme_id, "share_url": share_url, "seed_awemes": seed_awemes},
            )

        return None

    def _extract_with_ytdlp(self, url: str) -> Optional[Dict[str, Any]]:
        if yt_dlp is None:
            return None
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "logger": _QuietYtDlpLogger()}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as exc:
            return None

    @staticmethod
    def _extract_aweme_id(text: str) -> Optional[str]:
        if not text:
            return None
        patterns = [
            r"/(?:video|note|gallery|slides)/(\d+)",
            r"/share/(?:video|note|slides)/(\d+)",
            r"/slides/(\d+)",
            r'"aweme_id"\s*:\s*"(\d+)"',
            r'"awemeId"\s*:\s*"(\d+)"',
            r'[?&](?:modal_id|aweme_id|item_id)=(\d+)',
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _extract_sec_uid_from_url(url: str) -> Optional[str]:
        if not url:
            return None
        match = re.search(r"/user/([^/?#\"']+)", url)
        return match.group(1) if match else None

    @staticmethod
    def _search_first(text: str, patterns: Iterable[str]) -> Optional[str]:
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _extract_awemes_from_share_page(page: str) -> List[Dict[str, Any]]:
        if not page:
            return []
        key = '"videoInfoRes"'
        start = page.find(key)
        while start != -1:
            colon = page.find(":", start + len(key))
            brace = page.find("{", colon)
            if colon == -1 or brace == -1:
                break
            try:
                payload, _ = json.JSONDecoder().raw_decode(page[brace:])
            except ValueError:
                start = page.find(key, start + len(key))
                continue
            if isinstance(payload, dict):
                aweme_list = payload.get("item_list") or []
                return [item for item in aweme_list if isinstance(item, dict)]
            start = page.find(key, start + len(key))
        from html import unescape
        candidates = []
        for match in re.finditer(r'<script[^>]*id=["\'](?:RENDER_DATA|__NEXT_DATA__)["\'][^>]*>(.*?)</script>', page, re.S):
            candidates.append(unquote(unescape(match.group(1))))
        for marker in ('window._ROUTER_DATA', 'window.__INITIAL_STATE__'):
            start = page.find(marker)
            if start >= 0:
                brace = page.find('{', start + len(marker))
                if brace >= 0:
                    candidates.append(page[brace:])
        for candidate in candidates:
            try:
                payload, _ = json.JSONDecoder().raw_decode(candidate)
                awemes = DouyinAccountClient._find_awemes(payload)
                if awemes:
                    return awemes
            except ValueError:
                continue
        return []

    @staticmethod
    def _decode_jsonish_string(value: str) -> str:
        if not value:
            return value
        try:
            return json.loads(f'"{value}"')
        except Exception:
            return value


class YtDlpAccountDownloader:
    def __init__(self, output_dir: str):
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed")
        self.output_dir = output_dir
        os.makedirs(output_dir, exist_ok=True)

    def profile_from_url(self, url: str, platform: Optional[str] = None) -> AccountProfile:
        platform = platform or detect_platform(url)
        opts = {"quiet": True, "no_warnings": True, "skip_download": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        return profile_from_ytdlp_info(platform, info)

    def account_collection_urls(self, profile: AccountProfile) -> List[str]:
        if profile.platform == "youtube":
            base = profile.account_url.rstrip("/")
            return [f"{base}/videos", f"{base}/shorts", f"{base}/community"]
        return [profile.account_url]

    def download_account(
        self,
        profile: AccountProfile,
        max_items: Optional[int] = None,
        progress_callback: ProgressCallback = None,
    ) -> DownloadSummary:
        summary = DownloadSummary()
        archive_path = os.path.join(self.output_dir, f"{sanitize_filename(profile.platform)}_archive.txt")
        outtmpl = os.path.join(
            self.output_dir,
            sanitize_filename(profile.platform),
            sanitize_filename(profile.display_name, default=profile.account_id),
            "%(upload_date>%Y-%m-%d)s_%(id)s_%(title).120s.%(ext)s",
        )

        for collection_url in self.account_collection_urls(profile):
            opts = {
                "format": "bestvideo*+bestaudio/best",
                "outtmpl": outtmpl,
                "download_archive": archive_path,
                "ignoreerrors": True,
                "continuedl": True,
                "retries": 10,
                "fragment_retries": 10,
                "extractor_retries": 3,
                "sleep_interval": 1,
                "max_sleep_interval": 3,
                "writethumbnail": True,
                "quiet": True,
                "no_warnings": True,
            }
            if max_items:
                opts["playlistend"] = max_items

            if progress_callback:
                progress_callback(0, f"Downloading {collection_url}")

            before = self._file_snapshot()
            with yt_dlp.YoutubeDL(opts) as ydl:
                code = ydl.download([collection_url])
            after = self._file_snapshot()
            new_files = sorted(after - before)
            summary.downloaded_files.extend(new_files)
            summary.success_count += len(new_files)
            if code:
                summary.failed_count += 1
                summary.errors.append({"task_id": collection_url, "error": f"yt-dlp exit code {code}"})

        summary.total_count = summary.success_count + summary.failed_count
        return summary

    def _file_snapshot(self) -> set:
        files = set()
        for root, _, names in os.walk(self.output_dir):
            for name in names:
                files.add(os.path.join(root, name))
        return files


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/16.6 Mobile/15E148 Safari/604.1"
)


class _QuietYtDlpLogger:
    def debug(self, message):
        return None

    def warning(self, message):
        return None

    def error(self, message):
        return None


def task_hash(url: str) -> str:
    return hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
