import os

from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from core.settings import load_last_db_path as load_last_db_path
from core.settings import save_last_db_path as save_last_db_path

DEFAULT_DB_NAME = 'literature.db'


class StartupDialog(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("欢迎使用 PDF 文献管理器")
        self.setFixedSize(400, 200)
        self.result_path = None
        self.is_new_db = False  # True=新建数据库, False=打开已有
        
        layout = QVBoxLayout()
        layout.setSpacing(15)
        
        title = QLabel("请选择操作：")
        title.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(title)
        
        btn_layout = QVBoxLayout()
        btn_layout.setSpacing(10)
        
        self.btn_open_db = QPushButton("📂 打开已有的数据库文件")
        self.btn_open_db.setMinimumHeight(40)
        self.btn_open_db.clicked.connect(self._open_existing_db)
        btn_layout.addWidget(self.btn_open_db)
        
        self.btn_new_db = QPushButton("📁 选择文件夹（自动创建数据库）")
        self.btn_new_db.setMinimumHeight(40)
        self.btn_new_db.clicked.connect(self._create_new_db)
        btn_layout.addWidget(self.btn_new_db)
        
        layout.addLayout(btn_layout)
        layout.addStretch()
        
        self.setLayout(layout)
    
    def _open_existing_db(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "选择数据库文件",
            os.path.expanduser('~'),
            "SQLite Database (*.db);;All Files (*)"
        )
        if path:
            self.result_path = path
            self.is_new_db = False
            self.accept()
    
    def _create_new_db(self):
        directory = QFileDialog.getExistingDirectory(
            self,
            "选择文献文件夹",
            os.path.expanduser('~')
        )
        if not directory:
            return

        db_path = os.path.join(directory, DEFAULT_DB_NAME)
        if os.path.exists(db_path) and not confirm_open_existing(self, db_path):
            return
        self.result_path = db_path
        self.is_new_db = not os.path.exists(db_path)
        self.accept()


def confirm_open_existing(parent, path):
    """新建入口只允许打开已有库或取消，重建由独立菜单负责。"""
    return QMessageBox.question(
        parent, "数据库已存在",
        f"该文件夹已包含数据库：\n{path}\n\n是否打开已有数据库？取消可返回选择其他文件夹。",
        QMessageBox.Open | QMessageBox.Cancel, QMessageBox.Cancel,
    ) == QMessageBox.Open
