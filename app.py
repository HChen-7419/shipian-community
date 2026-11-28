#!/usr/bin/env python3
"""Local-only video download service. Requires existing yt-dlp and FFmpeg."""

import argparse
import copy
import fcntl
import hashlib
import heapq
import json
import math
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit


APP_ID = "shipian-community"
MAX_BODY = 5 * 1024 * 1024
MAX_LINKS = 1000
SAMPLE_URL = "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4"
SAMPLE_URLS = {SAMPLE_URL, "https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.webm"}
PLATFORMS = {"commons": "维基共享资源", "sample": "MDN 示例"}
COMMONS_VIDEO = re.compile(r"/wikipedia/commons/([0-9a-f])/(\1[0-9a-f])/[^/]+\.(?:webm|mp4|ogv)", re.I)
ACTIVE = {"queued", "downloading", "processing"}


def executable(name):
    found = shutil.which(name)
    if found:
        return found
    for directory in ["/opt/homebrew/bin", "/usr/local/bin"]:
        path = Path(directory) / name
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def stop_process(process, hard=False):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL if hard else signal.SIGTERM)
        except ProcessLookupError:
            pass


def platform_for(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.netloc.lower() != host or parsed.query:
        raise ValueError("只接受无账号、端口和查询参数的 HTTPS 视频文件链接。")
    if normalized_url(url) in SAMPLE_URLS:
        return "sample"
    if host == "upload.wikimedia.org" and COMMONS_VIDEO.fullmatch(parsed.path):
        return "commons"
    raise ValueError("仅支持 MDN 示例和 Wikimedia Commons 视频原始文件链接。")


def normalized_url(url):
    parsed = urlsplit(url)
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))


def extract_links(text):
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_BODY:
        raise ValueError("导入内容过大，请使用不超过 5 MB 的文本。")
    candidates = re.findall(r"https?://[^\s<>\"'，。；、！？，（）【】「」]+", text, re.I)
    accepted, rejected, seen = [], [], set()
    duplicates = 0
    for raw in candidates:
        url = raw.rstrip(".,;!?)】》」")
        try:
            platform = platform_for(url)
            url = normalized_url(url)
        except (ValueError, TypeError):
            rejected.append({"url": url[:500], "reason": "不是当前支持的视频站点链接"})
            continue
        if url in seen:
            duplicates += 1
            continue
        seen.add(url)
        accepted.append({"url": url, "platform": platform})
        if len(accepted) > MAX_LINKS:
            raise ValueError("每个文件最多导入 1000 个不同链接，请拆分后导入。")
    return {"links": accepted, "rejected": rejected[:100], "rejected_count": len(rejected), "duplicates": duplicates}


def finite_positive(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def transfer_estimate(task, fallback_speed=0):
    total = task.get("total")
    estimated = bool(task.get("total_estimated"))
    if not finite_positive(total) and finite_positive(task.get("estimated_total")):
        total = task["estimated_total"]
        estimated = bool(task.get("size_estimated"))
    if not finite_positive(total):
        formats = task.get("formats") or []
        selected = task.get("selected_format", "auto")
        chosen = next((item for item in formats if item["id"] == selected), None)
        if chosen:
            candidates = [chosen]
            if chosen.get("acodec") == "none" and chosen.get("vcodec") != "none":
                audio = [item for item in formats if item.get("vcodec") == "none"]
                candidates += [max(audio, key=lambda item: item.get("size") or 0)] if audio else []
        else:
            cap = {"1080": 1080, "720": 720, "480": 480}.get(task.get("quality"))
            candidates = [item for item in formats if item.get("vcodec") != "none"
                          and (not cap or (item.get("height") or 0) <= cap)]
            chosen = max(candidates, key=lambda item: (item.get("height") or 0, item.get("size") or 0), default=None)
            candidates = [chosen] if chosen else []
            if chosen and chosen.get("acodec") == "none":
                audio = [item for item in formats if item.get("vcodec") == "none"]
                candidates += [max(audio, key=lambda item: item.get("size") or 0)] if audio else []
        if candidates and all(finite_positive(item.get("size")) for item in candidates):
            total = sum(item["size"] for item in candidates)
            estimated = True
    total = total if finite_positive(total) else None
    status = task["status"]
    remaining = max(0, total - (task.get("downloaded") or 0)) if total else None
    eta = None
    if status == "completed":
        eta = 0
    elif status in {"queued", "downloading"} and remaining is not None:
        speed = task.get("speed") if status == "downloading" else fallback_speed
        if finite_positive(speed):
            eta = math.ceil(remaining / speed)
        elif status == "downloading" and finite_positive(task.get("eta")):
            eta = math.ceil(task["eta"])
    return {"estimated_total": total, "size_estimated": estimated, "eta_seconds": eta}


def summarize(tasks):
    relevant = [task for task in tasks if task["status"] != "canceled"]
    completed = sum(task["status"] == "completed" for task in relevant)
    known = bool(relevant) and all(task.get("total") for task in relevant)
    received = sum(task.get("downloaded") or 0 for task in relevant)
    total = sum(task.get("total") or 0 for task in relevant) if known else None
    speed = sum(task.get("speed") or 0 for task in relevant if task["status"] == "downloading")
    estimates = [transfer_estimate(task) for task in relevant]
    known_bytes = sum(item["estimated_total"] or 0 for item in estimates)
    unknown = sum(item["estimated_total"] is None for item in estimates)
    unfinished = [task for task in relevant if task["status"] != "completed"]
    # Include queued work; paused, failed and unknown-size work cannot have a reliable finish time.
    eta = (0 if not unfinished else
           math.ceil(sum(max(0, item["estimated_total"] - (task.get("downloaded") or 0))
                         for task, item in zip(relevant, estimates) if task["status"] != "completed") / speed)
           if speed > 0 and unknown == 0 and all(task["status"] in {"queued", "downloading"} for task in unfinished)
           else None)
    progress = (min(100, received / total * 100) if total else
                sum(min(100, max(0, task.get("progress") or 0)) for task in relevant) / len(relevant)
                if relevant else 0)
    return {
        "count": len(relevant), "completed": completed,
        "active": sum(task["status"] in ACTIVE for task in relevant),
        "transferring": sum(task["status"] == "downloading" for task in relevant),
        "queued": sum(task["status"] == "queued" for task in relevant),
        "failed": sum(task["status"] == "error" for task in relevant),
        "downloaded": received, "total_bytes": total, "progress": progress,
        "progress_basis": "bytes" if known else "tasks",
        "unknown_size": sum(not task.get("total") for task in relevant),
        "speed": speed, "estimated_total_bytes": known_bytes if not unknown else None,
        "known_total_bytes": known_bytes, "unknown_total_count": unknown,
        "size_estimated": any(item["size_estimated"] for item in estimates),
        "eta_seconds": eta, "unfinished": len(unfinished),
    }


def clean_error(message):
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(message))
    text = re.sub(r"https?://\S+", "[链接]", text)
    text = text.replace(str(Path.home()), "~")
    if "cookie" in text.lower() or "sign in" in text.lower() or "login" in text.lower():
        return "来源要求登录，社区版只支持无需登录即可下载的文件。"
    if any(word in text.lower() for word in ["403", "forbidden", "412", "captcha", "cloudflare"]):
        return "来源拒绝了请求。请确认原始视频文件公开且允许下载。"
    if any(word in text.lower() for word in ["timed out", "timeout", "unable to connect", "name resolution"]):
        return "连接超时或网络不可达。请检查本机网络后重试。"
    if "unsupported url" in text.lower():
        return "当前引擎无法识别此链接，请使用视频详情页或检查站点适配状态。"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return (lines[-1] if lines else "解析失败，请稍后重试。")[:500]


class Store:
    def __init__(self, directory, download_dir):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(str(self.directory / "library.sqlite3"), check_same_thread=False)
        self.lock = threading.RLock()
        self.db.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS batches (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        self.tasks = {row[0]: json.loads(row[1]) for row in self.db.execute("SELECT id,payload FROM tasks")}
        self.batches = {row[0]: json.loads(row[1]) for row in self.db.execute("SELECT id,payload FROM batches")}
        row = self.db.execute("SELECT payload FROM settings WHERE id=1").fetchone()
        self.settings = json.loads(row[0]) if row else {
            "download_dir": str(download_dir), "concurrency": 3,
            "default_quality": "best", "container": "original",
            "rate_limit_kbps": 0,
        }
        for task in self.tasks.values():
            if task["status"] in ACTIVE | {"parsing"}:
                task["status"] = "paused" if task.get("formats") else "error"
                task["error"] = "上次运行已中断，可继续下载。" if task.get("formats") else "上次解析已中断，请重试。"
                self.save(task)
        self.prune_empty_batches()

    def prune_empty_batches(self):
        with self.lock:
            occupied = {task.get("batch_id") for task in self.tasks.values()}
            empty = [batch_id for batch_id in self.batches if batch_id not in occupied]
            if empty:
                self.db.executemany("DELETE FROM batches WHERE id=?", [(item,) for item in empty])
                self.db.commit()
                for batch_id in empty:
                    del self.batches[batch_id]

    def save(self, task):
        with self.lock:
            self.tasks[task["id"]] = task
            self.db.execute("INSERT OR REPLACE INTO tasks VALUES (?,?)",
                            (task["id"], json.dumps(task, ensure_ascii=False)))
            self.db.commit()

    def update(self, task_id, **values):
        with self.lock:
            task = self.tasks.get(task_id)
            if task is not None:
                task.update(values)
                self.save(task)

    def save_settings(self, values):
        with self.lock:
            self.settings.update(values)
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (1,?)",
                            (json.dumps(self.settings, ensure_ascii=False),))
            self.db.commit()

    def save_batch(self, batch):
        with self.lock:
            self.batches[batch["id"]] = batch
            self.db.execute("INSERT OR REPLACE INTO batches VALUES (?,?)",
                            (batch["id"], json.dumps(batch, ensure_ascii=False)))
            self.db.commit()


class Manager:
    def __init__(self, directory, download_dir, token=None):
        self.store = Store(directory, download_dir)
        self.token = token or secrets.token_urlsafe(32)
        self.engine = executable("yt-dlp")
        self.ffmpeg = executable("ffmpeg")
        self.version = None
        self.parsing = ThreadPoolExecutor(max_workers=2, thread_name_prefix="parse")
        self.download_queue = queue.Queue()
        self.processes = {}
        self.cancel_events = {}
        self.stopping = threading.Event()
        self.workers = []
        self.engine_thread = threading.Thread(target=self.check_engine, daemon=True)
        self.engine_thread.start()
        for index in range(5):
            worker = threading.Thread(target=self.worker, args=(index,), daemon=True)
            worker.start()
            self.workers.append(worker)

    def check_engine(self):
        if self.engine:
            try:
                self.version = subprocess.check_output(
                    [self.engine, "--ignore-config", "--no-plugin-dirs", "--version"], text=True, timeout=15).strip()
            except (OSError, subprocess.SubprocessError):
                self.version = None

    def state(self, compact=False):
        with self.store.lock:
            if compact:
                tasks = []
                for task in self.store.tasks.values():
                    item = {key: copy.deepcopy(value) for key, value in task.items()
                            if key not in {"formats", "thumbnail", "filepath", "download_root"}}
                    item.update(transfer_estimate(task))
                    item.update(formats=[], has_formats=bool(task.get("formats")))
                    tasks.append(item)
                tasks.sort(key=lambda t: t["created"], reverse=True)
            else:
                tasks = sorted(copy.deepcopy(list(self.store.tasks.values())), key=lambda t: t["created"], reverse=True)
            settings = dict(self.store.settings)
            batches = sorted(copy.deepcopy(list(self.store.batches.values())), key=lambda item: item["created"], reverse=True)
        grouped = {}
        for task in tasks:
            grouped.setdefault(task.get("batch_id"), []).append(task)
        for batch in batches:
            batch["summary"] = summarize(grouped.get(batch["id"], []))
        summary = summarize(tasks)
        running = [task for task in tasks if task["status"] == "downloading" and finite_positive(task.get("speed"))]
        average_speed = summary["speed"] / len(running) if running else 0
        slots = [transfer_estimate(task)["eta_seconds"] or float("inf") for task in tasks
                 if task["status"] in {"downloading", "processing"}]
        slots.extend([0] * max(0, settings["concurrency"] - len(slots)))
        heapq.heapify(slots)
        queue_eta = {}
        for task in sorted(tasks, key=lambda item: item["created"]):
            if task["status"] == "queued":
                estimate = transfer_estimate(task, average_speed)
                duration = estimate["eta_seconds"]
                wait = heapq.heappop(slots) if slots else float("inf")
                finish = wait + duration if duration is not None else float("inf")
                queue_eta[task["id"]] = math.ceil(finish) if math.isfinite(finish) else None
                heapq.heappush(slots, finish)
        for task in tasks:
            task.update(transfer_estimate(task))
            if task["id"] in queue_eta:
                task["eta_seconds"] = queue_eta[task["id"]]
            task["has_formats"] = task.get("has_formats", bool(task.get("formats")))
            task.pop("filepath", None)
            task.pop("download_root", None)
            if compact:
                task["formats"] = []
                task.pop("thumbnail", None)
        platforms = [{"id": key, "name": name} for key, name in PLATFORMS.items()]
        return {
            "app": APP_ID, "api_version": 2, "tasks": tasks, "settings": settings,
            "batches": batches, "summary": summary,
            "engine": {"available": bool(self.version), "version": self.version, "ffmpeg": bool(self.ffmpeg),
                       "checking": self.engine_thread.is_alive()},
            "platforms": platforms,
        }

    def add(self, text, batch=None, auto_start=False):
        preview = extract_links(text)
        added, existing = [], 0
        with self.store.lock:
            batch_id = batch["id"] if batch else None
            known = {task["url"] for task in self.store.tasks.values()
                     if task["status"] != "canceled" and task.get("batch_id") == batch_id}
            if len(self.store.tasks) + len(preview["links"]) > 3000:
                raise ValueError("任务记录达到上限，请先移除不再需要的记录。")
            for entry in preview["links"]:
                if entry["url"] in known:
                    existing += 1
                    continue
                task_id = uuid.uuid4().hex
                task = {
                    **entry, "id": task_id, "status": "parsing", "title": "正在读取视频信息…",
                    "created": time.time(), "duration": None, "author": "", "thumbnail": "",
                    "formats": [], "progress": 0, "downloaded": 0, "total": None,
                    "speed": None, "eta": None, "error": "", "filename": "",
                    "quality": self.store.settings["default_quality"],
                    "container": self.store.settings["container"], "selected_format": "auto",
                    "batch_id": batch_id, "batch_name": batch["name"] if batch else None,
                    "auto_start": auto_start, "progress_known": False,
                    "rate_limit_kbps": self.store.settings.get("rate_limit_kbps", 0),
                }
                if batch:
                    task["download_root"] = batch["folder"]
                self.store.save(task)
                known.add(entry["url"])
                added.append(task_id)
                self.parsing.submit(self.parse, task_id)
        return {"added": len(added), "ids": added, "duplicates": preview["duplicates"] + existing,
                "rejected": preview["rejected"], "rejected_count": preview["rejected_count"]}

    def import_file(self, name, text):
        if not isinstance(name, str) or not name.strip() or len(name) > 1024:
            raise ValueError("文本文件名无效。")
        filename = name.replace("\\", "/").rsplit("/", 1)[-1]
        if Path(filename).suffix.lower() not in {".txt", ".csv", ".md", ".markdown", ".log"}:
            raise ValueError("请选择 TXT、CSV 或 Markdown 文本文件。")
        preview = extract_links(text)
        if not preview["links"]:
            raise ValueError("文件中没有可识别的已接入站点链接，未创建下载文件夹。")
        with self.store.lock:
            if len(self.store.tasks) + len(preview["links"]) > 3000:
                raise ValueError("任务记录达到上限，请先移除不再需要的记录。")
            stem = re.sub(r'[/\\:\x00-\x1f]', "_", Path(filename).stem).strip(" .") or "未命名批次"
            stem = stem.encode("utf-8")[:160].decode("utf-8", errors="ignore")
            root = Path(self.store.settings["download_dir"]).expanduser().resolve()
            root.mkdir(parents=True, exist_ok=True)
            index = 1
            while True:
                folder = root / (stem if index == 1 else "%s (%d)" % (stem, index))
                try:
                    folder.mkdir()
                    break
                except FileExistsError:
                    index += 1
            batch = {"id": uuid.uuid4().hex, "name": folder.name, "filename": filename,
                     "folder": str(folder), "created": time.time()}
            self.store.save_batch(batch)
            result = self.add(text, batch=batch, auto_start=True)
        return {**result, "batch": batch}

    def remove_batch(self, batch_id, confirmed=False):
        if not isinstance(batch_id, str) or type(confirmed) is not bool:
            raise ValueError("批次删除参数无效。")
        with self.store.lock:
            if batch_id not in self.store.batches:
                return {"removed": 0}
            tasks = [task for task in self.store.tasks.values() if task.get("batch_id") == batch_id]
            unfinished = sum(task["status"] != "completed" for task in tasks)
            if unfinished and not confirmed:
                return {"requires_confirmation": True, "unfinished": unfinished, "count": len(tasks)}
            for task in tasks:
                task["auto_start"] = False
                event = self.cancel_events.get(task["id"])
                if event:
                    event.set()
                process = self.processes.get(task["id"])
                if process:
                    stop_process(process)
            with self.store.db:
                self.store.db.executemany("DELETE FROM tasks WHERE id=?", [(task["id"],) for task in tasks])
                self.store.db.execute("DELETE FROM batches WHERE id=?", (batch_id,))
            for task in tasks:
                del self.store.tasks[task["id"]]
            del self.store.batches[batch_id]
            return {"removed": len(tasks)}

    def base_command(self):
        if not self.engine:
            raise ValueError("未找到 yt-dlp。本应用不会自动安装依赖。")
        command = [self.engine, "--ignore-config", "--no-plugin-dirs", "--use-extractors", "Generic",
                   "--no-playlist", "--no-colors",
                   "--socket-timeout", "20", "--retries", "2", "--extractor-retries", "1"]
        if self.ffmpeg:
            command.extend(["--ffmpeg-location", str(Path(self.ffmpeg).parent)])
        return command

    def parse(self, task_id):
        with self.store.lock:
            task = self.store.tasks.get(task_id)
            if not task or task["status"] != "parsing":
                return
            url = task["url"]
        try:
            platform_for(url)
            command = self.base_command() + [
                "--skip-download", "--dump-single-json", "--no-warnings",
                "--playlist-items", "1", "--", url,
            ]
            with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
                process = subprocess.Popen(command, stdout=output, stderr=errors, start_new_session=True)
                with self.store.lock:
                    self.processes[task_id] = process
                try:
                    process.wait(timeout=100)
                except subprocess.TimeoutExpired:
                    stop_process(process, hard=True)
                    process.wait()
                    raise ValueError("解析超时，请检查视频链接和网络后重试。")
                errors.seek(0)
                error_text = errors.read(16000).decode("utf-8", errors="replace")
                if process.returncode:
                    raise ValueError(clean_error(error_text))
                if output.tell() > 16 * 1024 * 1024:
                    raise ValueError("平台返回的数据过大，当前仅支持单条视频解析。")
                output.seek(0)
                info = json.load(output)
            if info.get("_type") in {"playlist", "multi_video"} or info.get("entries"):
                raise ValueError("此链接包含多段内容。首版请使用单条视频或具体分 P 的详情链接。")
            formats = []
            for fmt in info.get("formats") or ([info] if info.get("url") else []):
                if fmt.get("has_drm") or fmt.get("ext") in {"mhtml", "json", "jpg", "png"}:
                    continue
                if fmt.get("vcodec") == "none" and fmt.get("acodec") == "none":
                    continue
                formats.append({
                    "id": str(fmt.get("format_id") or "0"), "ext": fmt.get("ext") or "",
                    "height": fmt.get("height"), "width": fmt.get("width"), "fps": fmt.get("fps"),
                    "vcodec": fmt.get("vcodec"), "acodec": fmt.get("acodec"),
                    "audio": False if fmt.get("acodec") == "none" else True if fmt.get("acodec") else None,
                    "size": fmt.get("filesize") or fmt.get("filesize_approx"),
                    "estimated": not bool(fmt.get("filesize")),
                    "note": str(fmt.get("format_note") or "")[:100],
                })
            if not formats:
                raise ValueError("没有可下载的非 DRM 格式，或当前账号没有访问权限。")
            with self.store.lock:
                current = self.store.tasks.get(task_id)
                if not current or current["status"] != "parsing":
                    return
                is_sample = url in SAMPLE_URLS
                self.store.update(task_id, status="ready", title="Flower · 花间一刻" if is_sample else str(info.get("title") or "未命名视频"),
                                  author="MDN · CC0 示例" if is_sample else str(info.get("uploader") or info.get("channel") or ""),
                                  duration=info.get("duration"),
                                  formats=formats, video_id=str(info.get("id") or ""),
                                  extractor=info.get("extractor_key") or "", error="")
                if current.get("auto_start") and not self.stopping.is_set():
                    self.action([task_id], "start")
        except (OSError, ValueError, json.JSONDecodeError) as error:
            with self.store.lock:
                current = self.store.tasks.get(task_id)
                if current and current["status"] == "parsing":
                    self.store.update(task_id, status="error", error=clean_error(str(error)), title="未能解析视频")
        finally:
            with self.store.lock:
                self.processes.pop(task_id, None)

    def format_selector(self, task):
        selected = task.get("selected_format", "auto")
        if selected != "auto":
            formats = {fmt["id"]: fmt for fmt in task["formats"]}
            if selected not in formats or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", selected):
                raise ValueError("所选格式已失效，请重新解析。")
            fmt = formats[selected]
            if fmt.get("vcodec") != "none" and fmt.get("acodec") == "none":
                if not self.ffmpeg:
                    raise ValueError("此格式需要 FFmpeg 合并音轨，请改选带音频的格式。")
                return selected + "+bestaudio/" + selected
            return selected
        height = {"1080": 1080, "720": 720, "480": 480}.get(task.get("quality"))
        condition = "[height<=%d]" % height if height else ""
        if not self.ffmpeg:
            return "best" + condition
        return "bv*" + condition + "+ba/b" + condition

    def action(self, task_ids, action, options=None):
        options = options or {}
        if not isinstance(task_ids, list) or len(task_ids) > MAX_LINKS:
            raise ValueError("每次最多操作 1000 项任务。")
        changed = 0
        with self.store.lock:
            if action == "remove" and any(
                    self.store.tasks.get(task_id, {}).get("status") in ACTIVE | {"parsing"} for task_id in task_ids):
                raise ValueError("请先暂停或取消正在运行的任务。未移除任何记录。")
            for task_id in task_ids:
                task = self.store.tasks.get(task_id)
                if not task:
                    continue
                status = task["status"]
                if action == "start":
                    if status not in {"ready", "paused", "error", "canceled"} or not task.get("formats"):
                        continue
                    values = {}
                    for key, choices in [("quality", {"best", "1080", "720", "480"}),
                                         ("container", {"original", "mp4", "mkv", "audio"})]:
                        value = options.get(key, task.get(key))
                        if value not in choices:
                            raise ValueError("无效的下载设置。")
                        values[key] = value
                    selected = options.get("selected_format", task.get("selected_format", "auto"))
                    if selected != "auto" and selected not in {fmt["id"] for fmt in task["formats"]}:
                        raise ValueError("无效的视频格式。")
                    values["selected_format"] = selected
                    if values["container"] != "original" and not self.ffmpeg:
                        raise ValueError("格式处理需要 FFmpeg，请选择保留源格式。")
                    task.update(values)
                    self.format_selector(task)
                    self.store.update(task_id, status="queued", error="", speed=None, eta=None)
                    self.download_queue.put(task_id)
                elif action in {"pause", "cancel"}:
                    if status not in ACTIVE | {"parsing"}:
                        continue
                    if action == "pause" and status == "parsing":
                        # Let metadata finish, but do not auto-start this batch item.
                        self.store.update(task_id, auto_start=False)
                        changed += 1
                        continue
                    event = self.cancel_events.get(task_id)
                    if event:
                        event.set()
                    self.store.update(task_id, status="paused" if action == "pause" and task.get("formats") else "canceled",
                                      speed=None, eta=None)
                    process = self.processes.get(task_id)
                    if process and process.poll() is None:
                        stop_process(process)
                elif action == "retry":
                    if status in ACTIVE | {"parsing"}:
                        continue
                    self.store.update(task_id, status="parsing", error="", title="正在重新读取视频信息…")
                    self.parsing.submit(self.parse, task_id)
                elif action == "remove":
                    if status in ACTIVE | {"parsing"}:
                        raise ValueError("请先暂停或取消正在运行的任务。移除记录不会删除视频文件。")
                    del self.store.tasks[task_id]
                    self.store.db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
                    self.store.db.commit()
                else:
                    raise ValueError("未知的任务操作。")
                changed += 1
            if action == "remove":
                self.store.prune_empty_batches()
        return {"changed": changed}

    def worker(self, index):
        while not self.stopping.is_set():
            if index >= self.store.settings["concurrency"]:
                self.stopping.wait(0.25)
                continue
            try:
                task_id = self.download_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                with self.store.lock:
                    task = self.store.tasks.get(task_id)
                    if not task or task["status"] != "queued":
                        continue
                    # A paused worker retains exclusive ownership until its process exits.
                    if task_id in self.processes:
                        self.download_queue.put(task_id)
                        self.stopping.wait(0.1)
                        continue
                    self.store.update(task_id, status="downloading", error="")
                self.download(task_id)
            finally:
                self.download_queue.task_done()

    def download(self, task_id):
        process = None
        event = threading.Event()
        last_save = 0
        final_path = None
        errors = []
        plan = []
        parts = {}
        try:
            with self.store.lock:
                task = copy.deepcopy(self.store.tasks[task_id])
                platform_for(task["url"])
                self.cancel_events[task_id] = event
                folder = Path(task.get("download_root") or self.store.settings["download_dir"]).expanduser().resolve()
                folder.mkdir(parents=True, exist_ok=True)
                self.store.update(task_id, download_root=str(folder))
            recipe = hashlib.sha256(json.dumps(
                [task["quality"], task["container"], task["selected_format"]]).encode()).hexdigest()[:6]
            command = self.base_command() + [
                "--newline", "--progress", "--progress-delta", "0.5",
                "--progress-template", "download:__PROGRESS__%(progress)j",
                "--print", "after_move:__FILE__%(filepath)j",
                "--print", "before_dl:__PLAN__%(requested_formats)j",
                "--no-simulate", "--continue", "--no-overwrites",
                "--windows-filenames",
                "--paths", str(folder), "--output", "%(title).100B [%(id)s]-" + task_id[:8] + "-" + recipe + ".%(ext)s",
                "--format", self.format_selector(task),
            ]
            if task.get("rate_limit_kbps"):
                command.extend(["--limit-rate", "%dK" % task["rate_limit_kbps"]])
            if task["container"] == "audio":
                command.extend(["--extract-audio", "--audio-format", "mp3"])
            elif task["container"] in {"mp4", "mkv"}:
                command.extend(["--merge-output-format", task["container"], "--remux-video", task["container"]])
            command.extend(["--", task["url"]])
            with self.store.lock:
                current = self.store.tasks.get(task_id)
                if event.is_set() or not current or current["status"] != "downloading":
                    return
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, encoding="utf-8", errors="replace", bufsize=1,
                                           start_new_session=True)
                self.processes[task_id] = process
            for line in process.stdout:
                if line.startswith("__PLAN__"):
                    try:
                        raw_plan = json.loads(line[len("__PLAN__"):].strip())
                        if isinstance(raw_plan, list):
                            plan = [{"id": str(item.get("format_id") or index),
                                     "size": item.get("filesize") or item.get("filesize_approx")}
                                    for index, item in enumerate(raw_plan)]
                    except (ValueError, TypeError):
                        pass
                elif line.startswith("__PROGRESS__"):
                    try:
                        progress = json.loads(line[len("__PROGRESS__"):])
                        total = progress.get("total_bytes") or progress.get("total_bytes_estimate")
                        downloaded = progress.get("downloaded_bytes") or 0
                        part_id = str((progress.get("info_dict") or {}).get("format_id") or "single")
                        parts[part_id] = {"downloaded": downloaded, "total": total,
                                          "finished": progress.get("status") == "finished"}
                        if len(plan) > 1:
                            expected = [parts.get(item["id"], {"downloaded": 0, "total": item["size"],
                                                              "finished": False}) for item in plan]
                            all_known = all(item["total"] for item in expected)
                            full_total = sum(item["total"] or 0 for item in expected) if all_known else None
                            full_downloaded = sum(item["downloaded"] for item in expected)
                            fraction = (full_downloaded / full_total if full_total else
                                        sum(1 if item["finished"] else item["downloaded"] / item["total"]
                                            if item["total"] else 0 for item in expected) / len(expected))
                            finished = all(item["finished"] for item in expected)
                            downloaded, total = full_downloaded, full_total
                        else:
                            fraction = downloaded / total if total else 0
                            finished = progress.get("status") == "finished"
                        pct = min(99.5, max(0, fraction * 100))
                        if time.monotonic() - last_save >= 0.4 or progress.get("status") == "finished":
                            with self.store.lock:
                                current = self.store.tasks.get(task_id)
                                if current and current["status"] in {"downloading", "processing"}:
                                    self.store.update(task_id, progress=pct, downloaded=downloaded, total=total,
                                                      progress_known=bool(total) or bool(plan),
                                                      total_estimated=not bool(progress.get("total_bytes")),
                                                      speed=None if progress.get("status") == "finished" else progress.get("speed"),
                                                      eta=progress.get("eta"),
                                                      status="processing" if finished else "downloading")
                            last_save = time.monotonic()
                    except (ValueError, TypeError):
                        pass
                elif line.startswith("__FILE__"):
                    final_path = Path(json.loads(line[len("__FILE__"):].strip())).resolve()
                elif "ERROR:" in line or "WARNING:" in line:
                    errors.append(line[-2000:])
                    errors = errors[-5:]
            code = process.wait()
            with self.store.lock:
                current = self.store.tasks.get(task_id)
                if not current or current["status"] not in {"downloading", "processing"} or event.is_set():
                    return
                if code:
                    raise ValueError(clean_error("\n".join(errors) or "下载未完成，请重试。"))
                if not final_path or not final_path.is_file() or folder not in final_path.parents or final_path.stat().st_size == 0:
                    raise ValueError("下载进程已结束，但未找到完整视频文件。请重新解析后重试。")
                measured = self.probe_file(final_path)
                self.store.update(task_id, status="completed", progress=100, filepath=str(final_path),
                                  filename=final_path.name, downloaded=final_path.stat().st_size,
                                  total=final_path.stat().st_size, speed=None, eta=None,
                                  completed=time.time(), error="", progress_known=True, total_estimated=False, **measured)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            with self.store.lock:
                task = self.store.tasks.get(task_id)
                if task and task["status"] in {"downloading", "processing"}:
                    self.store.update(task_id, status="error", error=clean_error(str(error)), speed=None, eta=None)
        finally:
            if process and process.poll() is None:
                stop_process(process)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    stop_process(process, hard=True)
                    process.wait()
            if process and process.stdout:
                process.stdout.close()
            with self.store.lock:
                self.processes.pop(task_id, None)
                self.cancel_events.pop(task_id, None)

    def probe_file(self, path):
        probe = executable("ffprobe")
        if not probe:
            return {}
        try:
            result = subprocess.run(
                [probe, "-v", "error", "-show_entries",
                 "format=duration:stream=width,height,codec_type,codec_name", "-of", "json", str(path)],
                capture_output=True, text=True, timeout=10, check=True)
            info = json.loads(result.stdout)
            streams = info.get("streams", [])
            video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
            audio = next((stream for stream in streams if stream.get("codec_type") == "audio"), {})
            measured = {"actual_format": {"width": video.get("width"), "height": video.get("height"),
                                        "vcodec": video.get("codec_name"), "acodec": audio.get("codec_name"),
                                        "ext": path.suffix.lstrip(".")}}
            if info.get("format", {}).get("duration"):
                measured["duration"] = float(info["format"]["duration"])
            return measured
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}

    def settings(self, values):
        accepted = {}
        for key, choices in [("default_quality", {"best", "1080", "720", "480"}),
                             ("container", {"original", "mp4", "mkv", "audio"})]:
            if key in values:
                if values[key] not in choices:
                    raise ValueError("设置值无效。")
                accepted[key] = values[key]
        if "concurrency" in values:
            count = values["concurrency"]
            if type(count) is not int or not 1 <= count <= 5:
                raise ValueError("同时下载数必须在 1 到 5 之间。")
            accepted["concurrency"] = count
        if "rate_limit_kbps" in values:
            rate = values["rate_limit_kbps"]
            if type(rate) is not int or not 0 <= rate <= 102400:
                raise ValueError("每项速度上限必须为 0 至 102400 KiB/s，0 表示不限速。")
            accepted["rate_limit_kbps"] = rate
        if "download_dir" in values:
            value = values["download_dir"]
            if not isinstance(value, str) or not value.strip():
                raise ValueError("请选择有效的保存目录。")
            path = Path(value).expanduser()
            if not path.is_absolute():
                raise ValueError("保存目录必须是完整路径。")
            path = path.resolve()
            path.mkdir(parents=True, exist_ok=True)
            if not os.access(path, os.W_OK):
                raise ValueError("没有此目录的写入权限。")
            accepted["download_dir"] = str(path)
        self.store.save_settings(accepted)
        return {"saved": True}

    def shutdown(self):
        self.stopping.set()
        with self.store.lock:
            for task_id, process in list(self.processes.items()):
                task = self.store.tasks.get(task_id)
                if task and task["status"] in ACTIVE | {"parsing"}:
                    self.store.update(task_id, status="paused" if task.get("formats") else "error",
                                      error="应用已退出，可在下次运行时重试。", speed=None, eta=None)
                if process.poll() is None:
                    stop_process(process)
        self.parsing.shutdown(wait=True, cancel_futures=True)
        for worker in self.workers:
            worker.join(timeout=8)
        self.engine_thread.join(timeout=1)


class Handler(BaseHTTPRequestHandler):
    server_version = "ShipianCommunity/0.1"

    def log_message(self, fmt, *args):
        # URLs and imported text can contain sensitive information.
        pass

    @property
    def manager(self):
        return self.server.manager

    def valid_host(self):
        return self.headers.get("Host") in {
            "127.0.0.1:%s" % self.server.server_port, "localhost:%s" % self.server.server_port,
        }

    def send_headers(self, status, content_type, size=None, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' data: https:; connect-src 'self'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def respond(self, value, status=200):
        payload = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_headers(status, "application/json; charset=utf-8", len(payload))
        self.wfile.write(payload)

    def authorized(self):
        if not self.valid_host():
            self.respond({"error": "Invalid host"}, 403)
            return False
        origin = self.headers.get("Origin")
        allowed = {"http://127.0.0.1:%s" % self.server.server_port,
                   "http://localhost:%s" % self.server.server_port}
        if origin and origin not in allowed:
            self.respond({"error": "跨站请求已阻止。"}, 403)
            return False
        supplied = self.headers.get("X-Local-Token", "").encode()
        if not secrets.compare_digest(supplied, self.manager.token.encode()):
            self.respond({"error": "本地会话无效。"}, 403)
            return False
        return True

    def do_GET(self):
        if not self.authorized():
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/api/state":
            return self.respond(self.manager.state(compact=parse_qs(parsed.query).get("compact") == ["1"]))
        if path.startswith("/api/task/"):
            task_id = path.rsplit("/", 1)[-1]
            with self.manager.store.lock:
                task = copy.deepcopy(self.manager.store.tasks.get(task_id))
            if not task:
                return self.respond({"error": "任务已移除。"}, 404)
            task.pop("filepath", None)
            task.pop("download_root", None)
            return self.respond(task)
        return self.respond({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.authorized():
            return
        try:
            if "application/json" not in self.headers.get("Content-Type", ""):
                raise ValueError("请求必须使用 JSON。")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("请求内容为空或超过 5 MB。")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("无效请求。")
            path = urlsplit(self.path).path
            if path == "/api/preview":
                result = extract_links(body.get("text", ""))
            elif path == "/api/tasks":
                result = self.manager.add(body.get("text", ""))
            elif path == "/api/import-file":
                result = self.manager.import_file(body.get("name"), body.get("text", ""))
            elif path == "/api/action":
                result = self.manager.action(body.get("ids", []), body.get("action"), body.get("options"))
            elif path == "/api/batches/remove":
                result = self.manager.remove_batch(body.get("id"), body.get("confirmed", False))
            elif path == "/api/settings":
                result = self.manager.settings(body)
            elif path == "/api/reveal":
                if sys.platform != "darwin":
                    raise ValueError("此系统暂不支持直接打开文件夹。")
                task_id = body.get("id")
                batch_id = body.get("batch_id")
                with self.manager.store.lock:
                    task = self.manager.store.tasks.get(task_id, {})
                    target = (task.get("filepath") if task_id else
                              self.manager.store.batches.get(batch_id, {}).get("folder") if batch_id else
                              self.manager.store.settings["download_dir"])
                if not target or not Path(target).exists():
                    raise ValueError("文件或目录不存在。")
                subprocess.Popen(["/usr/bin/open", "-R", str(target)] if task_id else ["/usr/bin/open", str(target)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                result = {"opened": True}
            else:
                return self.respond({"error": "Not found"}, 404)
            self.respond(result)
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as error:
            self.respond({"error": clean_error(str(error))}, 400)


def main():
    parser = argparse.ArgumentParser(description="拾片 · 社区版：本地下载引擎")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--download-dir", type=Path, required=True)
    args = parser.parse_args()
    token = os.environ.pop("SHIPIAN_SESSION_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        parser.error("请从拾片社区版应用启动本地引擎。")
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    service_lock = (args.data_dir / "service.lock").open("a")
    try:
        fcntl.flock(service_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("社区版资料库正在被另一进程使用。")
    manager = Manager(args.data_dir, args.download_dir, token=token)
    ports = [0] if args.port == 0 else range(args.port, min(args.port + 20, 65536))
    server = None
    for port in ports:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        manager.shutdown()
        raise SystemExit("没有可用的本地端口。")
    server.manager = manager
    server.daemon_threads = True
    url = "http://127.0.0.1:%s" % server.server_port
    print("SHIPIAN_URL=" + url, flush=True)
    print("仅在本机运行，关闭终端或按 Ctrl+C 停止。", flush=True)

    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        manager.shutdown()
        server.server_close()
        service_lock.close()


if __name__ == "__main__":
    main()
