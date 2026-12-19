"""列表和详情侧栏共用的记录删除确认。"""
from PySide6.QtWidgets import QMessageBox


def confirm_delete(parent, table, selection):
    """成功后返回状态栏提示，取消或出错时保留选区及表单。"""
    db = parent.db
    window = parent.window()
    busy = getattr(window, "_library_busy", lambda: False)
    if db is None or busy():
        return None
    records = selection()
    if not records:
        QMessageBox.information(parent, "提示", "请先选中要删除的记录")
        return None

    ids = {row["id"] for row in records}
    unit = {"papers": "篇论文", "patents": "项专利", "softwares": "项软著"}[table]
    count = len(records)
    message = f"确定要删除选中的 {count} {unit}吗？"
    for record in records[:3]:
        title = record.get("software_name") or record.get("title") or "无标题"
        title = " ".join(str(title).split()).replace("<", "＜")
        message += f"\n#{record['id']}  {title[:50]}" + ("…" if len(title) > 50 else "")
    if count > 3:
        message += f"\n另有 {count - 3} 条记录"
    message += "\n\n磁盘上的附件会保留。所选记录中未保存的修改会丢失。"
    if count > 1:
        message += "\n删除前会在数据库同目录创建整库备份。"

    def confirm():
        reply = QMessageBox.question(parent, "确认删除", message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if reply != QMessageBox.Yes or busy():
            return False
        if db is not parent.db or ids != {row["id"] for row in selection()}:
            raise ValueError("文献库或所选记录已变更，请重新选择。")
        return True

    try:
        result = db.delete_items(table, records, confirm=confirm)
    except Exception as exc:
        QMessageBox.critical(parent, "未删除记录", str(exc))
        return None
    if result is None:
        return None
    deleted, backup = result
    message = f"已删除 {deleted} {unit}"
    if backup:
        message += f"。整库备份已保存至 {backup}"
    return message
