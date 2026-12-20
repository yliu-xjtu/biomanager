"""日历和周报仅使用合成的台账快照。"""
import unittest
from dataclasses import replace
from datetime import date

from core.project_agenda import calendar_bytes, weekly_report
from db.projects import Project, Task


class ProjectAgendaTests(unittest.TestCase):
    def setUp(self):
        self.projects = [Project(id="p", name="项目甲", number="内部编号", folder="/内部目录",
                                 notes="内部记录", tag="内部标签"),
                         Project(id="q", name="已归档", archived=True)]
        self.task = Task(id="t", project_id="p", title="提交报告", due="2026-12-31",
                         owner="王老师", notes="内部备注")

    def test_week_scope_completion_and_seven_day_boundaries(self):
        tasks = [
            replace(self.task, title="周一完成", completed="2026-12-28"),
            replace(self.task, title="今天完成", completed="2027-01-01"),
            replace(self.task, title="上周日完成", completed="2026-12-27"),
            replace(self.task, title="明天完成", completed="2027-01-02"),
            self.task,
            replace(self.task, title="末日到期", due="2027-01-07"),
            replace(self.task, title="今天到期", due="2027-01-01", owner=""),
            replace(self.task, title="范围之外", due="2027-01-08"),
            replace(self.task, title="另行安排", due=""),
            replace(self.task, title="其他项目", project_id="other"),
            replace(self.task, title="旧项目", project_id="q"),
        ]
        report = weekly_report(self.projects, tasks, date(2027, 1, 1))
        for text in ("本周已完成 · 2 项", "周一完成", "今天完成", "已逾期 · 1 项",
                     "2026-12-31  【项目甲】提交报告（负责人 王老师）", "待指定",
                     "2027-01-01 至 2027-01-07） · 2 项", "未设截止日期的待办 · 1 项"):
            self.assertIn(text, report)
        self.assertLess(report.index("今天到期"), report.index("末日到期"))
        for text in ("内部", "其他项目", "旧项目", "另行安排", "范围之外", "上周日完成", "明天完成"):
            self.assertNotIn(text, report)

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
