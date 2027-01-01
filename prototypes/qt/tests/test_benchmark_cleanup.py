"""The package benchmark must fail cleanly if startup never publishes a page."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from benchmarks.generate_catalog import generate


class BenchmarkCleanupTests(unittest.TestCase):
    def test_initial_read_deadline_reports_failure_and_closes_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "catalog.sqlite3"
            metrics = Path(directory) / "metrics.json"
            generate(database, 8)
            script = """
from unittest.mock import patch
from prototypes.qt.app import main
from prototypes.qt.gallery_filters import ReadDeadlineExceeded

with patch("prototypes.qt.gallery_operations.count_first_page",
           side_effect=ReadDeadlineExceeded("private-fixture-detail")):
    main()
"""
            result = subprocess.run(
                [sys.executable, "-c", script, "--catalog", str(database),
                 "--benchmark-json", str(metrics)],
                env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
                capture_output=True, text=True, timeout=45,
            )
            self.assertFalse(metrics.exists())
            self.assertNotIn("private-fixture-detail", result.stderr)
            self.assertNotIn("QThread: Destroyed", result.stderr)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Benchmark initial page failed (deadline)", result.stderr)
