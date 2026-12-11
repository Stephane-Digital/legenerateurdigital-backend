import unittest
from unittest.mock import Mock, patch

from services.pending_access_service import upsert_pending_access


class TrialReplayTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.result = self.db.execute.return_value

    @patch("services.pending_access_service.ensure_pending_access_table")
    def test_existing_trial_is_not_extended(self, _ensure):
        self.result.scalar_one_or_none.return_value = None
        result = upsert_pending_access(self.db, "test@example.invalid")
        self.assertFalse(result["created"])
        self.assertEqual(result["status"], "trial_already_requested")
        sql = str(self.db.execute.call_args.args[0])
        self.assertIn("WHERE EXCLUDED.access_type <> 'trial'", sql)
        self.assertIn("RETURNING id", sql)

    @patch("services.pending_access_service.ensure_pending_access_table")
    def test_first_trial(self, _ensure):
        self.result.scalar_one_or_none.return_value = 1
        result = upsert_pending_access(self.db, "test@example.invalid")
        self.assertTrue(result["created"])
        self.assertEqual(result["status"], "trial_pending")
        from datetime import datetime, timedelta
        self.assertEqual(datetime.fromisoformat(result["ends_at"]) -
                         datetime.fromisoformat(result["starts_at"]), timedelta(days=7))

    @patch("services.pending_access_service.ensure_pending_access_table")
    def test_paid_upsert_remains_available(self, _ensure):
        self.result.scalar_one_or_none.return_value = 1
        result = upsert_pending_access(self.db, "test@example.invalid",
                                       access_type="paid", plan="pro", duration_days=None)
        self.assertTrue(result["created"])
        self.assertEqual(result["status"], "paid_pending")
        self.assertIsNone(result["ends_at"])


if __name__ == "__main__":
    unittest.main()
