import copy
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app

COMMONS_URL = "https://upload.wikimedia.org/wikipedia/commons/3/3d/Test-webM.webm"

class LinkTests(unittest.TestCase):
    def test_share_text_and_duplicate(self):
        result = app.extract_links(f"好视频 {COMMONS_URL}，还有\n{COMMONS_URL}")
        self.assertEqual(len(result["links"]), 1)
        self.assertEqual(result["duplicates"], 1)

    def test_commons_accepts_only_original_media_links(self):
        self.assertEqual(app.platform_for(COMMONS_URL), "commons")
        self.assertEqual(app.platform_for(COMMONS_URL + "#section"), "commons")
        for url in [COMMONS_URL + "?token=test", COMMONS_URL.replace("/3/3d/", "/4/3d/"),
                    COMMONS_URL.replace("/commons/", "/commons/transcoded/"),
                    COMMONS_URL.replace(".webm", ".html"),
                    "https://commons.wikimedia.org/wiki/File:Test-webM.webm"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                app.platform_for(url)

    def test_rejects_local_and_lookalike_domains(self):
        path = "/wikipedia/commons/3/3d/Test-webM.webm"
        for url in ["http://127.0.0.1/a", "http://localhost/a", "file:///tmp/test",
                    "https://upload.wikimedia.org.evil.test" + path, "http://upload.wikimedia.org" + path,
                    "https://user@upload.wikimedia.org" + path, "https://upload.wikimedia.org:443" + path]:
            with self.assertRaises(ValueError):
                app.platform_for(url)

    def test_sample_exact_address_only(self):
        self.assertEqual(app.platform_for(app.SAMPLE_URL), "sample")
        with self.assertRaises(ValueError):
            app.platform_for("https://media.w3.org/another-file.mp4")

    def test_batch_limit(self):
        with self.assertRaises(ValueError):
            app.extract_links("\n".join(f"{COMMONS_URL[:-5]}-{i}.webm" for i in range(1001)))

    def test_error_hides_url_and_home(self):
        value = app.clean_error("ERROR: failed " + str(Path.home()) + "/test https://x.com/video?token=secret")
        self.assertNotIn("secret", value)
        self.assertNotIn(str(Path.home()), value)

    def test_login_error_describes_public_scope(self):
        self.assertIn("无需登录", app.clean_error("ERROR: please sign in"))


def task_fixture():
    return {
        "id": "test-id", "url": app.SAMPLE_URL,
        "platform": "sample", "created": time.time(), "title": "test",
        "author": "", "thumbnail": "", "duration": None, "status": "ready",
        "progress": 0, "downloaded": 0, "total": None, "speed": None, "eta": None,
        "error": "", "filename": "", "quality": "best", "container": "original", "selected_format": "auto",
        "formats": [
            {"id": "137", "height": 1080, "width": 1920, "fps": 30, "ext": "mp4", "vcodec": "h264",
             "acodec": "none", "size": 100, "estimated": True, "note": ""},
            {"id": "18", "height": 360, "width": 640, "fps": 30, "ext": "mp4", "vcodec": "h264",
             "acodec": "aac", "size": 100, "estimated": False, "note": ""},
        ],
    }


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        with patch.object(app.Manager, "check_engine"):
            self.manager = app.Manager(self.directory / "data", self.directory / "downloads")
        self.manager.engine = "/mock/yt-dlp"
        self.manager.ffmpeg = "/mock/ffmpeg"
        self.manager.store.settings["concurrency"] = 0
        self.task = task_fixture()
        self.manager.store.save(self.task)

    def tearDown(self):
        self.manager.shutdown()
        self.manager.store.db.close()
        self.temp.cleanup()

    def test_selected_video_adds_audio(self):
        self.task["selected_format"] = "137"
        self.assertEqual(self.manager.format_selector(self.task), "137+bestaudio/137")

    def test_progressive_format_does_not_add_audio(self):
        self.task["selected_format"] = "18"
        self.assertEqual(self.manager.format_selector(self.task), "18")

    def test_missing_ffmpeg_rejects_video_only(self):
        self.manager.ffmpeg = None
        self.task["selected_format"] = "137"
        with self.assertRaises(ValueError):
            self.manager.format_selector(self.task)

    def test_quality_cap(self):
        self.task["quality"] = "720"
        self.assertEqual(self.manager.format_selector(self.task), "bv*[height<=720]+ba/b[height<=720]")

    def test_invalid_format_rejected(self):
        self.task["selected_format"] = "137;echo secret"
        with self.assertRaises(ValueError):
            self.manager.format_selector(self.task)

    def test_public_state_hides_disk_paths(self):
        self.task.update(filepath="/secret/path.mp4", download_root="/secret")
        self.manager.store.save(self.task)
        state = self.manager.state()
        self.assertNotIn("filepath", state["tasks"][0])
        self.assertNotIn("download_root", state["tasks"][0])

    def test_thousand_task_file_queue_pause_and_resume(self):
        # Exercise queue/database scale without sending 1,000 requests to a website.
        text = "\n".join(f"{COMMONS_URL[:-5]}-{index}.webm" for index in range(1000))
        with patch.object(self.manager.parsing, "submit"):
            result = self.manager.import_file("queue-capacity.txt", text)
        self.assertEqual(result["added"], 1000)
        ids = result["ids"]
        for task_id in ids:
            self.manager.store.tasks[task_id].update(status="ready", formats=self.task["formats"])
        self.assertEqual(self.manager.action(ids, "start")["changed"], 1000)
        self.assertEqual(self.manager.download_queue.qsize(), 1000)
        self.assertEqual(self.manager.action(ids, "pause")["changed"], 1000)
        state = self.manager.state()
        batch = next(item for item in state["batches"] if item["id"] == result["batch"]["id"])
        self.assertEqual(batch["summary"]["count"], 1000)
        self.assertEqual(batch["summary"]["active"], 0)
        self.assertEqual(batch["summary"]["speed"], 0)
        self.assertEqual(sum(task["status"] == "paused" for task in state["tasks"]), 1000)
        self.assertEqual(self.manager.action(ids, "start")["changed"], 1000)
        self.assertEqual(sum(task["status"] == "queued" for task in self.manager.state()["tasks"]), 1000)
        self.assertEqual(self.manager.store.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1001)

    def test_pause_queued_resume(self):
        self.manager.action(["test-id"], "start")
        self.assertEqual(self.task["status"], "queued")
        self.manager.action(["test-id"], "pause")
        self.assertEqual(self.task["status"], "paused")
        self.manager.action(["test-id"], "start")
        self.assertEqual(self.task["status"], "queued")

    def test_remove_keeps_download(self):
        media = self.directory / "video.mp4"
        media.write_bytes(b"test media")
        self.task.update(status="completed", filepath=str(media))
        self.manager.action(["test-id"], "remove")
        self.assertTrue(media.exists())
        self.assertNotIn("test-id", self.manager.store.tasks)

    def make_batch(self):
        with patch.object(self.manager.parsing, "submit"):
            return self.manager.import_file("batch-delete.txt", app.SAMPLE_URL)

    def test_unfinished_batch_requires_confirmation_without_side_effects(self):
        result = self.make_batch()
        with patch("app.stop_process") as stop:
            response = self.manager.remove_batch(result["batch"]["id"])
        self.assertTrue(response["requires_confirmation"])
        self.assertEqual(response["unfinished"], 1)
        self.assertIn(result["ids"][0], self.manager.store.tasks)
        self.assertIn(result["batch"]["id"], self.manager.store.batches)
        stop.assert_not_called()

    def test_confirmed_batch_removal_stops_only_its_tasks_and_keeps_files(self):
        result = self.make_batch()
        task_id = result["ids"][0]
        folder = Path(result["batch"]["folder"])
        media = folder / "existing.mp4"
        partial = folder / "existing.mp4.part"
        media.write_bytes(b"complete")
        partial.write_bytes(b"partial")
        process = object()
        event = threading.Event()
        self.manager.processes[task_id] = process
        self.manager.cancel_events[task_id] = event
        with patch("app.stop_process") as stop:
            removed = self.manager.remove_batch(result["batch"]["id"], confirmed=True)
        self.manager.processes.pop(task_id)
        self.assertEqual(removed["removed"], 1)
        stop.assert_called_once_with(process)
        self.assertTrue(event.is_set())
        self.assertEqual(media.read_bytes(), b"complete")
        self.assertEqual(partial.read_bytes(), b"partial")
        self.assertIn("test-id", self.manager.store.tasks)
        self.assertNotIn(task_id, self.manager.store.tasks)
        self.assertNotIn(result["batch"]["id"], self.manager.store.batches)
        self.assertEqual(self.manager.store.db.execute("SELECT count(*) FROM batches").fetchone()[0], 0)

    def test_completed_batch_removal_needs_no_second_confirmation(self):
        result = self.make_batch()
        self.manager.store.update(result["ids"][0], status="completed")
        response = self.manager.remove_batch(result["batch"]["id"])
        self.assertEqual(response["removed"], 1)

    def test_remove_last_record_prunes_empty_batch(self):
        result = self.make_batch()
        self.manager.store.update(result["ids"][0], status="paused")
        self.manager.action(result["ids"], "remove")
        self.assertNotIn(result["batch"]["id"], self.manager.store.batches)
        self.assertTrue(Path(result["batch"]["folder"]).is_dir())

    def test_mixed_active_remove_is_rejected_before_any_record_is_deleted(self):
        result = self.make_batch()
        with self.assertRaises(ValueError):
            self.manager.action(["test-id", result["ids"][0]], "remove")
        self.assertIn("test-id", self.manager.store.tasks)
        self.assertIn(result["ids"][0], self.manager.store.tasks)
        self.assertIn(result["batch"]["id"], self.manager.store.batches)

    def test_startup_prunes_only_empty_batch_records(self):
        result = self.make_batch()
        self.manager.store.save_batch({"id": "empty", "name": "empty", "created": 0})
        before = set(self.manager.store.tasks)
        other = app.Store(self.directory / "data", self.directory / "downloads")
        self.assertEqual(set(other.tasks), before)
        self.assertNotIn("empty", other.batches)
        self.assertIn(result["batch"]["id"], other.batches)
        other.db.close()

    def test_compact_state_keeps_summary_and_fetchable_format_metadata(self):
        full = self.manager.state()
        compact = self.manager.state(compact=True)
        self.assertEqual(full["summary"], compact["summary"])
        self.assertTrue(compact["tasks"][0]["has_formats"])
        self.assertEqual(compact["tasks"][0]["formats"], [])
        self.assertEqual(len(self.manager.store.tasks["test-id"]["formats"]), 2)

    def test_queue_eta_updates_from_observed_throughput(self):
        self.task.update(status="downloading", total=1000, downloaded=100, speed=100)
        queued = dict(task_fixture(), id="queued", status="queued", total=1000, downloaded=0)
        self.manager.store.save(queued)
        first = {item["id"]: item for item in self.manager.state()["tasks"]}
        self.assertEqual(first["test-id"]["eta_seconds"], 9)
        self.assertGreaterEqual(first["queued"]["eta_seconds"], 10)
        self.task["downloaded"] = 500
        second = {item["id"]: item for item in self.manager.state()["tasks"]}
        self.assertEqual(second["test-id"]["eta_seconds"], 5)

    def test_unknown_queue_size_does_not_emit_infinity(self):
        self.task.update(status="downloading", total=100, speed=10)
        for index in range(3):
            self.manager.store.save(dict(task_fixture(), id="queued%d" % index, status="queued",
                                         formats=[], created=index))
        state = self.manager.state()
        json.dumps(state, allow_nan=False)
        self.assertTrue(all(item["eta_seconds"] is None for item in state["tasks"] if item["status"] == "queued"))

    def test_settings_reject_relative_directory_and_invalid_concurrency(self):
        for values in [{"download_dir": "../outside"}, {"concurrency": 6}, {"concurrency": True}]:
            with self.assertRaises(ValueError):
                self.manager.settings(values)

    def test_settings_persist(self):
        self.manager.settings({"concurrency": 2, "rate_limit_kbps": 512})
        other = app.Store(self.directory / "data", self.directory / "downloads")
        self.assertEqual(other.settings["concurrency"], 2)
        self.assertEqual(other.settings["rate_limit_kbps"], 512)
        other.db.close()

    def test_engine_ignores_user_configuration_and_plugins(self):
        command = self.manager.base_command()
        self.assertIn("--ignore-config", command)
        self.assertIn("--no-plugin-dirs", command)
        self.assertEqual(command[command.index("--use-extractors") + 1], "Generic")
        self.assertNotIn("--cookies", command)

    def test_disallowed_stored_url_never_starts_external_transfer(self):
        self.task.update(url="https://example.invalid/file.mp4", status="parsing")
        with patch("app.subprocess.Popen") as popen:
            self.manager.parse(self.task["id"])
            self.assertEqual(self.task["status"], "error")
            self.task["status"] = "downloading"
            self.manager.download(self.task["id"])
            self.assertEqual(self.task["status"], "error")
            popen.assert_not_called()

    def test_restart_recovers_active_state(self):
        self.task["status"] = "downloading"
        self.manager.store.save(self.task)
        other = app.Store(self.directory / "data", self.directory / "downloads")
        self.assertEqual(other.tasks["test-id"]["status"], "paused")
        other.db.close()

    def test_file_import_creates_named_folder_and_autostart_tasks(self):
        with patch.object(self.manager.parsing, "submit"):
            result = self.manager.import_file("我的收藏.txt", app.SAMPLE_URL + "\n" + app.SAMPLE_URL)
        batch = result["batch"]
        self.assertEqual(Path(batch["folder"]).name, "我的收藏")
        self.assertTrue(Path(batch["folder"]).is_dir())
        self.assertEqual(result["added"], 1)
        self.assertEqual(result["duplicates"], 1)
        task = self.manager.store.tasks[result["ids"][0]]
        self.assertEqual(task["batch_id"], batch["id"])
        self.assertTrue(task["auto_start"])
        self.assertEqual(task["download_root"], batch["folder"])

    def test_each_file_has_independent_downloads(self):
        with patch.object(self.manager.parsing, "submit"):
            first = self.manager.import_file("片单.txt", app.SAMPLE_URL)
            second = self.manager.import_file("片单.txt", app.SAMPLE_URL)
        self.assertEqual(first["added"], 1)
        self.assertEqual(second["added"], 1)
        self.assertEqual(Path(second["batch"]["folder"]).name, "片单 (2)")
        self.assertNotEqual(first["batch"]["id"], second["batch"]["id"])

    def test_invalid_or_empty_file_does_not_create_folder(self):
        for name, text in [("test.exe", app.SAMPLE_URL), ("empty.txt", "没有链接")]:
            with self.assertRaises(ValueError):
                self.manager.import_file(name, text)
        self.assertEqual(len(self.manager.store.batches), 0)

    def test_file_name_cannot_escape_download_root(self):
        with patch.object(self.manager.parsing, "submit"):
            result = self.manager.import_file("../../outside.txt", app.SAMPLE_URL)
        folder = Path(result["batch"]["folder"]).resolve()
        self.assertEqual(folder.parent, (self.directory / "downloads").resolve())

    def test_batch_persists_and_appears_in_state(self):
        with patch.object(self.manager.parsing, "submit"):
            result = self.manager.import_file("batch.txt", app.SAMPLE_URL)
        other = app.Store(self.directory / "data", self.directory / "downloads")
        self.assertIn(result["batch"]["id"], other.batches)
        other.db.close()
        batch = self.manager.state()["batches"][0]
        self.assertEqual(batch["summary"]["count"], 1)
        self.assertEqual(batch["summary"]["completed"], 0)

    def test_autostart_after_successful_parse(self):
        self.task.update(status="parsing", auto_start=True)
        payload = {"title": "Test", "formats": [
            {"format_id": "good", "ext": "mp4", "vcodec": "h264", "acodec": "aac"}]}
        class FakeProcess:
            returncode = 0
            def __init__(self, command, stdout, stderr, **kwargs):
                stdout.write(json.dumps(payload).encode())
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        with patch("app.subprocess.Popen", FakeProcess):
            self.manager.parse(self.task["id"])
        self.assertEqual(self.task["status"], "queued")

    def test_pause_during_parse_disables_autostart_without_losing_metadata(self):
        self.task.update(status="parsing", auto_start=True)
        self.manager.action([self.task["id"]], "pause")
        self.assertEqual(self.task["status"], "parsing")
        self.assertFalse(self.task["auto_start"])

    def test_rate_limit_validation(self):
        self.manager.settings({"rate_limit_kbps": 128})
        self.assertEqual(self.manager.store.settings["rate_limit_kbps"], 128)
        for value in [-1, 102401, True, "128"]:
            with self.assertRaises(ValueError):
                self.manager.settings({"rate_limit_kbps": value})

    def test_multistream_progress_counts_video_and_audio(self):
        self.task["status"] = "downloading"
        updates = []
        original = self.manager.store.update
        def record(task_id, **values):
            if "progress" in values:
                updates.append(values["progress"])
            original(task_id, **values)
        lines = [
            "__PLAN__" + json.dumps([{"format_id": "v", "filesize": 100}, {"format_id": "a", "filesize": 100}]),
            "__PROGRESS__" + json.dumps({"info_dict": {"format_id": "v"}, "status": "finished",
                                         "downloaded_bytes": 100, "total_bytes": 100}),
            "__PROGRESS__" + json.dumps({"info_dict": {"format_id": "a"}, "status": "finished",
                                         "downloaded_bytes": 100, "total_bytes": 100}),
            '__FILE__"/nonexistent/test.mp4"',
        ]
        class FakeProcess:
            returncode = 0
            def __init__(self, command, **kwargs): self.stdout = io.StringIO("\n".join(lines) + "\n")
            def wait(self, timeout=None): return 0
            def poll(self): return 0
        with patch("app.subprocess.Popen", FakeProcess), patch.object(self.manager.store, "update", side_effect=record):
            self.manager.download(self.task["id"])
        self.assertEqual(updates[0], 50)
        self.assertEqual(updates[1], 99.5)

    def test_parse_uses_real_formats_only(self):
        self.task.update(status="parsing", url=COMMONS_URL, platform="commons")
        payload = {"title": "Fixture title", "id": "fixture", "formats": [
            {"format_id": "good", "ext": "mp4", "height": 720, "vcodec": "h264", "acodec": "aac"},
            {"format_id": "drm", "ext": "mp4", "has_drm": True},
        ]}

        class FakeProcess:
            returncode = 0
            def __init__(self, command, stdout, stderr, **kwargs):
                stdout.write(json.dumps(payload).encode())
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0

        with patch("app.subprocess.Popen", FakeProcess):
            self.manager.parse(self.task["id"])
        self.assertEqual(self.task["status"], "ready")
        self.assertEqual([fmt["id"] for fmt in self.task["formats"]], ["good"])
        self.assertEqual(self.task["title"], "Fixture title")

    def test_download_requires_existing_nonempty_file(self):
        self.task["status"] = "downloading"

        class FakeProcess:
            returncode = 0
            def __init__(self, command, **kwargs):
                self.stdout = io.StringIO('__FILE__"/nonexistent/pretend.mp4"\n')
            def wait(self, timeout=None):
                return 0
            def poll(self):
                return 0

        with patch("app.subprocess.Popen", FakeProcess):
            self.manager.download(self.task["id"])
        self.assertEqual(self.task["status"], "error")
        self.assertIn("完整视频", self.task["error"])


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        with patch.object(app.Manager, "check_engine"):
            cls.manager = app.Manager(Path(cls.temp.name) / "data", Path(cls.temp.name) / "downloads")
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.server.manager = cls.manager
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.manager.shutdown()
        cls.manager.store.db.close()
        cls.temp.cleanup()

    def request(self, path, payload=None, token=True, origin=None):
        headers = {}
        if token:
            headers["X-Local-Token"] = self.manager.token
        if origin:
            headers["Origin"] = origin
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        return urlopen(Request(self.base + path, data=data, headers=headers), timeout=5)

    def test_state(self):
        with self.request("/api/state") as response:
            state = json.load(response)
            self.assertEqual(state["app"], "shipian-community")
            self.assertNotIn("token", state)
            self.assertNotIn("cookies", state)

    def test_read_requires_token(self):
        for path in ["/api/state", "/api/task/test-id"]:
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                self.request(path, token=False)
            self.assertEqual(error.exception.code, 403)

    def test_removed_post_routes_are_unavailable_even_with_token(self):
        for path in ["/api/cookies", "/api/cookies/remove", "/api/pick-folder"]:
            with self.subTest(path=path), self.assertRaises(HTTPError) as error:
                self.request(path, {"text": "synthetic-credential"})
            self.assertEqual(error.exception.code, 404)

    def test_compact_http_state_and_on_demand_formats(self):
        task = task_fixture()
        self.manager.store.save(task)
        try:
            with self.request("/api/state?compact=1") as response:
                state = json.load(response)
            row = next(item for item in state["tasks"] if item["id"] == task["id"])
            self.assertEqual(row["formats"], [])
            self.assertTrue(row["has_formats"])
            with self.request("/api/task/" + task["id"]) as response:
                self.assertEqual(len(json.load(response)["formats"]), 2)
        finally:
            self.manager.action([task["id"]], "remove")

    def test_batch_remove_http_confirmation_contract(self):
        with patch.object(self.manager.parsing, "submit"):
            result = self.manager.import_file("http-confirm.txt", app.SAMPLE_URL)
        batch_id = result["batch"]["id"]
        try:
            with self.request("/api/batches/remove", {"id": batch_id}) as response:
                self.assertTrue(json.load(response)["requires_confirmation"])
            self.assertIn(result["ids"][0], self.manager.store.tasks)
            with self.request("/api/batches/remove", {"id": batch_id, "confirmed": True}) as response:
                self.assertEqual(json.load(response)["removed"], 1)
            self.assertNotIn(batch_id, self.manager.store.batches)
        finally:
            self.manager.remove_batch(batch_id, confirmed=True)

    def test_write_requires_token(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/api/preview", {"text": app.SAMPLE_URL}, token=False)
        self.assertEqual(error.exception.code, 403)

    def test_write_rejects_foreign_origin(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/api/preview", {"text": app.SAMPLE_URL}, origin="https://evil.test")
        self.assertEqual(error.exception.code, 403)

    def test_dns_rebinding_host_rejected(self):
        with self.assertRaises(HTTPError) as error:
            urlopen(Request(self.base + "/api/state", headers={"Host": "evil.test"}), timeout=5)
        self.assertEqual(error.exception.code, 403)

    def test_preview(self):
        with self.request("/api/preview", {"text": app.SAMPLE_URL}) as response:
            self.assertEqual(json.load(response)["links"][0]["platform"], "sample")

    def test_cannot_read_project_files(self):
        for path in ["/", "/app.js", "/app.py", "/.runtime/library.sqlite3", "/api/file/test-id"]:
            with self.assertRaises(HTTPError) as error:
                self.request(path)
            self.assertEqual(error.exception.code, 404)

    def test_security_headers(self):
        with self.request("/api/state") as response:
            self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")


class SummaryTests(unittest.TestCase):
    def test_total_eta_includes_queued_work_and_uses_current_speed(self):
        tasks = [dict(task_fixture(), status="downloading", total=1000, downloaded=500, speed=100),
                 dict(task_fixture(), status="queued", total=1500, downloaded=0)]
        result = app.summarize(tasks)
        self.assertEqual(result["eta_seconds"], 20)
        self.assertEqual(result["estimated_total_bytes"], 2500)
        self.assertEqual(result["known_total_bytes"], 2500)

    def test_paused_or_processing_work_has_no_false_finish_time(self):
        for status in ["paused", "error", "processing", "parsing", "ready"]:
            result = app.summarize([dict(task_fixture(), status=status, total=1000, speed=100)])
            self.assertIsNone(result["eta_seconds"])

    def test_size_estimate_and_unknown_size_are_explicit(self):
        known = dict(task_fixture(), selected_format="18")
        unknown = dict(task_fixture(), id="unknown", formats=[])
        result = app.summarize([known, unknown])
        self.assertIsNone(result["estimated_total_bytes"])
        self.assertEqual(result["known_total_bytes"], 100)
        self.assertEqual(result["unknown_total_count"], 1)
        self.assertTrue(result["size_estimated"])

    def test_completed_eta_is_zero_and_stale_speeds_are_ignored(self):
        result = app.summarize([dict(task_fixture(), status="completed", total=100, downloaded=100, speed=500)])
        self.assertEqual(result["eta_seconds"], 0)
        self.assertEqual(result["speed"], 0)

    def test_known_sizes_are_byte_weighted(self):
        tasks = [dict(task_fixture(), downloaded=50, total=100, progress=50, status="downloading", speed=20),
                 dict(task_fixture(), downloaded=300, total=300, progress=100, status="completed", speed=99)]
        result = app.summarize(tasks)
        self.assertEqual(result["progress"], 87.5)
        self.assertEqual(result["speed"], 20)
        self.assertEqual(result["progress_basis"], "bytes")

    def test_unknown_sizes_are_explicit_task_estimate(self):
        tasks = [dict(task_fixture(), progress=50, total=None),
                 dict(task_fixture(), progress=100, total=300, status="completed")]
        result = app.summarize(tasks)
        self.assertEqual(result["progress"], 75)
        self.assertIsNone(result["total_bytes"])
        self.assertEqual(result["progress_basis"], "tasks")
        self.assertEqual(result["unknown_size"], 1)

    def test_no_transfers_means_zero_speed(self):
        self.assertEqual(app.summarize([dict(task_fixture(), status="processing", speed=500)])["speed"], 0)
        self.assertEqual(app.summarize([])["progress"], 0)


if __name__ == "__main__":
    unittest.main()
