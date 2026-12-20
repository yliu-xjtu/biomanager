"""使用系统默认程序打开本地附件或其所在目录。"""
import os

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox


def open_local_path(parent, path, *, containing_folder=False):
    if not path:
        QMessageBox.warning(parent, "无法打开", "此条目尚未关联本机可用的文件。跨系统迁移后，请到“文件 → 文献库维护 → 文献库检查”重新定位附件。")
        return

    target = os.path.abspath(path)
    if containing_folder:
        target = os.path.dirname(target)
        if not os.path.isdir(target):
            QMessageBox.warning(parent, "无法打开", f"文件夹不存在：\n{target}")
            return
    elif not os.path.isfile(target):
        QMessageBox.warning(parent, "无法打开", f"文件不存在：\n{target}")
        return

    if not QDesktopServices.openUrl(QUrl.fromLocalFile(target)):
        QMessageBox.warning(parent, "无法打开", f"系统无法打开以下路径，请检查默认打开程序：\n{target}")
