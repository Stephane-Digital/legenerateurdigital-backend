import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

from fastapi import HTTPException
from services.systemeio_billing_service import validate_window, apply_payment, _ref


class BillingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,11,12,tzinfo=timezone.utc)
        self.start=self.now-timedelta(days=10)
        self.end=self.start+timedelta(days=30)

    def test_current_verified_period(self):
        self.assertEqual(validate_window(self.start,self.end,self.start,self.now),(self.start,self.end))

    def test_future_and_expired_windows(self):
        for start,end,paid in ((self.now+timedelta(days=1),self.now+timedelta(days=31),self.now),
                              (self.now-timedelta(days=31),self.now-timedelta(days=1),self.now-timedelta(days=31))):
            with self.assertRaises(HTTPException):
                validate_window(start,end,paid,self.now)

    def test_paid_outside_window(self):
        for paid in (self.start-timedelta(seconds=1),self.now+timedelta(seconds=1)):
            with self.assertRaises(HTTPException):
                validate_window(self.start,self.end,paid,self.now)

    def test_naive_timestamp_rejected(self):
        with self.assertRaises(HTTPException):
            validate_window(self.start.replace(tzinfo=None),self.end,self.start,self.now)

    def test_not_monthly(self):
        with self.assertRaises(HTTPException):
            validate_window(self.start,self.start+timedelta(days=365),self.start,self.now)

    def test_mode_off_no_database_access(self):
        db=MagicMock()
        with patch.dict("os.environ",{"LGD_SIO_V2_APPLY_MODE":"off"}):
            with self.assertRaises(HTTPException) as ctx:
                apply_payment(db,event_id=1,user_id=1,period_start=self.start,
                              period_end=self.end,reconciliation_ref="test")
        self.assertEqual(ctx.exception.status_code,503)
        db.execute.assert_not_called()

    def test_reconciliation_ref_rejects_raw_email(self):
        with self.assertRaises(HTTPException): _ref("person@example.invalid")


if __name__=="__main__":
    unittest.main()
