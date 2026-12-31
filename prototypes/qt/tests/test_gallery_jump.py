"""Deterministic foreground queue order on generated gallery jumps."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListView

from artarchivist.catalog import connect
from benchmarks.generate_catalog import generate
from prototypes.qt.app import GalleryWindow, ThumbnailWorker
from prototypes.qt.tests.gallery_wait import dispose_window_and_wait, wait_for_initial_generation
from prototypes.qt.tests.thumbnail_fixture import isolate_thumbnail_authority


class GalleryJumpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database = root / 'generated.sqlite3'
        generate(database, 767)
        # The benchmark uses POSIX placeholders. Thumbnail admission needs
        # native absolute paths, including a drive on Windows.
        with connect(database) as db:
            rows = db.execute('SELECT asset_id, current_path FROM assets').fetchall()
            db.executemany('UPDATE assets SET current_path=? WHERE asset_id=?',
                           [(str(root / Path(path).name), asset_id) for asset_id, path in rows])
        isolate_thumbnail_authority(self, database, root)
        # Freeze consumption, leaving the real bounded queue and async page reads intact.
        frozen = patch.object(ThumbnailWorker, 'start', return_value=None)
        frozen.start()
        self.addCleanup(frozen.stop)
        self.window = GalleryWindow(database, enable_thumbnails=True, cache_root=root / 'cache',
                                    private_root=root / 'private', schedule_application_data_root=root / 'schedule')
        self.addCleanup(dispose_window_and_wait, self.window, self.app)
        self.view = self.window.gallery
        self.model = self.window.model
        self.worker = self.window.thumbnails
        self.view.setFixedSize(752, 420)
        self.window.show()
        wait_for_initial_generation(self.window, expected_count=767)
        self.until(lambda: not self.view.visualRect(self.model.index(766)).isEmpty()
                   and self.view.verticalScrollBar().maximum() > 0)

    def until(self, ready):
        loop = QEventLoop()
        timer = QTimer()
        timer.timeout.connect(loop.quit)
        timer.start(10)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        deadline.start(5000)
        while not ready() and deadline.isActive():
            loop.exec()
        self.assertTrue(ready())

    def queued(self):
        return [(asset['asset_id'], edge) for _, asset, edge in self.worker.requests.queue]

    def jump(self, row):
        self.view.scrollTo(self.model.index(row), QListView.ScrollHint.PositionAtCenter)

    def assert_target_first(self, row):
        def ready():
            asset = self.model.loaded_asset_at(row, request_missing=False)
            if asset is None:
                return False
            self.worker.binding(asset)  # Surface invalid fixtures instead of a queue timeout.
            return len(self.queued()) > 1

        self.until(ready)
        visible = self.view.viewport().rect()
        self.assertTrue(visible.intersects(self.view.visualRect(self.model.index(row))))
        target = self.model.loaded_asset_at(row)
        self.assertTrue(target['media_type'].startswith('image/'))
        item = (target['asset_id'], self.window.delegate.cell_size)
        self.assertEqual(self.queued()[0], item)
        self.assertEqual(self.queued().count(item), 1)
        self.assertLessEqual(len(self.queued()), 32)

    def test_explicit_jump_prioritizes_loaded_and_later_page_without_retargeting(self):
        focused = self.view.currentIndex()
        for row in (112, 386, 696):
            with self.subTest(row=row):
                if row == 386:
                    self.assertIsNone(self.model.loaded_asset_at(row, request_missing=False))
                self.jump(row)
                self.assert_target_first(row)
                self.assertEqual(self.view.currentIndex(), focused)

    def test_keyboard_end_prioritizes_focused_artwork(self):
        # Unloaded rows cannot receive keyboard focus.
        self.model.request_page(2)
        self.until(lambda: self.model.loaded_asset_at(766, request_missing=False) is not None)
        self.view.setFocus()
        self.view.setCurrentIndex(self.model.index(0))
        QTest.keyClick(self.view, Qt.Key.Key_End)
        self.assertEqual(self.view.currentIndex().row(), 766)
        self.assert_target_first(766)

    def test_later_jump_supersedes_target_before_paint(self):
        self.jump(112)
        self.jump(386)
        self.assert_target_first(386)
        stale = self.model.loaded_asset_at(112)['asset_id']
        self.assertNotIn(stale, [item[0] for item in self.queued()])
