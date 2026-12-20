"""仅用测试服务替身检查研究想法分析的文本边界及异步取消。"""
import json
import os
import unittest
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool, QTimer
from PySide6.QtWidgets import QApplication, QLabel

from core.model_review import LIMIT
from core.settings import write_preferences
from ui.idea_analysis import IdeaAnalysisDialog, analyse_idea

CONFIG = {"use_llm": True, "api_url": "https://model.invalid/endpoint?test=hidden", "api_key": "sample-key",
              "llm_model": "demo"}
SUGGESTION = {"hypothesis": "分组会影响均值", "novelty": "核对分组文献", "validation": "随机分组比较误差",
                  "risk": "控制样本偏差"}


class IdeaAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=tmp))
        self.enterContext(patch("core.proxy.get_proxies", return_value={}))
        self.post = self.enterContext(patch("requests.post"))
        self.post.return_value.status_code = 200
        self.reply(SUGGESTION)

    def reply(self, data):
        self.post.return_value.json.return_value = {"choices": [{"message": {"content": json.dumps(data)}}]}

    def dialog(self, note="私有文字"):
        dialog = IdeaAnalysisDialog(None, "标题", note, "已有分析")
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        return dialog

    def wait(self):
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()

    def test_local_analysis_copy_save_and_cancel_without_model(self):
        d = self.dialog()
        self.assertFalse(d.send.isVisible())
        self.assertEqual(d.result_edit.toPlainText(), "已有分析")
        with patch.object(QApplication, "clipboard") as clipboard:
            d.copy.click()
            clipboard.return_value.setText.assert_called_once_with("已有分析")
        d.close()

        def edit():
            dialog = QApplication.activeModalWidget()
            dialog.result_edit.setPlainText("手写的新想法")
            dialog.save.click()

        QTimer.singleShot(0, edit)
        self.assertEqual(analyse_idea(None, "", "讨论", ""), "手写的新想法")
        QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
        self.assertIsNone(analyse_idea(None, "标题", "设想", "旧分析"))
        self.post.assert_not_called()

    def test_only_reviewed_text_sent_once_and_replacement_can_be_undone(self):
        write_preferences(CONFIG)
        d = self.dialog()
        self.assertIn("model.invalid", d.findChild(QLabel).text())
        self.assertNotIn("hidden", d.findChild(QLabel).text())
        self.assertEqual(d.preview.toPlainText(), "标题\n\n私有文字")
        d.preview.setPlainText("可发的摘要")
        self.post.assert_not_called()
        d.send.click()
        d.send.click()
        self.assertFalse(d.save.isEnabled())
        self.assertTrue(d.result_edit.isReadOnly())
        self.wait()
        self.post.assert_called_once()
        options = self.post.call_args.kwargs
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(options["json"]["messages"][1:], [{"role": "user", "content": "可发的摘要"}])
        self.assertEqual(options["json"]["model"], "demo")
        self.assertTrue(d.save.isEnabled())
        self.assertFalse(d.result_edit.isReadOnly())
        for value in SUGGESTION.values():
            self.assertIn(value, d.result_edit.toPlainText())
        d.result_edit.undo()
        self.assertEqual(d.result_edit.toPlainText(), "已有分析")

    def test_no_silent_truncation_or_empty_submission(self):
        write_preferences(CONFIG)
        d = self.dialog("x" * LIMIT)
        self.assertFalse(d.send.isEnabled())
        d.preview.setPlainText(" ")
        self.assertFalse(d.send.isEnabled())
        d.preview.setPlainText("y" * LIMIT)
        self.assertTrue(d.send.isEnabled())
        self.post.assert_not_called()

    def test_failed_or_incomplete_output_keeps_current_draft_and_hides_credentials(self):
        write_preferences(CONFIG)
        d = self.dialog()
        d.result_edit.setPlainText("未保存分析")
        for data in ({}, {"risk": "无"}, dict(SUGGESTION, risk=CONFIG["api_key"]), None):
            self.reply(data)
            if data is None:
                self.post.side_effect = TimeoutError(CONFIG["api_key"])
            d.send.click()
            self.wait()
            self.assertTrue(d.send.isEnabled())
            self.assertNotIn(CONFIG["api_key"], d.status.text())
            self.assertEqual(d.result_edit.toPlainText(), "未保存分析")

    def test_late_result_ignored_after_cancel(self):
        write_preferences(CONFIG)
        d = self.dialog()
        started = Event()
        paused = Event()

        def delayed(*args, **kwargs):
            started.set()
            paused.wait(2)
            return self.post.return_value

        self.post.side_effect = delayed
        d.send.click()
        self.assertTrue(started.wait(2))
        d.reject()
        paused.set()
        self.wait()
        self.assertEqual(d.result_edit.toPlainText(), "已有分析")
        self.post.assert_called_once()

    def test_cancel_before_worker_starts_sends_nothing(self):
        write_preferences(CONFIG)
        d = self.dialog()
        with patch("ui.idea_analysis.QThreadPool") as pool:
            d.send.click()
            run = pool.globalInstance.return_value.start.call_args.args[0]
            d.reject()
            run()
        self.post.assert_not_called()
