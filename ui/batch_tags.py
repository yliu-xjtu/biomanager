"""论文、专利及软著的批量标签编辑。"""
import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from db.batch_tags import apply_tags, prepare_tags
from ui.paper_files_dialog import _Busy


class BatchTagsDialog(QDialog):
    def __init__(self, parent, db, tab, records):
        super().__init__(parent)
        self.db = db
        self.project = None
        self.changed_ids, self.backup = set(), None
        self.setWindowTitle("批量标签")
        area = self.screen().availableGeometry()
        self.resize(min(700, area.width() - 36), min(450, area.height() - 72))
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        unit = ("篇论文", "项专利", "项软著")[tab]
        actions.addWidget(QLabel(f"已选 {len(records)} {unit}"))
        actions.addStretch()
        self.add = QRadioButton("追加标签")
        self.remove = QRadioButton("移除标签")
        self.add.setChecked(True)
        actions.addWidget(self.add)
        actions.addWidget(self.remove)
        layout.addLayout(actions)

        columns = QHBoxLayout()
        left, right = QVBoxLayout(), QVBoxLayout()
        columns.addLayout(left, 2)
        columns.addLayout(right, 3)
        layout.addLayout(columns, 1)
        self.hint = QLabel()
        self.tags = QListWidget()
        self.tags.setAccessibleName("已有标签及选中记录中的使用数量")
        self.new_tags = QLineEdit()
        self.new_tags.setPlaceholderText("新标签，多个用分号隔开")
        self.new_tags.setClearButtonEnabled(True)
        left.addWidget(self.hint)
        left.addWidget(self.tags, 1)
        left.addWidget(self.new_tags)
        self.scope = QLabel()
        right.addWidget(self.scope)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("涉及的记录")
        right.addWidget(self.preview, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton("取消")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self.save = QPushButton("保存")
        self.save.setDefault(True)
        self.save.setEnabled(False)
        footer.addWidget(cancel)
        footer.addWidget(self.save)
        layout.addLayout(footer)
        try:
            self.selection = prepare_tags(db, tab, records)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(f"无法读取选中的记录。{exc}")
            self.new_tags.setEnabled(False)
            return
        self.remove.setEnabled(bool(self.selection.members))
        self.new_tags.setFocus()
        self.remove.toggled.connect(self._populate)
        self.new_tags.textChanged.connect(self._preview)
        self.tags.itemChanged.connect(self._preview)
        self.save.clicked.connect(self._save)
        self._populate()

    def link_project(self, project):
        self.setWindowTitle(f"关联项目成果 · {project.name}")
        if not hasattr(self, "selection"):
            return
        self.project = project
        self.hint.setText("将追加以下项目标签")
        self.tags.hide()
        self.add.hide()
        self.remove.hide()
        self.new_tags.setReadOnly(True)
        self.new_tags.setClearButtonEnabled(False)
        self.new_tags.setText(project.tag)
        self.save.setText("关联")

    def _populate(self):
        remove = self.remove.isChecked()
        self.new_tags.setVisible(not remove)
        self.hint.setText("勾选标签 · 已使用的记录数" if self.selection.tags else "请输入新标签")
        with QSignalBlocker(self.tags):
            self.tags.clear()
            for name in self.selection.tags:
                count = len(self.selection.members.get(name, ()))
                if remove and not count:
                    continue
                item = QListWidgetItem(f"{name}    {count} / {len(self.selection.records)}")
                item.setData(Qt.UserRole, name)
                item.setCheckState(Qt.Unchecked)
                item.setToolTip(name)
                self.tags.addItem(item)
        self._preview()

    def _names(self):
        items = (self.tags.item(i) for i in range(self.tags.count()))
        names = {item.data(Qt.UserRole) for item in items if item.checkState() == Qt.Checked}
        if not self.remove.isChecked():
            names.update(t.strip() for t in self.new_tags.text().replace("；", ";").split(";") if t.strip())
        return names

    def _preview(self):
        names, remove = self._names(), self.remove.isChecked()
        changed = self.selection.affected(names, remove)
        self.save.setEnabled(bool(changed))
        self.scope.setText(f"将修改 {len(changed)} 条记录" if names else "当前选择")
        self.preview.setPlainText("\n".join(
            f"#{rid}  {row.get('software_name') or row.get('title') or '无标题'}"
            for rid, row in self.selection.records.items() if not names or rid in changed
        ))
        msg = "仅移除选中记录上的标签，保留标签本身。" if remove else "保留其他标签，跳过已有的关联。"
        if names and not changed:
            msg = "没有需要修改的记录。"
        elif len(changed) > 1:
            msg += "保存前自动备份文献库。"
        self.status.setText(msg)

    def _save(self):
        names, remove = self._names(), self.remove.isChecked()
        if not self.save.isEnabled() or self.changed_ids:
            return
        if getattr(self.parentWidget(), "db", self.db) is not self.db:
            self.status.setText("文献库已切换，请重新选择。")
            return
        try:
            self.changed_ids, self.backup = _Busy(self).run(
                "正在核对记录并保存标签…", lambda: apply_tags(
                    self.db, self.selection, names, remove=remove, project=self.project))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(f"未保存。{exc}")
            return
        self.accept()
