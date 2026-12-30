"""Exercise the login selectors entirely offline, with synthetic fields."""

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sync_calendar import (
    BrowserLoginError, check_teaching_login, fetch_web_pages_with_browser, run, submit_unified_login,
)

try:
    from playwright.async_api import async_playwright
except ModuleNotFoundError:
    async_playwright = None


class FallbackTests(unittest.TestCase):
    def test_login_challenge_does_not_attempt_another_login(self):
        with patch("sync_calendar.fetch_web_pages_with_browser", new_callable=AsyncMock,
                   side_effect=BrowserLoginError("verification_required")), \
                patch("sync_calendar.QiangzhiAppClient") as app:
            with self.assertRaises(BrowserLoginError):
                run(SimpleNamespace(provider="qz_browser"))
            app.assert_not_called()


@unittest.skipUnless(async_playwright, "Install Playwright to exercise the local form fixtures")
class FormTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = await async_playwright().start()
        self.addAsyncCleanup(engine.stop)
        executable = os.getenv("TEST_CHROMIUM_PATH", engine.chromium.executable_path)
        if not Path(executable).is_file():
            self.skipTest("Chromium not installed")
        browser = await engine.chromium.launch(executable_path=executable)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page(offline=True)
        self.settings = SimpleNamespace(username="student", password="synthetic")
        await self.page.route("**/*", lambda route: route.fulfill(
            status=200, content_type="text/html; charset=utf-8", body=self.html))

    async def show(self, body, origin="https://uia.njfu.edu.cn"):
        self.html = body.replace("<form ", '<form method="post" ')
        await self.page.goto(origin + "/authserver/login")

    async def test_password_form_selection(self):
        for markup in [
            '<form id="fm1"><input id="username"><input type="hidden" id="password">'
            '<input type="password" id="passwordShow"><input type="submit" id="passbutton" value="登 录">',
            '<form id="casLoginForm"><input id="username"><input type="password" id="password">'
            '<button>登录</button>',
        ]:
            await self.show(markup.replace("<form ", '<form onsubmit="event.preventDefault();document.title=\'ok\'" ')
                            + '</form><form id="fm2"><input type="submit" value="登录"></form>')
            await submit_unified_login(self.page, self.settings)
            self.assertEqual(await self.page.title(), "ok")
            self.assertEqual(await self.page.locator("input[type=password]").input_value(), "synthetic")

    async def test_wrong_origin_challenge_or_other_destination_rejected(self):
        form = '<form id="fm1"><input id="username"><input type="password" id="passwordShow">' \
               '<input id="passbutton" type="submit" value="登录"></form>'
        for html, origin in [(form, "https://example.invalid"),
                             (form.replace("<form ", '<form action="https://example.invalid/" '), "https://uia.njfu.edu.cn"),
                             ("二次认证 发送验证码", "https://uia.njfu.edu.cn")]:
            await self.show(html, origin)
            with self.assertRaises(BrowserLoginError):
                await submit_unified_login(self.page, self.settings)
            if await self.page.locator("#username").count():
                self.assertEqual(await self.page.locator("#username").input_value(), "")

    async def test_challenge_alongside_password(self):
        await self.show('<form id="fm1"><input id="username"><input type="password">'
                        '<input placeholder="验证码"><input id="passbutton" type="submit"></form>')
        with self.assertRaisesRegex(BrowserLoginError, "verification_required"):
            await submit_unified_login(self.page, self.settings)
        self.assertEqual(await self.page.locator("#username").input_value(), "")

    async def test_login_redirect_and_internal_error(self):
        await self.show("请重新登录")
        with self.assertRaises(BrowserLoginError):
            await check_teaching_login(self.page)
        self.html = "<strong>500 错误</strong>服务器内部错误，请等待..."
        await self.page.goto("https://jwxt.njfu.edu.cn/jsxsd/xk/LoginToXk")
        with self.assertRaisesRegex(BrowserLoginError, "500"):
            await check_teaching_login(self.page)

    async def test_teaching_login_error_is_not_an_empty_schedule(self):
        self.html = "<table><tr><td>不存在该用户信息！</td></tr></table>"
        await self.page.goto("https://jwxt.njfu.edu.cn/jsxsd/xk/LoginToXk")
        with self.assertRaisesRegex(BrowserLoginError, "不存在该用户信息"):
            await check_teaching_login(self.page)

    async def test_session_redirect_aborts_schedule_but_preserves_valid_courses_on_exam_error(self):
        from playwright.async_api import BrowserType

        self.settings.base_url = "https://teaching.invalid/"
        self.settings.semester = "2030-2031-1"
        from datetime import date
        self.settings.first_monday = date(2030, 9, 2)
        self.settings.term_weeks = 20
        self.settings.term_source = "manual"
        self.settings.include_exams = True
        self.settings.exam_urls = [self.settings.base_url + "exam"]
        launch = BrowserType.launch
        executable = self.page.context.browser.browser_type.executable_path

        async def launch_offline(engine, **kwargs):
            browser = await launch(engine, executable_path=os.getenv("TEST_CHROMIUM_PATH", executable))
            original_page = browser.new_page

            async def new_page(**options):
                page = await original_page(offline=True, **options)
                await page.route("**/*", serve)
                return page

            browser.new_page = new_page
            return browser

        async def serve(route):
            url = route.request.url
            if url == self.settings.base_url:
                body = '<script>location.href="/student"</script>'
            elif url.endswith("/student"):
                body = "教务主页"
            elif "xskb_list" in url and stage == "exam":
                body = ('<table id="timetable"><tr><th>课程</th></tr><tr><td>'
                        '<div class="kbcontent">示例<font title="周次(节次)">1(周)[1-2节]</font>'
                        '</div></td></tr></table>')
            elif url.startswith("https://login.invalid/"):
                intercepted.append(url)
                body = "二次认证"
            else:
                redirected.append(url)
                target = "login" if stage == "schedule" else "logout"
                body = f'<script>location.replace("https://login.invalid/authserver/{target}")</script>'
            await route.fulfill(content_type="text/html; charset=utf-8", body=body)

        with patch.object(BrowserType, "launch", launch_offline), \
                patch("sync_calendar.LOGIN_ENTRY_URL", self.settings.base_url):
            for stage in ("schedule", "exam"):
                redirected = []
                intercepted = []
                if stage == "schedule":
                    with self.assertRaises(BrowserLoginError):
                        await fetch_web_pages_with_browser(self.settings)
                else:
                    with patch("sync_calendar.previous_events", return_value=[]):
                        result = await fetch_web_pages_with_browser(self.settings)
                    self.assertEqual([course.title for course in result], ["示例"])
                self.assertEqual(len(redirected), 1)
                self.assertEqual(len(intercepted), 1)
                self.assertIn("xskb_list" if stage == "schedule" else "/exam", redirected[0])
