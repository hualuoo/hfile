"""The installer in a real browser (static/installer/install.js): the form one step at a time, each step checked by
the program before the next, the site's address taken from the browser, and the last page waiting for the program
to start again. The browser tests' base: apps/web/test_browser.py; the pages without the script: tests.py."""

import re
import shutil
import tempfile
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.test import Client, override_settings

from config import configfile
from apps.web.test_browser import BrowserTestCase, expect

from . import service, token

STRONG = "a-Strong-pass-42"
# The address the program sees behind a reverse proxy that passes on another one than the browser's.
BEHIND_A_PROXY = "hfile.internal:8080"


@override_settings(ROOT_URLCONF="apps.installer.setup_urls", SETUP_MODE=True, ALLOWED_HOSTS=["*"])
class InstallerTests(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.home = Path(tempfile.mkdtemp(prefix="hfile-browser-install-"))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.config = self.home / "config.toml"
        configfile.create(self.config)  # as `hfile` makes it before installing: SQLite, no secret_key
        override = override_settings(CONFIG_FILE=self.config, CONFIG=configfile.load(self.config))
        override.enable()
        self.addCleanup(override.disable)

    @mock.patch.object(service, "restart_soon", return_value=True)
    @mock.patch.object(service, "install")
    def test_installing_step_by_step(self, install, restart):
        install.return_value = get_user_model()(username="boss")
        code = token.get()
        context = self.new_context()

        def behind_a_proxy(route):  # the form as the program renders it there
            if route.request.method != "GET":  # 开始安装 sends the form to this address too
                return route.continue_()
            url = urlsplit(route.request.url)
            answer = Client().get(f"{url.path}?{url.query}", HTTP_HOST=BEHIND_A_PROXY)
            route.fulfill(status=answer.status_code, headers=dict(answer.items()), body=answer.content)

        context.route(re.compile(r"/install/\?token="), behind_a_proxy)
        checked = []  # the steps the page asked the program about (POST /install/check/), in order
        context.on("request", lambda request: request.url.endswith("/install/check/") and checked.append(
            re.search(r'name="step"\r\n\r\n(\w+)', request.post_data).group(1)))
        page = self.open(context, f"/install/?token={code}")

        def step(name):
            return page.locator(f'section[data-step="{name}"]')

        # One step at a time, under the bar of the four.
        expect(page.locator(".install-steps .step-title")).to_have_text(["安装口令", "数据库", "网站", "管理员"])
        expect(step("token")).to_be_visible()
        for name in ("database", "site", "admin"):
            expect(step(name)).to_be_hidden()
        # 安装口令: a wrong one is said at its field, and the step stays.
        field = step("token").get_by_label("安装口令")
        expect(field).to_have_value(code)  # from ?token=
        field.fill("AAAA-BBBB-CCCC-DDDD")
        with self.assertLogs("installer", "WARNING"):  # the program notes a wrong token
            step("token").get_by_role("button", name="下一步").click()
            expect(step("token").locator(".field-error")).to_contain_text("安装口令不对")
        expect(step("token")).to_be_visible()
        field.fill(code)
        field.press("Enter")  # as 下一步
        expect(step("database")).to_be_visible()
        expect(step("token")).to_be_hidden()

        # 数据库: the chosen engine's fields only; 下一步 waits for the required ones; 测试连接 only looks.
        sqlite, mysql = page.locator('.db-part[data-engine="sqlite"]'), page.locator('.db-part[data-engine="mysql"]')
        expect(page.get_by_label("SQLite")).to_be_checked()
        expect(mysql).to_be_hidden()
        page.get_by_label("MySQL").check()
        expect(mysql).to_be_visible()
        expect(sqlite).to_be_hidden()
        page.get_by_label("SQLite").check()
        expect(sqlite).to_be_visible()
        file = page.get_by_label("数据库文件")
        file.fill("")
        expect(step("database").get_by_role("button", name="下一步")).to_be_disabled()
        expect(step("database").locator(".step-status")).to_have_text("还要填：数据库文件")
        file.fill("data/site.sqlite3")
        step("database").get_by_role("button", name="测试连接").click()
        database = self.home / "data" / "site.sqlite3"
        expect(step("database").locator(".step-notice")).to_have_text(
            f"能用：安装时会新建数据库文件 {database}，还有它所在的文件夹 {database.parent}。")
        self.assertFalse(database.parent.exists())  # a test changes nothing
        step("database").get_by_role("button", name="下一步").click()  # tested just now: not again

        # 网站: the address is the browser's, not the one the program saw.
        expect(step("site")).to_be_visible()
        expect(step("site").get_by_label("网站地址")).to_have_value(self.live_server_url)
        expect(step("site").locator(".path-prefix")).to_have_text(f"{self.live_server_url}/")
        step("site").get_by_label("站点名称").fill("我的网盘")
        step("site").get_by_role("button", name="下一步").click()

        # 管理员, then 开始安装: the page that waits for the program to start again.
        expect(step("admin")).to_be_visible()
        step("admin").get_by_label("用户名").fill("boss")
        step("admin").get_by_label(re.compile(r"^密码")).fill(STRONG)  # its label ends with the * of a required field
        step("admin").get_by_label("再输一次密码").fill(STRONG)
        step("admin").get_by_role("button", name="开始安装").click()
        state = page.locator("#restart-state")
        expect(state).to_have_text("程序正在重新启动，读入新的设置……")
        self.assertEqual(checked, ["token", "token", "database", "site", "admin"])
        self.assertEqual(install.call_args.kwargs["site_name"], "我的网盘")
        self.assertEqual(configfile.load(self.config)["site"]["url"], self.live_server_url)
        expect(page.locator("#open-site")).to_have_attribute("aria-disabled", "true")
        with page.expect_response(lambda answer: answer.url.endswith("/api/v1/site/")) as asked:
            pass  # the page asks the site's API until the program answers as the site
        self.assertEqual(asked.value.status, 503)  # still the installer
        with override_settings(ROOT_URLCONF="config.urls", SETUP_MODE=False):  # started again, installed
            expect(state).to_have_text("程序已经用新的设置启动了，可以打开网站，用刚才的管理员账号登录。")
            expect(page.locator("#open-site")).not_to_have_attribute("aria-disabled", "true")
        # The wrong token's answer, and the site's API while the program was still the installer.
        self.assertClean(page, allow=[r"^403 POST .*/install/check/$", r"^503 GET .*/api/v1/site/$",
                                      r"^console: Failed to load resource: .* (403|503)"])
