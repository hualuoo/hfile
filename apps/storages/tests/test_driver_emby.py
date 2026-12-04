"""Tests of the Emby / Jellyfin driver (apps.storages.drivers.emby) against the fake of a media server.

HFILE_CONFIG=... python -B manage.py test apps.storages.tests.test_driver_emby
"""

from __future__ import annotations

import time
import unittest
from unittest import mock

from apps.storages.drivers import http
from apps.storages.drivers.base import AuthError, BackendError, DriverError
from apps.storages.drivers.emby import EmbyDriver
from apps.storages.tests.contract import EMPTY_FOLDER, READ_ONLY_TREE, ReadOnlyContract
from apps.storages.tests.fake_cloud_http import LONG, LongBody, Response, json_response
from apps.storages.tests.fake_emby import USER_ID, FakeEmby

JSON = {"Content-Type": "application/json"}


def item(n):
    """A file of a listing's answer."""
    return {"Id": f"id{n}", "Name": f"Title {n}", "IsFolder": False, "Path": f"/srv/media/{n}.mkv", "Size": 1}


class FakeMixin:
    mode = "jellyfin"  # Jellyfin 12, as installed: legacy authorization off

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        files = {"/Lib" + path: data for path, data in READ_ONLY_TREE.items()}
        cls.fake = FakeEmby(files, folders=("/Lib" + EMPTY_FOLDER, "/Other"), mode=cls.mode).start()

    @classmethod
    def tearDownClass(cls):
        cls.fake.close()
        super().tearDownClass()

    def new_driver(self, **config):
        settings = {"url": self.fake.url, "username": "alice", "password": "pw-alice", "base_path": "/Lib", **config}
        driver = EmbyDriver({key: value for key, value in settings.items() if value is not None})
        self.addCleanup(driver.close)
        return driver


class JellyfinContractTests(FakeMixin, ReadOnlyContract, unittest.TestCase):
    def make_driver(self):
        return self.new_driver()


class JellyfinApiKeyContractTests(FakeMixin, ReadOnlyContract, unittest.TestCase):
    def make_driver(self):
        return self.new_driver(username=None, password=None, api_key=self.fake.api_key, user_id=USER_ID)


class EmbyContractTests(FakeMixin, ReadOnlyContract, unittest.TestCase):
    """Emby reads its own headers (X-Emby-Authorization, X-Emby-Token) only."""

    mode = "emby"

    def make_driver(self):
        return self.new_driver()


class EmbyStreamContractTests(FakeMixin, ReadOnlyContract, unittest.TestCase):
    def make_driver(self):
        return self.new_driver(link_method="stream")


class EmbyTests(FakeMixin, unittest.TestCase):
    def test_the_libraries_and_names(self):
        d = self.new_driver(base_path="/")
        self.assertEqual(sorted(e.name for e in d.list("/")), ["Lib", "Other"])
        names = sorted(e.name for e in d.list("/Lib/d"))
        self.assertIn("b.bin", names)  # the file's name on the server, not its title
        self.assertNotIn("Title of b.bin", names)

    def test_an_api_key_and_a_new_login(self):
        d = self.new_driver(username=None, password=None, api_key=self.fake.api_key, user_id=USER_ID)
        self.assertEqual(d.open("/a.txt").read(), READ_ONLY_TREE["/a.txt"])
        d = self.new_driver()
        d.list("/")
        self.fake.expire_tokens()
        d.listing_ttl = 0
        self.assertTrue(d.list("/"))  # logged in again
        with self.assertRaises(AuthError):
            self.new_driver(password="wrong").list("/")

    def test_without_the_download_permission(self):
        self.fake.can_download = False
        self.addCleanup(setattr, self.fake, "can_download", True)
        with self.assertRaises(DriverError):
            self.new_driver().open("/a.txt")
        self.assertEqual(self.new_driver(link_method="stream").open("/a.txt").read(), READ_ONLY_TREE["/a.txt"])

    def test_settings(self):
        check = EmbyDriver.validate_config
        self.assertEqual(check({"url": "http://192.168.1.10:8096", "username": "a"}), {})
        self.assertIn("user_id", check({"url": "http://x.example", "api_key": "k"}))
        self.assertIn("username", check({"url": "http://x.example"}))
        self.assertIn("url", check({"url": "x.example", "username": "a"}))

    def test_a_key_that_cant_be_sent(self):
        """The API key goes in headers, which httpx sends in ASCII only: one typed with a full-width letter made every
        request fail (UnicodeEncodeError, a 500 at the site) instead of the form saying what is wrong."""
        errors = EmbyDriver.validate_config({"url": "http://192.168.1.10:8096", "api_key": "密钥ｋｅｙ", "user_id": USER_ID})
        self.assertEqual(list(errors), ["api_key"])

    def pages(self, page, asked):
        """An answer for intercepting(): page(n) as the nth page of a folder's items, each asked for with the StartIndex
        put in `asked`; after 50, a last one (a driver that went on would take ever so long)."""
        def answer(request):
            if not request.path.endswith("/Items"):
                return None
            asked.append(request.arg("StartIndex"))
            return json_response(page(len(asked)) if len(asked) < 50 else {"Items": [], "TotalRecordCount": 0})
        return answer

    def test_pages_that_go_round(self):
        """A server that ignores StartIndex gives the first page again and again, as many times as its TotalRecordCount
        says (20,000 pages at most), and the same items were kept each time: a page of nothing new is an error."""
        d = self.new_driver()
        d.page_size = 2
        asked = []
        same = self.pages(lambda n: {"Items": [item(1), item(2)], "TotalRecordCount": 12}, asked)
        with self.fake.server.intercepting(same), self.assertRaises(BackendError):
            d.list("/")
        self.assertEqual(asked, ["0", "2"])

    def test_at_most_max_pages(self):
        d = self.new_driver()
        d.page_size, d.max_pages = 2, 3
        asked = []
        endless = self.pages(lambda n: {"Items": [item(2 * n), item(2 * n + 1)], "TotalRecordCount": 10 ** 9}, asked)
        with self.fake.server.intercepting(endless), self.assertRaises(BackendError):
            d.list("/")
        self.assertEqual(asked, ["0", "2", "4"])

    def test_a_slow_answer(self):
        """An API call has http.CALL_SECONDS in all, its tries included: httpx only limits each read, so a server
        answering slowly but steadily held a listing (and the admin waiting on 测试连接) as long as it liked."""
        d = self.new_driver()
        d.list("/")  # logged in, the base path found

        def slow():
            yield b'{"Items": ['
            for _ in range(100):
                time.sleep(0.1)
                yield b" "

        answer = lambda request: (Response(200, slow(), {**JSON, "Transfer-Encoding": "chunked"})
                                  if request.path.endswith("/Items") else None)
        started = time.monotonic()
        with self.fake.server.intercepting(answer), mock.patch.object(http, "CALL_SECONDS", 0.5), \
                self.assertRaises(BackendError):
            d.list("/")
        self.assertLess(time.monotonic() - started, 5)

    def test_a_long_answer(self):
        """At most http.ANSWER_BYTES of an answer are read: one without end (a broken server, or a proxy before it) was
        read into memory as long as it went on."""
        d = self.new_driver()
        d.list("/")
        body = LongBody(b'{"Items": [], "TotalRecordCount": 0}')
        answer = lambda request: Response(200, body, JSON, length=LONG) if request.path.endswith("/Items") else None
        with self.fake.server.intercepting(answer), mock.patch.object(http, "ANSWER_BYTES", 1024 * 1024), \
                self.assertRaises(BackendError):
            d.list("/")
        self.assertLess(body.sent, LONG // 4)

    def test_answers_that_cant_be_read(self):
        """The libraries' Items of another type than a list (a TypeError), JSON nested too deeply for json
        (RecursionError: 40 KB of [[[...]]]): an answer that can't be understood. A number of more digits than a 64-bit
        one has, which int() refuses past 4300 (ValueError): a size that isn't known. All were a 500 at the site."""
        d = self.new_driver(base_path="/")
        for items in (5, True):
            libraries = lambda request: json_response({"Items": items}) if request.path.endswith("/Views") else None
            with self.subTest(items=items), self.fake.server.intercepting(libraries), self.assertRaises(BackendError):
                d.list("/")
        d = self.new_driver()
        d.list("/")
        long_size = lambda request: (json_response({"Items": [{**item(1), "Size": "1" * 5000}], "TotalRecordCount": 1})
                                     if request.path.endswith("/Items") else None)
        with self.fake.server.intercepting(long_size):
            self.assertEqual([(entry.name, entry.size) for entry in d.list("/")], [("1.mkv", None)])
        deep = lambda request: Response(200, b"[" * 20000 + b"]" * 20000, JSON) if request.path.endswith("/Items") else None
        with self.fake.server.intercepting(deep), self.assertRaises(BackendError):
            d.list("/")


class SessionChecks:
    """The sessions of a login and of an API key, as Jellyfin and Emby keep them."""

    def test_two_storages_of_one_account(self):
        """Jellyfin ends a user's other sessions of a device at each login: two storages of one account (other
        base paths) are two devices, and don't log each other out."""
        whole, library = self.new_driver(base_path="/"), self.new_driver(base_path="/Lib")
        for _ in range(3):
            self.assertIn("Lib", [e.name for e in whole.list("/")])
            self.assertEqual(library.open("/a.txt").read(), READ_ONLY_TREE["/a.txt"])
            self.assertEqual(whole.open("/Lib/a.txt").read(), READ_ONLY_TREE["/a.txt"])
            self.assertIn("a.txt", [e.name for e in library.list("/")])

    def test_a_download_after_the_token_expired(self):
        d = self.new_driver()
        d.list("/")
        self.fake.expire_tokens()  # logged out on the server: a download logs in again too
        self.assertEqual(d.open("/a.txt").read(), READ_ONLY_TREE["/a.txt"])

    def test_a_wrong_user_id(self):
        d = self.new_driver(username=None, password=None, api_key=self.fake.api_key, user_id="0" * 32, base_path="/")
        with self.assertRaises(AuthError):
            d.check()


class JellyfinSessionTests(FakeMixin, SessionChecks, unittest.TestCase):
    pass


class EmbySessionTests(FakeMixin, SessionChecks, unittest.TestCase):
    mode = "emby"


if __name__ == "__main__":
    unittest.main()
