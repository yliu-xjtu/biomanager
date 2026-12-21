import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.extractor import set_bibkey_mode
from core.settings import log_path, read_preferences
from db.database import Database
from startup_dialog import StartupDialog, load_last_db_path, save_last_db_path

logger = logging.getLogger(__name__)


def configure_logging():
    # Finder 和打包后的程序可能没有可写的当前目录，也可能没有标准错误输出。
    handlers = [logging.StreamHandler()] if sys.stderr is not None else []
    try:
        file_log = RotatingFileHandler(log_path(), maxBytes=2_000_000, backupCount=2, encoding="utf-8")
        # 常规提取日志可能含论文及证书内容，不写入磁盘。
        file_log.setLevel(logging.WARNING)
        handlers.append(file_log)
    except OSError:
        pass
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=handlers or [logging.NullHandler()], force=True,
    )


def create_app():
    app = QApplication(sys.argv)
    app.setApplicationName("BioManager")
    app.setApplicationDisplayName("BioManager")
    if sys.platform != "darwin":
        app.setStyle("Fusion")
    resources = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
    app.setWindowIcon(QIcon(str(resources / "resources/icons/app.png")))
    set_bibkey_mode(read_preferences().get("bibkey_mode", "medium"))
    return app


def main():
    from core.i18n import tr

    configure_logging()
    app = create_app()
    db = None
    is_new_db = False
    last_path = load_last_db_path()
    if last_path and os.path.isfile(last_path):
        try:
            db = Database(last_path)
        except Exception as exc:
            logger.warning("无法打开上次使用的数据库：%s", exc)

    while db is None:
        dialog = StartupDialog(allow_language=True)
        if dialog.exec() != QDialog.Accepted or not dialog.result_path:
            return 0
        try:
            db = Database(dialog.result_path)
        except Exception as exc:
            QMessageBox.critical(None, tr("错误", "Error"), tr(f"无法打开数据库：\n{exc}", f"Cannot open library\n{exc}"))
            continue
        save_last_db_path(db.db_path)
        is_new_db = dialog.is_new_db

    from ui.main_window import MainWindow
    window = MainWindow(db, db.db_path)
    window.show()
    if is_new_db:
        window._refresh_database()
    logger.info("程序启动成功")
    return app.exec()


def smoke_test(*, english=False):
    """在独立的临时目录验证源代码或发行包，不访问用户文献库和真实偏好。"""
    import fitz

    from core.settings import write_preferences

    with TemporaryDirectory(prefix="BioManager-") as tmp:
        root = Path(tmp)
        os.environ["BIOMANAGER_DATA_DIR"] = str(root / "settings")
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        configure_logging()
        try:
            write_preferences({"dark_mode": english, "language": "en" if english else "zh", "show_ideas": True})
            from core.ideas import IdeaStore
            from ui.main_window import MainWindow

            app = create_app()
            if app.windowIcon().pixmap(32, 32).isNull():
                raise RuntimeError("缺少应用图标")
            if getattr(sys, "frozen", False):
                from core.local_ocr import find_tessdata, test_engine

                if not test_engine(find_tessdata("")):
                    raise RuntimeError("内置 OCR 识别测试失败")
            pdf = root / "样本 1.pdf"
            with fitz.open() as doc:
                doc.new_page().insert_text((30, 50), "BioManager")
                doc.save(str(pdf))
            with fitz.open(str(pdf)) as doc:
                if "BioManager" not in doc[0].get_text():
                    raise RuntimeError("无法读取 PDF")
            db = Database(str(root / "测试文献库.db"))
            save_last_db_path(db.db_path)
            if load_last_db_path() != db.db_path:
                raise RuntimeError("无法保存数据库路径")
            db.upsert_paper(title="测试文献")
            window = MainWindow(db, db.db_path)
            window.show()
            app.processEvents()
            window.paper_table_view.selectRow(0)
            if window.tab_widget.tabText(0) != ("Papers" if english else "论文"):
                raise RuntimeError("未加载保存的界面语言")
            if window.detail_panel.title_edit.text() != "测试文献" or not window.isVisible():
                raise RuntimeError("无法显示文献详情")
            window.ideas_page.note.setPlainText("测试想法")
            if not window.close() or [item.note for item in IdeaStore(db=db).entries.values()] != ["测试想法"]:
                raise RuntimeError("研究想法未随文献库保存")
            return 0
        except Exception:
            logger.exception("启动自检失败")
            return 1
        finally:
            logging.shutdown()


if __name__ == "__main__":
    sys.exit(smoke_test(english="--english" in sys.argv) if "--smoke-test" in sys.argv else main())
