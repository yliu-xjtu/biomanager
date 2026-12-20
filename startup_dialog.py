import os

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from core.i18n import language, set_language, tr
from core.settings import write_preferences, load_last_db_path as load_last_db_path
from core.settings import save_last_db_path as save_last_db_path

DEFAULT_DB_NAME = 'literature.db'


class StartupDialog(QDialog):
    def __init__(self, *, allow_language=False):
        super().__init__()
        self.setMinimumWidth(400)
        self.result_path = None
        self.is_new_db = False  # True=新建数据库, False=打开已有
        
        layout = QVBoxLayout()
        layout.setSpacing(15)
        
        if allow_language:
            self.locale_box = QComboBox()
            self.locale_box.addItem("简体中文", "zh")
            self.locale_box.addItem("English", "en")
            self.locale_box.setAccessibleName("界面语言 / Language")
            self.locale_box.setCurrentIndex(self.locale_box.findData(language()))
            self.locale_box.activated.connect(self._language_changed)
            layout.addWidget(self.locale_box)
        self.title = QLabel()
        self.title.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(self.title)
        
        btn_layout = QVBoxLayout()
        btn_layout.setSpacing(10)
        
        self.btn_open_db = QPushButton()
        self.btn_open_db.setMinimumHeight(40)
        self.btn_open_db.clicked.connect(self._open_existing_db)
        btn_layout.addWidget(self.btn_open_db)
        
        self.btn_new_db = QPushButton()
        self.btn_new_db.setMinimumHeight(40)
        self.btn_new_db.clicked.connect(self._create_new_db)
        btn_layout.addWidget(self.btn_new_db)
        
        layout.addLayout(btn_layout)
        layout.addStretch()
        
        self.setLayout(layout)
        self._translate()

    def _language_changed(self):
        code = self.locale_box.currentData()
        if code == language():
            return
        try:
            write_preferences({"language": code})
        except (OSError, ValueError) as exc:
            self.locale_box.setCurrentIndex(self.locale_box.findData(language()))
            QMessageBox.warning(self, tr("设置未保存", "Settings not saved"), str(exc))
            return
        set_language(code)
        self._translate()

    def _translate(self):
        self.setWindowTitle(tr("欢迎使用 PDF 文献管理器", "Welcome to BioManager"))
        self.title.setText(tr("请选择操作：", "Choose a library"))
        self.btn_open_db.setText(tr("📂 打开已有的数据库文件", "Open an existing library"))
        self.btn_new_db.setText(tr("📁 选择文件夹（自动创建数据库）", "Choose a folder to create a library"))
    
    def _open_existing_db(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            tr("选择数据库文件", "Choose a database file"),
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
            tr("选择文献文件夹", "Choose a library folder"),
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
        parent, tr("数据库已存在", "Library already exists"),
        tr(f"该文件夹已包含数据库：\n{path}\n\n是否打开已有数据库？取消可返回选择其他文件夹。",
           f"This folder already has a database.\n{path}\n\nOpen it? Cancel to choose another folder."),
        QMessageBox.Open | QMessageBox.Cancel, QMessageBox.Cancel,
    ) == QMessageBox.Open
