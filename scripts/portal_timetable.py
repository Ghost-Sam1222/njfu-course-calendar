"""Read the NJFU portal's rendered 我的课表. No credentials, cookies or HTML on disk."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

PORTAL_URL = "https://dapp.njfu.edu.cn/app/8232b6b93eda/9de35cb0f284"
GRID = 'main [class*="classTable_"]'
TRIGGER = 'main [class*="customSelectTrigger_"]'
OPTIONS = 'main [class*="optionItem_"]'
TERM = 'main input.ant-input'


class PortalError(Exception):
    """Only fixed diagnostics, never page text."""


@dataclass(frozen=True)
class Block:
    day: date
    week: int
    first: int
    last: int
    title: str
    location: str


@dataclass(frozen=True)
class Schedule:
    semester: str
    monday: date
    weeks: int
    blocks: list[Block]
    missing: set[date]


def semester_id(label: str) -> str:
    label = re.sub(r"\s+", "", label)
    label = re.sub(r"(秋季|春季)学期$", lambda m: "-1" if m[1] == "秋季" else "-2", label)
    match = re.fullmatch(r"(\d{4})-(\d{4})(?:-|学年第?)([123一二三])(?:学期)?", label)
    if not match or int(match[2]) != int(match[1]) + 1:
        raise ValueError("Unrecognized semester")
    term = match[3].translate(str.maketrans("一二三", "123"))
    return f"{match[1]}-{match[2]}-{term}"


# The portal overlays courses on empty cells. Read geometry and text together,
# excluding the hidden popover, the account header and all other page content.
READ_GRID = """root => Array.from(root.querySelectorAll('.ant-col'), col =>
    Array.from(col.children, el => ({
        height: el.style.height, top: el.style.top, position: el.style.position,
        lines: Array.from(el.children).filter(c => c.style.display !== 'none' &&
                    !(c.style.position === 'absolute' && !c.innerText.trim()))
                    .map(c => c.innerText.trim()),
        empty: !el.innerText.trim()
    })))"""


def pixels(value: str) -> int:
    if not re.fullmatch(r"\d+px", value):
        raise PortalError("invalid_geometry")
    return int(value[:-2])


def parse_grid(columns: list, week: int, monday: date | None, *, last: bool) -> tuple[date, list[Block], set[date]]:
    if not 2 <= len(columns) <= 8 or not 2 <= len(columns[0]) <= 13:
        raise PortalError("invalid_grid")
    labels = columns[0]
    head, unit = pixels(labels[0]["height"]), pixels(labels[1]["height"])
    if not head or not unit or any(
        row["lines"] != [f"第{i}节"] or pixels(row["height"]) != unit
        for i, row in enumerate(labels[1:], 1)
    ):
        raise PortalError("invalid_sections")
    days = set()
    blocks = []
    for col in columns[1:]:
        if len(col) < len(labels) or pixels(col[0]["height"]) != head:
            raise PortalError("incomplete_column")
        name, stamp = col[0]["lines"]
        day = date.fromisoformat(stamp)
        if name != "星期" + "一二三四五六日"[day.weekday()] or day in days:
            raise PortalError("invalid_weekday")
        if monday is None:
            if week != 1 or day.weekday() != 0:
                raise PortalError("missing_first_monday")
            monday = day
        if day != monday + timedelta(weeks=week - 1, days=day.weekday()):
            raise PortalError("stale_week")
        days.add(day)
        if any(not cell["empty"] or cell["position"] != "relative" or pixels(cell["height"]) != unit
               for cell in col[1:len(labels)]):
            raise PortalError("invalid_cells")
        for cell in col[len(labels):]:
            offset, height = pixels(cell["top"]) - head, pixels(cell["height"])
            if (cell["position"] != "absolute" or offset < 0 or not height
                    or offset % unit or height % unit or offset + height > unit * (len(labels) - 1)):
                raise PortalError("invalid_block")
            title, room = (v.replace("\u3000", " ").replace("\xa0", " ") for v in cell["lines"])
            if not title or any(len(v) > 160 or not v.isprintable() for v in (title, room)):
                raise PortalError("invalid_course")
            blocks.append(Block(day, week, 1 + offset // unit, (offset + height) // unit, title, room))
    missing = {monday + timedelta(weeks=week - 1, days=i) for i in range(7)} - days
    # The final teaching week may omit specific weekdays. Never shift columns.
    if missing and (not last or len(days) < 5):
        raise PortalError("missing_days")
    return monday, blocks, missing


async def read_schedule(page: Any) -> Schedule:
    # Track only the completion of DApp data requests, never bodies, URLs or headers.
    pending = set()
    failed = False

    def started(request: Any) -> None:
        if request.resource_type in ("fetch", "xhr") and urlsplit(request.url).hostname == "dapp.njfu.edu.cn":
            pending.add(request)

    def finished(request: Any) -> None:
        pending.discard(request)

    def rejected(request: Any) -> None:
        nonlocal failed
        if request in pending:
            failed = True
            pending.discard(request)

    def response_seen(response: Any) -> None:
        if response.status >= 400:
            rejected(response.request)

    handlers = {"request": started, "requestfinished": finished, "requestfailed": rejected, "response": response_seen}
    for name, handler in handlers.items():
        page.on(name, handler)
    try:
        return await collect_weeks(page, lambda: not pending and not failed)
    finally:
        for name, handler in handlers.items():
            page.remove_listener(name, handler)


async def collect_weeks(page: Any, settled: Any) -> Schedule:
    grid = page.locator(GRID)
    trigger = page.locator(TRIGGER)
    await grid.locator('[class*="tableTab_"]').first.wait_for(timeout=20000)
    if page.url.split("?")[0].split("#")[0] != PORTAL_URL:
        raise PortalError("unexpected_page")
    term = semester_id(await page.locator(TERM).input_value())
    weeks = sorted(int(w) for w in await page.locator(OPTIONS).all_text_contents())
    if not 1 <= len(weeks) <= 30 or weeks != list(range(1, len(weeks) + 1)):
        raise PortalError("incomplete_week_list")
    monday = None
    blocks = []
    missing = set()
    for week in weeks:
        label = f"第{week}周"
        old = await grid.locator('[class*="tableTab_"]').first.inner_text()
        changed = (await trigger.inner_text()).strip() != label
        if changed:
            await trigger.click(timeout=5000)
            await page.locator(OPTIONS).filter(has_text=re.compile(f"^{week}$")).click(timeout=5000)
        # On a failed query the selector may change while all cells still show the old week.
        await page.wait_for_function("""([grid, trigger, label, previous]) => {
            const header = document.querySelector(grid + ' [class*="tableTab_"]');
            return header && header.innerText !== previous &&
                document.querySelector(trigger)?.innerText.trim() === label &&
                !document.querySelector('main .ant-spin-spinning, main .ant-spin-blur, .ant-message-error');
        }""", arg=[GRID, TRIGGER, label, old if changed else ""], timeout=12000)
        # Some weeks render the day headers before the course overlays.
        # Require a quiet interval and reject a continuously changing grid.
        snapshot = await grid.evaluate(READ_GRID)
        stable = 0
        for _ in range(24):
            await asyncio.sleep(0.5)
            updated = await grid.evaluate(READ_GRID)
            if updated == snapshot and settled() and not await page.locator(
                    'main .ant-spin-spinning, main .ant-spin-blur, .ant-message-error').count():
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
            snapshot = updated
        else:
            raise PortalError("unstable_grid")
        if (semester_id(await page.locator(TERM).input_value()) != term
                or (await trigger.inner_text()).strip() != label
                or page.url.split("?")[0].split("#")[0] != PORTAL_URL):
            raise PortalError("selection_changed")
        monday, rows, skipped = parse_grid(snapshot, week, monday, last=week == len(weeks))
        missing.update(skipped)
        blocks.extend(rows)
    if not blocks or monday is None:
        raise PortalError("empty_timetable")
    if term.endswith("-1"):
        valid = monday.year == int(term[:4]) and 7 <= monday.month <= 10
    else:
        valid = term.endswith("-2") and monday.year == int(term[5:9]) and 1 <= monday.month <= 4
    if not valid:
        raise PortalError("invalid_term_dates")
    return Schedule(term, monday, len(weeks), blocks, missing)
