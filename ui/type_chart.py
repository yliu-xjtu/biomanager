"""使用 Qt 的字体回退绘制类型分布，避免依赖特定系统字体路径。"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QWidget

from core.i18n import tr


class TypeChart(QWidget):
    colors = ("#2585D9", "#429B66", "#E88B21")

    def __init__(self, counts, parent=None):
        super().__init__(parent)
        self.counts = tuple(counts)
        self.total = sum(counts)
        self.categories = (tr("论文", "Papers"), tr("专利", "Patents"), tr("软著", "Software copyrights"))
        self.setAccessibleName(tr("科研成果类型分布", "Research outputs by type"))
        self.setAccessibleDescription(tr("，", ", ").join(self.legend()))

    def legend(self):
        return [
            f"{name}   {count}   ({count / self.total:.1%})" if self.total else f"{name}   0"
            for name, count in zip(self.categories, self.counts)
        ]

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.Antialiasing)
            title_font = self.font()
            title_font.setBold(True)
            painter.setFont(title_font)
            painter.setPen(self.palette().windowText().color())
            painter.drawText(0, 0, self.width(), 48, Qt.AlignCenter, self.accessibleName())
            painter.setFont(self.font())
            if not self.total:
                painter.drawText(self.rect(), Qt.AlignCenter, tr("暂无记录", "No records"))
                return

            # 标签单独排在饼图右侧，占比很小的类别也不会挤在一起。
            labels = self.legend()
            legend_width = max(self.fontMetrics().horizontalAdvance(s) for s in labels) + 32
            diameter = min(self.height() - 72, self.width() - legend_width - 90)
            left = (self.width() - diameter - legend_width - 44) / 2
            center_y = (self.height() + 36) / 2
            pie = QRectF(left, center_y - diameter / 2, diameter, diameter)
            painter.setPen(Qt.NoPen)
            cumulative = start = 0
            for count, color in zip(self.counts, self.colors):
                cumulative += count
                end = round(360 * 16 * cumulative / self.total)
                painter.setBrush(QColor(color))
                painter.drawPie(pie, 90 * 16 + start, end - start)
                start = end

            x = pie.right() + 44
            for i, (text, color) in enumerate(zip(labels, self.colors)):
                y = center_y + (i - 1) * 40
                painter.fillRect(QRectF(x, y - 7, 14, 14), QColor(color))
                painter.setPen(self.palette().windowText().color())
                painter.drawText(QRectF(x + 24, y - 17, legend_width, 34),
                                 Qt.AlignVCenter | Qt.AlignLeft, text)
