"""Deterministic foreground queue order on generated gallery jumps."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QEvent, QEventLoop, QTimer, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QListView

from artarchivist.catalog import connect
from benchmarks.generate_catalog import generate
from prototypes.qt.app import GalleryWindow, ThumbnailWorker
from prototypes.qt.tests.gallery_wait import (
    dispose_window_and_wait, wait_for_detail, wait_for_generation_after, wait_for_initial_generation,
    wait_for_review_write,
)
from prototypes.qt.tests.thumbnail_fixture import isolate_thumbnail_authority


class GalleryJumpFixture(unittest.TestCase):
    count = 767

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        database = root / 'generated.sqlite3'
        generate(database, self.count)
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
        wait_for_initial_generation(self.window, expected_count=self.count)
        self.wait_for_layout()

    def wait_for_layout(self):
        last = self.model.rowCount() - 1
        self.until(lambda: not self.view.visualRect(self.model.index(last)).isEmpty()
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


class GalleryJumpTests(GalleryJumpFixture):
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


class FilteredKeyboardJumpTests(GalleryJumpFixture):
    # Each of the four generated media types has 767 rows.
    count = 3068

    def setUp(self):
        super().setUp()
        self.apply_type('image/png')
        self.view.setFocus()
        self.until(self.view.hasFocus)
        self.view.setCurrentIndex(self.model.index(0))
        self.assert_selected(0)
        self.assertIsNone(self.model.loaded_asset_at(766, request_missing=False))

    def apply_type(self, mime):
        generation = self.model._generation
        box = self.window.type_box
        box.setCurrentIndex(box.findData(mime))
        self.window.apply_filters_button.click()
        wait_for_generation_after(self.window, generation, expected_count=767)
        self.assertEqual(self.model.loaded_asset_at(0)['media_type'], mime)
        self.wait_for_layout()

    def assert_selected(self, row):
        self.assertEqual(self.view.currentIndex().row(), row)
        self.assertEqual([index.row() for index in self.view.selectedIndexes()], [row])

    def test_one_end_selects_last_filtered_asset_and_prioritizes_it(self):
        QTest.keyClick(self.view, Qt.Key.Key_End)
        self.until(lambda: self.view.currentIndex().row() == 766)
        self.assert_selected(766)
        target = self.model.loaded_asset_at(766, request_missing=False)
        self.assertEqual(target['media_type'], 'image/png')
        # PNGs occupy every fourth generated UUID, starting with zero.
        self.assertEqual(target['asset_id'], '00000000-0000-0000-0000-000000003064')
        wait_for_detail(self.window, target['asset_id'])
        self.until(lambda: target['asset_id'] in [item[0] for item in self.queued()])
        self.assert_target_first(766)

    def hold_end_reply(self):
        # Hold just the GUI delivery of a successful, real destination read.
        client = self.window.catalog_client
        submit = client.submit
        held = []

        def defer(category, operation, args=(), **kwargs):
            if operation == 'page' and args[-1] == 766 // self.model.page_size:
                callback = kwargs['callback']
                kwargs['callback'] = lambda reply: held.append((callback, reply))
            return submit(category, operation, args, **kwargs)

        with patch.object(client, 'submit', side_effect=defer):
            QTest.keyClick(self.view, Qt.Key.Key_End)
            self.until(lambda: bool(held))
        self.assert_selected(0)
        (callback, reply), = held
        self.assertEqual(reply.status, 'ok')
        return lambda status='ok': callback(replace(reply, status=status))

    def review_record(self, asset_id):
        with connect(self.window.database) as db:
            return tuple(db.execute('SELECT workflow_state, revision FROM assets WHERE asset_id=?',
                                    (asset_id,)).fetchone())

    def assert_jump_notice(self):
        message = self.view.accessibleDescription()
        self.assertIn('Escape', message)
        self.assertTrue(self.window.boundary_status.isVisible())
        self.assertEqual(self.window.boundary_status.text(), message)
        return message

    def test_pending_end_blocks_shift_review_and_enter_until_destination_arrives(self):
        first = self.model.loaded_asset_at(0)
        wait_for_detail(self.window, first['asset_id'])
        original = self.review_record(first['asset_id'])
        deliver = self.hold_end_reply()
        self.assert_jump_notice()
        # Include the separate modifier press a real shifted digit sends.
        QTest.keyPress(self.view, Qt.Key.Key_Shift)
        self.app.sendEvent(self.view, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_3, Qt.KeyboardModifier.ShiftModifier, '3'))
        QTest.keyRelease(self.view, Qt.Key.Key_Shift)
        QTest.keyClick(self.view, Qt.Key.Key_Enter)
        self.assertFalse(self.window._mutation_pending)
        self.assertIsNone(self.window.inspect_dialog)
        self.assert_selected(0)
        self.assert_jump_notice()
        deliver()
        self.assert_selected(766)
        wait_for_detail(self.window, '00000000-0000-0000-0000-000000003064')
        self.assertTrue(self.view.hasFocus())
        name = self.view.currentIndex().data(Qt.ItemDataRole.AccessibleTextRole)
        target = self.model.loaded_asset_at(766)
        self.assertIn(Path(target['current_path']).name, name)
        self.assertIn(f"state {target['workflow_state']}", name)
        self.assertEqual(self.view.accessibleDescription(), '')
        self.assertFalse(self.window.boundary_status.isVisible())
        self.assertEqual(self.review_record(first['asset_id']), original)

    def test_escape_while_loading_keeps_selection_after_late_page_delivery(self):
        deliver = self.hold_end_reply()
        QTest.keyClick(self.view, Qt.Key.Key_3)
        self.assertFalse(self.window._mutation_pending)
        self.assert_jump_notice()
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        self.assertEqual(self.view.accessibleDescription(), '')
        self.assertFalse(self.window.boundary_status.isVisible())
        deliver()
        self.assert_selected(0)
        self.assertTrue(self.view.hasFocus())

    def test_failed_end_blocks_old_target_until_escape_then_allows_review(self):
        first = self.model.loaded_asset_at(0)
        wait_for_detail(self.window, first['asset_id'])
        original = self.review_record(first['asset_id'])
        deliver = self.hold_end_reply()
        pending = self.assert_jump_notice()
        deliver('error')
        self.assertNotEqual(self.assert_jump_notice(), pending)
        QTest.keyClick(self.view, Qt.Key.Key_End)
        self.assertNotEqual(self.assert_jump_notice(), pending)
        QTest.keyClick(self.view, Qt.Key.Key_Return)
        QTest.keyClick(self.view, Qt.Key.Key_3)
        self.assertIsNone(self.window.inspect_dialog)
        self.assertFalse(self.window._mutation_pending)
        self.assert_jump_notice()
        self.assertEqual(self.review_record(first['asset_id']), original)
        QTest.keyClick(self.view, Qt.Key.Key_Escape)
        self.assertEqual(self.view.accessibleDescription(), '')
        self.assertFalse(self.window.boundary_status.isVisible())
        self.assert_selected(0)
        self.assertTrue(self.view.hasFocus())
        generation = self.model._generation
        QTest.keyClick(self.view, Qt.Key.Key_3)
        wait_for_review_write(self.window, row=0, asset_id=first['asset_id'],
                              previous_generation=generation, state='reviewed')
        self.assertEqual(self.review_record(first['asset_id']), ('reviewed', original[1] + 1))

    def test_repeated_end_cannot_fall_back_from_a_cached_disabled_last_row(self):
        # The query marks overflow rows unavailable even after the page loads.
        self.model.request_page(766 // self.model.page_size)
        self.until(lambda: self.model.loaded_asset_at(766, request_missing=False) is not None)
        self.model.loaded_asset_at(766).update(overflow=True, targetable=False)
        for _ in range(2):
            QTest.keyClick(self.view, Qt.Key.Key_End)
            self.assert_selected(0)
            self.assert_jump_notice()
        QTest.keyClick(self.view, Qt.Key.Key_3)
        self.assertFalse(self.window._mutation_pending)
        self.assert_jump_notice()

    def test_home_loads_first_page_after_eviction(self):
        QTest.keyClick(self.view, Qt.Key.Key_End)
        self.until(lambda: self.view.currentIndex().row() == 766)
        self.model._cache.pop(0, None)
        QTest.keyClick(self.view, Qt.Key.Key_Home)
        self.until(lambda: self.view.currentIndex().row() == 0)
        self.assert_selected(0)
        wait_for_detail(self.window, '00000000-0000-0000-0000-000000000000')

    def test_discarded_end_does_not_reactivate_on_later_page_read(self):
        deliver = self.hold_end_reply()
        deliver('superseded')
        self.model.request_page(766 // self.model.page_size)
        self.until(lambda: self.model.loaded_asset_at(766, request_missing=False) is not None)
        self.assert_selected(0)

    def test_focus_round_trip_cancels_end(self):
        deliver = self.hold_end_reply()
        self.window.search_box.setFocus()
        self.assertTrue(self.window.search_box.hasFocus())
        self.assertEqual(self.view.accessibleDescription(), '')
        self.assertFalse(self.window.boundary_status.isVisible())
        self.view.setFocus()
        deliver()
        self.assert_selected(0)

    def test_new_end_supersedes_an_older_selection_restore(self):
        with patch.object(self.model, 'request_rank') as rank:
            self.window._restore_asset_selection(self.model.loaded_asset_at(1)['asset_id'])
        ranked = rank.call_args.args[1]
        deliver = self.hold_end_reply()
        ranked(1, None)
        self.assert_selected(0)
        deliver()
        self.assert_selected(766)

    def test_keypad_end_reaches_unloaded_destination(self):
        QTest.keyClick(self.view, Qt.Key.Key_End, Qt.KeyboardModifier.KeypadModifier)
        self.until(lambda: self.model.loaded_asset_at(766, request_missing=False) is not None)
        self.assert_selected(766)

    def test_home_at_first_row_supersedes_pending_end(self):
        deliver = self.hold_end_reply()
        QTest.keyClick(self.view, Qt.Key.Key_Home)
        deliver()
        self.assertIsNotNone(self.model.loaded_asset_at(766, request_missing=False))
        self.assert_selected(0)

    def test_mouse_selection_supersedes_pending_end(self):
        deliver = self.hold_end_reply()
        point = self.view.visualRect(self.model.index(1)).center()
        self.assertTrue(self.view.viewport().rect().contains(point))
        QTest.mouseClick(self.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assert_selected(1)
        deliver()
        self.assertIsNotNone(self.model.loaded_asset_at(766, request_missing=False))
        self.assert_selected(1)

    def test_old_end_cannot_select_same_rank_in_new_filter(self):
        deliver = self.hold_end_reply()
        self.apply_type('image/jpeg')
        self.view.setCurrentIndex(self.model.index(0))
        deliver()
        self.assertIsNone(self.model.loaded_asset_at(766, request_missing=False))
        self.model.request_page(766 // self.model.page_size)
        self.until(lambda: self.model.loaded_asset_at(766, request_missing=False) is not None)
        self.assertEqual(self.model.loaded_asset_at(766)['media_type'], 'image/jpeg')
        self.assert_selected(0)
