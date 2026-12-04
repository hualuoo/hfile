"""Tests of apps.storages.drivers._cloud, the helpers the cloud drive drivers share."""

from __future__ import annotations

import datetime
import gzip
import io
import threading
import time
import unittest
from unittest import mock

import httpx

from apps.storages.drivers import _cloud, http
from apps.storages.drivers.base import AuthError, BackendError, DriverError
from apps.storages.tests.fake_cloud_http import LONG, FakeServer, LongBody, Response, file_response


class SmallHelperTests(unittest.TestCase):
    def test_usable_name(self):
        for name in ["a", "中文", "a b", " lead", ".hidden", "a.", "...a"]:
            self.assertTrue(_cloud.usable_name(name), name)
        for name in ["", ".", "..", "...", ".. ", " . ", "a/b", "a\x00b", "\ud800", None, 3]:
            self.assertFalse(_cloud.usable_name(name), repr(name))

    def test_as_int(self):
        self.assertEqual([_cloud.as_int(v) for v in [5, "7", " -3 ", "+2", 4.0]], [5, 7, -3, 2, 4])
        for value in ["²", "--5", "1.5", "", "x", True, None, 4.5]:
            self.assertIsNone(_cloud.as_int(value), repr(value))

    def test_as_int_of_too_many_digits(self):
        """More digits than a 64-bit number has are no number: int() refused more than 4300 of them (ValueError, not
        the storage's error), a 500 at the site."""
        self.assertEqual(_cloud.as_int("9" * 19), int("9" * 19))
        self.assertEqual(_cloud.as_int("-" + "9" * 19), -int("9" * 19))
        for value in ["9" * 20, "1" * 5000, " +" + "1" * 5000]:
            self.assertIsNone(_cloud.as_int(value), value[:30])

    def test_check_header(self):
        """A setting sent in a request header: httpx sends printable ASCII only (UnicodeEncodeError, a 500 at every
        request)."""
        for value in ["abc-123_.~+/=", "with space", "", None]:
            self.assertIsNone(_cloud.check_header(value, "令牌"), repr(value))
        for value in ["令牌", "ｔｏｋｅｎ", "tab\there", "line\n", "\x7f"]:
            message = _cloud.check_header(value, "令牌")
            self.assertIsNotNone(message, repr(value))
            self.assertIn("令牌", message)

    def test_parse_time(self):
        utc = datetime.timezone.utc
        self.assertEqual(_cloud.parse_time("2024-01-02T03:04:05Z"), datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=utc))
        self.assertEqual(_cloud.parse_time("2024-01-02T03:04:05.1234567Z").microsecond, 123456)
        self.assertEqual(_cloud.parse_time(1700000000), datetime.datetime.fromtimestamp(1700000000, utc))
        self.assertEqual(_cloud.parse_time("1700000000"), datetime.datetime.fromtimestamp(1700000000, utc))
        self.assertIsNotNone(_cloud.parse_time("2024-01-02T03:04:05").tzinfo)
        for value in [None, "", "²", "yesterday", 0, -5, True, [], "9" * 30]:
            self.assertIsNone(_cloud.parse_time(value), repr(value))

    def test_short(self):
        self.assertEqual(_cloud.short("a\nb\r\n c"), "a b c")
        self.assertEqual(len(_cloud.short("x" * 500)), 200)

    def test_origin(self):
        self.assertEqual(_cloud.origin("https://Graph.Microsoft.com/v1.0?x"), ("https", "graph.microsoft.com", 443))
        self.assertEqual(_cloud.origin("http://127.0.0.1:8080/"), ("http", "127.0.0.1", 8080))
        for url in ["/relative", "ftp://h/x", "http://[::1", ""]:
            self.assertEqual(_cloud.origin(url), ("", "", 0), url)

    def test_retry_after(self):
        def answer(value):  # header values as bytes, the way a server sends them
            return httpx.Response(429, headers={} if value is None else {"Retry-After": value.encode("latin-1")})

        self.assertEqual(_cloud.retry_after(answer(None)), 1.0)
        self.assertEqual(_cloud.retry_after(answer("3")), 3.0)
        self.assertIsNone(_cloud.retry_after(answer("3600")))
        self.assertEqual(_cloud.retry_after(answer("²")), 1.0)
        soon = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=2))
        self.assertLessEqual(_cloud.retry_after(answer(soon.strftime("%a, %d %b %Y %H:%M:%S GMT"))), 2.0)
        # An offset of many digits: email.utils raises OverflowError, which made a throttled answer a 500.
        self.assertEqual(_cloud.retry_after(answer("Tue, 02 Jan 2024 03:04:05 +99999999999999999999")), 1.0)

    def test_range_header(self):
        self.assertIsNone(_cloud.range_header(0, None, 100))
        self.assertIsNone(_cloud.range_header(0, 100, 100))
        self.assertEqual(_cloud.range_header(10, None, 100), "bytes=10-")
        self.assertEqual(_cloud.range_header(10, 5, 100), "bytes=10-14")

    def test_exact_body(self):
        self.assertEqual(b"".join(_cloud.exact_body(io.BytesIO(b"abcdef"), 4, chunk=3)), b"abcd")
        with self.assertRaises(DriverError):
            b"".join(_cloud.exact_body(io.BytesIO(b"ab"), 4))
        self.assertEqual(_cloud.read_exact(io.BytesIO(b"abc"), 10), b"abc")


class TokenCacheTests(unittest.TestCase):
    def test_refresh_once_and_reuse(self):
        calls = []

        def refresh():
            calls.append(1)
            time.sleep(0.05)
            return f"token-{len(calls)}", 3600

        tokens = _cloud.TokenCache(refresh)
        threads = [threading.Thread(target=tokens.get) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(calls), 1)
        tokens.invalidate("token-other")  # not the current one: nothing happens
        self.assertEqual(tokens.get(), "token-1")
        tokens.invalidate("token-1")
        self.assertEqual(tokens.get(), "token-2")

    def test_short_lifetimes_are_renewed_early(self):
        tokens = _cloud.TokenCache(lambda: ("t", 0.05))
        tokens.get()
        time.sleep(0.06)
        self.assertEqual(tokens.get(), "t")  # refreshed, no error

    def test_refusals_are_remembered(self):
        calls = []

        def refresh():
            calls.append(1)
            raise AuthError("授权失效了")

        tokens = _cloud.TokenCache(refresh)
        for _ in range(3):
            with self.assertRaises(AuthError) as caught:
                tokens.get()
            self.assertEqual(caught.exception.message, "授权失效了")
        self.assertEqual(len(calls), 1)

    def test_other_failures_are_not_remembered(self):
        calls = []

        def refresh():
            calls.append(1)
            if len(calls) == 1:
                raise BackendError("暂时不行")
            return "t", 3600

        tokens = _cloud.TokenCache(refresh)
        with self.assertRaises(BackendError):
            tokens.get()
        self.assertEqual(tokens.get(), "t")


class CacheAndLockTests(unittest.TestCase):
    def test_ttl_cache(self):
        cache = _cloud.TTLCache(2, 0.05)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.get("a")  # a is now the most recent
        cache.put("c", 3)  # b goes
        self.assertEqual((cache.get("a"), cache.get("b"), cache.get("c")), (1, None, 3))
        cache.discard_if(lambda key: key == "a")
        self.assertIsNone(cache.get("a"))
        time.sleep(0.08)  # past the 0.05 by more than a tick of Windows' clock (15.6 ms)
        self.assertIsNone(cache.get("c"))

    def test_keyed_locks(self):
        locks = _cloud.KeyedLocks()
        inside, most = [0], [0]

        def work(key):
            with locks.hold(key):
                inside[0] += 1
                most[0] = max(most[0], inside[0])
                time.sleep(0.02)
                inside[0] -= 1

        threads = [threading.Thread(target=work, args=("same",)) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(most[0], 1)
        self.assertEqual(locks._locks, {})  # nothing kept once nobody holds it
        # Different keys don't wait for each other: the five hold theirs at the same time. (Not timed: on a
        # busy machine five threads sleeping 0.02 s at once can take longer than 0.1 s, as if one after another.)
        together = threading.Barrier(5, timeout=10)

        def meet(key):
            with locks.hold(key):
                together.wait()

        threads = [threading.Thread(target=meet, args=(n,)) for n in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(together.broken, "different keys waited for each other")

    def test_rate_limiter(self):
        limiter = _cloud.RateLimiter(20)
        start = time.monotonic()
        for _ in range(5):
            limiter.wait()
        self.assertGreaterEqual(time.monotonic() - start, 0.18)  # 0.2, less a tick of Windows' clock (15.6 ms)
        # Four callers at once at 10 a second, waiting at most 0.15 s: turns 0 and 0.1 s away
        # are taken, the next ones (0.2 s away) refused at once.
        busy = _cloud.RateLimiter(10, longest=0.15, service="测试")
        outcomes = []
        barrier = threading.Barrier(4)

        def call():
            barrier.wait()
            try:
                busy.wait()
                outcomes.append("ok")
            except BackendError as error:
                outcomes.append(error.message)

        threads = [threading.Thread(target=call) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("ok"), 2)
        self.assertTrue(all("测试" in o for o in outcomes if o != "ok"))


class DigitTests(unittest.TestCase):
    def test_only_ascii_digits_are_numbers(self):
        """STOR-17: isdigit() takes "²", which int() then refuses: a ValueError, not the storage's error."""
        odd = httpx.Response(206, headers=[(b"content-range", "bytes ²-9/10".encode())], content=b"x")
        with self.assertRaises(BackendError):
            _cloud.response_stream(odd, offset=0, length=None, total=10, service="X")

    def test_numbers_with_too_many_digits(self):
        """A Content-Range (h11 checks Content-Length's digits only) with more than 4300 digits: int() raised
        ValueError, a 500 at the site. Such a start is the wrong range; a total of more digits than a 64-bit number has
        isn't one, as when there is none."""
        long = "1" * 5000
        with self.assertRaises(BackendError):
            answer = httpx.Response(206, headers={"content-range": f"bytes {long}-0/10"}, content=b"x")
            _cloud.response_stream(answer, offset=0, length=1, total=10, service="X")
        for headers, status in (({"content-range": f"bytes 0-0/{long}"}, 206), ({"content-length": long}, 200),
                                ({"content-range": "bytes 0-0/" + "9" * 20}, 206)):
            with self.subTest(headers=str(headers)[:40]):
                answer = httpx.Response(status, headers=headers, stream=httpx.ByteStream(b"x"))  # not read yet
                stream = _cloud.response_stream(answer, offset=0, length=1, total=10, service="X")
                self.assertEqual((stream.total, stream.read()), (10, b"x"))
        answer = httpx.Response(206, headers={"content-range": "bytes 0-0/" + "9" * 19}, content=b"x")
        self.assertEqual(_cloud.response_stream(answer, offset=0, length=1, total=10, service="X").total, int("9" * 19))


class JsonTests(unittest.TestCase):
    """JSON from a server: what isn't JSON is None. So is JSON nested so deeply that json gives up (RecursionError,
    which nothing turned into the storage's error: a 500 at the site); 40 KB of it are enough."""

    DEEP = b"[" * 20000 + b"]" * 20000

    def test_json_or_none(self):
        def answer(body):
            return httpx.Response(200, content=body, headers={"Content-Type": "application/json"})

        self.assertEqual(_cloud.json_or_none(answer(b'{"a": [1]}')), {"a": [1]})
        for body in (b"", b"<html>", b"\xff", self.DEEP):
            self.assertIsNone(_cloud.json_or_none(answer(body)), body[:10])

    def test_parse_json(self):
        self.assertEqual(_cloud.parse_json('{"a": 1}'), {"a": 1})
        self.assertEqual(_cloud.parse_json(b'["\xe4\xb8\xad"]'), ["中"])
        self.assertEqual(_cloud.parse_json('{"a": "b\nc"}', strict=False), {"a": "b\nc"})  # json.loads' options
        for text in ("", "nope", b"\xff\xfe\xfd", '{"a": "b\nc"}', self.DEEP, self.DEEP.decode()):
            self.assertIsNone(_cloud.parse_json(text), text[:10])


class PagesTests(unittest.TestCase):
    """_cloud.Pages: the pages of one listing, which a server can't make go on without end."""

    def test_a_listing_of_several_pages(self):
        pages = _cloud.Pages("测试")
        for n in range(5):
            pages.next_page(f"cursor-{n}", [f"{n}-a", f"{n}-b"])
        pages.next_page("cursor-5", [])  # an empty page, with more after it: no harm
        pages.next_page("cursor-6", ["4-b", "6-a"])  # some of them again (the folder changed meanwhile), and new ones

    def test_a_cursor_given_before(self):
        pages = _cloud.Pages("测试")
        pages.next_page("a", [1])
        pages.next_page("b", [2])
        with self.assertRaises(BackendError) as caught:
            pages.next_page("a", [3])
        self.assertIn("测试", caught.exception.message)

    def test_a_page_of_nothing_new(self):
        """A server that ignores the cursor (or an offset) gives the first page again and again."""
        pages = _cloud.Pages("测试")
        pages.next_page(100, ["a", "b"])
        with self.assertRaises(BackendError):
            pages.next_page(200, ["b", "a"])

    def test_at_most_so_many_pages(self):
        pages = _cloud.Pages("测试", 3)
        pages.next_page(1, ["a"])
        pages.next_page(2, ["b"])  # three pages asked for
        with self.assertRaises(BackendError):
            pages.next_page(3, ["c"])
        pages = _cloud.Pages("测试")  # 1000 pages, as WebDAV's listings
        for n in range(1, 1000):
            pages.next_page(n, [n])
        with self.assertRaises(BackendError):
            pages.next_page(1000, [1000])

    def test_keys_that_arent_names_or_ids(self):
        """Keys straight from a server's JSON: what isn't a str or an int (a list, can't go in a set) is left out."""
        pages = _cloud.Pages("测试")
        pages.next_page("a", [["x"], {"y": 1}, None, "z"])
        with self.assertRaises(BackendError):
            pages.next_page("b", [["x"], "z"])


class ResponseStreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = bytes(range(256)) * 400
        cls.mode = "ok"

        def handle(request):
            if cls.mode == "short":  # chunked, and ended early: the HTTP client sees no error
                return Response(200, iter([cls.data[:1000]]), {"Transfer-Encoding": "chunked"})
            if cls.mode == "gzip":
                return Response(200, b"\x1f\x8b...", {"Content-Encoding": "gzip"})
            if cls.mode == "ignore-range":
                return Response(200, cls.data)
            if cls.mode == "long":  # chunked, longer than the listing said, and no length to go by
                return Response(200, iter([cls.data, b"more"]), {"Transfer-Encoding": "chunked"})
            if cls.mode == "resized":  # the download has another size than the listing gave
                return file_response(cls.data[:5000], request.header("Range"))
            return file_response(cls.data, request.header("Range"))

        cls.server = FakeServer(handle).start()
        cls.client = httpx.Client()

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.close()

    def stream(self, offset=0, length=None, total=None, mode="ok"):
        type(self).mode = mode
        headers = {"Accept-Encoding": "identity"}
        span = _cloud.range_header(offset, length, total)
        if span:
            headers["Range"] = span
        response = self.client.send(self.client.build_request("GET", self.server.url + "/f", headers=headers),
                                    stream=True)
        return _cloud.response_stream(response, offset=offset, length=length, total=total, service="测试")

    def test_ranges(self):
        total = len(self.data)
        self.assertEqual(self.stream(100, 50, total).read(), self.data[100:150])
        self.assertEqual(self.stream(total - 10, None, total).read(), self.data[-10:])
        self.assertEqual(self.stream(0, None, total).read(), self.data)

    def test_server_ignoring_the_range(self):
        stream = self.stream(1000, 20, len(self.data), mode="ignore-range")
        self.assertEqual((stream.offset, stream.size), (1000, 20))
        self.assertEqual(stream.read(), self.data[1000:1020])

    def test_short_body_is_an_error(self):
        with self.assertRaises(BackendError):
            self.stream(0, None, len(self.data), mode="short").read()

    def test_the_downloads_own_size_counts(self):
        """A listing can give another size than the download has: the stream promises what the download has."""
        for listed in (1000, 9000):
            with self.subTest(listed=listed):
                stream = self.stream(0, None, listed, mode="resized")
                self.assertEqual((stream.size, stream.total), (5000, 5000))
                self.assertEqual(stream.read(), self.data[:5000])
        stream = self.stream(100, None, 9000, mode="resized")
        self.assertEqual((stream.offset, stream.size, stream.total), (100, 4900, 5000))
        self.assertEqual(stream.read(), self.data[100:5000])

    def test_a_body_longer_than_promised_is_an_error(self):
        """Passed on, the end would be cut off at Content-Length and the file look complete."""
        stream = self.stream(0, None, len(self.data), mode="long")
        self.assertEqual(stream.size, len(self.data))
        with self.assertRaises(BackendError):
            stream.read()

    def test_encoded_body_is_refused(self):
        with self.assertRaises(BackendError):
            self.stream(0, None, None, mode="gzip")

    def test_close_early(self):
        stream = self.stream(0, None, len(self.data))
        next(iter(stream))
        stream.close()
        self.assertTrue(stream.closed)


class DrainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def handle(request):
            if request.path == "/done":
                return Response(204)
            return Response(404, b"<html>not found</html>" * 20, {"Content-Type": "text/html"})

        cls.server = FakeServer(handle).start()
        cls.addClassCleanup(cls.server.close)

    def test_the_connection_is_used_again(self):
        """Closed before the end of its body, even an empty one (a 204's, a HEAD's), an answer took its connection with
        it: the next request made a new one (with TLS, a new handshake)."""
        for method, path in (("GET", "/missing"), ("DELETE", "/done"), ("HEAD", "/missing")):
            with self.subTest(method=method), httpx.Client() as client:
                before = self.server.connections
                for _ in range(3):
                    http.drain(client.send(client.build_request(method, self.server.url + path), stream=True))
                self.assertEqual(self.server.connections - before, 1)

    def test_an_answer_read_already_is_only_closed(self):
        with httpx.Client() as client:
            whole = client.get(self.server.url + "/missing")
            streamed = client.send(client.build_request("GET", self.server.url + "/missing"), stream=True)
            next(streamed.iter_raw(10))  # begun
            for response in (whole, streamed):
                http.drain(response)
                self.assertTrue(response.is_closed)


class ReadErrorTests(unittest.TestCase):
    """http.read_error(): the words of an error answer, from the first DRAIN_BYTES of its body."""

    WORDS = b'{"error": "no such file"}'

    @classmethod
    def setUpClass(cls):
        def slow():
            yield cls.WORDS
            for _ in range(100):
                time.sleep(0.1)
                yield b" "

        def handle(request):
            if request.path == "/gzip":
                return Response(404, gzip.compress(cls.WORDS), {"Content-Type": "application/json", "Content-Encoding": "gzip"})
            if request.path == "/slow":
                return Response(404, slow(), {"Content-Type": "application/json", "Transfer-Encoding": "chunked"})
            return Response(404, cls.WORDS, {"Content-Type": "application/json"})

        cls.server = FakeServer(handle).start()
        cls.addClassCleanup(cls.server.close)

    def read_error(self, client, path):
        streamed = client.send(client.build_request("GET", self.server.url + path), stream=True)
        answer = http.read_error(streamed)
        self.assertTrue(streamed.is_closed)
        return answer

    def test_the_words(self):
        with httpx.Client() as client:
            before = self.server.connections
            for _ in range(3):
                answer = self.read_error(client, "/short")
                self.assertEqual((answer.status_code, answer.json()), (404, {"error": "no such file"}))
                self.assertEqual(answer.headers["content-type"], "application/json")
            self.assertEqual(self.server.connections - before, 1)  # read to its end: the connection is used again

    def test_a_long_body(self):
        """The first DRAIN_BYTES: the site holds no more of it, and stops reading."""
        body = LongBody(self.WORDS)
        with self.server.intercepting(lambda request: Response(404, body, {"Content-Type": "application/json"}, length=LONG)), \
                httpx.Client() as client:
            answer = self.read_error(client, "/long")
        self.assertEqual(len(answer.content), http.DRAIN_BYTES)
        self.assertEqual(answer.json(), {"error": "no such file"})  # spaces after it, which JSON allows
        self.assertLess(body.sent, LONG // 4)

    def test_a_compressed_body(self):
        with httpx.Client() as client:
            answer = self.read_error(client, "/gzip")
        self.assertEqual(answer.json(), {"error": "no such file"})
        self.assertNotIn("content-encoding", answer.headers)

    def test_a_slow_body(self):
        """Read in DRAIN_SECONDS at most: httpx's timeout is for each read, which a server that sends a little
        every now and then never runs into."""
        with mock.patch.object(http, "DRAIN_SECONDS", 0.5), httpx.Client() as client:
            started = time.monotonic()
            answer = self.read_error(client, "/slow")
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(answer.content.startswith(self.WORDS))


class FetchTests(unittest.TestCase):
    """http.fetch(): the answer of an API call, read whole by a deadline and up to a limit. httpx only limits each read
    (and the drivers read whole answers however long): a server that answered slowly but steadily held the call as
    long as it liked, and one that answered without end filled the memory."""

    WORDS = b'{"items": [], "next": null}'

    @classmethod
    def setUpClass(cls):
        cls.asked = []
        cls.released = threading.Event()

        def slow():  # a little every 0.1 s, for 10 s
            yield b"["
            for _ in range(100):
                time.sleep(0.1)
                yield b" "

        def handle(request):
            cls.asked.append(request.path)
            if request.path == "/slow":
                return Response(200, slow(), {"Content-Type": "application/json", "Transfer-Encoding": "chunked"})
            if request.path == "/silent":  # no answer until the test is over
                cls.released.wait(10)
                return Response(204)
            if request.path == "/gzip":
                return Response(200, gzip.compress(cls.WORDS), {"Content-Type": "application/json", "Content-Encoding": "gzip"})
            return Response(200, cls.WORDS, {"Content-Type": "application/json", "X-Page": "1"})

        cls.server = FakeServer(handle).start()
        cls.addClassCleanup(cls.server.close)
        cls.addClassCleanup(cls.released.set)  # first: the server waits for the request still waiting
        cls.client = http.client()
        cls.addClassCleanup(cls.client.close)

    def setUp(self):
        del self.asked[:]

    def fetch(self, path, **kwargs):
        return http.fetch(self.client, self.client.build_request("GET", self.server.url + path), service="测试", **kwargs)

    def test_the_answer(self):
        """Read whole and closed, its connection used again; json(), text and json_or_none() work on it."""
        before = self.server.connections
        with http.client() as client:
            for _ in range(3):
                answer = http.fetch(client, client.build_request("GET", self.server.url + "/items"), service="测试")
                self.assertEqual((answer.status_code, answer.json(), answer.headers["x-page"]), (200, {"items": [], "next": None}, "1"))
                self.assertEqual(answer.text, self.WORDS.decode())
                self.assertEqual(_cloud.json_or_none(answer), {"items": [], "next": None})
                self.assertEqual(answer.url, self.server.url + "/items")
        self.assertEqual(self.server.connections - before, 1)

    def test_a_compressed_answer(self):
        answer = self.fetch("/gzip")
        self.assertEqual(answer.json(), {"items": [], "next": None})
        self.assertNotIn("content-encoding", answer.headers)

    def test_a_header_not_in_ascii(self):
        """A header value with bytes above 127, UTF-8 here as some servers and proxies send: it comes as it was. It was
        given to httpx again as text, which httpx encodes in ASCII: UnicodeEncodeError, a 500 at the site."""
        note = "中文".encode().decode("latin-1")  # the fake server writes headers in Latin-1: these are UTF-8's bytes
        reply = lambda request: Response(200, self.WORDS, {"Content-Type": "application/json", "X-Note": note})
        with self.server.intercepting(reply):
            answer = self.fetch("/items")
        self.assertEqual((answer.json(), answer.headers["x-note"]), ({"items": [], "next": None}, "中文"))

    def test_a_slow_answer(self):
        started = time.monotonic()
        with self.assertRaises(BackendError) as caught:
            self.fetch("/slow", ends=time.monotonic() + 0.5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("测试", caught.exception.message)

    def test_no_answer(self):
        """Each wait of a try (connecting, each read) is at most the time left: the deadline, not httpx's timeout."""
        started = time.monotonic()
        with self.assertRaises(BackendError):
            self.fetch("/silent", ends=time.monotonic() + 0.3)
        self.assertLess(time.monotonic() - started, 5)

    def test_the_deadline_by_default(self):
        with mock.patch.object(http, "CALL_SECONDS", 0.5), self.assertRaises(BackendError):
            self.fetch("/slow")

    def test_a_deadline_gone_by(self):
        """No try starts after the deadline: a driver's tries share one."""
        with self.assertRaises(BackendError):
            self.fetch("/items", ends=time.monotonic() - 1)
        self.assertEqual(self.asked, [])

    def test_no_deadline(self):
        request = self.client.build_request("GET", self.server.url + "/items")
        before = dict(request.extensions["timeout"])
        self.assertEqual(http.fetch(self.client, request, service="测试", ends=None).json(), {"items": [], "next": None})
        self.assertEqual(request.extensions["timeout"], before)

    def test_timeouts_of_a_try(self):
        """At most the time left, and no longer than the request's own."""
        seen = []

        def handler(request):
            seen.append(request.extensions["timeout"])
            return httpx.Response(200, json={})

        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            http.fetch(client, client.build_request("GET", "http://storage.test/", timeout=60), service="测试",
                       ends=time.monotonic() + 5)
            http.fetch(client, client.build_request("GET", "http://storage.test/", timeout=httpx.Timeout(1, connect=8)),
                       service="测试", ends=time.monotonic() + 5)
        self.assertTrue(all(4 < value <= 5 for value in seen[0].values()), seen[0])
        self.assertEqual({key: value for key, value in seen[1].items() if key != "connect"}, {"read": 1, "write": 1, "pool": 1})
        self.assertTrue(4 < seen[1]["connect"] <= 5, seen[1])

    def test_a_long_answer(self):
        body = LongBody(self.WORDS)
        with self.server.intercepting(lambda request: Response(200, body, {"Content-Type": "application/json"}, length=LONG)):
            with self.assertRaises(BackendError) as caught:
                self.fetch("/long", limit=64 * 1024)
            self.assertIn("测试", caught.exception.message)
            self.assertLess(body.sent, LONG // 4)
            with mock.patch.object(http, "ANSWER_BYTES", 64 * 1024), self.assertRaises(BackendError):
                self.fetch("/long")
        self.assertEqual(self.fetch("/items", limit=len(self.WORDS)).json(), {"items": [], "next": None})

    def test_other_failures_are_httpxs(self):
        """For the driver to tell the user (transport_error()), or try again."""
        with self.assertRaises(httpx.ConnectError):
            http.fetch(self.client, self.client.build_request("GET", "http://127.0.0.1:1/"), service="测试")


if __name__ == "__main__":
    unittest.main()
