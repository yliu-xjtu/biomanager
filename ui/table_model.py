"""论文、专利、软著共用的表格显示和视图排序。"""

import math
import re

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSize, Qt

from core.paper_kind import ENTRY_LABELS, impact_tooltip, paper_entry, publication_type
from core.i18n import label, tr

COLUMNS = ['序号', '标题', '作者', '年份', '期刊或会议', '文件名', '附件解析', '匹配分', 'DOI', '引用键', '标签',
           '本人位次', '通讯作者', '类型', '影响因子']
COL_WIDTHS = [68, 280, 160, 60, 136, 160, 80, 70, 210, 140, 160, 90, 90, 88, 88]
_STATUS = {
    'pending': '等待解析',
    'success': '成功',
    'needs_review': '需审核',
    'needs_ocr': '需OCR',
    'failed': '失败',
}
_DISPLAY, _BACKGROUND = Qt.DisplayRole, Qt.BackgroundRole
_FLAGS = Qt.ItemIsSelectable | Qt.ItemIsEnabled


def format_author_name(author: str) -> str:
    # 保留作者原有姓名顺序。
    return author


def format_authors_for_display(authors_text: str) -> str:
    if not authors_text:
        return ''
    return '; '.join(filter(None, map(str.strip, authors_text.split(';'))))


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def format_confidence(value, source=None) -> str:
    score = _number(value)
    if source in ("pdf", "review", "none") and score == 0:
        return "—"
    return f'{score:.1f}' if score is not None else ''


class RecordTableModel(QAbstractTableModel):
    """_source 保持数据库返回的顺序，_data 始终对应当前视图的行号。"""

    score_column = None  # 证书按整行标色，论文只标识别分数列。
    optional_fields = ("tag_text",)

    def __init__(self, data=None):
        super().__init__()
        self._source = self._data = data or []
        self._sort_column = 0
        self._reverse = False
        self.tag_names = {}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._data)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def _display(self, item, field):
        value = item.get(field)
        if field == "tag_text" and value is None:
            return "；".join(self.tag_names.get(item.get("id"), ()))
        if field == 'software_name' and not value:
            value = item.get('title')
        if field == 'authors':
            return format_authors_for_display(str(value or ''))
        if field == 'parse_status':
            return label(str(_STATUS.get(value, value or '')))
        if field == 'patent_type' and value in ('发明', '实用新型', '外观设计'):
            return label(value)
        if field == 'confidence':
            return format_confidence(value, item.get("source"))
        return str(value) if value is not None else ''

    def data(self, index, role=_DISPLAY):
        # 表格绘制会为同一个单元格反复请求字体、对齐方式等角色。
        if role not in (_DISPLAY, _BACKGROUND, Qt.ToolTipRole) or not index.isValid():
            return None
        row, column = index.row(), index.column()
        if not (0 <= row < len(self._data) and 0 <= column < len(self.fields)):
            return None
        item = self._data[row]
        if column == 0 and item.get("starred"):
            if role == Qt.ToolTipRole:
                return tr("已星标，右键可取消星标", "Starred. Right-click to remove the star.")
            if role == _DISPLAY:
                return f"★ {row + 1}"
        if role == Qt.ToolTipRole:
            value = self._display(item, self.fields[column])
            return value or None
        if role == _DISPLAY:
            return str(row + 1) if column == 0 else self._display(item, self.fields[column])
        if self.score_column is None or column == self.score_column:
            score = _number(item.get('confidence'))
            if self.score_column is not None and format_confidence(score, item.get('source')) == "—":
                return None
            if score is not None and score < 80:
                return Qt.lightGray if score < 50 else Qt.yellow
        return None

    def headerData(self, section, orientation, role=_DISPLAY):
        if orientation != Qt.Horizontal or not 0 <= section < len(self.columns):
            return None
        if role == _DISPLAY:
            return label(self.columns[section])
        if role == Qt.ToolTipRole:
            action = (tr("点击恢复手动顺序", "Click to restore manual order") if section == 0 else
                      tr("点击按此列排序，再次点击切换升降序", "Click to sort. Click again to reverse the order"))
            return action + tr("，右键管理显示列", ". Right-click to choose columns.")
        if role == Qt.SizeHintRole:
            return QSize(self.widths[section], 30)
        return None

    def flags(self, index):
        return _FLAGS if index.isValid() else Qt.NoItemFlags

    def is_manual_order(self):
        return self._sort_column == 0

    def _key(self, item, field):
        if field in ('year', 'confidence'):
            return _number(item.get(field))
        text = self._display(item, field).strip().casefold()
        if field.endswith('_date'):
            # 兼容 2023年9月 和 2023-10-01 等混合写法。
            return tuple(map(int, re.findall(r'\d{1,4}', text))) or None
        if field == 'version' and text:
            return [int(s) if s.isdecimal() else s for s in re.split(r'(\d{1,18})', text)]
        return text or None

    def _ordered(self, items):
        if self.is_manual_order():
            return items
        field = self.fields[self._sort_column]
        # 缺值始终在末尾，同值保留手动顺序。
        present, missing = [], []
        for item in items:
            value = self._key(item, field)
            if value is None:
                missing.append(item)
            else:
                present.append((value, item))
        present.sort(key=lambda pair: pair[0], reverse=self._reverse)
        return [item for _, item in present] + missing

    def sort(self, column, order=Qt.AscendingOrder):
        if not -1 <= column < len(self.fields):
            return
        self._sort_column = max(column, 0)
        self._reverse = order == Qt.DescendingOrder
        ordered = self._ordered(self._source)
        if ordered is self._data or not ordered:
            return
        # 不能用模型重置或只交换行内容，否则会丢失选区或把操作指向另一条记录。
        self.layoutAboutToBeChanged.emit()
        indexes = self.persistentIndexList()
        if indexes:
            positions = {id(item): row for row, item in enumerate(ordered)}
            targets = [self.index(positions[id(self._data[i.row()])], i.column()) for i in indexes]
            self.changePersistentIndexList(indexes, targets)
        self._data = ordered
        self.layoutChanged.emit()

    def update_data(self, data):
        ordered = self._ordered(data)
        self.beginResetModel()
        self._source, self._data = data, ordered
        self.endResetModel()


class PaperTableModel(RecordTableModel):
    columns, widths = COLUMNS, COL_WIDTHS
    fields = ('', 'title', 'authors', 'year', 'venue', 'file_name', 'parse_status', 'confidence',
              'doi', 'bibtex_key', 'tag_text', 'author_rank', 'corresponding', 'publication_type', 'impact_factor')
    optional_fields = ("doi", "bibtex_key", "tag_text", "author_rank", "corresponding")
    score_column = 7

    def __init__(self, data=None):
        super().__init__(data)
        self.authorship = {}
        self.author_style = "original"

    def set_author_style(self, style):
        self.author_style = style
        if self.rowCount():
            col = self.fields.index("authors")
            if self._sort_column == col:
                self.sort(col, Qt.DescendingOrder if self._reverse else Qt.AscendingOrder)
            self.dataChanged.emit(self.index(0, col), self.index(self.rowCount() - 1, col))

    def _display(self, item, field):
        if field == "authors" and self.author_style != "original":
            from core.names import display_authors
            return display_authors(item.get(field) or "", self.author_style)
        if field == "publication_type":
            return label(ENTRY_LABELS[paper_entry(item)])
        if field == "impact_factor":
            if publication_type(paper_entry(item)) == "conference":
                return "—"
            number = _number(item.get(field))
            return str(number) if number is not None and number >= 0 else ""
        if field in ("author_rank", "corresponding"):
            values = self.authorship.get(item.get("id"))
            if values:
                value = values[0 if field == "author_rank" else 1]
                return label(str(value or ""))
        return super()._display(item, field)

    def _key(self, item, field):
        if field in ("author_rank", "impact_factor"):
            return _number(self._display(item, field))
        return super()._key(item, field)

    def data(self, index, role=_DISPLAY):
        if role == Qt.ToolTipRole and 0 <= index.row() < len(self._data):
            if index.column() == self.fields.index("impact_factor"):
                return impact_tooltip(self._data[index.row()])
            if index.column() == self.fields.index("publication_type"):
                return tr("可在右侧详情选择期刊论文或会议论文，保存时同步更新 BibTeX 类型。",
                          "Select journal or conference in Details. Saving updates the BibTeX type.")
        if role == Qt.ToolTipRole and index.column() == 2 and 0 <= index.row() < len(self._data):
            paper = self._data[index.row()]
            rank, contact = self.authorship.get(paper.get("id"), (None, ""))
            if rank or contact:
                return self._display(paper, "authors") + tr(
                    f"\n本人位次  {rank or '未识别'}    通讯作者  {contact or '未核实'}",
                    f"\nMy position  {rank or 'unknown'}    Corresponding author  {label(contact) or 'unverified'}")
        if role == Qt.ToolTipRole and index.column() == self.score_column:
            return tr("在线题录匹配分，不代表 OCR 准确率。破折号表示没有可用的匹配分。",
                      "Online metadata match score. A dash means no score is available. OCR accuracy is separate.")
        if (role in (_DISPLAY, Qt.ToolTipRole) and index.column() == 5
                and 0 <= index.row() < len(self._data)):
            paper = self._data[index.row()]
            if paper.get("file_count", 0) > 1:
                if role == Qt.ToolTipRole:
                    return "\n".join(paper["file_names"])
                return tr(f'{paper["file_count"]} 份 · {paper["file_name"]}',
                          f'{paper["file_count"]} files · {paper["file_name"]}')
        return super().data(index, role)

    def get_paper_at(self, row):
        return self._data[row] if 0 <= row < len(self._data) else None

    def get_selected_papers(self, rows):
        return [self._data[r] for r in rows if 0 <= r < len(self._data)]
