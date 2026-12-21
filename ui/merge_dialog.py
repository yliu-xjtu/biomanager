"""两条历史论文的字段比较及确认。"""
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import label, tr
from core.merge import FIELDS, apply_merge, merged_fields


def _display(value):
    if value is None or not str(value).strip():
        return "—"
    return str(value)


def _names(links, key):
    return "\n".join(item[1] for item in getattr(links, key))


class MergeDialog(QDialog):
    def __init__(self, db, comparison, parent=None, *, editor_warning=""):
        super().__init__(parent)
        self.db = db
        self.comparison = comparison
        self.editor_warning = editor_warning
        self.backup_path = None
        self.selectors = {}
        self.rows = []
        self.setWindowTitle(tr("核对重复论文", "Review Duplicate Papers"))
        area = self.screen().availableGeometry()
        self.resize(min(970, area.width() - 32), min(710, area.height() - 64))
        pair = comparison.pair
        a, b = pair.left, pair.right
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        head = QHBoxLayout()
        head.addWidget(QLabel(tr("保留记录", "Keep record")))
        self.keeper = QComboBox()
        for paper in (a, b):
            self.keeper.addItem(f"#{paper['id']}", paper["id"])
        head.addWidget(self.keeper)
        head.addStretch()
        reasons = QLabel(tr("匹配依据  ", "Matched by  ") + " · ".join(map(label, pair.reasons)))
        reasons.setWordWrap(True)
        head.addWidget(reasons)
        layout.addLayout(head)
        self.blocked = pair.doi_conflict or comparison.funding_conflict
        if pair.doi_conflict:
            instruction = tr(
                "两条 DOI 不同，已禁止合并。请在论文详情中核实 DOI，保存更正后重新检查。",
                "The DOIs differ. Verify and save the correct DOIs in paper details before merging.",
            )
            self.keeper.setEnabled(False)
        elif comparison.funding_conflict:
            instruction = tr("两条记录的资助号或位次不同。请对照正式版，在论文列表右键“编辑资助号”，统一后再合并。",
                             "Funding or order differs. Check the final paper, then use Edit funding in the paper list before merging.")
            self.keeper.setEnabled(False)
        else:
            instruction = tr(
                "空缺字段自动补齐。不同值默认采用保留记录，也可逐项选择。点击行可查看完整内容。",
                "Missing values are filled automatically. Choose which value to keep for each difference. Click a row to see full details.",
            )
        hint = QLabel(instruction)
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(
            [
                tr("字段", "Field"),
                tr(f"记录 #{a['id']}", f"Record #{a['id']}"),
                tr(f"记录 #{b['id']}", f"Record #{b['id']}"),
                tr("合并方式", "Merge rule"),
            ]
        )
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setDefaultSectionSize(38)
        name_width = max(self.fontMetrics().horizontalAdvance(label(name)) for name in FIELDS.values())
        self.table.setColumnWidth(0, max(102, name_width + 24))
        self.table.setColumnWidth(3, max(142, self.fontMetrics().horizontalAdvance(tr("跟随保留记录", "Kept record")) + 68))
        for col in (1, 2):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        layout.addWidget(self.table, 3)

        for key, name in FIELDS.items():
            if key != "title" and _display(a[key]) == _display(b[key]) == "—":
                continue
            self._row(key, label(name), a[key], b[key])
        if comparison.funding_conflict:
            left, right = comparison.left_links.funding, comparison.right_links.funding
            none = tr("已确认无编号", "Confirmed none")
            self._row("funding", tr("资助号", "Grant numbers"),
                      "；".join(left.numbers) or none, "；".join(right.numbers) or none)
        for key, name in (("tags", tr("标签", "Tags")), ("files", tr("附件路径", "File paths"))):
            self._row(key, name, _names(comparison.left_links, key), _names(comparison.right_links, key))
        self._row("notes", tr("笔记", "Notes"), a["notes"], b["notes"])
        self._row("source", tr("来源", "Source"), a["source"], b["source"])
        self._row("confidence", tr("置信度", "Confidence"), a["confidence"], b["confidence"])

        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMinimumHeight(94)
        self.preview.setAccessibleName(tr("所选字段的完整内容及合并预览", "Complete field values and merge preview"))
        layout.addWidget(self.preview, 1)

        footer = QHBoxLayout()
        count = len(comparison.files)
        summary = QLabel(
            tr(
                f"共 {count} 个附件、{len(comparison.tags)} 个标签。合并前自动备份，保留原文件。",
                f"Files {count} · Tags {len(comparison.tags)}. The app backs up the database and keeps original files.",
            )
        )
        summary.setWordWrap(True)
        footer.addWidget(summary)
        footer.addStretch()
        close = QPushButton(tr("返回", "Back"))
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.merge_button = QPushButton(tr("合并…", "Merge…"))
        self.merge_button.setEnabled(not self.blocked)
        self.merge_button.setAutoDefault(False)
        self.merge_button.clicked.connect(self._submit)
        footer.addWidget(self.merge_button)
        layout.addLayout(footer)
        self.table.currentCellChanged.connect(self._preview)
        self.keeper.currentIndexChanged.connect(self._update)
        self.table.setCurrentCell(0, 0)
        self._update()

    def _row(self, key, name, left, right):
        row = len(self.rows)
        self.rows.append((key, name, _display(left), _display(right)))
        self.table.insertRow(row)
        for col, value in enumerate((name, _display(left), _display(right))):
            self.table.setItem(row, col, QTableWidgetItem(" ".join(value.splitlines())))

        if self.blocked:
            action = tr("仅核对", "Review only")
            if key == "doi" and self.comparison.pair.doi_conflict:
                action = tr("DOI 冲突", "DOI conflict")
            if key == "funding":
                action = tr("资助号冲突", "Funding conflict")
        elif key in ("tags", "files", "notes"):
            action = tr("合并去重", "Combine unique")
        elif key in self.comparison.conflicts:
            source = QComboBox()
            source.setAccessibleName(tr(f"{name}的来源", f"Source of {name}"))
            source.addItem(tr("跟随保留记录", "Kept record"), None)
            for paper in (self.comparison.pair.left, self.comparison.pair.right):
                source.addItem(tr(f"记录 #{paper['id']}", f"Record #{paper['id']}"), paper["id"])
            self.selectors[key] = source
            source.currentIndexChanged.connect(lambda _, r=row: self._select(r))
            self.table.setCellWidget(row, 3, source)
            return
        elif key in ("source", "confidence"):
            action = tr("跟随保留记录", "Kept record")
        elif _display(left) == _display(right):
            action = tr("一致", "Identical")
        elif key == "doi" and left and right:
            action = tr("DOI 等价", "Equivalent DOI")
        else:
            action = tr("采用非空值", "Use filled value")
        self.table.setItem(row, 3, QTableWidgetItem(action))

    def _select(self, row):
        self.table.setCurrentCell(row, 0)
        self._update()

    def _choices(self):
        return {key: box.currentData() for key, box in self.selectors.items()
                if box.currentData() is not None}

    def _update(self):
        if not self.blocked:
            result = self._result()
            for row, (key, _, left, right) in enumerate(self.rows):
                for col, value in ((1, left), (2, right)):
                    item = self.table.item(row, col)
                    font = item.font()
                    font.setBold(left != right and value == _display(result[key]) and value != "—")
                    item.setFont(font)
            self.merge_button.setText(tr(f"合并至 #{self.keeper.currentData()}…", f"Merge into #{self.keeper.currentData()}…"))
        self._preview()

    def _result(self):
        keep_id = self.keeper.currentData()
        pair = self.comparison.pair
        keep = pair.left if pair.left["id"] == keep_id else pair.right
        return {
            **merged_fields(self.comparison, keep_id, self._choices()),
            "tags": _names(self.comparison, "tags"), "files": _names(self.comparison, "files"),
            "source": keep["source"], "confidence": keep["confidence"],
        }

    def _preview(self):
        row = self.table.currentRow()
        if row < 0:
            return
        key, name, a, b = self.rows[row]
        pair = self.comparison.pair
        lines = [f"#{pair.left['id']}  {name}    {a}", f"#{pair.right['id']}  {name}    {b}"]
        if not self.blocked:
            lines.append(tr("合并后    ", "After merge    ") + _display(self._result()[key]))
        self.preview.setPlainText("\n\n".join(lines))

    def _submit(self):
        keep = self.keeper.currentData()
        pair = self.comparison.pair
        other = pair.right["id"] if keep == pair.left["id"] else pair.left["id"]
        reply = QMessageBox.question(
            self, tr("确认合并论文", "Confirm Merge"),
            tr(
                f"保留记录 #{keep}，将记录 #{other} 的标签、附件和笔记并入后删除该条目。"
                "\n有差异的字段将采用表中选定的值。未选用的值可从备份找回。"
                f"\n{self.editor_warning}\n确认这两条记录是同一篇论文吗？",
                f"Keep #{keep}, transfer the tags, files and notes from #{other}, then delete #{other}."
                "\nThe selected values will be kept. Other values can be recovered from the backup."
                f"\n{self.editor_warning}\nAre these records for the same paper?",
            ),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            self.backup_path = apply_merge(self.db, self.comparison, keep, self._choices())
        except Exception as exc:
            QMessageBox.warning(self, tr("未合并论文", "Merge Failed"), str(exc))
            return
        self.accept()
