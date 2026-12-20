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

from core.i18n import tr
from db.batch_tags import apply_tags, prepare_tags
from ui.paper_files_dialog import _Busy


class BatchTagsDialog(QDialog):
    def __init__(self, parent, db, tab, records):
        super().__init__(parent)
        self.db = db
        self.project = None
        self.changed_ids, self.backup = set(), None
        self.setWindowTitle(tr("批量标签", "Batch Tags"))
        area = self.screen().availableGeometry()
        self.resize(min(700, area.width() - 36), min(450, area.height() - 72))
        layout = QVBoxLayout(self)
        actions = QHBoxLayout()
        unit = (tr("篇论文", "papers"), tr("项专利", "patents"), tr("项软著", "software copyrights"))[tab]
        actions.addWidget(QLabel(tr(f"已选 {len(records)} {unit}", f"Selected {unit} · {len(records)}")))
        actions.addStretch()
        self.add = QRadioButton(tr("追加标签", "Add tags"))
        self.remove = QRadioButton(tr("移除标签", "Remove tags"))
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
        self.hint.setWordWrap(True)
        self.tags = QListWidget()
        self.tags.setAccessibleName(tr("已有标签及选中记录中的使用数量", "Existing tags and counts in the current selection"))
        self.new_tags = QLineEdit()
        self.new_tags.setPlaceholderText(tr("新标签，多个用分号隔开", "New tags, e.g. one; two"))
        self.new_tags.setClearButtonEnabled(True)
        left.addWidget(self.hint)
        left.addWidget(self.tags, 1)
        left.addWidget(self.new_tags)
        self.scope = QLabel()
        right.addWidget(self.scope)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName(tr("涉及的记录", "Affected records"))
        right.addWidget(self.preview, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        footer.addStretch()
        cancel = QPushButton(tr("取消", "Cancel"))
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        self.save = QPushButton(tr("保存", "Save"))
        self.save.setDefault(True)
        self.save.setEnabled(False)
        footer.addWidget(cancel)
        footer.addWidget(self.save)
        layout.addLayout(footer)
        try:
            self.selection = prepare_tags(db, tab, records)
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(tr(f"无法读取选中的记录。{exc}", f"Could not read selected records. {exc}"))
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
        self.setWindowTitle(tr(f"关联项目成果 · {project.name}", f"Link project outputs · {project.name}"))
        if not hasattr(self, "selection"):
            return
        self.project = project
        self.hint.setText(tr("将追加以下项目标签", "Project tag to add"))
        self.tags.hide()
        self.add.hide()
        self.remove.hide()
        self.new_tags.setReadOnly(True)
        self.new_tags.setClearButtonEnabled(False)
        self.new_tags.setText(project.tag)
        self.save.setText(tr("关联", "Link"))

    def _populate(self):
        remove = self.remove.isChecked()
        self.new_tags.setVisible(not remove)
        self.hint.setText(tr("勾选标签 · 已使用的记录数", "Select tags · Usage") if self.selection.tags else tr("请输入新标签", "Enter new tags"))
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
        self.scope.setText(
            tr(f"将修改 {len(changed)} 条记录", f"Records to update · {len(changed)}")
            if names
            else tr("当前选择", "Current selection")
        )
        self.preview.setPlainText("\n".join(
            f"#{rid}  {row.get('software_name') or row.get('title') or tr('无标题', 'Untitled')}"
            for rid, row in self.selection.records.items() if not names or rid in changed
        ))
        msg = (
            tr("仅移除选中记录上的标签，保留标签本身。", "Remove these tags only from the selected records. ")
            if remove
            else tr("保留其他标签，跳过已有的关联。", "Keep existing tags and skip duplicates. ")
        )
        if names and not changed:
            msg = tr("没有需要修改的记录。", "No changes needed.")
        elif len(changed) > 1:
            msg += tr("保存前自动备份文献库。", "A database backup will be created before saving.")
        self.status.setText(msg)

    def _save(self):
        names, remove = self._names(), self.remove.isChecked()
        if not self.save.isEnabled() or self.changed_ids:
            return
        if getattr(self.parentWidget(), "db", self.db) is not self.db:
            self.status.setText(tr("文献库已切换，请重新选择。", "The library changed. Please select the records again."))
            return
        try:
            self.changed_ids, self.backup = _Busy(self).run(
                tr("正在核对记录并保存标签…", "Checking records and saving tags…"), lambda: apply_tags(
                    self.db, self.selection, names, remove=remove, project=self.project))
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status.setText(tr(f"未保存。{exc}", f"Could not save. {exc}"))
            return
        self.accept()
