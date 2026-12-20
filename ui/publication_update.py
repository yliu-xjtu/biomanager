"""主动核对出版信息，按当前可见选区确定范围。"""
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from core.doi import valid_doi
from core.publication_update import publisher_link
from ui.library_view import selected_rows


def check_publications(window):
    if window.tab_widget.currentIndex() != 0 or not window.db:
        window.statusBar().showMessage("请在论文列表中检查出版信息。")
        return
    panel = window.detail_panel
    if not panel._can_review():
        return
    snapshot = window._list_filter
    if not snapshot or not snapshot.is_current(window.db, 0):
        window.refresh_table()
        window.statusBar().showMessage("论文列表已刷新，请重新选择核对范围。")
        return
    selected = selected_rows(window.paper_table_view)
    rows = selected or window.paper_model._data
    dirty = panel.current_paper if panel.current_paper and panel._form() != panel._baseline else None
    eligible = [row for row in rows if (not dirty or row["id"] != dirty["id"])
                and valid_doi(row.get("doi")) and str(row.get("title") or "").strip()]
    if not eligible:
        QMessageBox.information(window, "检查出版信息", "没有可检查的论文。请先保存修改，并确认论文有标题和有效 DOI。")
        return
    scope = "已选择" if selected else "当前筛选范围内有"
    skipped = len(rows) - len(eligible)
    prompt = (f"{scope} {len(rows)} 篇论文。将向 Crossref 发送 {len(eligible)} 篇的 DOI，"
              "缺少记录或中文原题时按同一 DOI 尝试 OpenAlex，核对年份、卷期和页码。")
    if skipped:
        prompt += f"\n跳过 {skipped} 篇有未保存编辑或缺少有效 DOI、标题的论文。"
    prompt += "\n只发送 DOI，首页首发标记在本机检查。不上传标题、笔记或附件。已有值默认保留，PDF 不会被替换。继续吗？"
    if QMessageBox.question(window, "检查出版信息", prompt, QMessageBox.Yes | QMessageBox.No,
                            QMessageBox.No) != QMessageBox.Yes:
        return
    if not snapshot.is_current(window.db, 0):
        QMessageBox.warning(window, "未联网", "文献库已经变化，请重新选择核对范围。")
        return
    panel._review_selected("publication", papers=eligible)


def open_publisher(parent, paper):
    url = publisher_link(paper)
    if not url or not QDesktopServices.openUrl(QUrl.fromEncoded(url.encode("ascii"))):
        QMessageBox.warning(parent, "无法打开", "请检查 DOI 和默认浏览器。")
