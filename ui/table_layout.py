"""记住每类列表的表头布局。仅保存列标识和尺寸，不保存排序、记录或选择。"""
import logging

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QMenu

from core.settings import read_preferences, write_preferences


class TableLayout(QObject):
    def __init__(self, table, tab):
        super().__init__(table)
        self._key = ("table_layout_paper", "table_layout_patent", "table_layout_software")[tab]
        self._fields = [field or "number" for field in table.model().fields]
        self._header = h = table.horizontalHeader()
        h.setMinimumSectionSize(32)
        h.setMaximumSectionSize(2400)
        self._resizing = self._applying = False
        self._timer = QTimer(self, singleShot=True, interval=400)
        self._timer.timeout.connect(self.flush)

        # 隐藏列的 sectionSize 为 0。绑定信号前读出实际初始宽度，以便恢复默认。
        hidden = [key for i, key in enumerate(self._fields) if h.isSectionHidden(i)]
        widths = {}
        for i, key in enumerate(self._fields):
            if key in hidden:
                h.showSection(i)
            widths[key] = h.sectionSize(i)
        order = self._fields.copy()
        paper_fields = ["publication_type", "impact_factor"]
        if tab == 0:
            # 逻辑列号保持稳定，显示时将新列放在刊名旁。
            order = [k for k in order if k not in paper_fields]
            pos = order.index("venue") + 1
            order[pos:pos] = paper_fields
        self._default = {"order": order, "hidden": hidden, "widths": widths}
        saved = read_preferences().get(self._key)
        # 兼容没有署名列或没有类型、影响因子列的历史布局。
        if (tab == 0 and isinstance(saved, dict) and isinstance(saved.get("order"), list)
                and isinstance(saved.get("hidden"), list) and isinstance(saved.get("widths"), dict)
                and "venue" in saved["order"]):
            order = saved["order"].copy()
            extra = [k for k in paper_fields if k not in order]
            pos = order.index("venue") + 1
            order[pos:pos] = extra
            optional = [k for k in ("author_rank", "corresponding") if k not in order]
            saved = {"order": order + optional, "hidden": saved["hidden"] + optional,
                     "widths": {**saved["widths"], **{key: widths[key] for key in extra + optional}}}
        self._apply(saved if self._valid(saved) else self._default)
        self._saved = self._state()
        h.setSectionsMovable(True)
        h.setContextMenuPolicy(Qt.CustomContextMenu)
        h.customContextMenuRequested.connect(self._show_menu)
        h.viewport().installEventFilter(self)
        h.sectionResized.connect(self._resized)
        h.sectionMoved.connect(self._moved)

    def _valid(self, state):
        if not isinstance(state, dict):
            return False
        order, hidden, widths = (state.get(k) for k in ("order", "hidden", "widths"))
        return (isinstance(order, list) and len(order) == len(self._fields)
                and order[:2] == self._fields[:2] and all(key in order for key in self._fields)
                and isinstance(hidden, list) and len(hidden) <= len(order) - 2
                and all(key in self._fields[2:] for key in hidden)
                and isinstance(widths, dict) and widths.keys() == set(self._fields)
                and all(type(w) is int and 32 <= w <= 2400 for w in widths.values()))

    def _state(self):
        h = self._header
        return {
            "order": [self._fields[h.logicalIndex(i)] for i in range(len(self._fields))],
            "hidden": [key for i, key in enumerate(self._fields) if h.isSectionHidden(i)],
            "widths": self._widths.copy(),
        }

    def _apply(self, state):
        self._applying = True
        try:
            h = self._header
            self._widths = state["widths"].copy()
            for visual, key in enumerate(state["order"]):
                i = self._fields.index(key)
                h.moveSection(h.visualIndex(i), visual)
                h.showSection(i)
                h.resizeSection(i, self._widths[key])
                h.setSectionHidden(i, key in state["hidden"])
        finally:
            self._applying = False

    def eventFilter(self, obj, event):
        # 样式切换或程序调整列宽不会替用户改写偏好。双击分隔线自适应也属于手动调整。
        if event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            self._resizing = event.button() == Qt.LeftButton
        elif event.type() in (QEvent.MouseButtonRelease, QEvent.UngrabMouse, QEvent.Hide):
            self._resizing = False
        return False

    def _resized(self, i, old, size):
        if self._resizing and not self._applying and size > 0:
            self._widths[self._fields[i]] = size
            self._timer.start()

    def _moved(self, logical, old, new):
        if self._applying:
            return
        if min(old, new) < 2:
            self._applying = True
            try:
                self._header.moveSection(new, old)
            finally:
                self._applying = False
            return
        self._timer.start()

    def _toggle(self, i, visible):
        self._header.setSectionHidden(i, not visible)
        self._timer.start()

    def show_authorship(self):
        for key in ("author_rank", "corresponding"):
            i = self._fields.index(key)
            self._toggle(i, True)
            previous = "authors" if key == "author_rank" else "author_rank"
            start = self._header.visualIndex(self._fields.index(previous))
            old = self._header.visualIndex(i)
            self._header.moveSection(old, start + int(old > start))

    def _reset(self):
        self._apply(self._default)
        self._timer.start()

    def _menu(self):
        h = self._header
        menu = QMenu(h)
        for visual in range(len(self._fields)):
            i = h.logicalIndex(visual)
            action = menu.addAction(h.model().headerData(i, Qt.Horizontal))
            action.setCheckable(True)
            action.setChecked(not h.isSectionHidden(i))
            action.setEnabled(i >= 2)
            action.triggered.connect(lambda checked, col=i: self._toggle(col, checked))
        menu.addSeparator()
        from core.i18n import tr
        menu.addAction(tr("恢复默认列布局", "Reset column layout"), self._reset)
        return menu

    def _show_menu(self, pos):
        menu = self._menu()
        try:
            menu.exec(self._header.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def flush(self):
        self._timer.stop()
        state = self._state()
        if state != self._saved:
            try:
                write_preferences({self._key: state})
            except (OSError, ValueError):
                logging.getLogger(__name__).warning("无法保存列表列布局，本次调整仅在当前窗口生效")
            else:
                self._saved = state
