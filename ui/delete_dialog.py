"""列表和详情侧栏共用的记录删除确认。"""
from PySide6.QtWidgets import QMessageBox

from core.i18n import tr


def confirm_delete(parent, table, selection):
    """成功后返回状态栏提示，取消或出错时保留选区及表单。"""
    db = parent.db
    window = parent.window()
    busy = getattr(window, "_library_busy", lambda: False)
    if db is None or busy():
        return None
    records = selection()
    if not records:
        QMessageBox.information(parent, tr("提示", "Notice"), tr("请先选中要删除的记录", "Select records to delete first."))
        return None

    ids = {row["id"] for row in records}
    unit = {"papers": tr("篇论文", "papers"), "patents": tr("项专利", "patents"), "softwares": tr("项软著", "software copyrights")}[table]
    count = len(records)
    message = tr(f"确定要删除选中的 {count} {unit}吗？", f"Delete selected records? Selected {unit} · {count}")
    for record in records[:3]:
        title = record.get("software_name") or record.get("title") or tr("无标题", "Untitled")
        title = " ".join(str(title).split()).replace("<", "＜")
        message += f"\n#{record['id']}  {title[:50]}" + ("…" if len(title) > 50 else "")
    if count > 3:
        message += tr(f"\n另有 {count - 3} 条记录", f"\n…and {count - 3} more")
    message += tr("\n\n磁盘上的附件会保留。所选记录中未保存的修改会丢失。", "\n\nFiles on disk will be kept. Unsaved changes to these records will be lost.")
    if count > 1:
        message += tr("\n删除前会在数据库同目录创建整库备份。", "\nThe app will back up the database in the same folder first.")

    def confirm():
        reply = QMessageBox.question(
            parent, tr("确认删除", "Confirm Deletion"), message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes or busy():
            return False
        if db is not parent.db or ids != {row["id"] for row in selection()}:
            raise ValueError(tr("文献库或所选记录已变更，请重新选择。", "The library or selection changed. Select the records again."))
        return True

    try:
        result = db.delete_items(table, records, confirm=confirm)
    except Exception as exc:
        QMessageBox.critical(parent, tr("未删除记录", "Could Not Delete Records"), str(exc))
        return None
    if result is None:
        return None
    deleted, backup = result
    message = tr(f"已删除 {deleted} {unit}", f"Deleted {unit} · {deleted}")
    if backup:
        message += tr(f"。整库备份已保存至 {backup}", f". Database backup saved to {backup}")
    return message
