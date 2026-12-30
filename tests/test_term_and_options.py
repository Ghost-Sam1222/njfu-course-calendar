from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from sync_calendar import CourseEvent, SyncError, course_credit, generate_ics, load_settings, main, resolve_term_from_qz, run, stable_event_uid


class TermAndOptionTests(unittest.TestCase):
    def test_current_teaching_week_payload(self) -> None:
        payload = {"data": {"xnxqid": "2026-2027-1", "zc": "9", "s_time": "2026-10-26"}}
        with patch("sync_calendar.request_json", return_value=payload) as request:
            self.assertEqual(resolve_term_from_qz("https://school.example/", date(2026, 10, 26)),
                             ("2026-2027-1", date(2026, 8, 31)))
        self.assertEqual(request.call_args.kwargs["params"]["currDate"], "2026-10-26")
        with patch("sync_calendar.request_json", return_value=payload):
            self.assertEqual(resolve_term_from_qz("https://school.example/", date(2027, 3, 1)), (None, None))

    def settings(self, root: Path, extra: dict[str, str] | None = None):
        values = {
            "JW_USERNAME": "demo", "JW_PASSWORD": "demo", "AUTO_TERM": "false",
            "JW_SEMESTER": "2025-2026-2", "TERM_FIRST_MONDAY": "2026-03-02",
            "AUTO_EXCLUDE_HOLIDAYS": "false", "CALENDAR_OVERRIDES_PATH": str(root / "missing.json"),
        }
        values.update(extra or {})
        args = argparse.Namespace(output_ics=str(root / "calendar.ics"), output_json=str(root / "timetable.json"))
        with patch.dict("os.environ", values, clear=True), patch("sync_calendar.load_dotenv"):
            return load_settings(args)

    def test_school_term_switch_and_failure_preserves_calendar(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calendar = root / "calendar.ics"
            calendar.write_text("published calendar", encoding="utf-8")
            with patch("sync_calendar.resolve_term_from_qz", return_value=("2026-2027-1", date(2026, 8, 31))):
                settings = self.settings(root, {"AUTO_TERM": "true", "JW_SEMESTER": "2025-2026-2"})
            self.assertEqual((settings.semester, settings.first_monday, settings.term_source),
                             ("2026-2027-1", date(2026, 8, 31), "school_reported"))
            with patch("sync_calendar.resolve_term_from_qz", return_value=(None, None)):
                with self.assertRaisesRegex(SyncError, "did not provide both"):
                    self.settings(root, {"AUTO_TERM": "true"})
            self.assertEqual(calendar.read_text(encoding="utf-8"), "published calendar")

    def test_failed_school_lookup_exits_with_existing_outputs_intact(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = [root / name for name in ("calendar.ics", "timetable.json", "term-summary.json")]
            for path in paths:
                path.write_text("previous output", encoding="utf-8")
            with patch.dict("os.environ", {"AUTO_TERM": "true"}, clear=True), \
                    patch("sync_calendar.load_dotenv"), \
                    patch("sync_calendar.request_json", side_effect=SyncError("HTTP 403")), \
                    patch("sys.argv", ["sync_calendar.py", "--output-ics", str(paths[0]), "--output-json", str(paths[1])]), \
                    patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.assertEqual(main(), 1)
                self.assertIn("access_forbidden", errors.getvalue())
            self.assertTrue(all(path.read_text(encoding="utf-8") == "previous output" for path in paths))

    def test_manual_configuration_and_reminder_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(root, {"ENABLE_REMINDERS": "false", "REMINDER_FIRST_MINUTES": "bad"})
            self.assertEqual(settings.reminder_minutes, ())
            self.assertEqual(settings.term_source, "manual")
            legacy = self.settings(root, {"AUTO_TERM": ""})
            self.assertEqual(legacy.term_source, "manual")
            with self.assertRaisesRegex(SyncError, "first reminder"):
                self.settings(root, {"ENABLE_REMINDERS": "true", "REMINDER_FIRST_MINUTES": "10", "REMINDER_SECOND_MINUTES": "10"})

    def test_ics_credit_alarm_and_stable_uid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            event = CourseEvent("课程", "老师", "教室", datetime(2026, 3, 2, 8), datetime(2026, 3, 2, 9), 1,
                                {"credit": "2.0", "sections": [1, 2]})
            unknown = CourseEvent("未知学分", "", "", datetime(2026, 3, 2, 10), datetime(2026, 3, 2, 11), 1,
                                  {})
            self.assertEqual(course_credit({"xf": 0}), "0")
            plain = generate_ics(self.settings(root), [event, unknown])
            configured = generate_ics(self.settings(root, {"SHOW_CREDITS": "true", "ENABLE_REMINDERS": "true",
                                                          "REMINDER_FIRST_MINUTES": "60", "REMINDER_SECOND_MINUTES": "10"}),
                                      [event, unknown])
            self.assertNotIn("BEGIN:VALARM", plain)
            self.assertNotIn("学分：", plain)
            self.assertIn("学分：2", configured)
            self.assertNotIn("学分：0", configured)
            self.assertEqual(configured.count("TRIGGER:-PT60M"), 2)
            self.assertEqual(configured.count("TRIGGER:-PT10M"), 2)
            self.assertIn(stable_event_uid(event), plain)
            self.assertIn(stable_event_uid(event), configured)

    def test_summary_is_course_end_date_not_exam_date(self) -> None:
        fixture = Path(__file__).resolve().parents[1] / "examples/sample-qz-app.json"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = self.settings(root)
            run(settings, fixture)
            summary = json.loads((root / "term-summary.json").read_text(encoding="utf-8"))
            events = json.loads(settings.output_json.read_text(encoding="utf-8"))
            self.assertEqual(summary["last_class_date"], max(e["starts_at"][:10] for e in events))
            self.assertEqual(summary["last_class_date_basis"], "latest_generated_course_event")
            self.assertNotIn("exam_date", summary)


if __name__ == "__main__":
    unittest.main()
