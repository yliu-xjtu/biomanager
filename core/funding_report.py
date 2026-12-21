"""按完整编号匹配。候选可以查到，但只有登记清单中的编号参与统计。"""
from collections import defaultdict

from core.achievement_export import report_snapshot, write_achievements
from core.i18n import tr
from db.funding import funding_records, number_key


def project_names(projects):
    names = defaultdict(list)
    for p in projects:
        if p.number:
            names[number_key(p.number)].append(p.name)
    return names


def resolve_query(text, projects):
    key = number_key(text)
    if not key:
        return ""
    for project in projects:
        if number_key(project.number) == key:
            return project.number
    matches = {p.number for p in projects if p.number and key in (number_key(p.name), number_key(p.short_name))}
    return matches.pop() if len(matches) == 1 else text.strip()


def report_date(record, by_application):
    return record.application_year if record.kind == "patent" and by_application else record.year


def candidates(record):
    return tuple(dict.fromkeys(h.number for e in record.evidence if e.pending for h in e.hits))


def select_records(records, query="", kind="", year="", state="", by_application=False, order="position"):
    key = number_key(query)
    result = []
    for record in records:
        if kind and record.kind != kind:
            continue
        if state == "pending" and not record.pending:
            continue
        if state == "missing" and record.mode:
            continue
        if state == "registered" and (not record.numbers or key and not record.position(key)):
            continue
        if year and (report_date(record, by_application) or "?") != year:
            continue
        if key and not record.position(key) and key not in map(number_key, candidates(record)):
            continue
        result.append(record)

    def priority(r):
        date = -int(report_date(r, by_application) or 0)
        position = r.position(key) if key and r.kind == "paper" else 0
        rank = position or 10**9
        candidate = not r.position(key) if key else False
        return (candidate, *((date, rank) if order == "year" else (rank, date)), r.kind, r.title, r.id)

    return sorted(result, key=priority)


def position_label(record, query):
    position = record.position(query)
    return f"{position}/{len(record.numbers)}" if position and record.kind == "paper" else ""


def registered(records, query):
    return [r for r in records if r.numbers and (not query or r.position(query))]


def export_funding(db, path, rows, query, projects, by_application):
    # 导出前复核已显示的编号，避免将旧位次与另一条成果的新题录拼在一起。
    details = report_snapshot(db)
    current = {(r.kind, r.id): r for r in funding_records(db)}
    names = project_names(projects).get(number_key(query), [])
    groups = {0: [], 1: []}
    for r in registered(rows, query):
        tab = int(r.kind == "patent")
        item = details[tab].get(r.id)
        if not item or current.get((r.kind, r.id)) != r:
            raise ValueError(tr("成果已修改，请刷新后再导出。", "Records changed. Refresh before exporting."))
        groups[tab].append(dict(
            item, query_number=query, project_name=names[0] if len(names) == 1 else "",
            funding_numbers="；".join(r.numbers), funding_position=position_label(r, query),
            funding_source={"pdf": "PDF", "manual": "人工核实", "single": "专利登记", "legacy": "历史专利"}[r.mode],
            needs_review="是" if r.pending else "",
        ))
    write_achievements(path, {k: v for k, v in groups.items() if v}, by_application=by_application)
