"""批量专利核对弹窗的离线交互与写入边界。"""
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog

from ui.patent_batch import PatentBatchDialog

MODEL = {"use_llm": True, "api_url": "https://model.invalid:8443/chat", "api_key": "test-secret"}


class PatentBatchDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.db = object()
        self.rows = [{"id": 12, "title": "样例设备"}, {"id": 7, "title": "样例系统"}]
        one = SimpleNamespace(record=self.rows[0], changes={"inventors": "陈甲;林清"}, reason="证书一致",
                              needs_inventors=False)
        two = SimpleNamespace(record=self.rows[1], changes={}, reason="姓名读数不同", needs_inventors=True)
        self.batch = SimpleNamespace(cancelled=False, items=(one, two), ready=(one,))
        self.prepare = self.mock_call("core.patent_batch.prepare_patents", return_value=self.batch)
        self.apply = self.mock_call("core.patent_batch.apply_patents", return_value=(1, "sample-backup.db"))
        self.settings = self.mock_call("ui.patent_batch.load_settings", return_value=MODEL.copy())
        for target in ("requests.sessions.Session.request", "PySide6.QtWidgets.QMessageBox.question"):
            probe = self.mock_call(target, side_effect=AssertionError("unexpected network or confirmation"))
            self.addCleanup(probe.assert_not_called)

    def mock_call(self, name, **effects):
        mocked = patch(name, **effects)
        self.addCleanup(mocked.stop)
        return mocked.start()

    def open_dialog(self):
        self.dialog = PatentBatchDialog(None, self.db, self.rows)
        self.addCleanup(self.dialog.deleteLater)
        self.dialog.show()
        self.app.processEvents()
        return self.dialog

    def finish(self):
        self.assertTrue(self.dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(self.dialog.worker)

    def test_offline_default_preview_and_single_batch_apply(self):
        dialog = self.open_dialog()
        self.assertFalse(dialog.model.isChecked())
        self.prepare.assert_not_called()
        dialog.start_button.click()
        self.finish()
        self.assertIsNone(self.prepare.call_args.kwargs["model_settings"])
        self.apply.assert_not_called()
        self.assertEqual(dialog.updated_ids, set())
        self.assertTrue(dialog.review_button.isEnabled())
        dialog.table.setCurrentCell(0, 0)
        self.assertIn("陈甲;林清", dialog.preview.toPlainText())
        self.assertFalse(dialog.review_button.isEnabled())
        dialog.apply_button.click()
        dialog.apply_button.click()
        dialog.reject()  # 写入阶段关闭不能中断事务或丢失返回结果
        self.assertTrue(dialog.isVisible())
        self.finish()
        self.apply.assert_called_once_with(self.db, self.batch)
        self.assertEqual(dialog.updated_ids, {12})
        self.assertIn("sample-backup.db", dialog.summary.text())
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.review_button.click()
        self.assertEqual(dialog.review_id, 7)
        self.assertEqual(dialog.result(), QDialog.Accepted)

    def test_service_is_opt_in_and_bound_to_displayed_host(self):
        dialog = self.open_dialog()
        self.assertIn("model.invalid:8443", dialog.notice.text())
        self.assertIn("300", dialog.notice.text())
        self.assertNotIn(MODEL["api_key"], dialog.notice.text())
        dialog.model.setChecked(True)
        self.settings.return_value["api_url"] = "https://another.invalid/"
        dialog.start_button.click()
        self.finish()
        self.assertEqual(self.prepare.call_args.kwargs["model_settings"]["api_url"], MODEL["api_url"])
        dialog.review_button.click()
        self.assertEqual(dialog.review_id, 7)
        self.apply.assert_not_called()

    def test_cancellation_before_worker_returns_discards_results(self):
        self.settings.return_value = {}
        dialog = self.open_dialog()
        self.assertFalse(dialog.model.isEnabled())
        entered, released = threading.Event(), threading.Event()
        observed = []

        def prepare(db, records, *, model_settings, cancelled, progress):
            progress(1, len(records))
            entered.set()
            released.wait(3)
            observed.append(cancelled())
            return self.batch

        self.prepare.side_effect = prepare
        dialog.start_button.click()
        try:
            self.assertTrue(entered.wait(2))
            self.app.processEvents()
            self.assertEqual(dialog.progress.value(), 1)
            dialog.cancel_button.click()
        finally:
            released.set()
            self.finish()
        self.assertEqual(observed, [True])
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.updated_ids)
        self.apply.assert_not_called()

    def test_write_failure_drops_stale_proposals_and_resets_model_consent(self):
        dialog = self.open_dialog()
        dialog.model.setChecked(True)
        dialog.start_button.click()
        self.finish()
        self.apply.side_effect = ValueError("专利已变更，请重新核对。")
        dialog.apply_button.click()
        self.finish()
        self.assertIn("已变更", dialog.summary.text())
        self.assertFalse(dialog.updated_ids)
        self.assertFalse(dialog.model.isChecked())
        self.assertFalse(dialog.apply_button.isEnabled())
        self.assertFalse(dialog.review_button.isEnabled())
        self.assertTrue(dialog.start_button.isEnabled())
