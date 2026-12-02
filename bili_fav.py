#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""B 站收藏夹整理工具。

功能：
  - 查看自己的收藏夹列表
  - 按关键字搜索某个收藏夹里的视频（本地匹配标题或 UP 主名称）
  - 批量把匹配关键字的视频移动到另一个收藏夹，并在移动后核对结果
  - 记录移动日志，可按日志撤销

只依赖 Python 标准库，无需 pip 安装。
使用前需要提供 B 站网页端 Cookie（SESSDATA + bili_jct），运行 auth 命令按提示操作。
"""

import argparse
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

API_BASE = "https://api.bilibili.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
SCRIPT_DIR = Path(__file__).resolve().parent
COOKIE_FILE = SCRIPT_DIR / ".bilibili_cookie"
DEFAULT_DELAY = 0.6
PAGE_SIZE = 20       # 收藏夹列表接口每页上限
MOVE_BATCH = 20      # 单次移动请求携带的资源数量
AUTH_CODES = {-101, -111}
RATE_LIMIT_CODES = {-352, -412, -509, -799}


class BiliError(Exception):
    """所有可预期错误的基类。"""


class ApiError(BiliError):
    def __init__(self, code, message):
        super().__init__("API 返回 code=%s: %s" % (code, message))
        self.code = code
        self.message = message


class AuthError(BiliError):
    """登录凭证缺失、失效或被风控要求重新登录。"""


class RateLimitError(BiliError):
    """请求过于频繁或触发风控。"""


class NetworkError(BiliError):
    """网络错误、超时或接口返回异常内容。"""


# ---------------------------------------------------------------- Cookie 处理

def normalize_cookie(raw):
    text = (raw or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[len("cookie:"):].strip()
    text = " ".join(text.split())
    if not text:
        raise ValueError("Cookie 为空")
    values = {}
    for part in text.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep:
            values[key.strip()] = value.strip()
    missing = [name for name in ("SESSDATA", "bili_jct") if not values.get(name)]
    if missing:
        raise ValueError("Cookie 缺少字段：%s（需要同时提供 SESSDATA 和 bili_jct）" % "、".join(missing))
    return text


def cookie_value(cookie, name):
    for part in cookie.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key.strip() == name:
            return value.strip()
    return ""


def load_cookie():
    raw = os.environ.get("BILI_COOKIE", "").strip()
    if not raw and COOKIE_FILE.exists():
        raw = COOKIE_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        raise SystemExit(
            "未找到登录凭证。请先运行：\n"
            "  python bili_fav.py auth\n"
            "然后按提示粘贴 Cookie（需要 SESSDATA 和 bili_jct 两个字段）。"
        )
    try:
        return normalize_cookie(raw)
    except ValueError as exc:
        raise SystemExit("本地保存的 Cookie 无效：%s\n请重新运行 python bili_fav.py auth" % exc)


def save_cookie(cookie):
    """保存 Cookie，并尽量限制文件权限（Windows 用 icacls，其他系统 chmod 600）。"""
    COOKIE_FILE.write_text(cookie + "\n", encoding="utf-8")
    try:
        if os.name == "nt":
            user = os.environ.get("USERNAME", "")
            if user:
                subprocess.run(
                    ["icacls", str(COOKIE_FILE), "/inheritance:r", "/grant:r", user + ":F"],
                    capture_output=True,
                    timeout=10,
                )
        else:
            os.chmod(COOKIE_FILE, 0o600)
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP 客户端

class BiliClient:
    def __init__(self, cookie, delay=DEFAULT_DELAY):
        self.cookie = cookie
        self.csrf = cookie_value(cookie, "bili_jct")
        self.delay = max(0.0, float(delay))
        self._next_request_at = 0.0
        self._tag_cache = {}

    def _throttle(self):
        """所有请求统一节流，并带抖动，避免固定频率触发风控。"""
        now = time.monotonic()
        if now < self._next_request_at:
            time.sleep(self._next_request_at - now)
        if self.delay:
            self._next_request_at = time.monotonic() + self.delay * random.uniform(0.75, 1.25)
        else:
            self._next_request_at = time.monotonic()

    @staticmethod
    def _backoff(attempt):
        time.sleep((2 ** attempt) + random.uniform(0, 1))

    def _request(self, path, params=None, data=None):
        """data 不为 None 表示 POST。移动等非幂等写操作不做自动重试。"""
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
        is_post = body is not None
        attempts = 1 if is_post else 3
        headers = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
            "Cookie": self.cookie,
            "Accept": "application/json, text/plain, */*",
        }
        if is_post:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        last_error = None
        for attempt in range(attempts):
            self._throttle()
            request = urllib.request.Request(
                url, data=body, headers=headers, method="POST" if is_post else "GET"
            )
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                if exc.code == 412:
                    raise RateLimitError("请求触发风控校验（HTTP 412），请稍后再试")
                if exc.code == 429:
                    raise RateLimitError("请求过于频繁（HTTP 429），请稍后再试")
                if exc.code == 403:
                    raise RateLimitError("请求被拒绝（HTTP 403），可能触发风控")
                if 500 <= exc.code < 600:
                    last_error = "HTTP %s" % exc.code
                    if attempt + 1 < attempts:
                        self._backoff(attempt)
                        continue
                    raise NetworkError("服务端错误（HTTP %s）" % exc.code)
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:200]
                except Exception:
                    pass
                raise NetworkError("请求失败（HTTP %s）：%s" % (exc.code, detail or exc.reason))
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = getattr(exc, "reason", None) or str(exc)
                if attempt + 1 < attempts:
                    self._backoff(attempt)
                    continue
                raise NetworkError("网络请求失败：%s" % last_error)

            try:
                payload = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                snippet = raw[:200].decode("utf-8", "replace")
                if attempt + 1 < attempts:
                    self._backoff(attempt)
                    continue
                raise NetworkError("接口返回了非 JSON 内容：%s" % snippet)
            if not isinstance(payload, dict):
                raise NetworkError("接口返回格式异常：%s" % (str(payload)[:200],))
            return payload

    def call(self, path, params=None, data=None):
        payload = self._request(path, params=params, data=data)
        code = payload.get("code")
        if code != 0:
            message = payload.get("message") or payload.get("msg") or ""
            if code in AUTH_CODES:
                raise AuthError(
                    "登录凭证无效或已过期（code=%s）：%s\n请重新运行 python bili_fav.py auth"
                    % (code, message)
                )
            if code in RATE_LIMIT_CODES:
                raise RateLimitError("请求被限流或风控拦截（code=%s）：%s" % (code, message))
            raise ApiError(code, message)
        return payload.get("data")

    def whoami(self):
        data = self.call("/x/web-interface/nav")
        if not data or not data.get("isLogin"):
            raise AuthError("Cookie 未登录或已过期，请重新运行 python bili_fav.py auth")
        return data

    def folders(self, mid):
        data = self.call(
            "/x/v3/fav/folder/created/list-all",
            params={"up_mid": mid, "type": 2, "rid": 0},
        )
        items = (data or {}).get("list") or []
        return [
            {
                "id": item.get("id"),
                "title": item.get("title") or "",
                "count": item.get("media_count") or 0,
            }
            for item in items
        ]

    def iter_media(self, folder_id, progress=None):
        """分页遍历整个收藏夹，不向服务端下发 keyword，保证本地匹配（含 UP 名）不漏。"""
        page = 1
        seen = 0
        total = None
        while True:
            data = self.call(
                "/x/v3/fav/resource/list",
                params={
                    "media_id": folder_id,
                    "pn": page,
                    "ps": PAGE_SIZE,
                    "order": "mtime",
                    "type": 0,
                    "tid": 0,
                    "platform": "web",
                },
            )
            data = data or {}
            total = (data.get("info") or {}).get("media_count") or total
            for item in data.get("medias") or []:
                seen += 1
                yield item
            if progress:
                progress(seen, total)
            if not data.get("has_more"):
                break
            page += 1

    def folder_keys(self, folder_id, progress=None):
        """返回收藏夹内全部 (id, type)。先用 ids 接口快查，超过 1000 条则回退全量分页。"""
        keys = set()
        data = None
        try:
            data = self.call(
                "/x/v3/fav/resource/ids",
                params={"media_id": folder_id, "platform": "web"},
            )
        except ApiError:
            data = None
        if isinstance(data, list) and len(data) < 1000:
            for item in data:
                if isinstance(item, dict) and item.get("id") is not None:
                    keys.add((item.get("id"), item.get("type")))
            return keys
        keys = set()
        for item in self.iter_media(folder_id, progress=progress):
            keys.add((item.get("id"), item.get("type")))
        return keys

    def fetch_tags(self, bvid):
        """获取单个视频的标签名称列表，结果在客户端内缓存。"""
        if not bvid:
            return []
        if bvid in self._tag_cache:
            return self._tag_cache[bvid]
        try:
            data = self.call("/x/tag/archive/tags", params={"bvid": bvid})
        except ApiError:
            data = []
        tags = []
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict) and entry.get("tag_name"):
                    tags.append(entry["tag_name"])
        self._tag_cache[bvid] = tags
        return tags

    def move(self, resources, src_id, tar_id):
        return self._transfer("/x/v3/fav/resource/move", resources, src_id, tar_id)

    def copy(self, resources, src_id, tar_id):
        return self._transfer("/x/v3/fav/resource/copy", resources, src_id, tar_id)

    def _transfer(self, path, resources, src_id, tar_id):
        data = {
            "resources": ",".join("%s:%s" % (r["id"], r["type"]) for r in resources),
            "src_media_id": src_id,
            "tar_media_id": tar_id,
            "platform": "web",
            "csrf": self.csrf,
            "csrf_token": self.csrf,
        }
        return self.call(path, data=data)


# ---------------------------------------------------------------- 关键字与收藏夹

def require_keyword(keyword):
    value = (keyword or "").strip()
    if not value:
        raise ValueError("关键字不能为空")
    return value


def match_keyword(item, keyword):
    needle = require_keyword(keyword).casefold()
    title = (item.get("title") or "").casefold()
    upper = ((item.get("upper") or {}).get("name") or "").casefold()
    return needle in title or needle in upper


def item_key(item):
    return (item.get("id"), item.get("type"))


def basic_matches(items, keyword):
    keyword = require_keyword(keyword)
    return [item for item in items if match_keyword(item, keyword)]


def tag_candidates(items, keyword, basic):
    """标题/UP 未命中、且有 bvid 的视频才需要查询标签。"""
    require_keyword(keyword)
    matched = {item_key(item) for item in basic}
    return [
        item for item in items
        if item_key(item) not in matched and item.get("type") == 2 and item.get("bvid")
    ]


def tag_matches(client, items, keyword, basic, progress=None, should_stop=None):
    keyword = require_keyword(keyword)
    needle = keyword.casefold()
    matched = {item_key(item) for item in basic}
    candidates = tag_candidates(items, keyword, basic)
    for index, item in enumerate(candidates, 1):
        if should_stop and should_stop():
            break
        if any(needle in tag.casefold() for tag in client.fetch_tags(item.get("bvid"))):
            matched.add(item_key(item))
        if progress:
            progress(index, len(candidates))
    return [item for item in items if item_key(item) in matched]


def collect_matches(client, folder_id, keyword, progress=None, tags=True,
                    tag_progress=None, confirm_tags=None, should_stop=None):
    """拉取整个收藏夹后本地匹配标题/UP；可选逐个查询标签。"""
    keyword = require_keyword(keyword)
    items = list(client.iter_media(folder_id, progress=progress))
    basic = basic_matches(items, keyword)
    if not tags:
        return basic
    candidates = tag_candidates(items, keyword, basic)
    if candidates and confirm_tags and not confirm_tags(len(candidates)):
        return basic
    return tag_matches(
        client, items, keyword, basic, progress=tag_progress, should_stop=should_stop
    )


def resolve_folder(folders, query, strict=False):
    query = str(query).strip()
    if query.isdigit():
        target_id = int(query)
        for folder in folders:
            if folder["id"] == target_id:
                return folder
        raise SystemExit("找不到 id 为 %s 的收藏夹。可用 python bili_fav.py folders 查看。" % query)
    exact = [f for f in folders if f["title"] == query]
    if len(exact) == 1:
        return exact[0]
    fuzzy = [f for f in folders if query in f["title"]]
    if len(fuzzy) == 1:
        if strict:
            raise SystemExit(
                "“%s”只是模糊匹配到“%s”。使用 --yes 时必须提供精确名称或 id。"
                % (query, fuzzy[0]["title"])
            )
        return fuzzy[0]
    if len(fuzzy) > 1:
        names = "、".join("%s(id=%s)" % (f["title"], f["id"]) for f in fuzzy)
        raise SystemExit("收藏夹名称不唯一：%s。请改用 id 指定。" % names)
    raise SystemExit("找不到收藏夹“%s”。可用 python bili_fav.py folders 查看。" % query)


def shorten(text, limit=60):
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def print_media(items):
    for idx, item in enumerate(items, 1):
        upper = (item.get("upper") or {}).get("name") or "?"
        print(
            "%3d. %s | UP：%s | BV：%s | type=%s id=%s"
            % (
                idx,
                shorten(item.get("title"), 50),
                shorten(upper, 20),
                item.get("bvid") or "-",
                item.get("type"),
                item.get("id"),
            )
        )


# ---------------------------------------------------------------- 移动与日志

class MoveOutcome:
    def __init__(self, src, tar, action="move"):
        self.src = src
        self.tar = tar
        self.action = action
        self.succeeded = []
        self.failed = []      # (item, reason)
        self.uncertain = []   # (item, reason)
        self.skipped = []     # 未提交的视频
        self.aborted = None
        self.interrupted = False
        self.verified = False
        self.verify_error = None
        self.log_path = None
        self.log_error = None


def _log_path(log_dir, action):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = Path(log_dir) / ("%s_log_%s.jsonl" % (action, stamp))
    if path.exists():
        path = Path(log_dir) / ("%s_log_%s_%d.jsonl" % (action, stamp, int(time.time() * 1000) % 1000))
    return path


def _transfer_batch_with_backoff(transfer, batch, src_id, tar_id, attempts=3):
    """限流/风控时整批指数退避重试；不降级为逐条请求。"""
    for attempt in range(attempts):
        try:
            return transfer(batch, src_id, tar_id)
        except RateLimitError:
            if attempt + 1 >= attempts:
                raise
            time.sleep((2 ** (attempt + 1)) + random.uniform(0, 1))


def _notify(callback, done, total, message):
    if not callback:
        return
    try:
        callback(done, total, message)
    except Exception:
        pass


def run_transfer(client, items, src, tar, action="move", log_dir=None, on_progress=None, verify=True):
    """执行移动/复制并写日志。可预期错误会记录在返回值中，不向调用方抛出。"""
    outcome = MoveOutcome(src, tar, action)
    transfer = client.copy if action == "copy" else client.move
    log_dir = Path(log_dir) if log_dir else SCRIPT_DIR
    outcome.log_path = _log_path(log_dir, action)
    total = len(items)
    attempted = []  # (item, 是否声称成功, 批次错误原因)
    done = 0

    try:
        for start in range(0, total, MOVE_BATCH):
            batch = items[start: start + MOVE_BATCH]
            try:
                _transfer_batch_with_backoff(transfer, batch, src["id"], tar["id"])
            except KeyboardInterrupt:
                outcome.interrupted = True
                for item in batch:
                    attempted.append((item, False, "请求被中断，结果未知"))
                break
            except (AuthError, RateLimitError) as exc:
                outcome.aborted = exc
                break
            except NetworkError as exc:
                outcome.aborted = exc
                for item in batch:
                    attempted.append((item, False, "网络异常，结果未知：%s" % exc))
                break
            except ApiError as exc:
                for item in batch:
                    attempted.append((item, False, str(exc)))
                done += len(batch)
                _notify(on_progress, done, total, "批次失败：%s" % exc.message)
                continue
            except Exception as exc:
                outcome.aborted = NetworkError("移动请求异常：%s" % exc)
                for item in batch:
                    attempted.append((item, False, "请求异常，结果未知：%s" % exc))
                break
            for item in batch:
                attempted.append((item, True, ""))
            done += len(batch)
            _notify(on_progress, done, total, "已提交 %d/%d" % (done, total))
    except KeyboardInterrupt:
        outcome.interrupted = True

    outcome.skipped = items[len(attempted):]

    src_keys = tar_keys = None
    if attempted and verify:
        try:
            if action == "copy":
                _notify(on_progress, 0, 0, "正在核对目标收藏夹…")
                tar_keys = client.folder_keys(
                    tar["id"],
                    progress=lambda seen, total_: _notify(
                        on_progress, 0, 0, "核对目标收藏夹 %d/%s" % (seen, total_ or "?")
                    ),
                )
            else:
                _notify(on_progress, 0, 0, "正在核对源收藏夹…")
                src_keys = client.folder_keys(
                    src["id"],
                    progress=lambda seen, total_: _notify(
                        on_progress, 0, 0, "核对源收藏夹 %d/%s" % (seen, total_ or "?")
                    ),
                )
                _notify(on_progress, 0, 0, "正在核对目标收藏夹…")
                tar_keys = client.folder_keys(
                    tar["id"],
                    progress=lambda seen, total_: _notify(
                        on_progress, 0, 0, "核对目标收藏夹 %d/%s" % (seen, total_ or "?")
                    ),
                )
            outcome.verified = True
        except KeyboardInterrupt:
            outcome.interrupted = True
            outcome.verify_error = "核对被中断"
        except BiliError as exc:
            outcome.verify_error = "核对失败：%s" % exc
        if not outcome.verified:
            src_keys = tar_keys = None

    for item, claimed, error in attempted:
        key = item_key(item)
        if outcome.verified:
            if action == "copy":
                if key in tar_keys:
                    outcome.succeeded.append(item)
                else:
                    outcome.failed.append((item, error or "核对后目标收藏夹中未找到"))
            elif key in src_keys:
                outcome.failed.append((item, error or "核对后视频仍在源收藏夹"))
            elif key in tar_keys:
                outcome.succeeded.append(item)
            else:
                outcome.uncertain.append(
                    (item, error or "核对后源收藏夹和目标收藏夹中均未找到")
                )
        elif claimed:
            outcome.succeeded.append(item)
        else:
            outcome.uncertain.append((item, error or "转移结果未确认"))

    try:
        _write_move_log(outcome)
    except Exception as exc:
        outcome.log_error = str(exc)
    return outcome


def _log_entries(outcome):
    base = {
        "action": outcome.action,
        "src_id": outcome.src.get("id"),
        "src_title": outcome.src.get("title"),
        "tar_id": outcome.tar.get("id"),
        "tar_title": outcome.tar.get("title"),
    }

    def entry(item, result, reason="", verified=None):
        data = dict(base)
        data.update(
            {
                "time": datetime.now().astimezone().isoformat(timespec="seconds"),
                "id": item.get("id"),
                "type": item.get("type"),
                "bvid": item.get("bvid"),
                "title": item.get("title"),
                "result": result,
                "reason": reason,
            }
        )
        if verified is not None:
            data["verified"] = verified
        return data

    entries = []
    for item in outcome.succeeded:
        entries.append(entry(item, "success", verified=outcome.verified))
    for item, reason in outcome.failed:
        entries.append(entry(item, "failed", reason, verified=outcome.verified))
    for item, reason in outcome.uncertain:
        entries.append(entry(item, "uncertain", reason, verified=False))
    for item in outcome.skipped:
        entries.append(entry(item, "skipped", "流程中止，未提交"))
    return entries


def _write_move_log(outcome):
    entries = _log_entries(outcome)
    with outcome.log_path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def read_move_log(path):
    entries = []
    text = Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def undo_from_log(client, log_path, on_progress=None, verify=True):
    """读取 move 日志，把成功项从目标收藏夹移回源收藏夹。"""
    entries = read_move_log(log_path)
    groups = {}
    for entry in entries:
        if entry.get("result") != "success" or entry.get("action") != "move":
            continue
        key = (entry.get("src_id"), entry.get("tar_id"))
        group = groups.setdefault(
            key,
            {
                "src": {"id": entry.get("src_id"), "title": entry.get("src_title") or ""},
                "tar": {"id": entry.get("tar_id"), "title": entry.get("tar_title") or ""},
                "items": [],
            },
        )
        item = {
            "id": entry.get("id"),
            "type": entry.get("type"),
            "bvid": entry.get("bvid"),
            "title": entry.get("title"),
        }
        if not any(
            existing["id"] == item["id"] and existing["type"] == item["type"]
            for existing in group["items"]
        ):
            group["items"].append(item)

    outcomes = []
    for group in groups.values():
        if not group["items"]:
            continue
        outcomes.append(
            run_transfer(
                client,
                group["items"],
                group["tar"],
                group["src"],
                action="undo",
                on_progress=on_progress,
                verify=verify,
            )
        )
    return outcomes


def latest_move_log():
    logs = sorted(
        SCRIPT_DIR.glob("move_log_*.jsonl"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    return logs[0] if logs else None


def _print_outcome(outcome):
    print(
        "结果：成功 %d，失败 %d，未确认 %d，未处理 %d"
        % (
            len(outcome.succeeded),
            len(outcome.failed),
            len(outcome.uncertain),
            len(outcome.skipped),
        )
    )
    if outcome.verified:
        if outcome.action == "copy":
            print("已按 (id, type) 核对目标收藏夹。")
        else:
            print("已按 (id, type) 核对源收藏夹和目标收藏夹。")
    elif outcome.verify_error:
        print(outcome.verify_error)
    if outcome.aborted:
        print("流程已中止：%s" % outcome.aborted)
        if isinstance(outcome.aborted, AuthError):
            print("请重新登录后，针对剩余未处理视频重新执行。")
    if outcome.interrupted:
        print("流程被手动中断。")
    if outcome.log_error:
        print("日志写入失败：%s" % outcome.log_error)
    if outcome.log_path:
        print("操作日志：%s" % outcome.log_path)

    for title, items in (("失败", outcome.failed), ("未确认", outcome.uncertain)):
        if not items:
            continue
        print("%s清单：" % title)
        for item, reason in items[:30]:
            print("  - %s (id=%s)：%s" % (shorten(item.get("title"), 40), item.get("id"), reason))
        if len(items) > 30:
            print("  ……其余 %d 条见日志文件" % (len(items) - 30))


# ---------------------------------------------------------------- 子命令

def cmd_auth(args):
    raw = (args.cookie or "").strip()
    if not raw:
        print("请粘贴浏览器中的 B 站 Cookie（需包含 SESSDATA 和 bili_jct）：")
        raw = input("> ").strip()
    try:
        cookie = normalize_cookie(raw)
    except ValueError as exc:
        raise SystemExit("Cookie 无效：%s" % exc)

    client = BiliClient(cookie)
    data = client.whoami()
    save_cookie(cookie)
    print("登录成功：%s（UID %s）" % (data.get("uname", "?"), data.get("mid")))
    print("凭证已保存到：%s" % COOKIE_FILE)
    print("注意：凭证以明文保存，已尽量限制文件权限，请勿分享该文件。")


def cmd_folders(args):
    client = BiliClient(load_cookie())
    me = client.whoami()
    folders = client.folders(me["mid"])
    print("账号：%s（UID %s）" % (me.get("uname", "?"), me.get("mid")))
    print("共 %d 个收藏夹：" % len(folders))
    for folder in folders:
        print("  id=%-12s %s（%s 个视频）" % (folder["id"], folder["title"], folder["count"]))


def _console_scan_progress(seen, total):
    if total and (seen >= total or seen % 200 == 0):
        print("  已扫描 %d/%d" % (seen, total))


def _console_tag_progress(done, total):
    if done >= total or done % 20 == 0:
        print("  标签匹配 %d/%d" % (done, total))


def _collect_for_cli(client, folder_id, keyword, include_tags):
    if include_tags:
        print("标签匹配已开启：标题/UP 未命中的视频会逐个查询标签，可能较慢。")
    return collect_matches(
        client,
        folder_id,
        keyword,
        progress=_console_scan_progress,
        tags=include_tags,
        tag_progress=_console_tag_progress,
    )


def cmd_search(args):
    keyword = require_keyword(args.keyword)
    client = BiliClient(load_cookie(), delay=args.delay)
    me = client.whoami()
    folders = client.folders(me["mid"])
    folder = resolve_folder(folders, args.folder)
    print("在收藏夹“%s”(id=%s) 中搜索关键字：%s" % (folder["title"], folder["id"], keyword))

    items = _collect_for_cli(client, folder["id"], keyword, not args.no_tags)
    if not items:
        print("没有匹配的视频。")
        return
    print("匹配到 %d 个视频：" % len(items))
    print_media(items)


def _cmd_transfer(args, action):
    label = "复制" if action == "copy" else "移动"
    keyword = require_keyword(args.keyword)
    client = BiliClient(load_cookie(), delay=args.delay)
    me = client.whoami()
    folders = client.folders(me["mid"])
    src = resolve_folder(folders, args.from_folder, strict=args.yes)
    tar = resolve_folder(folders, args.to_folder, strict=args.yes)
    if src["id"] == tar["id"]:
        raise SystemExit("源收藏夹和目标收藏夹相同，无需%s。" % label)

    print("源收藏夹：%s (id=%s)" % (src["title"], src["id"]))
    print("目标收藏夹：%s (id=%s)" % (tar["title"], tar["id"]))
    print("关键字：%s" % keyword)
    print("操作：%s" % ("复制（源收藏夹保留）" if action == "copy" else "移动"))

    items = _collect_for_cli(client, src["id"], keyword, not args.no_tags)
    if not items:
        print("没有匹配的视频。")
        return

    total_matched = len(items)
    if args.limit and args.limit < len(items):
        items = items[: args.limit]
        print("共匹配 %d 个，按 --limit 只处理前 %d 个：" % (total_matched, len(items)))
    else:
        print("匹配到 %d 个视频：" % len(items))
    print_media(items)

    if args.dry_run:
        print("--dry-run 模式：未执行任何%s。" % label)
        return

    if not args.yes:
        if action == "copy":
            prompt = "确认把以上 %d 个视频从“%s”复制到“%s”？（源收藏夹保留）[y/N] "
        else:
            prompt = "确认把以上 %d 个视频从“%s”移动到“%s”？[y/N] "
        answer = input(prompt % (len(items), src["title"], tar["title"]))
        if answer.strip().lower() not in ("y", "yes"):
            print("已取消。")
            return

    outcome = run_transfer(
        client,
        items,
        src,
        tar,
        action=action,
        on_progress=lambda d, t, message: print(message),
        verify=not args.no_verify,
    )
    _print_outcome(outcome)
    if outcome.failed or outcome.uncertain or outcome.aborted or outcome.interrupted:
        sys.exit(1)


def cmd_move(args):
    _cmd_transfer(args, "move")


def cmd_copy(args):
    _cmd_transfer(args, "copy")


def cmd_undo(args):
    log_path = Path(args.log) if args.log else latest_move_log()
    if not log_path or not log_path.exists():
        raise SystemExit("找不到移动日志。可用 --log 指定 move_log_*.jsonl 文件。")

    entries = read_move_log(log_path)
    successes = [
        entry for entry in entries
        if entry.get("result") == "success" and entry.get("action") == "move"
    ]
    if not successes:
        print("日志中没有可撤销的成功移动记录：%s" % log_path)
        return

    print("日志：%s" % log_path)
    print("可撤销 %d 个视频：" % len(successes))
    for entry in successes[:20]:
        print(
            "  - %s（%s → %s）"
            % (shorten(entry.get("title"), 40), entry.get("tar_title"), entry.get("src_title"))
        )
    if len(successes) > 20:
        print("  ……其余 %d 条" % (len(successes) - 20))

    if args.dry_run:
        print("--dry-run 模式：未执行撤销。")
        return

    if not args.yes:
        answer = input("确认把以上视频移回原收藏夹？[y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("已取消。")
            return

    client = BiliClient(load_cookie(), delay=args.delay)
    client.whoami()
    outcomes = undo_from_log(
        client,
        log_path,
        on_progress=lambda d, t, message: print(message),
        verify=not args.no_verify,
    )
    failed = 0
    for outcome in outcomes:
        _print_outcome(outcome)
        failed += len(outcome.failed) + len(outcome.uncertain)
        if outcome.aborted or outcome.interrupted:
            failed += 1
    if failed:
        sys.exit(1)


def cmd_gui(args):
    import bili_fav_gui

    bili_fav_gui.main()


# ---------------------------------------------------------------- 入口

def non_negative_int(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是整数")
    if number < 0:
        raise argparse.ArgumentTypeError("不能为负数")
    return number


def non_negative_float(value):
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是数字")
    if number < 0:
        raise argparse.ArgumentTypeError("不能为负数")
    return number


def _add_transfer_arguments(parser, action):
    label = "复制" if action == "copy" else "移动"
    parser.add_argument("--from", dest="from_folder", required=True, help="源收藏夹 id 或名称")
    parser.add_argument("--to", dest="to_folder", required=True, help="目标收藏夹 id 或名称")
    parser.add_argument("--keyword", required=True,
                        help="关键字（匹配标题、UP 主名称或标签，不能为空）")
    parser.add_argument("--dry-run", action="store_true", help="只预览，不实际%s" % label)
    parser.add_argument("--yes", action="store_true",
                        help="跳过确认（此时收藏夹必须使用精确名称或 id）")
    parser.add_argument("--limit", type=non_negative_int, default=0, help="最多处理前 N 个匹配结果")
    parser.add_argument("--delay", type=non_negative_float, default=DEFAULT_DELAY,
                        help="请求间隔秒数（默认 %.1f，带随机抖动）" % DEFAULT_DELAY)
    parser.add_argument("--no-tags", action="store_true", help="不匹配视频标签（默认会匹配）")
    parser.add_argument("--no-verify", action="store_true", help="%s后不核对收藏夹状态" % label)


def build_parser():
    parser = argparse.ArgumentParser(
        description="B 站收藏夹整理工具：按关键字搜索并批量移动/复制视频。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python bili_fav.py auth\n"
            "  python bili_fav.py folders\n"
            "  python bili_fav.py search --folder 默认收藏夹 --keyword 教程\n"
            "  python bili_fav.py move --from 默认收藏夹 --to 学习 --keyword 教程 --dry-run\n"
            "  python bili_fav.py move --from 默认收藏夹 --to 学习 --keyword 教程\n"
            "  python bili_fav.py copy --from 默认收藏夹 --to 学习 --keyword 教程 --dry-run\n"
            "  python bili_fav.py copy --from 默认收藏夹 --to 学习 --keyword 教程\n"
            "  python bili_fav.py undo --dry-run\n"
            "  python bili_fav.py undo\n"
            "  python bili_fav.py gui\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="保存/更新登录 Cookie")
    p_auth.add_argument("--cookie", help="直接传入 Cookie 字符串；不传则交互式粘贴")
    p_auth.set_defaults(func=cmd_auth)

    p_folders = sub.add_parser("folders", help="列出全部收藏夹")
    p_folders.set_defaults(func=cmd_folders)

    p_search = sub.add_parser("search", help="按关键字搜索收藏夹中的视频")
    p_search.add_argument("--folder", required=True, help="收藏夹 id 或名称")
    p_search.add_argument("--keyword", required=True,
                          help="关键字（匹配标题、UP 主名称或标签）")
    p_search.add_argument("--no-tags", action="store_true", help="不匹配视频标签（默认会匹配）")
    p_search.add_argument("--delay", type=non_negative_float, default=DEFAULT_DELAY,
                          help="请求间隔秒数（默认 %.1f，带随机抖动）" % DEFAULT_DELAY)
    p_search.set_defaults(func=cmd_search)

    p_move = sub.add_parser("move", help="批量移动匹配关键字的视频")
    _add_transfer_arguments(p_move, "move")
    p_move.set_defaults(func=cmd_move)

    p_copy = sub.add_parser("copy", help="批量复制匹配关键字的视频（源收藏夹保留）")
    _add_transfer_arguments(p_copy, "copy")
    p_copy.set_defaults(func=cmd_copy)

    p_undo = sub.add_parser("undo", help="按移动日志撤销上一次移动")
    p_undo.add_argument("--log", help="指定 move_log_*.jsonl；默认取最新的移动日志")
    p_undo.add_argument("--dry-run", action="store_true", help="只预览，不实际撤销")
    p_undo.add_argument("--yes", action="store_true", help="跳过确认")
    p_undo.add_argument("--delay", type=non_negative_float, default=DEFAULT_DELAY,
                        help="请求间隔秒数（默认 %.1f，带随机抖动）" % DEFAULT_DELAY)
    p_undo.add_argument("--no-verify", action="store_true", help="撤销后不核对收藏夹状态")
    p_undo.set_defaults(func=cmd_undo)

    p_gui = sub.add_parser("gui", help="打开图形界面")
    p_gui.set_defaults(func=cmd_gui)
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\n已中断。")
        sys.exit(130)
    except (BiliError, ValueError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
