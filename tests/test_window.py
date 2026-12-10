from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from quick_itch.model import Upload
from quick_itch.updater import DownloadResult
from quick_itch.window import Window


class WindowProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["tests", "-platform", "offscreen"])

    def wait_for(self, predicate):
        deadline = monotonic() + 5
        while not predicate() and monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate())

    def test_extraction_and_finalizing_remain_visible_until_download_finishes(self):
        store = Mock()
        store.setting.return_value = None
        updater = Mock()
        window = Window(store, updater)
        extract, finish = Event(), Event()
        upload = Upload(42, "asset.zip", 100, "hosted", 99)

        def download(account, selections, progress=None, on_stage=None):
            on_stage(1, 1, upload.label, "Extracting", 50, 100)
            if not extract.wait(5):
                raise TimeoutError("Window did not render extraction progress")
            on_stage(1, 1, upload.label, "Cleaning up", 0, None)
            if not finish.wait(5):
                raise TimeoutError("Window did not render cleanup progress")
            return DownloadResult(saved=1)

        updater.download_many.side_effect = download
        try:
            window.start_downloads([(1, upload)])
            self.wait_for(lambda: "Extracting" in window.status.text())
            self.assertIn(upload.label, window.status.text())
            self.assertFalse(window.progress.isHidden())
            self.assertEqual(window.progress.value(), 50)
            self.assertFalse(window.settings.isEnabled())

            extract.set()
            self.wait_for(lambda: "Cleaning up" in window.status.text())
            self.assertEqual((window.progress.minimum(), window.progress.maximum()), (0, 0))
            self.assertFalse(window.progress.isHidden())

            finish.set()
            self.wait_for(lambda: window.settings.isEnabled())
            self.assertTrue(window.progress.isHidden())
            self.assertIn("Saved 1", window.status.text())
        finally:
            extract.set()
            finish.set()
            window.executor.shutdown(wait=True)
            window.close()
