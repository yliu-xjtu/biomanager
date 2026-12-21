"""用项目和任务快照生成截止日历。仅输出名称、任务、负责人及日期。"""
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5


def calendar_entries(projects, tasks):
    """预览与导出共用同一范围和顺序，包含已逾期的待办。"""
    names = {p.id: p.name for p in projects if not p.archived}
    dated = ((names[t.project_id], t) for t in tasks if t.project_id in names and t.due and not t.completed)
    return sorted(dated, key=lambda entry: entry[1].due)


def _escape(text):
    # 先处理原有反斜杠，换行只作为 TEXT 中的转义字符，不能形成新属性。
    value = "\n".join(text.splitlines())
    value = "".join(c for c in value if c in "\t\n" or (c >= " " and c != "\x7f"))
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")


def _fold(line):
    # RFC 5545 的 75 字节上限包含续行开头的空格，不能切开 UTF-8 字符。
    part = bytearray()
    for char in line:
        data = char.encode("utf-8")
        if len(part) + len(data) > 75:
            yield bytes(part)
            part = bytearray(b" ")
        part.extend(data)
    yield bytes(part)


def calendar_bytes(projects, tasks) -> bytes:
    """每个有截止日期的未完成任务生成一个全天事件，不占用会议时段。"""
    dated = calendar_entries(projects, tasks)
    if not dated:
        raise ValueError("没有设置截止日期的未完成任务可导出。")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//BioManager//Project Deadlines//ZH"]
    for name, task in dated:
        due = date.fromisoformat(task.due)
        if due == date.max:
            raise ValueError("截止日期过晚，无法生成次日结束的日历事件。")
        uid = uuid5(NAMESPACE_URL, f"urn:biomanager:task:{task.id}")
        lines.extend([
            "BEGIN:VEVENT", f"UID:{uid}@biomanager.local", f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{due.isoformat().replace('-', '')}",
            f"DTEND;VALUE=DATE:{(due + timedelta(days=1)).isoformat().replace('-', '')}",
            "TRANSP:TRANSPARENT", f"SUMMARY:【{_escape(name)}】{_escape(task.title)}",
        ])
        if task.owner:
            lines.append(f"DESCRIPTION:负责人 {_escape(task.owner)}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return b"\r\n".join(part for line in lines for part in _fold(line)) + b"\r\n"
