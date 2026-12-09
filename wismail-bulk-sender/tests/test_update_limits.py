import tempfile
import unittest
from pathlib import Path

from deploy.update_limits import update


class UpdateLimitsTests(unittest.TestCase):
    def test_updates_only_limits_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_bytes(b"WISMAIL_SECRET=keep-this-private\nWISMAIL_DAILY_LIMIT=100\n"
                             b"WISMAIL_HOURLY_LIMIT=20\nWISMAIL_MIN_INTERVAL_SECONDS=60\n")
            self.assertTrue(update(path))
            self.assertEqual(path.read_bytes(),
                             b"WISMAIL_SECRET=keep-this-private\nWISMAIL_DAILY_LIMIT=2000\n"
                             b"WISMAIL_HOURLY_LIMIT=180\nWISMAIL_MIN_INTERVAL_SECONDS=20\n")
            self.assertFalse(update(path))

    def test_adds_missing_hourly_limit_and_preserves_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_bytes(b"WISMAIL_SECRET=keep-this-private\nWISMAIL_DAILY_LIMIT=100\n"
                             b"WISMAIL_MIN_INTERVAL_SECONDS=60\n")
            self.assertTrue(update(path))
            self.assertIn(b"WISMAIL_SECRET=keep-this-private\n", path.read_bytes())
            self.assertIn(b"WISMAIL_HOURLY_LIMIT=180\n", path.read_bytes())

    def test_rejects_missing_daily_or_interval_without_changing_existing_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"WISMAIL_SECRET=keep-this-private"
            path.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "缺少"):
                update(path)
            self.assertEqual(path.read_bytes(), original)

    def test_rejects_duplicate_limit_without_modifying_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            original = b"WISMAIL_DAILY_LIMIT=100\nWISMAIL_DAILY_LIMIT=200\n"
            path.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "重复"):
                update(path)
            self.assertEqual(path.read_bytes(), original)
