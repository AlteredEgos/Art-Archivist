"""Generated UI/worker outcomes; associations stay mocked and originals read-only."""
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, Qt, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from artarchivist import catalog, external_actions as api
from artarchivist.sources import add_source, scan_sources
from prototypes.qt.app import GalleryWindow, main
from prototypes.qt.external_actions import ExternalActionWorker
from prototypes.qt.tests.gallery_wait import (
    dispose_window_and_wait, wait_for_asset_at, wait_for_generation_after,
    wait_for_initial_generation, wait_for_rank, wait_for_selected_asset,
    wait_for_startup_validation,
)


def _observed_external_probe(entered, *args):
    """Spawn-picklable test marker; all validation/dispatch uses the real helper."""
    entered.set()
    api._external_helper(*args)


def _lose_requested_reply(*args):
    """Run the real check and inert handler, dropping only its final acknowledgement."""
    channel = args[-1]

    class Channel:
        def send(self, value):
            if value.get("status") != "requested":
                channel.send(value)

        def __getattr__(self, name):
            return getattr(channel, name)

    api._external_helper(*args[:-1], Channel())


class ExternalActionUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # UI expectations use the same canonical paths stored by the catalog.
        self.root = Path(self.temp.name).resolve(strict=True)
        self.db = self.root / "generated.sqlite3"
        catalog.initialize(self.db)
        self.files = []
        self.ids = []
        for name in ("alpha $(`literal`) ; ' café %.png", "beta.png"):
            path = self.root / name
            path.write_bytes(b"\x89PNG\r\n\x1a\nfictional" + name.encode())
            self.files.append(path)
            self.ids.append(catalog.index_file(self.db, path))
        self.log = self.root / "readonly-receipt.json"
        self.stub = self.root / "trusted_stub.py"
        self.stub.write_text(
            "import json, sys\nfrom pathlib import Path\n"
            "receipt = Path(sys.argv[1])\n"
            "stage = receipt.with_suffix('.partial')\n"
            "stage.write_text(json.dumps(sys.argv[2:]))\n"
            "stage.replace(receipt)\n")
        self.command = api.CommandSpec(sys.executable, (str(self.stub), str(self.log), "fixed $(`literal`)"))
        self.settings = api.ExternalSettings(self.command, self.command)
        self.window = GalleryWindow(self.db, external_settings=self.settings,
                                    external_settings_path=self.root / "local-settings.json")
        self.window.show()
        self.app.processEvents()
        wait_for_startup_validation(self.window)
        wait_for_initial_generation(self.window, expected_count=2)
        self.select(0)
        self.before = self.snapshot()

    def tearDown(self):
        if self.window.external_worker is not None:
            self.window.cancel_external_action()
            self.wait(lambda: self.window.external_worker is None)
        dispose_window_and_wait(self.window, self.app)
        self.temp.cleanup()

    def wait(self, predicate, timeout=8):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(predicate(), "bounded Qt work did not finish")
        self.app.processEvents()

    def select(self, number):
        row = wait_for_rank(self.window, self.ids[number])
        wait_for_asset_at(self.window, row, self.ids[number])
        index = self.window.model.index(row)
        self.window.gallery.selectionModel().setCurrentIndex(index, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        wait_for_selected_asset(self.window, self.ids[number], row=row)

    def snapshot(self):
        with catalog.connect(self.db) as db:
            rows = list(db.iterdump())
        return rows, [(p.read_bytes(), p.stat().st_mtime_ns) for p in self.files]

    def test_keyboard_literal_file_folder_and_captured_identity_under_filter_config_drift(self):
        button = self.window.open_external_button
        button.setFocus()
        self.app.processEvents()
        self.assertIs(self.app.focusWidget(), button)
        QTest.keyClick(button, Qt.Key.Key_Space)
        worker = self.window.external_worker
        self.assertEqual(worker.target.asset_id, self.ids[0])
        self.assertFalse(button.isEnabled())
        self.assertIsNone(self.window.open_containing_folder())
        self.select(1)
        previous_generation = self.window.model._generation
        self.window.model.set_metadata_filters(search="beta")
        wait_for_generation_after(self.window, previous_generation, expected_count=1,
                                  description='beta search generation while action is pending')
        # A later configuration cannot retarget or replace the captured command.
        self.window.external_settings = api.ExternalSettings(api.CommandSpec(str(self.root / "missing-tool")), self.command)
        self.wait(lambda: self.window.external_worker is None)
        self.wait(self.log.exists)
        self.assertEqual(json.loads(self.log.read_text()), ["fixed $(`literal`)", str(self.files[0])])
        self.assertEqual(worker.outcome.status, "requested")
        self.assertIn(self.ids[0], self.window.external_feedback.text())
        self.assertEqual(self.snapshot(), self.before)
        previous_generation = self.window.model._generation
        self.window.model.set_metadata_filters()
        wait_for_generation_after(self.window, previous_generation, expected_count=2,
                                  description='cleared direct model filters after action')
        self.select(1)
        self.log.unlink()
        self.window.open_folder_button.setFocus()
        QTest.keyClick(self.window.open_folder_button, Qt.Key.Key_Space)
        self.wait(lambda: self.window.external_worker is None)
        self.wait(self.log.exists)
        self.assertEqual(json.loads(self.log.read_text()), ["fixed $(`literal`)", str(self.root)])
        self.assertEqual(self.snapshot(), self.before)

    def test_uncertain_folder_handoff_after_lost_reply_identifies_captured_action(self):
        real_execute = api.execute_external_action

        def factory(**kwargs):
            return multiprocessing.get_context("spawn").Process(
                target=_lose_requested_reply, args=kwargs["args"])

        def execute(*args, **kwargs):
            return real_execute(*args, **kwargs, process_factory=factory)

        with patch.object(api, "execute_external_action", side_effect=execute) as calls:
            button = self.window.open_folder_button
            button.setFocus()
            QTest.keyClick(button, Qt.Key.Key_Space)
            worker = self.window.external_worker
            self.assertIsNotNone(worker)
            self.wait(lambda: self.window.external_worker is None)
            self.wait(self.log.exists)
            calls.assert_called_once()
        self.assertEqual(json.loads(self.log.read_text()), ["fixed $(`literal`)", str(self.root)])
        self.assertTrue(worker.outcome.permit_sent)
        self.assertTrue(worker.outcome.cleanup_complete)
        self.assertEqual(worker.outcome.status, "uncertain")
        feedback = self.window.external_feedback.text()
        self.assertIn(self.ids[0], feedback)
        self.assertIn("Open containing folder", feedback)
        self.assertIn("uncertain", feedback.casefold())
        self.assertIn("check", feedback.casefold())
        self.assertEqual(self.snapshot(), self.before)

    def test_uncertain_handoff_survives_offline_focus_and_return(self):
        folder = self.root / "generated"
        folder.mkdir()
        image = folder / "offline.png"
        Image.new("RGB", (16, 16), "blue").save(image)
        self.files.append(image)
        source_id = add_source(self.db, folder, existing_file_policy="inbox")["source_id"]
        for _ in range(2):
            scan_sources(self.db, source_id=source_id, quiet_seconds=0)
        with catalog.connect(self.db) as db:
            db.execute("UPDATE sources SET health='offline' WHERE source_id=?", (source_id,))
            self.ids.append(db.execute("SELECT asset_id FROM assets WHERE source_id=?",
                                       (source_id,)).fetchone()[0])
        previous = self.window.model._generation
        self.window.model.refresh()
        wait_for_generation_after(self.window, previous, expected_count=3)
        self.select(0)
        before = self.snapshot()
        entered, release = threading.Event(), threading.Event()

        def lost_ack(database, target, action, command, **kwargs):
            entered.set()
            if not release.wait(15):
                raise TimeoutError("Test did not release the simulated handoff")
            return api.ActionResult("uncertain", "", target, action, permit_sent=True)

        with patch.object(api, "execute_external_action", side_effect=lost_ack) as execute:
            try:
                self.window.open_external_button.click()
                self.wait(entered.is_set)
                self.select(2)
                self.assertEqual(self.window._selected_asset()["source_health"], "offline")
                self.assertIsNone(self.window.external_worker.outcome)
            finally:
                release.set()
                self.wait(lambda: self.window.external_worker is None)
            feedback = self.window.external_feedback.text()
            self.assertIn(self.ids[0], feedback)
            self.assertIn("Open in Editor", feedback)
            self.assertIn("uncertain", feedback.casefold())
            self.assertIn("check", feedback.casefold())
            availability = self.window.external_availability
            self.assertTrue(availability.isVisible())
            self.assertIn("offline", availability.text().casefold())
            self.assertFalse(self.window.open_external_button.isEnabled())
            self.assertFalse(self.window.open_folder_button.isEnabled())
            self.select(0)
            self.assertTrue(self.window.open_external_button.isEnabled())
            self.assertTrue(self.window.open_folder_button.isEnabled())
            self.assertTrue(availability.isHidden())
            self.assertEqual(availability.text(), "")
            self.assertEqual(self.window.external_feedback.text(), feedback)
            execute.assert_called_once()
        self.assertFalse(self.log.exists())
        self.assertEqual(self.snapshot(), before)

    def test_cached_display_revision_refuses_after_catalog_aba(self):
        # Materialize the displayed row before another writer advances it.
        target = api.capture_target(self.window._selected_asset())
        with catalog.connect(self.db) as db:
            db.execute("UPDATE assets SET rating=5 WHERE asset_id=?", (target.asset_id,))
            db.execute("UPDATE assets SET rating=NULL WHERE asset_id=?", (target.asset_id,))
        before = self.snapshot()
        worker = self.window.open_external_file()
        self.assertEqual(worker.target, target)
        self.wait(lambda: self.window.external_worker is None)
        self.assertEqual(worker.outcome.status, "refused")
        self.assertFalse(self.log.exists())
        self.assertEqual(self.snapshot(), before)

    def test_local_settings_dialog_keyboard_validation_save_and_lazy_load(self):
        dialog = self.window.open_external_settings()
        association, executable, arguments = dialog.fields[api.OpenAction.FILE]
        self.assertEqual(association.accessibleName(), "Open in Editor default application")
        executable.setText("relative-tool")
        dialog.save_button.setFocus()
        QTest.keyClick(dialog.save_button, Qt.Key.Key_Space)
        self.assertIn("absolute", dialog.feedback.text())
        self.assertIsNone(self.window.external_worker)
        executable.setText(sys.executable)
        arguments.setPlainText(str(self.stub) + "\n" + str(self.log) + "\nfixed literal")
        QTest.keyClick(dialog.save_button, Qt.Key.Key_Space)
        self.wait(lambda: self.window.external_worker is None)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(self.window.external_settings.file.fixed_args[-1], "fixed literal")
        self.assertEqual(self.snapshot(), self.before)
        self.window.external_settings = None
        worker = self.window.open_external_file()
        self.assertTrue(worker.settings_task)
        self.select(1)
        self.wait(lambda: self.window.external_worker is None)
        self.wait(self.log.exists)
        self.assertEqual(json.loads(self.log.read_text())[-1], str(self.files[0]))
        self.assertEqual(self.snapshot(), self.before)

    def test_gui_remains_responsive_cancellation_and_close_reap_worker(self):
        # The writer blocks real helper validation; cached selection stays local.
        blocker = sqlite3.connect(self.db)
        blocker.execute("BEGIN EXCLUSIVE")
        context = multiprocessing.get_context("spawn")
        entered = context.Event()
        real_execute = api.execute_external_action
        def process_factory(**kwargs):
            return context.Process(target=_observed_external_probe,
                                   args=(entered, *kwargs["args"]))
        def observed_execute(*args, **kwargs):
            return real_execute(*args, **kwargs, process_factory=process_factory)
        ticks = []
        timer = QTimer()
        timer.timeout.connect(lambda: ticks.append(1))
        worker = None
        try:
            with patch.object(api, "execute_external_action", side_effect=observed_execute):
                worker = self.window.open_external_file()
                # Observe real child entry before sampling GUI progress. Both
                # waits pump Qt events and remain below the operation deadline.
                self.wait(lambda: entered.is_set() or worker.outcome is not None, timeout=3)
                self.assertTrue(entered.is_set(), worker.outcome)
                self.assertIsNone(worker.outcome)
                timer.start(10)
                self.wait(lambda: len(ticks) > 2 or worker.outcome is not None, timeout=1)
                self.assertGreater(len(ticks), 2)
                self.assertIsNone(worker.outcome)
                self.assertIs(self.window.external_worker, worker)
                self.assertTrue(worker.isRunning())
                self.assertFalse(self.window.close())
                self.assertTrue(self.window.isVisible())
                self.wait(lambda: self.window.external_worker is None)
                self.wait(lambda: not self.window.isVisible())
        finally:
            timer.stop()
            # Retain the lock until cancellation/reaping even if an assertion
            # fails; never let failure cleanup accidentally enable a handoff.
            try:
                if self.window.external_worker is not None:
                    self.window.cancel_external_action()
                    self.wait(lambda: self.window.external_worker is None)
            finally:
                blocker.rollback()
                blocker.close()
        self.assertEqual(worker.outcome.status, "cancelled")
        self.assertFalse(worker.outcome.permit_sent)
        self.assertTrue(worker.outcome.cleanup_complete)
        self.assertIsNone(worker.unreaped_process)
        self.assertFalse(self.log.exists())
        self.assertTrue(self.window._closing)
        self.assertFalse(self.window.isVisible())
        self.assertIsNone(self.window.model._db)
        self.assertTrue(self.window.catalog_client.gateway.close_complete)
        self.assertFalse(self.window.catalog_client.gateway.isRunning())
        # Avoid closing the already closed model a second time in tearDown.
        self.window.close = lambda: True
        self.assertEqual(self.snapshot(), self.before)

    def test_known_default_association_rejection_and_local_url_encoding(self):
        with patch.object(QDesktopServices, "openUrl", return_value=True) as opened:
            api._default_association(str(self.files[0]))
            url = opened.call_args.args[0]
            self.assertTrue(url.isLocalFile())
            self.assertEqual(Path(url.toLocalFile()), self.files[0])
            self.assertEqual(url.scheme(), "file")
        with patch.object(QDesktopServices, "openUrl", return_value=False):
            with self.assertRaises(api.DispatchRejected):
                api._default_association(str(self.files[0]))
        self.assertEqual(self.snapshot(), self.before)

    def test_unreaped_ownership_blocks_replacement_and_close(self):
        error = RuntimeError("generated unreaped cleanup double")
        error.process = object()
        with patch.object(api, "execute_external_action", side_effect=error):
            worker = self.window.open_external_file()
            self.wait(lambda: not worker.isRunning())
            self.assertTrue(self.window.external_cleanup_failed)
            self.assertIs(self.window.external_worker, worker)
            self.assertIs(worker.unreaped_process, error.process)
            self.assertFalse(self.window.open_external_button.isEnabled())
            self.assertFalse(self.window.open_folder_button.isEnabled())
            self.assertIsNone(self.window.open_external_file())
            self.assertIsNone(self.window.open_external_settings())
            self.assertFalse(self.window.close())
            self.assertTrue(self.window.isVisible())
        # The policy double owns no real process; release it for test teardown.
        self.window.external_cleanup_failed = False
        self.window.external_worker = None
        worker.deleteLater()
        self.assertEqual(self.snapshot(), self.before)

    def test_html_like_filename_and_error_feedback_are_literal_plain_text(self):
        # The typed service adapter is mocked; this test isolates Qt rendering.
        # A literal '<' filename is valid on POSIX but forbidden on Windows.
        asset = dict(self.window._selected_asset())
        asset["current_path"] = str(self.root / "<b>fictional.png")
        if os.name != "nt":
            Path(asset["current_path"]).write_bytes(b"fictional generated bytes")
        def refuse(database, target, action, command, **kwargs):
            return api.ActionResult("refused", '<img src="file:///fictional-resource"> denied', target, action)
        with patch.object(self.window, "_selected_asset", return_value=asset), patch.object(api, "execute_external_action", side_effect=refuse):
            worker = self.window.open_external_file()
            self.assertIn("<b>fictional.png", self.window.external_feedback.text())
            self.assertEqual(self.window.external_feedback.textFormat(), Qt.TextFormat.PlainText)
            self.wait(lambda: self.window.external_worker is None)
        self.assertEqual(worker.outcome.status, "refused")
        self.assertIn('<b>fictional.png', self.window.external_feedback.text())
        self.assertIn('<img src="file:///fictional-resource">', self.window.external_feedback.text())
        self.assertEqual(self.window.external_feedback.textFormat(), Qt.TextFormat.PlainText)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.snapshot(), self.before)

    def test_source_cli_probe_is_real_worker_read_only_and_never_dispatches(self):
        completed = subprocess.run([sys.executable, "-m", "prototypes.qt.app", "--catalog", str(self.db),
                                    "--smoke-external-probe-id", self.ids[0]],
                                   env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
                                   check=True, capture_output=True, text=True, timeout=15)
        self.assertEqual(json.loads(completed.stdout), {"status": "probe_ready", "permit_sent": False,
                                                       "dispatched": False, "cleanup_complete": True})
        self.assertFalse(self.log.exists())
        self.assertEqual(self.snapshot(), self.before)

    def test_probe_worker_withholds_permit_and_reaps_through_actual_qthread(self):
        worker = ExternalActionWorker(self.db, api.capture_target(self.window._selected_asset()),
                                      api.OpenAction.FILE, self.command, probe_only=True)
        worker.start()
        self.wait(lambda: not worker.isRunning())
        self.assertEqual(worker.outcome.status, "probe_ready")
        self.assertFalse(worker.outcome.permit_sent)
        self.assertFalse(worker.outcome.dispatched)
        self.assertTrue(worker.outcome.cleanup_complete)
        self.assertIsNone(worker.unreaped_process)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.snapshot(), self.before)
