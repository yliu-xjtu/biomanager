"""三个成果列表共用的视图操作，不会修改库内记录。"""
from PySide6.QtCore import QItemSelection, QItemSelectionModel, QSignalBlocker

EMPTY_FILTER = ("", None, None, None)
_GROUPS = (
    ("待核对", "已核实", "期刊论文", "会议论文", "类型待确认", "第一作者", "通讯作者", "缺作者", "缺 DOI", "多份附件"),
    ("待核对", "缺发明人", "缺专利号"),
    ("缺登记号", "缺著作权人"),
)
_MISSING = {"缺作者": "authors", "缺 DOI": "doi", "缺发明人": "inventors", "缺专利号": "patent_number",
            "缺登记号": "registration_number", "缺著作权人": "copyright_holder", "未关联附件": "file_path"}


def statuses(tab):
    return ("已星标", *_GROUPS[tab], "未标标签", "未关联附件", "年份未填")


def matching(source, filters):
    rows = source.matching(*filters[:3])
    status = filters[3]
    if status == "已星标":
        return [row for row in rows if row.get("starred")]
    if status in ("期刊论文", "会议论文", "类型待确认"):
        from core.paper_kind import paper_entry
        entry = {"期刊论文": "article", "会议论文": "inproceedings", "类型待确认": ""}[status]
        return [row for row in rows if paper_entry(row) == entry]
    if status in ("第一作者", "通讯作者"):
        index, value = (0, 1) if status == "第一作者" else (1, "是")
        return [row for row in rows if source.authorship.get(row["id"], (None, ""))[index] == value]
    if status == "待核对":
        ids = source.review_reasons()
        return [row for row in rows if row["id"] in ids]
    if status == "已核实":
        source.review_reasons()
        return [row for row in rows if row["id"] in source.reviewed]
    if status == "未标标签":
        return [row for row in rows if not source.tag_names.get(row["id"])]
    if status == "多份附件":
        return [row for row in rows if row.get("file_count", 0) > 1]
    if status == "年份未填":
        missing = {r["id"] for r, year in zip(source.items, source.years) if not year}
        return [row for row in rows if row["id"] in missing]
    if status in _MISSING:
        return [row for row in rows if not str(row.get(_MISSING[status]) or "").strip()]
    return rows


def selected_rows(table):
    """导出和批量操作均按当前表格顺序，不使用点击顺序。"""
    items = table.model()._data
    return [items[i] for i in sorted(index.row() for index in table.selectionModel().selectedRows())]


def update_table(table, items, *, keep_selection):
    """刷新后只恢复仍然可见的同一批 ID，避免误选原位置上的其他记录。"""
    model, selection = table.model(), table.selectionModel()
    ids = {r["id"] for r in selected_rows(table)} if keep_selection else set()
    current = table.currentIndex()
    current_id = model._data[current.row()]["id"] if current.isValid() and ids else None
    model.update_data(items)
    if not ids:
        return
    chosen = QItemSelection()
    for i, item in enumerate(model._data):
        if item["id"] not in ids:
            continue
        first = model.index(i, 0)
        chosen.select(first, model.index(i, model.columnCount() - 1))
        if item["id"] == current_id:
            # 同一记录已有编辑面板，不能因为行号变化而重载表单、抹掉草稿。
            with QSignalBlocker(selection):
                selection.setCurrentIndex(first, QItemSelectionModel.NoUpdate)
    if not chosen.isEmpty():
        selection.select(chosen, QItemSelectionModel.ClearAndSelect)
