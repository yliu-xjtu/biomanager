"""日历仅使用合成的台账快照。"""
import unittest
from dataclasses import replace
from datetime import date

from core.project_agenda import calendar_bytes
from db.projects import Project, Task


class ProjectAgendaTests(unittest.TestCase):
    def setUp(self):
        self.projects = [Project(id="p", name="项目甲", number="内部编号", folder="/内部目录",
                                 notes="内部记录", tag="内部标签"),
                         Project(id="q", name="已归档", archived=True)]
        self.task = Task(id="t", project_id="p", title="提交报告", due="2026-12-31",
                         owner="王老师", notes="内部备注")

    def test_calendar_rejects_dates_without_a_representable_end(self):
        with self.assertRaisesRegex(ValueError, "截止日期过晚"):
            calendar_bytes(self.projects, [replace(self.task, due=date.max.isoformat())])

    def test_calendar_excludes_undated_completed_and_out_of_scope(self):
        excluded = [replace(self.task, due=""), replace(self.task, completed="2026-12-31"),
                    replace(self.task, project_id="q"), replace(self.task, project_id="other")]
        with self.assertRaisesRegex(ValueError, "未完成任务"):
            calendar_bytes(self.projects, excluded)
        leap = replace(self.task, id="leap", due="2024-02-29")
        text = calendar_bytes(self.projects, [self.task, leap, *excluded]).decode()
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertEqual(text.count("TRANSP:TRANSPARENT"), 2)
        self.assertRegex(text, r"DTSTAMP:\d{8}T\d{6}Z\r\n")
        self.assertIn("DTSTART;VALUE=DATE:20240229\r\nDTEND;VALUE=DATE:20240301", text)
        self.assertIn("DTSTART;VALUE=DATE:20261231\r\nDTEND;VALUE=DATE:20270101", text)
        self.assertIn("SUMMARY:【项目甲】提交报告", text)
        self.assertIn("DESCRIPTION:负责人 王老师", text)
        self.assertNotIn("内部", text)
        ids = [line for line in text.splitlines() if line.startswith("UID:")]
        self.assertEqual(len(set(ids)), 2)
        changed = replace(self.task, title="新标题", due="2027-01-02")
        self.assertIn(ids[1], calendar_bytes(self.projects, [changed]).decode())

    def test_folded_utf8_text_and_embedded_line_breaks(self):
        name = "中文🗓️" * 25
        title = "支撑材料,第一批;A\\B\r\nBEGIN:VALARM"
        task = replace(self.task, title=title, owner="甲\n乙")
        data = calendar_bytes([replace(self.projects[0], name=name)], [task])
        self.assertIn(b"\r\n ", data)
        for line in data.split(b"\r\n"):
            self.assertLessEqual(len(line), 75)
            self.assertNotIn("\n", line.decode("utf-8"))
            self.assertNotIn(b"\r", line)
        text = data.decode().replace("\r\n ", "")
        self.assertIn(f"SUMMARY:【{name}】" + r"支撑材料\,第一批\;A\\B\nBEGIN:VALARM", text)
        self.assertIn(r"DESCRIPTION:负责人 甲\n乙", text)
        self.assertNotIn("\r\nBEGIN:VALARM", text)
