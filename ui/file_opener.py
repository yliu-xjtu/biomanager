"""使用系统默认程序打开本地附件或其所在目录。"""
import os

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from core.i18n import tr


def open_local_path(parent, path, *, containing_folder=False):
    if not path:
        QMessageBox.warning(
            parent,
            tr("无法打开", "Cannot Open"),
            tr(
                "此条目尚未关联本机可用的文件。跨系统迁移后，请到“文件 → 文献库维护 → 文献库检查”重新定位附件。",
                "No local file is linked. Relink the attachment under File → Library Maintenance → Check Library.",
            ),
        )
        return

    target = os.path.abspath(path)
    if containing_folder:
        target = os.path.dirname(target)
        if not os.path.isdir(target):
            QMessageBox.warning(parent, tr("无法打开", "Cannot Open"), tr(f"文件夹不存在：\n{target}", f"Folder not found\n{target}"))
            return
    elif not os.path.isfile(target):
        QMessageBox.warning(parent, tr("无法打开", "Cannot Open"), tr(f"文件不存在：\n{target}", f"File not found\n{target}"))
        return

    if not QDesktopServices.openUrl(QUrl.fromLocalFile(target)):
        QMessageBox.warning(
            parent,
            tr("无法打开", "Cannot Open"),
            tr(
                f"系统无法打开以下路径，请检查默认打开程序：\n{target}",
                f"Check the default app for this file. The system could not open\n{target}",
            ),
        )
