"""The copy task API (apps/copytasks/views.py): admins only, what it checks before a task is made, and what the page
gets back."""

import os
from unittest import mock

from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.activity.describe import describe
from apps.activity.models import ActivityLog

from .. import runner
from ..models import CopyFailure, CopyLog, CopyTask
from .test_runner import CopyTestCase, options

API = "/api/v1/manage/copy-tasks/"
Status = CopyTask.Status


class ApiTestCase(CopyTestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient(enforce_csrf_checks=True)
        self.login(self.admin)

    def login(self, user):
        self.client.force_login(user)
        response = self.client.get("/api/v1/session/")
        self.client.credentials(HTTP_X_CSRFTOKEN=response.json()["csrf_token"])

    def create(self, **changes):
        data = options(source=self.source.pk, target=self.target.pk)
        data.update(changes)
        return self.client.post(API, data, format="json")


class PermissionTests(ApiTestCase):
    def test_admins_only(self):
        with mock.patch.object(runner, "start_thread"):
            task_id = self.create().json()["id"]
        paths = [("get", API), ("post", API), ("get", f"{API}{task_id}/"), ("get", f"{API}{task_id}/failures/"),
                 ("get", f"{API}{task_id}/log/"),
                 ("post", f"{API}{task_id}/stop/"), ("post", f"{API}{task_id}/resume/"), ("get", f"{API}storages/"),
                 ("get", f"{API}folders/?storage={self.source.pk}")]
        member = User.objects.create_user("bob", password="pw-bob-2026")
        for user in (None, member):
            client = APIClient()
            if user is not None:
                client.force_login(user)
            for method, path in paths:
                with self.subTest(user=user, method=method, path=path):
                    response = getattr(client, method)(path, {}, format="json")
                    self.assertIn(response.status_code, (401, 403))
        self.assertEqual(CopyTask.objects.count(), 1)


class CreateTests(ApiTestCase):
    def test_creates_and_runs_it(self):
        response = self.create(threads=3, speed_limit=1024 * 1024, same_name="skip", retries=0)
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["status"], Status.DONE)
        self.assertEqual(data["files"], {"total": 4, "copied": 4, "skipped": 0, "failed": 0})
        self.assertEqual((data["threads"], data["speed_limit"], data["same_file"], data["same_name"], data["retries"]),
                         (3, 1024 * 1024, "skip", "skip", 0))
        self.assertEqual(data["source"], {"id": self.source.pk, "name": "存储 src", "key": "src"})
        self.assertEqual(data["created_by"], {"id": self.admin.pk, "username": "admin"})
        self.assertEqual((data["can_stop"], data["can_resume"], data["current"], data["failures_count"]), (False, False, [], 0))
        entry = ActivityLog.objects.get(kind=ActivityLog.Kind.CREATE_COPY_TASK)
        self.assertEqual((entry.actor, entry.storage, entry.path, entry.to_path), (self.admin, self.source, "/", "/"))
        self.assertEqual(entry.detail, {"task": data["id"], "to_storage": "存储 dst", "to_storage_id": self.target.pk,
                                        "threads": 3, "speed_limit": 1024 * 1024, "same_file": "skip",
                                        "same_name": "skip", "retries": 0})
        self.assertEqual(describe(entry), f"任务 #{data['id']}；→ 存储 dst：/；3 个线程，限速 1.0\xa0MB/秒，"
                                          "相同文件：跳过，同名文件：跳过，重试 0 次")

    def test_defaults(self):
        """What the body may leave out (not the paths); "" is the root, as "/" is."""
        with mock.patch.object(runner, "start_thread"):
            response = self.client.post(API, {"source": self.source.pk, "target": self.target.pk, "source_path": "",
                                              "target_path": "/"}, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual((data["source_path"], data["target_path"], data["threads"], data["speed_limit"],
                          data["same_file"], data["same_name"], data["retries"]), ("/", "/", 4, 0, "skip", "overwrite", 3))
        self.assertEqual((data["status"], data["scanning"], data["can_stop"]), (Status.RUNNING, True, True))

    def test_the_paths_are_needed(self):
        """A path left out or misspelt was the root (API-01's class): the whole source storage was copied, or the
        source folder into the target's root, over the files of the same name and another size there. A name
        that isn't a setting was ignored (API-05's class): "sameName": "skip" made a task that overwrote them."""
        self.files(self.dst, {"docs/b.txt": b"OLD CONTENT, other size"})
        needed, unknown = "该字段是必填项。", "复制任务没有这一项设置。"
        for body, errors in (
            ({"source_path": "/docs", "targetPath": "/backup/2026"}, {"target_path": [needed], "targetPath": [unknown]}),
            ({"sourcePath": "/docs", "target_path": "/"}, {"source_path": [needed], "sourcePath": [unknown]}),
            ({}, {"source_path": [needed], "target_path": [needed]}),
            ({"source_path": "/", "target_path": "/", "sameName": "skip"}, {"sameName": [unknown]}),
        ):
            with self.subTest(body=body):
                response = self.client.post(API, {"source": self.source.pk, "target": self.target.pk, **body}, format="json")
                self.assertEqual((response.status_code, response.json()), (400, errors))
        # A form without them, too.
        response = self.client.post(API, {"source": str(self.source.pk), "target": str(self.target.pk)}, format="multipart")
        self.assertEqual((response.status_code, sorted(response.json())), (400, ["source_path", "target_path"]))
        # 20 named at most, each name cut at 100 characters.
        response = self.create(**{f"{n:02}" + "x" * 200: 1 for n in range(30)})
        self.assertEqual((response.status_code, len(response.json()), {len(name) for name in response.json()}),
                         (400, 20, {100}))
        self.assertEqual(CopyTask.objects.count(), 0)
        self.assertEqual((self.dst / "docs" / "b.txt").read_bytes(), b"OLD CONTENT, other size")
        self.assertFalse((self.dst / "backup").exists())

    def test_refused(self):
        disabled = self.storage("off", "local", self.folder("off"), enabled=False)
        readonly = self.storage("ro", "test-copy-readonly", self.folder("ro"))
        strict = self.storage("strict", "test-copy-strict", self.folder("strict"))
        self.files(self.src, {"file.txt": b"x", "f#g/h.txt": b"h"})
        self.files(self.dst, {"docs": b"a file"})
        cases = [
            ({"source": 999}, "source", "没有这个存储源。"),
            ({"source": "x"}, "source", "请选择从哪个存储源复制。"),
            ({"target": None}, "target", "请选择复制到哪个存储源。"),
            ({"source": disabled.pk}, "source", "这个存储源已停用，请先启用它。"),
            ({"target": readonly.pk}, "target", "不能复制到这个存储源：它是只读的，或者不能上传文件。"),
            ({"source_path": "/a/../b"}, "source_path", "路径里不能有 . 或 .. 这样只有点和空格的一段。"),
            ({"source_path": "/missing"}, "source_path", "这个文件夹不存在。"),
            ({"source_path": "/file.txt"}, "source_path", "这是一个文件，不是文件夹。"),
            ({"target_path": "/x/" * 300}, "target_path", "路径的层数太多（最多 256 层）。"),
            ({"target_path": "/docs"}, "target_path", "这是一个文件，不是文件夹。"),
            ({"source_path": "/docs"}, "target_path", "这个文件夹里有一个和源文件夹同名的文件（docs）。"),
            ({"source_path": "/f#g", "target": strict.pk}, "source_path",
             "目标存储源不能用这个文件夹的名字：这种存储的名字里不能有这些字符：#"),
            ({"threads": 0}, "threads", "线程数：1 到 16 的整数。"),
            ({"threads": 17}, "threads", "线程数：1 到 16 的整数。"),
            ({"threads": True}, "threads", "线程数：1 到 16 的整数。"),
            ({"speed_limit": -1}, "speed_limit", "限速的单位是字节每秒：0（不限）到 10.0\xa0GB 的整数。"),
            ({"retries": 11}, "retries", "重试次数：0 到 10 的整数。"),
            ({"same_file": "rename"}, "same_file", "只能是 skip（跳过）或 overwrite（覆盖）。"),
        ]
        for changes, field, message in cases:
            with self.subTest(changes=changes):
                response = self.create(**changes)
                self.assertEqual(response.status_code, 400, response.content)
                if message:
                    self.assertEqual(response.json(), {field: [message]})
        self.assertEqual(CopyTask.objects.count(), 0)

    def test_the_folders_it_makes(self):
        """The folders of target_path that aren't there yet are made by the task: their names get the rules for new
        names, as the files API's new folders and uploads do (SEC-07's class: text-direction marks, control
        characters and \\ made it into the target). The folders there already are used as they are. Neither path
        has a part of only dots between backslashes, as for the files API: a server on Windows takes /x\\..\\y for /y."""
        refused = "目标存储源不能用这个文件夹的名字：{}"
        bidi = "名字里不能有文字方向控制符（发现了 U+202E）：它会让名字显示成另一个样子。"
        control = "名字里不能有换行、制表符这类控制字符。"
        for target_path, problem in (("/invoice\u202etxt.exe/line\nbreak", bidi), ("/backup/line\nbreak", control),
                                     ("/x\tx/y", control), ("/x\x1b[31m", control), ("/a\\b", "名字里不能有 \\。")):
            with self.subTest(target_path=target_path):
                response = self.create(source_path="/docs", target_path=target_path)
                self.assertEqual((response.status_code, response.json()), (400, {"target_path": [refused.format(problem)]}))
        for field, path in (("target_path", "/x\\..\\y"), ("source_path", "/docs\\..\\docs"), ("target_path", "/x\\ . ")):
            with self.subTest(path=path):
                response = self.create(**{field: path})
                self.assertEqual((response.status_code, response.json()), (400, {field: ["路径不对：不能有 . 或 .. 这样的一段。"]}))
        response = self.client.get(f"{API}folders/", {"storage": self.source.pk, "path": "/x\\..\\docs"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(CopyTask.objects.count(), 0)
        self.assertEqual(list(self.dst.iterdir()), [])
        # A folder there already keeps its name; one made in it doesn't get such a name.
        self.files(self.dst, {"odd\u202ename/": None})
        response = self.create(source_path="/docs", target_path="/odd\u202ename/x\u202ey")
        self.assertEqual(response.json(), {"target_path": [refused.format(bidi)]})
        with mock.patch.object(runner, "start_thread"):
            response = self.create(source_path="/docs", target_path="/odd\u202ename/new")
        self.assertEqual((response.status_code, response.json()["target_path"]), (201, "/odd\u202ename/new/docs"))

    def test_folders_of_one_storage_apart(self):
        """In the same storage source, the source folder and its copy (the folder of its name in the target folder)."""
        same = {"target": self.source.pk}
        self.files(self.src, {"docs/docs/": None})
        refused = [("/docs", "/docs/deep/x", "/docs/deep/x/docs"), ("/docs/deep", "/docs", "/docs/deep"), ("/", "/x", "/x"),
                   ("/docs", "/docs", "/docs/docs"), ("/docs", "/", "/docs"), ("/docs/docs", "/", "/docs")]
        for source_path, target_path, copy in refused:
            with self.subTest(source_path=source_path, target_path=target_path):
                response = self.create(source_path=source_path, target_path=target_path, **same)
                self.assertEqual(response.json(), {"target_path": [
                    f"在同一个存储源里，源文件夹和复制出来的文件夹（{copy}）不能是同一个，也不能一个在另一个里面。"]})
        with mock.patch.object(runner, "start_thread"):
            for source_path, target_path, copy in (("/docs", "/docs-copy", "/docs-copy/docs"), ("/docs/deep", "/", "/deep")):
                with self.subTest(source_path=source_path, target_path=target_path):
                    response = self.create(source_path=source_path, target_path=target_path, **same)
                    self.assertEqual((response.status_code, response.json()["target_path"]), (201, copy))

    def test_folders_of_one_storage_apart_where_they_really_are(self):
        """The local storage follows the links inside its folder: with /lnk a link to /a, copying /a into /lnk made
        /a/a (and one more level with each 继续), and copying /a/sub into /lnk wrote each of its files over itself.
        Told by where the folders really are, as the driver's own copy() does."""
        same = {"target": self.source.pk}
        self.files(self.src, {"a/f.txt": b"alpha-content", "a/sub/g.txt": b"gee", "a/x/x/": None, "b/": None})
        os.symlink("a", self.src / "lnk")  # /lnk is /a
        os.symlink("b", self.src / "lnkb")  # /lnkb is /b
        before = self.tree(self.src / "a")
        refused = [("/a", "/lnk", "/lnk/a"), ("/a/sub", "/lnk", "/lnk/sub"), ("/lnk/sub", "/a", "/a/sub"),
                   ("/a", "/lnk/new/deeper", "/lnk/new/deeper/a"), ("/a/x/x", "/lnk", "/lnk/x")]
        for source_path, target_path, copy in refused:
            with self.subTest(source_path=source_path, target_path=target_path):
                response = self.create(source_path=source_path, target_path=target_path, same_file="overwrite", **same)
                self.assertEqual((response.status_code, response.json()), (400, {"target_path": [
                    f"在同一个存储源里，源文件夹和复制出来的文件夹（{copy}）不能是同一个，也不能一个在另一个里面。"]}))
        self.assertEqual(CopyTask.objects.count(), 0)
        self.assertEqual(self.tree(self.src / "a"), before)
        with mock.patch.object(runner, "start_thread"):
            for source_path, target_path, copy in (("/a", "/lnkb", "/lnkb/a"), ("/lnk/sub", "/b", "/b/sub"),
                                                   ("/a/sub", "/lnk/x", "/lnk/x/sub")):
                with self.subTest(source_path=source_path, target_path=target_path):
                    response = self.create(source_path=source_path, target_path=target_path, **same)
                    self.assertEqual((response.status_code, response.json()["target_path"]), (201, copy))


class TaskTests(ApiTestCase):
    def test_list_and_detail(self):
        with mock.patch.object(runner, "start_thread"):
            first = self.create().json()["id"]
        second = self.create(source_path="/docs").json()["id"]
        response = self.client.get(API)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["count"], 2)
        self.assertEqual([task["id"] for task in data["results"]], [second, first])
        self.assertNotIn("current", data["results"][0])
        detail = self.client.get(f"{API}{first}/").json()
        self.assertEqual((detail["status"], detail["current"], detail["failures_count"]), (Status.RUNNING, [], 0))
        self.assertEqual(self.client.get(f"{API}12345/").status_code, 404)

    def test_failures(self):
        self.files(self.dst, {f"f{n:02}.txt/": None for n in range(60)})
        self.files(self.src, {f"f{n:02}.txt": b"x" for n in range(60)})
        task_id = self.create().json()["id"]
        self.assertEqual(CopyFailure.objects.filter(task_id=task_id).count(), 60)
        page = self.client.get(f"{API}{task_id}/failures/").json()
        self.assertEqual((page["count"], len(page["results"])), (60, 50))
        self.assertEqual(page["results"][0], {"id": page["results"][0]["id"], "path": "/f00.txt", "is_dir": False,
                                              "size": 1, "message": "目标文件夹里有同名的文件夹。", "attempts": 0})
        self.assertEqual(len(self.client.get(f"{API}{task_id}/failures/?page=2").json()["results"]), 10)
        detail = self.client.get(f"{API}{task_id}/").json()
        self.assertEqual((detail["status"], detail["failures_count"], detail["can_resume"]), (Status.FAILED, 60, True))

    def test_stop_and_resume(self):
        with mock.patch.object(runner, "start_thread"):
            task_id = self.create().json()["id"]
        response = self.client.post(f"{API}{task_id}/stop/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["status"], response.json()["can_stop"]), (Status.STOPPING, False))
        self.assertEqual(self.client.post(f"{API}{task_id}/stop/").status_code, 200)  # again: the same
        self.assertEqual(ActivityLog.objects.filter(kind=ActivityLog.Kind.STOP_COPY_TASK).count(), 1)
        response = self.client.post(f"{API}{task_id}/resume/")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "只有失败或停止的任务才能继续。"})
        CopyTask.objects.filter(pk=task_id).update(status=Status.STOPPED)
        response = self.client.post(f"{API}{task_id}/resume/")
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual((response.json()["status"], response.json()["run"]), (Status.DONE, 2))
        response = self.client.post(f"{API}{task_id}/stop/")
        self.assertEqual((response.status_code, response.json()), (409, {"detail": "这个任务没有在运行。"}))
        entry = ActivityLog.objects.get(kind=ActivityLog.Kind.RESUME_COPY_TASK)
        self.assertEqual(describe(entry), f"任务 #{task_id}；→ 存储 dst：/；第 2 次运行")
        self.assertEqual(self.client.post(f"{API}999/stop/").status_code, 404)


class PickerTests(ApiTestCase):
    def test_storages(self):
        readonly = self.storage("ro", "test-copy-readonly", self.folder("ro"))
        self.storage("off", "local", self.folder("off"), enabled=False)
        data = self.client.get(f"{API}storages/").json()
        self.assertEqual([(item["key"], item["writable"]) for item in data], [("src", True), ("dst", True), ("ro", False)])
        self.assertEqual(data[2]["id"], readonly.pk)

    def test_folders(self):
        self.files(self.src, {"docs/Zeta/": None, "docs/alpha/": None})
        data = self.client.get(f"{API}folders/", {"storage": self.source.pk, "path": "/docs"}).json()
        self.assertEqual(data, {"storage": self.source.pk, "path": "/docs", "folders": ["alpha", "deep", "Zeta"]})
        self.assertEqual(self.client.get(f"{API}folders/", {"storage": self.source.pk}).json()["folders"], ["docs", "empty"])
        self.assertEqual(self.client.get(f"{API}folders/", {"storage": self.source.pk, "path": "/nope"}).status_code, 404)
        self.assertEqual(self.client.get(f"{API}folders/", {"storage": 999}).status_code, 404)
        response = self.client.get(f"{API}folders/")
        self.assertEqual((response.status_code, response.json()), (400, {"storage": ["请选择一个存储源。"]}))


class LogTests(ApiTestCase):
    def test_the_log(self):
        task_id = self.create().json()["id"]
        data = self.client.get(f"{API}{task_id}/log/").json()
        lines = data["results"]
        self.assertFalse(data["more"])
        self.assertEqual([line["kind"] for line in lines], ["ended", "copied", "copied", "copied", "copied", "started"])
        self.assertEqual([line["id"] for line in lines], sorted((line["id"] for line in lines), reverse=True))
        self.assertEqual((lines[0]["status"], lines[0]["status_label"], lines[0]["run"]), ("done", "完成", 1))
        self.assertEqual(sorted(line["path"] for line in lines[1:-1]), ["/a.txt", "/docs/b.txt", "/docs/deep/c.bin", "/zero.txt"])
        self.assertEqual(set(lines[1]), {"id", "at", "run", "kind", "path", "is_dir", "size", "seconds", "attempts",
                                         "status", "status_label", "message"})
        self.assertEqual(self.client.get(f"{API}999/log/").status_code, 404)

    def test_pages(self):
        """Newest first, 100 at a time: ?before= goes back, ?after= follows; `more` says there are more of them there."""
        with mock.patch.object(runner, "start_thread"):
            task_id = self.create().json()["id"]  # one line: it began
        CopyLog.objects.bulk_create([CopyLog(task_id=task_id, run=1, kind="copied", path=f"/f{n:03}") for n in range(250)])
        get = lambda **query: self.client.get(f"{API}{task_id}/log/", query).json()  # noqa: E731
        first = get()
        self.assertEqual((first["results"][0]["path"], len(first["results"]), first["more"]), ("/f249", 100, True))
        second = get(before=first["results"][-1]["id"])
        self.assertEqual((second["results"][0]["path"], len(second["results"]), second["more"]), ("/f149", 100, True))
        third = get(before=second["results"][-1]["id"])
        self.assertEqual(([line["path"] for line in third["results"][-2:]], third["more"]), (["/f000", ""], False))
        CopyLog.objects.create(task_id=task_id, run=1, kind="copied", path="/new")
        newer = get(after=first["results"][0]["id"])
        self.assertEqual(([line["path"] for line in newer["results"]], newer["more"]), (["/new"], False))
        behind = get(after=second["results"][-1]["id"])  # 101 newer: the newest 100, and more between
        self.assertEqual((behind["results"][0]["path"], len(behind["results"]), behind["more"]), ("/new", 100, True))
        response = self.client.get(f"{API}{task_id}/log/", {"before": "x"})
        self.assertEqual((response.status_code, response.json()), (400, {"before": ["应该是记录的 id（正整数）。"]}))
