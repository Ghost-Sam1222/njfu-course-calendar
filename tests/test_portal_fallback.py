"""No campus requests: use an offline Chromium and synthetic responses only."""

import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from portal_timetable import PORTAL_URL, Block, Schedule, PortalError, parse_grid
import sync_calendar as sync

try:
    from playwright.async_api import BrowserType, async_playwright
except ImportError:
    async_playwright = None


MONDAY = date(2030, 9, 2)
SAMPLE = Schedule("2030-2031-1", MONDAY, 2, [
    Block(MONDAY, 1, 1, 3, "课程甲", "A"),
    Block(MONDAY + timedelta(days=9), 2, 3, 4, "课程乙", ""),
], set())


def page_html():
    return """<main><input class="ant-input" value="2030-2031 秋季学期">
    <div class="customSelectTrigger_x" onclick="options.style.display='block'">第2周</div>
    <div id="options" style="display:none">
      <div class="optionItem_x" onclick="selectWeek(2)">2</div>
      <div class="optionItem_x" onclick="selectWeek(1)">1</div>
    </div>
    <div class="classTable_x"></div>
    <script>
    function draw(w) {
        let labels='<div style="height:65px">节次</div>',cells='';
        for(let n=1;n<=11;n++){
            labels+='<div style="height:60px"><div>第'+n+'节</div></div>';
            cells+='<div style="position:relative;height:60px"></div>';
        }
        let html='<div class="ant-col">'+labels+'</div>';
        for(let d of (w===2?[0,2,4,5,6]:[0,1,2,3,4,5,6])){
            let day=new Date(Date.UTC(2030,8,2+(w-1)*7+d)).toISOString().slice(0,10);
            html+='<div class="ant-col"><div class="tableTab_x" style="height:65px"><div>星期'+
                '一二三四五六日'[d]+'</div><div>'+day+'</div></div>'+cells;
            if(d===(w===1?0:2)){
                html+='<div style="position:absolute;top:'+(w===1?65:185)+'px;height:'+(w===1?180:120)+'px">'+
                  '<div style="position:absolute;display:block"></div><div>课程'+(w===1?'甲':'乙')+
                  '</div><div>'+(w===1?'A':'')+'</div></div>';
            }
            html+='</div>';
        }
        let grid = document.querySelector('.classTable_x');
        grid.innerHTML = html;
        let delayed = grid.querySelector('[style*="top:"]'), parent = delayed.parentElement;
        delayed.remove();
        setTimeout(()=>parent.appendChild(delayed), 1200);
    }
    function selectWeek(w){
        options.style.display='none';
        document.querySelector('.customSelectTrigger_x').innerText='第'+w+'周';
        setTimeout(()=>draw(w),80);
    }
    draw(2);
    </script></main>"""


class FallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.files = [root / f for f in ("calendar.ics", "timetable.json", "term-summary.json")]
        self.out = root / "github-output"
        values = dict(JW_PROVIDER="qz_browser", JW_USERNAME="test", JW_PASSWORD="synthetic",
                      AUTO_TERM="false", JW_SEMESTER=SAMPLE.semester, TERM_FIRST_MONDAY=MONDAY.isoformat(),
                      TERM_WEEKS="2", AUTO_EXCLUDE_HOLIDAYS="false", GITHUB_OUTPUT=str(self.out),
                      CALENDAR_OVERRIDES_PATH=str(root / "adjust.json"))
        if "TEST_CHROMIUM_PATH" in os.environ:
            values["TEST_CHROMIUM_PATH"] = os.environ["TEST_CHROMIUM_PATH"]
        args = ["test", "--output-ics", str(self.files[0]), "--output-json", str(self.files[1])]
        for mock in (patch.dict(os.environ, values, clear=True), patch("sys.argv", args),
                     patch("sync_calendar.load_dotenv"), patch("sys.stderr", new_callable=io.StringIO)):
            self.errors = mock.start()
            self.addCleanup(mock.stop)

    def generate(self, result):
        with patch.object(sync, "fetch_web_pages_with_browser",
                          side_effect=result if isinstance(result, Exception) else None,
                          return_value=result):
            return sync.main()

    def test_legitimate_week_exclusion(self):
        self.assertEqual(self.generate(SAMPLE), 0)
        self.out.unlink()
        os.environ["EXCLUDE_DATES"] = "2030-09-09..2030-09-15"
        self.assertEqual(self.generate(SAMPLE), 0)
        self.assertTrue(self.out.exists())
        self.assertEqual(self.files[0].read_text().count("BEGIN:VEVENT"), 1)

    def test_portal_single_section_cannot_replace_known_double(self):
        settings = sync.load_settings(sync.build_parser().parse_args())
        html = ('<table id="timetable"><tr><th>星期一</th></tr><tr><td>'
                '<div class="kbcontent">课程甲<font title="周次(节次)">1(周)[01-02节]</font>'
                '</div></td></tr></table>')
        self.assertEqual(self.generate(sync.web_html_to_events(settings, html)), 0)
        before = [p.read_bytes() for p in self.files]
        self.assertIn("DTEND;TZID=Asia/Shanghai:20300902T094000", self.files[0].read_text())
        self.out.unlink()
        shortened = replace(SAMPLE, blocks=[replace(SAMPLE.blocks[0], last=1)])
        self.assertEqual(self.generate(shortened), 0)
        self.assertFalse(self.out.exists())
        self.assertEqual([p.read_bytes() for p in self.files], before)
        self.assertEqual(self.generate(sync.web_html_to_events(settings, html.replace("01-02", "01-01"))), 0)
        self.assertTrue(self.out.exists())
        self.assertIn("DTEND;TZID=Asia/Shanghai:20300902T084500", self.files[0].read_text())

    def test_portal_allows_new_single_and_respects_manual_extension(self):
        single = replace(SAMPLE.blocks[0], last=1)
        schedule = replace(SAMPLE, blocks=[single, SAMPLE.blocks[1]])
        self.assertEqual(self.generate(schedule), 0)
        self.assertIn("DTEND;TZID=Asia/Shanghai:20300902T084500", self.files[0].read_text())
        self.assertIn("DTEND;TZID=Asia/Shanghai:20300911T114000", self.files[0].read_text())
        Path(os.environ["CALENDAR_OVERRIDES_PATH"]).write_text(json.dumps({
            "update": [{"title": "课程甲", "starts_at": "2030-09-02T08:00:00",
                        "ends_at": "2030-09-02T09:40:00"}]}))
        for _ in range(2):
            self.out.unlink()
            self.assertEqual(self.generate(schedule), 0)
            self.assertTrue(self.out.exists())
            self.assertIn("DTEND;TZID=Asia/Shanghai:20300902T094000", self.files[0].read_text())

    def test_shortened_makeup_keeps_old_calendar(self):
        os.environ.update(EXCLUDE_DATES="2030-09-02", MAKEUP_DAY_MAP="2030-09-07=2030-09-02")
        self.assertEqual(self.generate(SAMPLE), 0)
        before = [p.read_bytes() for p in self.files]
        self.assertIn("DTEND;TZID=Asia/Shanghai:20300907T104500", self.files[0].read_text())
        self.out.unlink()
        shortened = replace(SAMPLE, blocks=[replace(SAMPLE.blocks[0], last=1), SAMPLE.blocks[1]])
        self.assertEqual(self.generate(shortened), 0)
        self.assertFalse(self.out.exists())
        self.assertEqual([p.read_bytes() for p in self.files], before)

    def test_output_failure_rolls_back_and_next_sync_recovers(self):
        self.assertEqual(self.generate(SAMPLE), 0)
        before = [p.read_bytes() for p in self.files]
        self.out.unlink()
        changed = replace(SAMPLE, blocks=[replace(SAMPLE.blocks[0], location="B"), SAMPLE.blocks[1]])
        original = os.replace
        for target in (self.files[2], self.files[0]):
            def fail_replace(src, dest):
                if dest == target:
                    raise OSError("simulated write error")
                return original(src, dest)

            with patch.object(os, "replace", side_effect=fail_replace):
                self.assertEqual(self.generate(changed), 1)
            self.assertFalse(self.out.exists())
            self.assertEqual([p.read_bytes() for p in self.files], before)
        self.assertEqual(self.generate(changed), 0)
        self.assertTrue(self.out.exists())
        self.assertIn("LOCATION:B", self.files[0].read_text())

    def test_shifted_exam_column(self):
        html = ("<table><tr><th>课程名称</th><th>考试时间</th><th>考场</th><th>学号</th></tr>"
                "<tr><td>示例</td><td>2030-09-09 14:00-15:30</td><td>private-id</td></tr></table>")
        settings = sync.load_settings(sync.build_parser().parse_args())
        self.assertEqual(sync.exam_html_to_events(settings, html), [])

    def test_half_and_below_rejected_even_in_same_week(self):
        old = sync.portal_events(SAMPLE)[:1] * 10
        for n in (4, 5):
            with self.assertRaises(sync.SourcesUnavailable):
                sync.check_coverage(old[:n], old)
        sync.check_coverage(old, old)

    def test_fullwidth_week_numbers(self):
        for sep in ("，", "、"):
            self.assertEqual(sync.expand_weeks(f"1{sep}2(周)[01-02节]"), [1, 2])

    def test_exam_privacy_and_cancellation(self):
        os.environ["INCLUDE_EXAMS"] = "true"
        settings = sync.load_settings(sync.build_parser().parse_args())
        exam = sync.exam_row_to_event(settings, {"课程名称": "考试一", "考试时间": "2030-09-10 10:00-11:00",
                                                  "座位": "private-seat", "学号": "private-id"})
        self.assertIsNotNone(exam)
        self.assertEqual(self.generate([*sync.portal_events(SAMPLE), exam]), 0)
        for p in self.files:
            self.assertNotIn("private-", p.read_text())
        Path(os.environ["CALENDAR_OVERRIDES_PATH"]).write_text(json.dumps({
            "cancel": [{"title": exam.title, "starts_at": exam.starts_at.isoformat()}]}))
        self.assertEqual(self.generate(SAMPLE), 0)
        self.assertNotIn(exam.title, self.files[0].read_text())

    def test_missing_days_and_malformed_geometry(self):
        def cell(lines, h="60px", pos="relative", top=""):
            return dict(lines=lines, height=h, position=pos, top=top, empty=not lines)
        labels = [cell(["节次"], "65px"), cell(["第1节"])]
        cols = [[cell(["星期" + "一二三四五六日"[i], (MONDAY+timedelta(days=i)).isoformat()], "65px"),
                 cell([])] for i in range(7)]
        for bad in ([labels, *cols[:-1]], [labels, *cols[1:], cols[1]]):
            with self.assertRaises(PortalError):
                parse_grid(bad, 1, MONDAY, last=False)
        cols[0].append(cell(["课程", ""], pos="absolute", top="66px"))
        with self.assertRaises(PortalError):
            parse_grid([labels, *cols], 1, MONDAY, last=False)

    def test_unresolved_term_to_portal(self):
        os.environ["AUTO_TERM"] = "true"
        with patch.object(sync, "infer_term_info", side_effect=sync.TermLookupError("offline")), \
                patch.object(sync, "datetime", wraps=sync.datetime) as dt:
            dt.now.return_value = sync.datetime.combine(MONDAY, sync.time(0))
            self.assertEqual(self.generate(SAMPLE), 0, self.errors.getvalue())
        summary = json.loads(self.files[2].read_text())
        self.assertEqual(summary["first_monday"], MONDAY.isoformat())
        self.assertEqual(summary["timetable_source"], "school_portal")
        self.assertEqual(self.out.read_text(), "generated=true\n")
        with self.assertRaises(PortalError):
            sync.verify_portal_term(SAMPLE, MONDAY - timedelta(days=1))

    def test_cached_exams_unchanged_uid_and_manual_update(self):
        os.environ["INCLUDE_EXAMS"] = "true"
        courses = sync.portal_events(SAMPLE)
        old = replace(courses[0], teacher="教师甲")
        exam = replace(old, title="考试", event_type="exam", week=0, raw={"private": "ignored"})
        self.assertEqual(self.generate([old, courses[1], exam]), 0)
        Path(os.environ["CALENDAR_OVERRIDES_PATH"]).write_text(json.dumps({
            "update": [{"title": "课程乙", "starts_at": "2030-09-11T10:00:00", "location": "B"}]}))
        self.assertEqual(self.generate(SAMPLE), 0, self.errors.getvalue())
        text = self.files[0].read_text()
        for line in ("LOCATION:B", "SUMMARY:考试", sync.stable_event_uid(old), "20300902T104500"):
            self.assertIn(line, text)
        self.assertNotIn("private", self.files[1].read_text())
        self.assertEqual(text.count("BEGIN:VEVENT"), 3)

    def test_both_failed_no_changes_no_publish(self):
        self.assertEqual(self.generate(TimeoutError("secret")), 1)
        self.assertFalse(any(p.exists() for p in self.files))
        self.assertEqual(self.generate(SAMPLE), 0)
        before = [p.read_bytes() for p in self.files]
        self.out.unlink()
        for result in [TimeoutError("secret"), replace(SAMPLE, blocks=[]), replace(SAMPLE, weeks=1),
                       replace(SAMPLE, missing={MONDAY}), replace(SAMPLE, blocks=SAMPLE.blocks[:1]),
                       replace(SAMPLE, semester="2029-2030-1"), replace(SAMPLE, monday=date(2030, 9, 9))]:
            self.assertEqual(self.generate(result), 0, self.errors.getvalue())
            self.assertEqual([p.read_bytes() for p in self.files], before)
            self.assertFalse(self.out.exists())
        os.environ["SOFT_FAIL_ON_SOURCE_UNAVAILABLE"] = "false"
        self.assertEqual(self.generate(TimeoutError("secret")), 1)
        self.assertNotIn("secret", self.errors.getvalue())
        self.assertEqual([p.read_bytes() for p in self.files], before)

    @unittest.skipUnless(async_playwright, "Playwright required")
    def test_browser_chain(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as engine:
            executable = os.getenv("TEST_CHROMIUM_PATH", engine.chromium.executable_path)
        if not Path(executable).is_file():
            self.skipTest("Chromium not installed")
        launch = BrowserType.launch

        async def offline(engine, **kwargs):
            browser = await launch(engine, executable_path=executable)
            original = browser.new_page

            async def new_page(**options):
                page = await original(offline=True, **options)
                await page.route("**/*", serve)
                return page

            browser.new_page = new_page
            return browser

        async def serve(route):
            url = route.request.url
            visits.append(url)
            status = 200
            if url == PORTAL_URL:
                body = page_html()
                if mode == "down":
                    status = 503
            elif url == sync.LOGIN_ENTRY_URL:
                body = '<script>location.replace("/home")</script>'
                if mode == "login_redirect":
                    body = '<script>location.replace("https://uia.njfu.edu.cn/authserver/login")</script>'
                if mode == "404":
                    status = 404
                if mode == "login":
                    body = '<script>location.replace("https://uia.njfu.edu.cn/authserver/login")</script>'
            elif url == "https://uia.njfu.edu.cn/authserver/login" and mode == "login_redirect":
                body = ('<form method="post" id="fm1"><input id="username"><input type="password">'
                        '<input type="submit" id="passbutton"></form>')
                if route.request.method == "POST":
                    body = '<script>location.replace("https://jwxt.njfu.edu.cn/home")</script>'
            elif url.endswith("/home"):
                body = "服务器内部错误" if mode in ("500", "login_redirect") else "首页"
            elif url.endswith("/exam"):
                status, body = 500, "服务器内部错误"
            elif "xskb_list" in url:
                body = '<table id="timetable"><tr><th>节次</th></tr><tr><td>空</td></tr></table>'
                if mode in ("web", "partial", "exam"):
                    body = body.replace("空", '<div class="kbcontent"><font>课程甲</font>'
                                        '<font title="周次(节次)">1-2(周)[01-02节]</font></div>')
                    if mode == "partial":
                        body = body.replace("1-2(周)", "1(周)")
            else:
                body = "请输入验证码"
            await route.fulfill(status=status, body=body, content_type="text/html; charset=utf-8")

        with patch.object(BrowserType, "launch", offline), patch.object(sync, "QiangzhiAppClient") as app:
            for mode in ("web", "404", "500", "empty", "login", "down", "partial", "exam", "login_redirect"):
                visits = []
                with self.subTest(mode=mode):
                    for path in [*self.files, self.out]:
                        path.unlink(missing_ok=True)
                    os.environ["INCLUDE_EXAMS"] = str(mode == "exam").lower()
                    os.environ["EXAM_URLS"] = "https://jwxt.njfu.edu.cn/exam"
                    if mode in ("partial", "down"):
                        self.assertEqual(self.generate(SAMPLE), 0)
                        self.out.unlink()
                    result = sync.main()
                    self.assertEqual(result, int(mode == "login"), self.errors.getvalue())
                    self.assertEqual(PORTAL_URL in visits, mode not in ("web", "login", "exam"))
                    if mode == "login_redirect":
                        self.assertEqual(visits.count("https://uia.njfu.edu.cn/authserver/login"), 2)
                    if mode in ("login", "down"):
                        self.assertFalse(self.out.exists())
                        continue
                    self.assertEqual(self.out.read_text(), "generated=true\n")
                    self.assertEqual(json.loads(self.files[2].read_text())["timetable_source"],
                                     "school_web" if mode in ("web", "exam") else "school_portal")
                    if mode not in ("web", "exam"):
                        rows = json.loads(self.files[1].read_text())
                        self.assertEqual([(e["title"], e["starts_at"], e["ends_at"]) for e in rows],
                                         [(e.title, e.starts_at.isoformat(), e.ends_at.isoformat())
                                          for e in sync.portal_events(SAMPLE)])
            app.assert_not_called()
