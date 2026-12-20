"""主动核对出版信息，按当前可见选区确定范围。"""
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from core.i18n import tr
from core.doi import valid_doi
from core.publication_update import publisher_link
from ui.library_view import selected_rows


def check_publications(window):
    if window.tab_widget.currentIndex() != 0 or not window.db:
        window.statusBar().showMessage(tr("请在论文列表中检查出版信息。", "Check publication details in the paper list."))
        return
    panel = window.detail_panel
    if not panel._can_review():
        return
    snapshot = window._list_filter
    if not snapshot or not snapshot.is_current(window.db, 0):
        window.refresh_table()
        window.statusBar().showMessage(tr("论文列表已刷新，请重新选择核对范围。", "The paper list was refreshed. Select the review scope again."))
        return
    selected = selected_rows(window.paper_table_view)
    rows = selected or window.paper_model._data
    dirty = panel.current_paper if panel.current_paper and panel._form() != panel._baseline else None
    eligible = [row for row in rows if (not dirty or row["id"] != dirty["id"])
                and valid_doi(row.get("doi")) and str(row.get("title") or "").strip()]
    if not eligible:
        QMessageBox.information(window, tr("检查出版信息", "Check publication details"), tr("没有可检查的论文。请先保存修改，并确认论文有标题和有效 DOI。", "No eligible papers. Save any changes and check for titles and valid DOIs."))
        return
    scope = tr("已选择", "Selected papers") if selected else tr("当前筛选范围内有", "Papers in the current filter")
    skipped = len(rows) - len(eligible)
    prompt = (tr(
        "{0} {1} 篇论文。将向 Crossref 发送 {2} 篇的 DOI，缺少记录或中文原题时按同一 DOI 尝试 OpenAlex，核对年份、卷期和页码。",
        "{0}: {1}. Send {2} DOIs to Crossref to check year, volume, issue and pages. If a record or original Chinese title is missing, try the same DOI on OpenAlex.").format(scope, len(rows), len(eligible)))
    if skipped:
        prompt += tr("\n跳过 {0} 篇有未保存编辑或缺少有效 DOI、标题的论文。", "\nSkipped {0} papers with unsaved edits, missing titles or invalid DOIs.").format(skipped)
    prompt += tr(
        "\n只发送 DOI，首页首发标记在本机检查。不上传标题、笔记或附件。已有值默认保留，PDF 不会被替换。继续吗？",
        "\nOnly DOIs are sent. First-page early publication markers are checked locally. No titles, notes or files are uploaded. Existing values are kept by default. PDFs stay unchanged. Continue?")
    if QMessageBox.question(window, tr("检查出版信息", "Check publication details"), prompt, QMessageBox.Yes | QMessageBox.No,
                            QMessageBox.No) != QMessageBox.Yes:
        return
    if not snapshot.is_current(window.db, 0):
        QMessageBox.warning(window, tr("未联网", "Offline"), tr("文献库已经变化，请重新选择核对范围。", "Library changed. Select the review scope again."))
        return
    panel._review_selected("publication", papers=eligible)


def open_publisher(parent, paper):
    url = publisher_link(paper)
    if not url or not QDesktopServices.openUrl(QUrl.fromEncoded(url.encode("ascii"))):
        QMessageBox.warning(parent, tr("无法打开", "Could not open"), tr("请检查 DOI 和默认浏览器。", "Check the DOI and default browser."))
