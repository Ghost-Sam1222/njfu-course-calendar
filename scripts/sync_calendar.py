#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import time as time_module
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from portal_timetable import PORTAL_URL, GRID, PortalError, Schedule, read_schedule

DEFAULT_BASE_URL = "https://jwxt.njfu.edu.cn"
DEFAULT_TZ = "Asia/Shanghai"
TIMETABLE_PATH = "jsxsd/xskb/xskb_list.do"
LOGIN_ENTRY_URL = DEFAULT_BASE_URL + "/"
DEFAULT_EXAM_URLS = [
    "https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list.do",
    "https://jwxt.njfu.edu.cn/jsxsd/xsks/xsksap_list",
]
DEFAULT_HOLIDAY_ICS_URLS = [
    "https://raw.githubusercontent.com/YangH9/ChinaCalendar/master/cal_holiday_1.ics",
]
DEFAULT_SCHOOL_EXCLUDE_DATES = "2026-09-25..2026-10-07"
DEFAULT_SCHOOL_MAKEUP_DAY_MAP = "2026-09-20=2026-10-06,2026-10-10=2026-10-07"
SECTION_TIMES = {
    1: ("08:00", "08:45"),
    2: ("08:55", "09:40"),
    3: ("10:00", "10:45"),
    4: ("10:55", "11:40"),
    5: ("14:00", "14:45"),
    6: ("14:50", "15:35"),
    7: ("15:55", "16:40"),
    8: ("16:45", "17:30"),
    9: ("18:30", "19:15"),
    10: ("19:20", "20:05"),
    11: ("20:15", "21:00"),
    12: ("21:05", "21:50"),
}


class SyncError(RuntimeError):
    pass


class BrowserLoginError(SyncError):
    """Stop before retrying an explicit authentication rejection via another API."""


class TeachingSiteError(BrowserLoginError):
    """School-side error after SSO, not an explicit password rejection."""


class SourcesUnavailable(SyncError):
    """No verified timetable available."""


class TermLookupError(SyncError):
    pass


@dataclass(frozen=True)
class Settings:
    base_url: str
    username: str
    password: str
    semester: str
    first_monday: date
    term_weeks: int
    calendar_name: str
    timezone_id: str
    refresh_interval: str
    output_ics: Path
    output_json: Path
    provider: str
    excluded_dates: frozenset[date]
    makeup_dates: frozenset[date]
    makeup_day_map: dict[date, date]
    auto_exclude_holidays: bool
    holiday_ics_urls: tuple[str, ...]
    include_exams: bool
    exam_urls: tuple[str, ...]
    overrides_path: Path
    term_source: str = "manual"
    show_credits: bool = False
    reminders_enabled: bool = False
    reminder_minutes: tuple[int, ...] = ()


@dataclass(frozen=True)
class CourseEvent:
    title: str
    teacher: str
    location: str
    starts_at: datetime
    ends_at: datetime
    week: int
    raw: dict[str, Any]
    event_type: str = "course"


@dataclass
class LoginAttempt:
    submitted: bool = False

    async def login(self, page: Any, settings: Settings) -> None:
        if self.submitted:
            raise BrowserLoginError("session_not_accepted")
        self.submitted = True
        await submit_unified_login(page, settings)
        try:
            await page.wait_for_url(lambda url: not is_school_login(url), wait_until="commit", timeout=30000)
            await page.wait_for_load_state("domcontentloaded", timeout=30000)
        except Exception:
            if is_school_login(page.url):
                reason = await classify_unified_login_failure(page, settings)
                if reason != "login_form_still_visible":
                    raise BrowserLoginError(reason) from None
            # The portal may reuse an accepted SSO session. Never resubmit here.
            raise TeachingSiteError("login_navigation_failed") from None


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value


def build_timetable_url(settings: Settings) -> str:
    params = urlencode(
        {
            "Ves632DSdyV": "NEW_XSD_PYGL",
            "xnxq01id": settings.semester,
        }
    )
    return f"{urljoin(settings.base_url, TIMETABLE_PATH)}?{params}"


def require_env(name: str) -> str:
    value = env(name)
    if not value:
        raise SyncError(f"Missing required environment variable: {name}")
    return value


def request_json(endpoint: str, label: str, params: dict[str, str]) -> Any:
    try:
        import requests
    except ImportError as exc:
        raise SyncError("Missing dependency: requests. Run `pip install -r requirements.txt`.") from exc

    response = request_with_retries(
        requests.get,
        endpoint,
        params=params,
        headers={
            "User-Agent": "course-calendar-sync/1.0 (+https://github.com/Ghost-Sam1222/njfu-course-calendar)",
            "Accept": "application/json, text/plain, */*",
        },
        timeout=20,
    )
    if response.status_code >= 400:
        raise SyncError(f"{label} HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise SyncError(f"{label} did not return JSON.") from exc


def request_with_retries(request: Any, endpoint: str, **kwargs: Any) -> Any:
    try:
        import requests
    except ImportError as exc:
        raise SyncError("Missing dependency: requests. Run `pip install -r requirements.txt`.") from exc

    for retry, delay in enumerate((1, 2, 4), start=1):
        try:
            return request(endpoint, **kwargs)
        except (requests.exceptions.SSLError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            print(f"warning: network request failed (attempt {retry}/4): {type(exc).__name__}", file=sys.stderr)
            time_module.sleep(delay)
    try:
        return request(endpoint, **kwargs)
    except (requests.exceptions.SSLError, requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        raise SyncError(f"Network request failed after 3 retries: {type(exc).__name__}") from exc


def flatten_dicts(value: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(value, dict):
        rows.append(value)
        for child in value.values():
            rows.extend(flatten_dicts(child))
    elif isinstance(value, list):
        for child in value:
            rows.extend(flatten_dicts(child))
    return rows


def parse_int_from_value(value: Any) -> Optional[int]:
    match = re.search(r"\d+", normalize_text(value))
    return int(match.group(0)) if match else None


def parse_any_date(value: Any) -> Optional[date]:
    text = normalize_text(value)
    match = re.search(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if not match:
        return None
    year, month, day = (int(item) for item in match.groups())
    return date(year, month, day)


def find_semester_value(row: dict[str, Any]) -> Optional[str]:
    for key in ("xnxqid", "xnxqh", "xnxq", "dqxn", "currentSemester"):
        value = normalize_text(row.get(key))
        if re.fullmatch(r"\d{4}-\d{4}-[12]", value):
            return value
    for value in row.values():
        text = normalize_text(value)
        match = re.search(r"(\d{4}-\d{4}-[12])", text)
        if match:
            return match.group(1)
    return None


def resolve_term_from_qz(base_url: str, today: date) -> tuple[Optional[str], Optional[date]]:
    endpoint = urljoin(base_url, "app.do")
    payload = request_json(
        endpoint,
        "current teaching week",
        params={"method": "getCurrentTime", "currDate": today.isoformat()},
    )
    for row in flatten_dicts(payload):
        week = None
        for key in ("zc", "week", "dqzc", "currentWeek"):
            week = parse_int_from_value(row.get(key))
            if week:
                break
        week_start = None
        for key in ("s_time", "startTime", "startDate", "kssj", "weekStart"):
            week_start = parse_any_date(row.get(key))
            if week_start:
                break
        if week and 1 <= week <= 30 and week_start and week_start <= today < week_start + timedelta(days=7):
            semester = find_semester_value(row)
            return semester, week_start - timedelta(weeks=week - 1)
    return None, None


def infer_term_info(base_url: str, today: date) -> tuple[str, date]:
    try:
        semester, first_monday = resolve_term_from_qz(base_url, today)
    except Exception as exc:
        category = source_failure_category(exc) if isinstance(exc, SyncError) else type(exc).__name__
        raise TermLookupError(f"School term lookup failed ({category}); keeping the published calendar.") from exc
    if not semester or not re.fullmatch(r"\d{4}-\d{4}-[12]", semester) or first_monday is None:
        raise TermLookupError("School term lookup did not provide both semester and teaching-week dates; keeping the published calendar.")
    if first_monday.weekday() != 0:
        raise TermLookupError("School term lookup returned a teaching-week date that is not Monday; keeping the published calendar.")
    return semester, first_monday


def parse_date(value: str, name: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise SyncError(f"{name} must use YYYY-MM-DD, got {value!r}") from exc


def parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def parse_reminders(enabled: bool) -> tuple[int, ...]:
    if not enabled:
        return ()
    first = env("REMINDER_FIRST_MINUTES", "30")
    second = env("REMINDER_SECOND_MINUTES")
    values = (first, second) if second else (first,)
    try:
        minutes = tuple(int(value) for value in values)
    except (TypeError, ValueError) as exc:
        raise SyncError("Reminder times must be whole minutes before class.") from exc
    if any(value <= 0 or value > 10080 for value in minutes):
        raise SyncError("Reminder times must be 1 to 10080 minutes before class.")
    if len(minutes) == 2 and minutes[0] <= minutes[1]:
        raise SyncError("The first reminder must be earlier than the second (more minutes before class).")
    return minutes


def parse_date_set(value: Optional[str], name: str) -> frozenset[date]:
    if not value:
        return frozenset()
    dates: set[date] = set()
    for raw_part in re.split(r"[,，\n]", value):
        part = raw_part.strip()
        if not part:
            continue
        separator = ".." if ".." in part else "~" if "~" in part else None
        if separator:
            start_text, end_text = [item.strip() for item in part.split(separator, 1)]
            start = parse_date(start_text, name)
            end = parse_date(end_text, name)
            if end < start:
                raise SyncError(f"{name} range ends before it starts: {part!r}")
            cursor = start
            while cursor <= end:
                dates.add(cursor)
                cursor += timedelta(days=1)
        else:
            dates.add(parse_date(part, name))
    return frozenset(dates)


def parse_date_map(value: Optional[str], name: str) -> dict[date, date]:
    if not value:
        return {}
    mapped: dict[date, date] = {}
    for raw_part in re.split(r"[,，\n]", value):
        part = raw_part.strip()
        if not part:
            continue
        separator = "=>" if "=>" in part else "=" if "=" in part else None
        if separator is None:
            raise SyncError(f"{name} item must use ACTUAL=SOURCE, got {part!r}")
        actual_text, source_text = [item.strip() for item in part.split(separator, 1)]
        actual = parse_date(actual_text, name)
        source = parse_date(source_text, name)
        mapped[actual] = source
    return mapped


def parse_url_list(value: Optional[str]) -> tuple[str, ...]:
    if not value:
        return tuple(DEFAULT_EXAM_URLS)
    return tuple(part.strip() for part in re.split(r"[,，\n]", value) if part.strip())


def parse_holiday_url_list(value: Optional[str]) -> tuple[str, ...]:
    if not value:
        return tuple(DEFAULT_HOLIDAY_ICS_URLS)
    return tuple(part.strip() for part in re.split(r"[,，\n]", value) if part.strip())


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def load_settings(args: argparse.Namespace) -> Settings:
    load_dotenv(Path(".env"))
    today = datetime.now(ZoneInfo(DEFAULT_TZ)).date()
    base_url = env("JW_BASE_URL", DEFAULT_BASE_URL).rstrip("/") + "/"
    legacy_manual = bool(env("JW_SEMESTER") and env("TERM_FIRST_MONDAY"))
    auto_term = parse_bool(env("AUTO_TERM"), default=not legacy_manual)
    if auto_term:
        try:
            semester, first_monday = infer_term_info(base_url, today)
            term_source = "school_reported"
        except TermLookupError:
            if env("JW_PROVIDER", "qz_app") != "qz_browser" or getattr(args, "raw_json", None):
                raise
            # Never build a QZ request or an event from unresolved term data.
            semester, first_monday, term_source = "", date.min, "portal_pending"
    else:
        semester = require_env("JW_SEMESTER")
        first_monday = parse_date(require_env("TERM_FIRST_MONDAY"), "TERM_FIRST_MONDAY")
        if first_monday.weekday() != 0:
            raise SyncError("TERM_FIRST_MONDAY must be a Monday.")
        term_source = "manual"
    excluded_dates = set(parse_date_set(DEFAULT_SCHOOL_EXCLUDE_DATES, "DEFAULT_SCHOOL_EXCLUDE_DATES"))
    excluded_dates.update(
        parse_date_set(
            env("EXCLUDE_DATES", env("SKIP_DATES")),
            "EXCLUDE_DATES",
        )
    )
    makeup_day_map = parse_date_map(DEFAULT_SCHOOL_MAKEUP_DAY_MAP, "DEFAULT_SCHOOL_MAKEUP_DAY_MAP")
    makeup_day_map.update(parse_date_map(env("MAKEUP_DAY_MAP"), "MAKEUP_DAY_MAP"))
    makeup_dates = set(parse_date_set(env("MAKEUP_DATES", env("KEEP_DATES")), "MAKEUP_DATES"))
    makeup_dates.update(makeup_day_map)
    return Settings(
        base_url=base_url,
        username=require_env("JW_USERNAME"),
        password=require_env("JW_PASSWORD"),
        semester=semester,
        first_monday=first_monday,
        term_weeks=int(env("TERM_WEEKS", "20")),
        calendar_name=env("CALENDAR_NAME", "南林课表"),
        timezone_id=env("CALENDAR_TIMEZONE", DEFAULT_TZ),
        refresh_interval=env("CALENDAR_REFRESH_INTERVAL", "PT6H"),
        output_ics=Path(args.output_ics),
        output_json=Path(args.output_json),
        provider=env("JW_PROVIDER", "qz_app"),
        excluded_dates=frozenset(excluded_dates),
        makeup_dates=frozenset(makeup_dates),
        makeup_day_map=makeup_day_map,
        auto_exclude_holidays=parse_bool(env("AUTO_EXCLUDE_HOLIDAYS"), default=True),
        holiday_ics_urls=parse_holiday_url_list(env("HOLIDAY_ICS_URLS", env("HOLIDAY_ICS_URL"))),
        include_exams=parse_bool(env("INCLUDE_EXAMS"), default=False),
        exam_urls=parse_url_list(env("EXAM_URLS", env("EXAM_URL"))),
        overrides_path=Path(env("CALENDAR_OVERRIDES_PATH", "data/calendar-overrides.json")),
        term_source=term_source,
        show_credits=parse_bool(env("SHOW_CREDITS")),
        reminders_enabled=parse_bool(env("ENABLE_REMINDERS")),
        reminder_minutes=parse_reminders(parse_bool(env("ENABLE_REMINDERS"))),
    )


class QiangzhiAppClient:
    def __init__(self, settings: Settings) -> None:
        try:
            import requests
        except ImportError as exc:
            raise SyncError("Missing dependency: requests. Run `pip install -r requirements.txt`.") from exc

        self.settings = settings
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
                "Accept": "application/json, text/plain, */*",
            }
        )

    def login(self) -> str:
        params = {
            "method": "authUser",
            "xh": self.settings.username,
            "pwd": self.settings.password,
        }
        payload = self._request_json("login", params=params)
        if not isinstance(payload, dict):
            raise SyncError("Unexpected login response.")
        token = payload.get("token")
        if not token or token == "-1":
            raise BrowserLoginError("Login failed.")
        return str(token)

    def fetch_week(self, token: str, week: int) -> list[dict[str, Any]]:
        params = {
            "method": "getKbcxAzc",
            "xh": self.settings.username,
            "xnxqid": self.settings.semester,
            "zc": str(week),
        }
        payload = self._request_json(f"week {week}", params=params, headers={"token": token})
        if isinstance(payload, dict) and payload.get("token") == "-1":
            raise SyncError(f"Timetable request for week {week} was rejected: token invalid")
        if not isinstance(payload, list):
            raise SyncError(f"Unexpected timetable response for week {week}.")
        return payload

    def fetch_term(self) -> list[dict[str, Any]]:
        token = self.login()
        rows: list[dict[str, Any]] = []
        for week in range(1, self.settings.term_weeks + 1):
            for item in self.fetch_week(token, week):
                if isinstance(item, dict):
                    item["_week"] = week
                    rows.append(item)
        return rows

    def _request_json(
        self,
        label: str,
        params: dict[str, str],
        headers: Optional[dict[str, str]] = None,
    ) -> Any:
        errors: list[str] = []
        endpoint = urljoin(self.settings.base_url, "app.do")
        for method in ("get", "post"):
            request = getattr(self.session, method)
            kwargs = {"params": params} if method == "get" else {"data": params}
            response = request_with_retries(request, endpoint, headers=headers, timeout=30, **kwargs)
            try:
                return self._json_response(response, f"{label} {method.upper()}")
            except SyncError as exc:
                errors.append(str(exc))
        raise SyncError("; ".join(errors))

    def _json_response(self, response: Any, label: str) -> Any:
        if response.status_code >= 400:
            raise SyncError(f"{label} HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise SyncError(
                f"{label} did not return JSON."
            ) from exc


def is_school_login(url: str) -> bool:
    parts = urlsplit(url)
    return (parts.scheme, parts.netloc, parts.path) == ("https", "uia.njfu.edu.cn", "/authserver/login")


async def submit_unified_login(page: Any, settings: Settings) -> None:
    if not is_school_login(page.url):
        raise BrowserLoginError("unexpected_login_origin")
    # The current fm1 uses #password for the hidden encrypted value.
    form = page.locator("form:is(#fm1, #casLoginForm):has(#username:visible):has(input[type=password]:visible)")
    if await form.count() != 1:
        raise BrowserLoginError(await classify_unified_login_failure(page, settings))
    if await form.locator(
        'input:is([placeholder*="验证码"], [autocomplete="one-time-code"], '
        '[name*="captcha" i], [name*="otp" i]):visible'
    ).count():
        raise BrowserLoginError("verification_required")
    action = await form.evaluate("element => element.action")
    submit = form.locator("#passbutton:visible") if await form.get_attribute("id") == "fm1" else (
        form.get_by_role("button", name="登录", exact=True)
    )
    if (not is_school_login(action) or (await form.get_attribute("method") or "").lower() != "post"
            or await submit.count() != 1 or await submit.get_attribute("formaction") is not None
            or await submit.get_attribute("formmethod") is not None):
        raise BrowserLoginError("unexpected_login_form")
    await form.locator("#username:visible").fill(settings.username)
    await form.locator("input[type=password]:visible").fill(settings.password)
    try:
        # Do not let a slow service redirect turn a completed CAS submit into a second login.
        await submit.click(no_wait_after=True)
    except Exception:
        raise BrowserLoginError("登录提交结果未知，已停止重复登录。") from None


async def read_teaching_site(page: Any, settings: Settings, login: LoginAttempt) -> list[CourseEvent]:
    await goto_with_retries(page, LOGIN_ENTRY_URL, "login page")
    # The root page redirects via JavaScript; the student landing page can log SSO out.
    if page.url == LOGIN_ENTRY_URL:
        await check_teaching_error(page)
        await page.wait_for_url(lambda url: url != LOGIN_ENTRY_URL, timeout=15000)
    if is_school_login(page.url):
        await login.login(page, settings)
    await check_teaching_login(page)
    await goto_with_retries(page, build_timetable_url(settings), "timetable page")
    await check_teaching_login(page)
    try:
        await page.wait_for_selector("#timetable", timeout=25000)
    except Exception as exc:
        await check_teaching_login(page)
        raise SyncError("Could not find #timetable after login.") from exc
    courses = web_html_to_events(settings, await page.content())
    if not courses:
        raise SyncError("Timetable returned no events")
    if any(not 1 <= c.week <= settings.term_weeks for c in courses):
        raise SyncError("invalid_course_week")
    check_coverage(courses, previous_events(settings))
    return courses


async def read_optional_exams(page: Any, settings: Settings) -> list[CourseEvent]:
    for exam_url in settings.exam_urls:
        try:
            await goto_with_retries(page, exam_url, "exam page")
            await check_teaching_login(page)
            content = await page.content()
            if looks_like_exam_page(content):
                return exam_html_to_events(settings, content)
        except BrowserLoginError:
            break
        except Exception:
            continue
    return []


async def read_portal(page: Any, settings: Settings, login: LoginAttempt) -> Schedule:
    await goto_with_retries(page, PORTAL_URL, "portal")
    # The app first loads a JS shell, then either displays the grid or redirects to CAS.
    await page.wait_for_function("""grid => document.querySelector(grid) ||
        (location.hostname === 'uia.njfu.edu.cn' && location.pathname === '/authserver/login'
         && document.querySelector('form'))""", arg=GRID, timeout=25000)
    if is_school_login(page.url):
        await login.login(page, settings)
    return await read_schedule(page)


async def fetch_web_pages_with_browser(settings: Settings) -> list[CourseEvent] | Schedule:
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise SyncError("Missing dependency: playwright. Run `pip install -r requirements.txt`.") from exc

    async with async_playwright() as playwright:
        proxy_url = env("HTTPS_PROXY", env("HTTP_PROXY"))
        browser = await playwright.chromium.launch(
            headless=True,
            proxy={"server": proxy_url} if proxy_url else None,
        )
        page = await browser.new_page(
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            locale="zh-CN",
        )
        login = LoginAttempt()
        try:
            if getattr(settings, "term_source", None) != "portal_pending":
                try:
                    courses = await asyncio.wait_for(read_teaching_site(page, settings, login), 100)
                except TeachingSiteError:
                    print("warning: teaching site SSO failed.", file=sys.stderr)
                except BrowserLoginError:
                    raise
                except Exception as exc:
                    print(f"warning: teaching site unavailable ({browser_failure_category(exc)}).", file=sys.stderr)
                else:
                    if settings.include_exams:
                        try:
                            courses.extend(await asyncio.wait_for(read_optional_exams(page, settings), 35))
                        except TimeoutError:
                            print("warning: exam query timed out.", file=sys.stderr)
                    return courses
            print("warning: trying portal timetable.", file=sys.stderr)
            try:
                return await asyncio.wait_for(read_portal(page, settings, login), 150)
            except TeachingSiteError:
                raise SourcesUnavailable("Portal navigation failed.") from None
        finally:
            await browser.close()


async def goto_with_retries(page: Any, url: str, label: str) -> None:
    transient_markers = ("ERR_CONNECTION_RESET", "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT", "ERR_SSL")
    for retry, delay in enumerate((1, 2, 4), start=1):
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if response and response.status >= 400:
                raise SyncError(f"{label} HTTP {response.status}")
            return
        except Exception as exc:
            if not any(marker in str(exc) for marker in transient_markers):
                raise
            print(f"warning: {label} navigation failed (attempt {retry}/4): {type(exc).__name__}", file=sys.stderr)
            await asyncio.sleep(delay)
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if response and response.status >= 400:
            raise SyncError(f"{label} HTTP {response.status}")
    except Exception as exc:
        raise SyncError(f"{label} navigation failed after 3 retries: {type(exc).__name__}") from exc


async def check_teaching_login(page: Any) -> None:
    path = urlsplit(page.url).path
    if path in ("/authserver/login", "/authserver/logout"):
        if is_school_login(page.url) or (path == "/authserver/logout" and urlsplit(page.url).hostname == "uia.njfu.edu.cn"):
            raise TeachingSiteError("teaching_session_ended")
        raise BrowserLoginError("统一认证已退出，请检查教务入口。")
    await check_teaching_error(page)


async def check_teaching_error(page: Any) -> None:
    if await page.get_by_text(re.compile("Request Page Not Found|您请求的页面不存在")).count():
        raise TeachingSiteError("teaching_site_404")
    if await page.get_by_text("服务器内部错误", exact=False).count():
        raise TeachingSiteError("教务系统返回 500 服务器内部错误，请稍后再试。")
    if await page.get_by_text("不存在该用户信息", exact=False).count():
        raise TeachingSiteError("教务单点登录返回「不存在该用户信息」，请检查教务入口。")


async def classify_unified_login_failure(page: Any, settings: Settings) -> str:
    try:
        text = normalize_text(redact_sensitive_text(await page.locator("body").inner_text(), settings))
    except Exception:
        return "login_form_still_visible"

    if any(marker in text for marker in ("用户名或密码错误", "账号或密码错误", "密码错误")):
        return "credentials_rejected"
    if any(marker in text for marker in ("验证码", "滑块", "人机验证")):
        return "verification_required"
    if any(marker in text for marker in ("账号已锁定", "账户已锁定", "账号已停用")):
        return "account_unavailable"
    return "login_form_still_visible"


def is_hidden_tag(tag: Any) -> bool:
    style = (tag.get("style") or "").replace(" ", "").lower()
    return "display:none" in style


def looks_like_exam_page(html: str) -> bool:
    return "考试" in html and any(word in html for word in ("考试时间", "考试日期", "考试地点", "课程名称", "考试安排"))


def expand_weeks(week_spec: str) -> list[int]:
    text = normalize_text(week_spec).replace("，", ",").replace("、", ",")
    match = re.search(r"([0-9,\-\s]+)\(周\)", text)
    if not match:
        return []
    weeks: set[int] = set()
    for part in match.group(1).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            start_text, end_text = part.split("-", 1)
            start, end = int(start_text), int(end_text)
            weeks.update(range(start, end + 1))
        else:
            weeks.add(int(part))
    if "单周" in text:
        weeks = {week for week in weeks if week % 2 == 1}
    if "双周" in text:
        weeks = {week for week in weeks if week % 2 == 0}
    return sorted(weeks)


def parse_sections(week_spec: str) -> list[int]:
    match = re.search(r"\[([0-9\-\s]+)节\]", normalize_text(week_spec))
    if not match:
        return []
    return [int(value) for value in re.findall(r"\d+", match.group(1))]


def time_for_sections(sections: list[int]) -> tuple[time, time]:
    if not sections:
        raise SyncError("Course is missing class sections.")
    start_text = SECTION_TIMES[min(sections)][0]
    end_text = SECTION_TIMES[max(sections)][1]
    return parse_time_value(start_text, "section start"), parse_time_value(end_text, "section end")


def parse_course_div(div: Any) -> list[dict[str, str]]:
    courses: list[dict[str, str]] = []
    current: dict[str, str] = {}

    def flush() -> None:
        nonlocal current
        if current.get("title") and current.get("week_spec"):
            courses.append(current)
        current = {}

    for child in div.children:
        text = normalize_text(child.get_text(" ", strip=True) if hasattr(child, "get_text") else str(child))
        if not text:
            continue
        if set(text) <= {"-"} and len(text) >= 5:
            flush()
            continue
        if getattr(child, "name", None) is None:
            if not current and text:
                current["title"] = text
            continue
        if child.name != "font" or is_hidden_tag(child):
            continue
        title = normalize_text(child.get("title"))
        if title == "教师":
            current["teacher"] = text
        elif title == "周次(节次)":
            current["week_spec"] = text
        elif title == "教室":
            current["location"] = text
        elif title == "学分":
            current["credit"] = text
        elif not title and "title" not in current:
            current["title"] = text
    flush()
    return courses


def web_html_to_events(settings: Settings, html: str) -> list[CourseEvent]:
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise SyncError("Missing dependency: beautifulsoup4. Run `pip install -r requirements.txt`.") from exc

    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table", {"id": "timetable"})
    if table is None:
        raise SyncError("Could not find #timetable in the rendered timetable page.")
    events: list[CourseEvent] = []
    seen: set[str] = set()
    rows = table.find_all("tr")
    for row in rows[1:]:
        cells = row.find_all("td", recursive=False)
        for weekday_index, cell in enumerate(cells, start=1):
            for div in cell.find_all("div", class_="kbcontent", recursive=False):
                if is_hidden_tag(div):
                    continue
                for course in parse_course_div(div):
                    sections = parse_sections(course["week_spec"])
                    start_time, end_time = time_for_sections(sections)
                    weeks = expand_weeks(course["week_spec"])
                    if not weeks or weekday_index > 7:
                        raise SyncError("Invalid course week or weekday.")
                    for week in weeks:
                        class_date = settings.first_monday + timedelta(weeks=week - 1, days=weekday_index - 1)
                        event = CourseEvent(
                            title=course["title"],
                            teacher=course.get("teacher", ""),
                            location=course.get("location", ""),
                            starts_at=datetime.combine(class_date, start_time),
                            ends_at=datetime.combine(class_date, end_time),
                            week=week,
                            raw={
                                "source": "web",
                                "week_spec": course["week_spec"],
                                "sections": sections,
                                "weekday": weekday_index,
                                **({"credit": course["credit"]} if course.get("credit") else {}),
                            },
                        )
                        key = stable_event_uid(event)
                        if key not in seen:
                            seen.add(key)
                            events.append(event)
    return sorted(events, key=lambda item: (item.starts_at, item.ends_at, item.title))


def infer_exam_year(settings: Settings) -> int:
    match = re.match(r"(\d{4})-(\d{4})-([12])", settings.semester)
    if not match:
        return settings.first_monday.year
    start_year, end_year, term = match.groups()
    return int(end_year if term == "2" else start_year)


def normalize_header(value: str) -> str:
    return re.sub(r"[\s:：()（）\[\]【】]", "", normalize_text(value))


def find_row_value(row: dict[str, str], keywords: tuple[str, ...], avoid: tuple[str, ...] = ()) -> str:
    for header, value in row.items():
        if value and all(word in header for word in keywords) and not any(word in header for word in avoid):
            return value
    return ""


def parse_exam_date(text: str, settings: Settings) -> Optional[date]:
    normalized = normalize_text(text)
    patterns = [
        r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})",
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?",
    ]
    for pattern in patterns:
        match = re.search(pattern, normalized)
        if match:
            year, month, day = (int(item) for item in match.groups())
            return date(year, month, day)
    match = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日?", normalized)
    if match:
        month, day = (int(item) for item in match.groups())
        return date(infer_exam_year(settings), month, day)
    return None


def parse_exam_time_range(text: str) -> Optional[tuple[time, time]]:
    normalized = normalize_text(text)
    clock = r"(\d{1,2}:\d{2}(?::\d{2})?)"
    match = re.search(rf"(?<![\d:]){clock}\s*(?:-|~|－|—|至|到)\s*{clock}(?![\d:])", normalized)
    if not match:
        return None
    start_text, end_text = match.groups()
    return parse_time_value(start_text, "exam start"), parse_time_value(end_text, "exam end")


def exam_row_to_event(settings: Settings, row: dict[str, str]) -> Optional[CourseEvent]:
    title = (
        find_row_value(row, ("课程",), avoid=("代码", "编号"))
        or find_row_value(row, ("科目",))
        or find_row_value(row, ("名称",))
    )
    date_text = find_row_value(row, ("日期",)) or find_row_value(row, ("时间",))
    time_text = find_row_value(row, ("时间",)) or date_text
    exam_date = parse_exam_date(date_text + " " + time_text, settings)
    time_range = parse_exam_time_range(time_text)
    if not title or exam_date is None or time_range is None or time_range[0] >= time_range[1]:
        return None
    location = (
        find_row_value(row, ("地点",))
        or find_row_value(row, ("考场",))
        or find_row_value(row, ("教室",))
    )
    start_time, end_time = time_range
    raw = {"source": "exam"}
    return CourseEvent(
        title=f"期末考试：{title}",
        teacher="",
        location=location,
        starts_at=datetime.combine(exam_date, start_time),
        ends_at=datetime.combine(exam_date, end_time),
        week=0,
        raw=raw,
        event_type="exam",
        )


def redact_sensitive_text(text: str, settings: Settings) -> str:
    redacted = text
    for secret in (settings.username, settings.password):
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def exam_html_to_events(settings: Settings, html: str) -> list[CourseEvent]:
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise SyncError("Missing dependency: beautifulsoup4. Run `pip install -r requirements.txt`.") from exc

    soup = BeautifulSoup(html, "html.parser")
    events: list[CourseEvent] = []
    seen: set[str] = set()
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        headers: list[str] = []
        for row in rows:
            cells = row.find_all(["th", "td"], recursive=False)
            values = [normalize_text(cell.get_text(" ", strip=True)) for cell in cells]
            if not any(values):
                continue
            normalized = [normalize_header(value) for value in values]
            if not headers and any("课程" in item or "科目" in item for item in normalized) and any(
                "时间" in item or "日期" in item for item in normalized
            ):
                headers = normalized
                continue
            if not headers or len(values) < 2:
                continue
            if len(values) != len(headers) or len(set(headers)) != len(headers):
                return []
            row_data = {
                headers[index]: value
                for index, value in enumerate(values[: len(headers)])
                if value
            }
            event = exam_row_to_event(settings, row_data)
            if event is None:
                continue
            key = stable_event_uid(event)
            if key not in seen:
                seen.add(key)
                events.append(event)
    return sorted(events, key=lambda item: (item.starts_at, item.ends_at, item.title))


def parse_time_value(value: Any, field_name: str) -> time:
    if value is None:
        raise SyncError(f"Missing time field: {field_name}")
    text = str(value).strip()
    for pattern in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, pattern).time()
        except ValueError:
            pass
    raise SyncError(f"Invalid time in {field_name}: {text!r}")


def weekday_from_kcsj(kcsj: str) -> int:
    if not kcsj or not kcsj[0].isdigit():
        raise SyncError(f"Invalid kcsj weekday: {kcsj!r}")
    weekday = int(kcsj[0])
    if weekday < 1 or weekday > 7:
        raise SyncError(f"Invalid kcsj weekday: {kcsj!r}")
    return weekday


def normalize_text(value: Any, fallback: str = "") -> str:
    if value is None:
        return fallback
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or fallback


def course_credit(raw: dict[str, Any]) -> Optional[str]:
    value = normalize_text(raw["credit"] if "credit" in raw else raw.get("xf"))
    if not re.fullmatch(r"\d{1,2}(?:\.\d{1,2})?", value):
        return None
    return value.rstrip("0").rstrip(".") if "." in value else value


def course_rows_to_events(settings: Settings, rows: list[dict[str, Any]]) -> list[CourseEvent]:
    events: list[CourseEvent] = []
    seen: set[str] = set()
    for row in rows:
        title = normalize_text(row.get("kcmc"), "未命名课程")
        if title in {"无", "无课"}:
            continue
        week = int(row.get("_week", 0))
        kcsj = normalize_text(row.get("kcsj"))
        if not week or not kcsj:
            continue
        class_date = settings.first_monday + timedelta(weeks=week - 1, days=weekday_from_kcsj(kcsj) - 1)
        start = datetime.combine(class_date, parse_time_value(row.get("kssj"), "kssj"))
        end = datetime.combine(class_date, parse_time_value(row.get("jssj"), "jssj"))
        if end <= start:
            end = start + timedelta(minutes=45)
        event = CourseEvent(
            title=title,
            teacher=normalize_text(row.get("jsxm")),
            location=normalize_text(row.get("jsmc")),
            starts_at=start,
            ends_at=end,
            week=week,
            raw=row,
        )
        key = stable_event_uid(event)
        if key in seen:
            continue
        seen.add(key)
        events.append(event)
    return sorted(events, key=lambda item: (item.starts_at, item.ends_at, item.title))


def filter_excluded_dates(settings: Settings, events: list[CourseEvent]) -> list[CourseEvent]:
    excluded_dates = set(settings.excluded_dates)
    if settings.auto_exclude_holidays:
        excluded_dates.update(fetch_holiday_dates(settings))
    excluded_dates.difference_update(settings.makeup_dates)
    if not excluded_dates:
        return events
    return [
        event
        for event in events
        if event.event_type != "course" or event.starts_at.date() not in excluded_dates
    ]


def apply_makeup_day_map(
    settings: Settings, events: list[CourseEvent], *, originals: Optional[list[CourseEvent]] = None,
) -> list[CourseEvent]:
    if not settings.makeup_day_map:
        return events
    expanded = list(events)
    source_events = events if originals is None else originals
    seen = {stable_event_uid(event) for event in expanded}
    for actual_date, source_date in settings.makeup_day_map.items():
        for event in source_events:
            if event.event_type != "course" or event.starts_at.date() != source_date:
                continue
            starts_at = datetime.combine(actual_date, event.starts_at.time())
            ends_at = datetime.combine(actual_date, event.ends_at.time())
            raw = dict(event.raw)
            raw["makeup_from"] = source_date.isoformat()
            makeup_event = CourseEvent(
                title=event.title,
                teacher=event.teacher,
                location=event.location,
                starts_at=starts_at,
                ends_at=ends_at,
                week=event.week,
                raw=raw,
                event_type=event.event_type,
            )
            key = stable_event_uid(makeup_event)
            if key not in seen:
                seen.add(key)
                expanded.append(makeup_event)
    return expanded


def fetch_holiday_dates(settings: Settings) -> set[date]:
    dates: set[date] = set()
    for url in settings.holiday_ics_urls:
        try:
            text = fetch_text(url)
            dates.update(parse_holiday_ics_dates(text))
        except Exception as exc:  # pragma: no cover - depends on external service.
            print(f"warning: could not fetch holiday calendar ({type(exc).__name__})", file=sys.stderr)
    if dates:
        term_start = settings.first_monday
        term_end = settings.first_monday + timedelta(weeks=settings.term_weeks, days=-1)
        dates = {item for item in dates if term_start <= item <= term_end}
        print(f"Loaded {len(dates)} holiday skip dates from external calendar.")
    return dates


def fetch_text(url: str) -> str:
    request = Request(
        url,
        headers={
            "User-Agent": "course-calendar-sync/1.0 (+https://github.com/Ghost-Sam1222/njfu-course-calendar)",
            "Accept": "text/calendar,text/plain,*/*",
        },
    )
    with urlopen(request, timeout=30) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def unfold_ics_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw_line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw_line.startswith((" ", "\t")) and lines:
            lines[-1] += raw_line[1:]
        elif raw_line:
            lines.append(raw_line)
    return lines


def split_ics_property(line: str) -> tuple[str, str]:
    if ":" not in line:
        return "", ""
    name, value = line.split(":", 1)
    return name.split(";", 1)[0].upper(), value.strip()


def parse_ics_date_value(value: str) -> Optional[date]:
    match = re.match(r"(\d{4})(\d{2})(\d{2})", value.strip())
    if not match:
        return None
    year, month, day = (int(item) for item in match.groups())
    return date(year, month, day)


def expand_date_span(start: date, end_exclusive: Optional[date]) -> set[date]:
    if end_exclusive is None or end_exclusive <= start:
        end_exclusive = start + timedelta(days=1)
    dates: set[date] = set()
    cursor = start
    while cursor < end_exclusive:
        dates.add(cursor)
        cursor += timedelta(days=1)
    return dates


def parse_holiday_ics_dates(text: str) -> set[date]:
    dates: set[date] = set()
    event: dict[str, str] = {}
    in_event = False
    for line in unfold_ics_lines(text):
        if line == "BEGIN:VEVENT":
            event = {}
            in_event = True
            continue
        if line == "END:VEVENT":
            summary = event.get("SUMMARY", "")
            if "假期" in summary and "补班" not in summary:
                start = parse_ics_date_value(event.get("DTSTART", ""))
                end = parse_ics_date_value(event.get("DTEND", ""))
                if start:
                    dates.update(expand_date_span(start, end))
            event = {}
            in_event = False
            continue
        if not in_event:
            continue
        name, value = split_ics_property(line)
        if name in {"SUMMARY", "DTSTART", "DTEND"}:
            event[name] = value
    return dates


def stable_event_uid(event: CourseEvent) -> str:
    identity = "|".join(
        [
            event.title,
            event.starts_at.isoformat(),
            event.ends_at.isoformat(),
            event.location,
            event.teacher,
        ]
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"{digest}@course-calendar-sync"


def ics_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def fold_ics_line(line: str) -> str:
    encoded = line.encode("utf-8")
    if len(encoded) <= 75:
        return line
    parts: list[str] = []
    current = ""
    current_len = 0
    for char in line:
        char_len = len(char.encode("utf-8"))
        limit = 75 if not parts else 74
        if current_len + char_len > limit:
            parts.append(current)
            current = char
            current_len = char_len
        else:
            current += char
            current_len += char_len
    parts.append(current)
    return "\r\n ".join(parts)


def fmt_local(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%S")


def fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def generate_ics(settings: Settings, events: list[CourseEvent]) -> str:
    now = fmt_utc(datetime.now(timezone.utc))
    cal_id = uuid.uuid5(uuid.NAMESPACE_URL, settings.base_url + settings.username)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//course-calendar-sync//NJFU Timetable//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{ics_escape(settings.calendar_name)}",
        f"X-WR-TIMEZONE:{ics_escape(settings.timezone_id)}",
        f"X-WR-RELCALID:{cal_id}",
        f"REFRESH-INTERVAL;VALUE=DURATION:{settings.refresh_interval}",
        f"X-PUBLISHED-TTL:{settings.refresh_interval}",
    ]
    for event in events:
        description_parts = ["考试" if event.event_type == "exam" else f"第{event.week}周"]
        if event.teacher:
            description_parts.append(f"教师：{event.teacher}")
        if settings.show_credits and event.event_type == "course":
            credit = course_credit(event.raw)
            if credit:
                description_parts.append(f"学分：{credit}")
        kkzc = normalize_text(event.raw.get("kkzc"))
        if kkzc:
            description_parts.append(f"节次：{kkzc}")
        sections = event.raw.get("sections")
        if sections:
            description_parts.append(f"节次：{min(sections):02d}-{max(sections):02d}节")
        makeup_from = normalize_text(event.raw.get("makeup_from"))
        if makeup_from:
            description_parts.append(f"补课源日期：{makeup_from}")
        manual_note = normalize_text(event.raw.get("manual_note"))
        if manual_note:
            description_parts.append(manual_note)
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{stable_event_uid(event)}",
                f"DTSTAMP:{now}",
                f"LAST-MODIFIED:{now}",
                f"DTSTART;TZID={settings.timezone_id}:{fmt_local(event.starts_at)}",
                f"DTEND;TZID={settings.timezone_id}:{fmt_local(event.ends_at)}",
                f"SUMMARY:{ics_escape(event.title)}",
                f"LOCATION:{ics_escape(event.location)}",
                f"DESCRIPTION:{ics_escape(chr(10).join(description_parts))}",
            ]
        )
        if settings.reminders_enabled:
            for minutes in settings.reminder_minutes:
                lines.extend(
                    [
                        "BEGIN:VALARM",
                        "ACTION:DISPLAY",
                        f"DESCRIPTION:{ics_escape(event.title)}",
                        f"TRIGGER:-PT{minutes}M",
                        "END:VALARM",
                    ]
                )
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold_ics_line(line) for line in lines) + "\r\n"


def publish_outputs(outputs: list[tuple[Path, str]]) -> None:
    """Stage everything before replacing files. Publish ICS last, rolling back on I/O errors."""
    if len({path.resolve() for path, _ in outputs}) != len(outputs):
        raise SyncError("Output paths must be distinct.")
    with ExitStack() as cleanup, ExitStack() as rollback:
        def stage(path: Path, data: bytes) -> Path:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                staged = Path(temp.name)
                cleanup.callback(staged.unlink, missing_ok=True)
                temp.write(data)
            return staged

        try:
            pending = []
            for path, payload in outputs:
                path.parent.mkdir(parents=True, exist_ok=True)
                staged = stage(path, payload.encode("utf-8"))
                backup = stage(path, path.read_bytes()) if path.exists() else None
                pending.append((path, staged, backup))
            for path, staged, backup in pending:
                os.replace(staged, path)
                if backup is not None:
                    rollback.callback(os.replace, backup, path)
                else:
                    rollback.callback(path.unlink, missing_ok=True)
            rollback.pop_all()
        except OSError:
            raise SyncError("Could not publish calendar files.") from None


def timetable_json(events: list[CourseEvent]) -> str:
    payload = [
        {
            "title": event.title,
            "teacher": event.teacher,
            "location": event.location,
            "starts_at": event.starts_at.isoformat(),
            "ends_at": event.ends_at.isoformat(),
            "week": event.week,
            "event_type": event.event_type,
            "raw": event.raw,
        }
        for event in events
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


def term_summary_json(settings: Settings, events: list[CourseEvent], timetable_source: str) -> str:
    course_dates = [event.starts_at.date() for event in events if event.event_type == "course"]
    payload = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "semester": settings.semester,
        "first_monday": settings.first_monday.isoformat(),
        "last_class_date": max(course_dates).isoformat() if course_dates else None,
        "last_class_date_basis": "latest_generated_course_event",
        "term_source": settings.term_source,
        "timetable_source": timetable_source,
        "confidence": {"term": "reported" if settings.term_source == "school_reported" else "configured", "last_class_date": "derived"},
        "has_manual_adjustments": any(event.raw.get("manual_note") or event.raw.get("source") == "manual_override" for event in events),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def load_raw_rows(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise SyncError(f"Raw JSON must be a list, got {type(payload).__name__}")
    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        if "_week" not in item:
            raise SyncError("Every raw JSON row must include _week when using --raw-json")
        rows.append(item)
    return rows


def apply_calendar_overrides(settings: Settings, events: list[CourseEvent]) -> list[CourseEvent]:
    if not settings.overrides_path.exists():
        return events
    try:
        overrides = json.loads(settings.overrides_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"Could not read calendar overrides: {type(exc).__name__}") from exc
    if not isinstance(overrides, dict):
        raise SyncError("Calendar overrides must be a JSON object.")

    cancelled = {
        (item.get("title"), item.get("starts_at"))
        for item in overrides.get("cancel", [])
        if isinstance(item, dict)
    }
    updated = {
        (item.get("title"), item.get("starts_at")): item
        for item in overrides.get("update", [])
        if isinstance(item, dict)
    }
    result: list[CourseEvent] = []
    for event in events:
        key = (event.title, event.starts_at.strftime("%Y-%m-%dT%H:%M:%S"))
        if key in cancelled:
            continue
        update = updated.get(key)
        if update:
            ends_at = event.ends_at
            if isinstance(update.get("ends_at"), str):
                ends_at = datetime.fromisoformat(update["ends_at"]).replace(tzinfo=event.ends_at.tzinfo)
            if ends_at <= event.starts_at:
                raise SyncError("Updated calendar override must end after it starts.")
            location = update.get("location", event.location)
            if not isinstance(location, str):
                raise SyncError(f"Calendar override location must be text for {event.title}.")
            raw = dict(event.raw)
            note = update.get("note")
            if note is not None:
                if not isinstance(note, str):
                    raise SyncError(f"Calendar override note must be text for {event.title}.")
                raw["manual_note"] = note
            result.append(replace(event, ends_at=ends_at, location=location, raw=raw))
        else:
            result.append(event)
    existing = {
        (event.title, event.starts_at.strftime("%Y-%m-%dT%H:%M:%S"))
        for event in result
    }
    for item in overrides.get("add", []):
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        teacher = item.get("teacher")
        location = item.get("location")
        starts_at = item.get("starts_at")
        ends_at = item.get("ends_at")
        week = item.get("week")
        if not all(isinstance(value, str) for value in (title, teacher, location, starts_at, ends_at)) or not isinstance(week, int):
            raise SyncError("Added calendar overrides need title, teacher, location, times, and week.")
        start = datetime.fromisoformat(starts_at)
        end = datetime.fromisoformat(ends_at)
        if end <= start:
            raise SyncError(f"Added calendar override ends before it starts: {title}.")
        if not settings.first_monday <= start.date() < settings.first_monday + timedelta(weeks=settings.term_weeks):
            continue
        key = (title, start.strftime("%Y-%m-%dT%H:%M:%S"))
        if key not in existing:
            result.append(
                CourseEvent(
                    title=title,
                    teacher=teacher,
                    location=location,
                    starts_at=start,
                    ends_at=end,
                    week=week,
                    raw={"source": "manual_override", "manual_note": item.get("note", "")},
                )
            )
            existing.add(key)
    return result


def portal_events(schedule: Schedule) -> list[CourseEvent]:
    events = []
    for block in schedule.blocks:
        sections = list(range(block.first, block.last + 1))
        start, end = time_for_sections(sections)
        events.append(CourseEvent(
            block.title, "", block.location, datetime.combine(block.day, start),
            datetime.combine(block.day, end), block.week,
            {"source": "portal", "sections": sections, "weekday": block.day.isoweekday()},
        ))
    return list({stable_event_uid(event): event for event in events}.values())


def verify_portal_term(schedule: Schedule, today: date, settings: Settings | None = None) -> None:
    if settings and settings.term_source != "portal_pending":
        if (settings.semester, settings.first_monday) != (schedule.semester, schedule.monday):
            raise PortalError("term_mismatch")
    elif not schedule.monday <= today < schedule.monday + timedelta(weeks=schedule.weeks):
        raise PortalError("stale_term")
    if settings and schedule.weeks < settings.term_weeks:
        raise PortalError("short_term")


def previous_events(settings: Settings) -> list[CourseEvent]:
    """Read only event fields from the matching calendar. Never republish raw cached rows."""
    if not settings.output_ics.exists():
        return []
    payload = settings.output_ics.read_text(encoding="utf-8")
    if not payload.strip():
        return []
    cal_id = uuid.uuid5(uuid.NAMESPACE_URL, settings.base_url + settings.username)
    if f"X-WR-RELCALID:{cal_id}" not in payload.splitlines():
        # A different account's inherited files must never supply teachers or exams.
        return []
    previous = []
    try:
        rows = json.loads(settings.output_json.read_text(encoding="utf-8"))
        for row in rows:
            start = datetime.fromisoformat(row["starts_at"])
            if not settings.first_monday <= start.date() < settings.first_monday + timedelta(weeks=settings.term_weeks):
                continue
            raw = row.get("raw", {})
            metadata: dict[str, Any] = {"source": "manual_override"} if raw.get("source") == "manual_override" else {}
            # Retain only the original section span. An override can extend a
            # single lesson without making it a multi-section teaching block.
            sections = raw.get("sections")
            if (row.get("event_type", "course") == "course" and isinstance(sections, list)
                    and all(type(s) is int and s in SECTION_TIMES for s in sections)):
                metadata["sections"] = sections
            event = CourseEvent(row["title"], row["teacher"], row["location"], start,
                                datetime.fromisoformat(row["ends_at"]), row["week"], metadata,
                                row.get("event_type", "course"))
            previous.append(event)
        if len(rows) != payload.splitlines().count("BEGIN:VEVENT") or any(
                f"UID:{stable_event_uid(e)}" not in payload for e in previous):
            raise ValueError
    except (ValueError, OSError, KeyError, TypeError, AttributeError):
        raise SourcesUnavailable("Could not verify the previous timetable.") from None
    return previous


def check_coverage(events: list[CourseEvent], previous: list[CourseEvent]) -> None:
    courses = [e for e in events if e.event_type == "course"]
    previous = [e for e in previous if e.event_type == "course" and e.raw.get("source") != "manual_override"]
    if {e.week for e in previous if e.week} - {e.week for e in courses}:
        raise SourcesUnavailable("Missing a previously scheduled week.")
    if previous and len(courses) * 2 <= len(previous):
        raise SourcesUnavailable("Course count dropped by at least half.")


def protect_previous(settings: Settings, events: list[CourseEvent], schedule: Schedule | None,
                     old: list[CourseEvent]) -> list[CourseEvent]:
    previous = [e for e in old if e.event_type == "course"]
    check_coverage(events, previous)
    if settings.include_exams and not any(e.event_type == "exam" for e in events):
        print("warning: no fresh exams, keeping prior exams in this term.", file=sys.stderr)
        events.extend(e for e in old if e.event_type == "exam")
    if schedule:
        if any(e.starts_at.date() in schedule.missing for e in previous):
            raise SourcesUnavailable("Portal omitted a previously scheduled date.")
        # A matching teacher keeps an unchanged lesson's UID stable across sources.
        teachers = {(e.title, e.starts_at, e.ends_at, e.location): e.teacher for e in previous}
        events = [replace(e, teacher=teachers.get((e.title, e.starts_at, e.ends_at, e.location), ""))
                  if e.raw.get("source") == "portal" else e for e in events]
    return events


def check_portal_sections(events: list[CourseEvent], previous: list[CourseEvent]) -> None:
    # Compare actual dates after holiday, makeup and cancellation rules.
    multi_section = {
        (e.title, e.starts_at) for e in previous
        if e.event_type == "course" and e.raw.get("source") != "manual_override"
        and len(set(e.raw.get("sections", []))) > 1
    }
    if any(e.raw.get("source") == "portal" and len(e.raw["sections"]) == 1
           and (e.title, e.starts_at) in multi_section for e in events):
        raise SourcesUnavailable("Portal shortened a known multi-section course to one section.")


def run(settings: Settings, raw_json: Optional[Path] = None) -> None:
    schedule = None
    if raw_json:
        timetable_source = "fixture"
        rows = load_raw_rows(raw_json)
        events = course_rows_to_events(settings, rows)
    elif settings.provider == "qz_browser":
        try:
            fetched = asyncio.run(fetch_web_pages_with_browser(settings))
            if isinstance(fetched, Schedule):
                schedule = fetched
                verify_portal_term(schedule, datetime.now(ZoneInfo(DEFAULT_TZ)).date(), settings)
                settings = replace(
                    settings, semester=schedule.semester, first_monday=schedule.monday,
                    term_weeks=schedule.weeks,
                    term_source="manual" if settings.term_source == "manual" else "school_reported",
                )
                events = portal_events(schedule)
                timetable_source = "school_portal"
            else:
                events = fetched
                timetable_source = "school_web"
        except BrowserLoginError:
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, PortalError) else type(exc).__name__
            raise SourcesUnavailable(f"Cannot verify either timetable ({reason}).") from None
    else:
        if settings.provider != "qz_app":
            raise SyncError(f"Unsupported JW_PROVIDER: {settings.provider}")
        rows = QiangzhiAppClient(settings).fetch_term()
        timetable_source = "school_app_api"
        events = course_rows_to_events(settings, rows)
    if not events:
        raise SyncError(
            f"Timetable returned no events for {settings.semester}. "
            "Refusing to overwrite the published calendar."
        )
    # Compare source coverage before exclusions. A newly declared holiday
    # can legitimately remove all remaining classes in a teaching week.
    previous = []
    if settings.provider == "qz_browser" and not raw_json:
        previous = previous_events(settings)
        events = protect_previous(settings, events, schedule, previous)
    events = apply_makeup_day_map(settings, events)
    events = filter_excluded_dates(settings, events)
    if not any(e.event_type == "course" for e in events):
        raise SourcesUnavailable("No courses after filtering.")
    events = apply_calendar_overrides(settings, events)
    if schedule:
        check_portal_sections(events, previous)
    events = sorted(events, key=lambda item: (item.starts_at, item.ends_at, item.title))
    if not any(e.event_type == "course" for e in events):
        raise SourcesUnavailable("No courses after calendar adjustments.")
    publish_outputs([
        (settings.output_json, timetable_json(events)),
        (settings.output_json.with_name("term-summary.json"), term_summary_json(settings, events, timetable_source)),
        (settings.output_ics, generate_ics(settings, events)),
    ])
    print(f"Timetable source: {timetable_source}")
    print(
        f"Generated {settings.output_ics} with {len(events)} events "
        f"for {settings.semester}, weeks 1-{settings.term_weeks}."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sync Qiangzhi timetable to an iCalendar file.")
    parser.add_argument("--output-ics", default="public/calendar.ics")
    parser.add_argument("--output-json", default="data/timetable.json")
    parser.add_argument("--raw-json", help="Read raw Qiangzhi app timetable rows from a JSON file.")
    return parser


def is_temporary_source_unavailable(exc: SyncError) -> bool:
    text = str(exc)
    markers = (
        "HTTP 403",
        "access_forbidden",
        "禁止访问",
        "系统正在维护",
        "出错页面",
        "did not return JSON",
        "Timetable returned no events",
        "Could not find #timetable",
    )
    return isinstance(exc, SourcesUnavailable) or any(marker in text for marker in markers)


def browser_failure_category(exc: Exception) -> str:
    text = str(exc)
    if isinstance(exc, SourcesUnavailable):
        return "incomplete_timetable"
    if isinstance(exc, SyncError):
        http = re.search(r"HTTP [45]\d\d", text)
        if http:
            return http[0]
    if "Could not find #timetable" in text:
        return "timetable_container_missing"
    if "navigation failed" in text:
        return "navigation_failed"
    return type(exc).__name__


def source_failure_category(exc: SyncError) -> str:
    if isinstance(exc, SourcesUnavailable):
        return str(exc)
    text = str(exc)
    if "HTTP 403" in text or "access_forbidden" in text:
        return "access_forbidden"
    if "系统正在维护" in text or "出错页面" in text:
        return "system_unavailable"
    if "did not return JSON" in text:
        return "non_json_response"
    if "Timetable returned no events" in text:
        return "empty_timetable"
    if "Could not find #timetable" in text:
        return "timetable_container_missing"
    return "source_unavailable"


def main() -> int:
    try:
        args = build_parser().parse_args()
        settings = load_settings(args)
        run(settings, Path(args.raw_json) if args.raw_json else None)
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("generated=true\n")
        return 0
    except SyncError as exc:
        if (not isinstance(exc, TermLookupError)
                and parse_bool(env("SOFT_FAIL_ON_SOURCE_UNAVAILABLE"), default=True)
                and is_temporary_source_unavailable(exc)
                and Path(args.output_ics).is_file() and Path(args.output_ics).stat().st_size):
            print(f"warning: timetable source unavailable ({source_failure_category(exc)}).", file=sys.stderr)
            print("warning: keeping the previously published calendar without changes.")
            return 0
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
