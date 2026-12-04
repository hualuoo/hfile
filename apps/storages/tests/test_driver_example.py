"""Tests of the example driver (apps.storages.drivers.example) against the fake of its made-up API: what the tests
of a new driver look like (docs/development.md, 添加存储源).

HFILE_CONFIG=... python -B manage.py test apps.storages.tests.test_driver_example
"""

from __future__ import annotations

import io
import time
import unittest
from unittest import mock

import httpx

from apps.storages.drivers import http
from apps.storages.drivers.base import AlreadyExists, AuthError, BackendError, DriverError, NotADirectory, NotFound
from apps.storages.drivers.example import ExampleDriver
from apps.storages.tests.contract import DriverContract
from apps.storages.tests.fake_cloud_http import LONG, LongBody, Response, json_response
from apps.storages.tests.fake_example import FakeExampleDrive

JSON = {"Content-Type": "application/json"}


def item(name):
    return {"name": name, "type": "file", "size": 1, "modified": "2026-01-02T03:04:05Z"}


class FakeMixin:
    """One fake server for each test class, and drivers pointed at it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fake = FakeExampleDrive().start()
        # Pages of two items, so that every listing of the tests goes through several.
        cls.Driver = type("SmallPagesExampleDriver", (ExampleDriver,), {"page_size": 2})

    @classmethod
    def tearDownClass(cls):
        cls.fake.close()
        super().tearDownClass()

    def new_driver(self, **config):
        driver = self.Driver({"url": self.fake.url, "token": self.fake.token, **config})
        self.addCleanup(driver.close)
        return driver


class ExampleContractTests(FakeMixin, DriverContract, unittest.TestCase):
    def make_driver(self):
        self.fake.reset()
        return self.new_driver()


class ExampleBasePathContractTests(FakeMixin, DriverContract, unittest.TestCase):
    """The same, with the storage's root in a folder of the server."""

    def make_driver(self):
        self.fake.reset()
        self.fake.make_folder("/mnt/files")
        return self.new_driver(base_path="/mnt/files")


class ExampleTests(FakeMixin, unittest.TestCase):
    """What is special about this backend: what the contract can't know."""

    def setUp(self):
        super().setUp()
        self.fake.reset()

    def put(self, driver, path, data):
        driver.write(path, io.BytesIO(data), len(data))

    def test_a_refused_token(self):
        with self.assertRaises(AuthError):
            self.new_driver(token="wrong").list("/")

    def test_a_folder_over_several_pages(self):
        d = self.new_driver()
        for i in range(5):
            self.put(d, f"/many/{i}.txt", b"x")
        del self.fake.calls[:]
        self.assertEqual(sorted(entry.name for entry in d.list("/many")), [f"{i}.txt" for i in range(5)])
        self.assertEqual(self.fake.calls, [("GET", "/api/v1/children")] * 3)

    def test_throttled_calls_are_made_again(self):
        d = self.new_driver()
        self.fake.throttle = 2
        self.assertEqual(d.list("/"), [])
        self.fake.throttle = 3  # one more than the driver waits out
        with self.assertRaises(BackendError):
            d.list("/")

    def test_a_throttled_upload_isnt_sent_again(self):
        d = self.new_driver()
        self.fake.throttle = 1
        with self.assertRaises(BackendError):
            self.put(d, "/a.txt", b"a")
        self.assertEqual(self.fake.calls, [("PUT", "/api/v1/content")])

    def test_links_need_no_token(self):
        d = self.new_driver()
        self.put(d, "/a.txt", b"abc")
        response = httpx.get(d.download_url("/a.txt", filename="名字.txt"))
        self.assertEqual(response.content, b"abc")
        self.assertEqual(response.headers["content-disposition"], "attachment; filename*=UTF-8''%E5%90%8D%E5%AD%97.txt")
        self.assertIsNone(self.fake.link_requests[-1]["authorization"])
        with self.assertRaises(NotFound):
            d.download_url("/missing.txt", filename="missing.txt")

    def test_the_servers_errors(self):
        d = self.new_driver()
        self.put(d, "/f.txt", b"f")
        with self.assertRaises(NotADirectory):
            self.put(d, "/f.txt/inner.txt", b"x")  # the folder above is a file
        with self.assertRaises(AlreadyExists):
            d.mkdir("/f.txt")

    def test_a_base_path_that_is_missing(self):
        with self.assertRaises(NotFound) as caught:
            self.new_driver(base_path="/nope").check()
        self.assertIn("/nope", caught.exception.message)

    def test_settings(self):
        check = ExampleDriver.validate_config
        self.assertEqual(check({"url": "https://cloud.example.com", "token": "t"}), {})
        self.assertIn("url", check({"url": "cloud.example.com", "token": "t"}))
        self.assertIn("base_path", check({"url": "https://cloud.example.com", "token": "t", "base_path": "/a/../b"}))

    def test_a_token_that_cant_be_sent(self):
        """The token goes in a header, which httpx sends in ASCII only: one typed with a full-width letter made every
        request fail (UnicodeEncodeError, a 500 at the site) instead of the form saying what is wrong."""
        errors = ExampleDriver.validate_config({"url": "https://cloud.example.com", "token": "令牌ｔｏｋｅｎ"})
        self.assertEqual(list(errors), ["token"])

    def test_a_long_error_isnt_read_whole(self):
        """The body of an error answer: its first 64 KiB, for the words in it (http.read_error()). It was read whole,
        however long."""
        d = self.new_driver()
        self.put(d, "/a.txt", b"abc")
        body = LongBody(b'{"error": {"code": "locked", "message": "the file is locked"}}')
        answer = lambda request: (Response(400, body, JSON, length=LONG)
                                  if request.method == "GET" and request.path.endswith("/content") else None)
        with self.fake.server.intercepting(answer), self.assertRaisesRegex(DriverError, "the file is locked"):
            d.open("/a.txt")
        self.assertLess(body.sent, LONG // 4)

    def test_a_slow_answer(self):
        """An API call has http.CALL_SECONDS in all, tries again included: httpx only limits each read, so a server
        answering slowly but steadily held the call (and the admin waiting on 测试连接) as long as it liked."""
        d = self.new_driver()

        def slow():
            yield b'{"items": ['
            for _ in range(100):
                time.sleep(0.1)
                yield b" "

        answer = lambda request: (Response(200, slow(), {**JSON, "Transfer-Encoding": "chunked"})
                                  if request.path.endswith("/children") else None)
        started = time.monotonic()
        with self.fake.server.intercepting(answer), mock.patch.object(http, "CALL_SECONDS", 0.5), \
                self.assertRaises(BackendError):
            d.list("/")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_long_answer(self):
        """At most http.ANSWER_BYTES of an answer are read: one without end (a broken server, or a proxy before it) was
        read into memory as long as it went on."""
        d = self.new_driver()
        body = LongBody(b'{"items": [], "next": null}')
        answer = lambda request: Response(200, body, JSON, length=LONG) if request.path.endswith("/children") else None
        with self.fake.server.intercepting(answer), mock.patch.object(http, "ANSWER_BYTES", 1024 * 1024), \
                self.assertRaises(BackendError):
            d.list("/")
        self.assertLess(body.sent, LONG // 4)

    def pages(self, page, asked):
        """An answer for intercepting(): page(n) as the nth page of a listing, each asked for with the cursor put in
        `asked`; after 50, a last one (a driver that went on would take ever so long)."""
        def answer(request):
            if not request.path.endswith("/children"):
                return None
            asked.append(request.arg("cursor"))
            return json_response(page(len(asked)) if len(asked) < 50 else {"items": [], "next": None})
        return answer

    def test_pages_that_go_round(self):
        """A cursor given before, or a page of nothing new (a server ignoring the cursor), ends a listing with an
        error: it went on for 100,000 pages."""
        d = self.new_driver()
        for case, page in (("the same cursor", lambda n: {"items": [item(f"{n}.txt")], "next": "same"}),
                           ("the same page", lambda n: {"items": [item("a.txt"), item("b.txt")], "next": str(n)})):
            asked = []
            with self.subTest(case):
                with self.fake.server.intercepting(self.pages(page, asked)), self.assertRaises(BackendError):
                    d.list("/")
                self.assertEqual(len(asked), 2)

    def test_at_most_max_pages(self):
        d = self.new_driver()
        d.max_pages = 3
        asked = []
        endless = self.pages(lambda n: {"items": [item(f"{n}.txt")], "next": str(n)}, asked)  # new names, new cursors
        with self.fake.server.intercepting(endless), self.assertRaises(BackendError):
            d.list("/")
        self.assertEqual(asked, [None, "1", "2"])

    def test_numbers_of_too_many_digits(self):
        """int() refuses more than 4300 digits (ValueError, a 500 at the site): a size of more digits than a 64-bit
        number has isn't known, a range that starts at such a number is the wrong one."""
        d = self.new_driver()
        self.put(d, "/a.txt", b"abc")
        listing = lambda request: (json_response({"items": [{"name": "a.bin", "type": "file", "size": "1" * 5000}], "next": None})
                                   if request.path.endswith("/children") else None)
        with self.fake.server.intercepting(listing):
            self.assertEqual([(entry.name, entry.size) for entry in d.list("/")], [("a.bin", None)])
        ranged = lambda request: (Response(206, b"b", {"Content-Range": "bytes " + "1" * 5000 + "-1/3"})
                                  if request.method == "GET" and request.path.endswith("/content") else None)
        with self.fake.server.intercepting(ranged), self.assertRaises(BackendError):
            d.open("/a.txt", 1, 1)

    def test_json_nested_too_deeply(self):
        """json gives up on it (RecursionError, a 500 at the site): an answer that can't be understood."""
        d = self.new_driver()
        deep = lambda request: Response(200, b"[" * 20000 + b"]" * 20000, JSON) if request.path.endswith("/children") else None
        with self.fake.server.intercepting(deep), self.assertRaises(BackendError):
            d.list("/")
