import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from services import trial_phone_service as phone, twilio_verify_service as provider

CONFIG = provider.VerifyConfig("VA"+"a"*32,"SK"+"b"*32,"fake-secret",10)
NUMBER = "+33612345678"
SID = "VE"+"c"*32


class SmsTests(unittest.TestCase):
    def test_normalization(self):
        for value in ("06 12 34 56 78", "0033612345678", "+33 6 12 34 56 78"):
            self.assertEqual(phone.normalize_phone(value), NUMBER)

    def test_invalid_or_outside_scope(self):
        for value in ("+330612345678","+442012345678","0123456789","+3361234567","06abc"):
            with self.assertRaises(HTTPException):
                phone.normalize_phone(value)

    def test_off_does_not_call_provider(self):
        factory = MagicMock()
        with patch.dict("os.environ",{},clear=True), patch.object(provider.requests,"post") as post:
            with self.assertRaises(HTTPException):
                phone.start_trial_sms(factory,activation_id=1,phone=NUMBER,trusted_ip="8.8.8.8")
            post.assert_not_called()
            factory.assert_not_called()

    def test_double_opt_in_and_explicit_limit(self):
        env={"LGD_TRIAL_SMS_MODE":"live","LGD_TRIAL_SMS_SERVICE_SID":CONFIG.service_sid,
             "LGD_TRIAL_SMS_API_KEY_SID":CONFIG.api_key,"LGD_TRIAL_SMS_API_KEY_SECRET":"fake"}
        with patch.dict("os.environ",env,clear=True):
            with self.assertRaises(HTTPException): provider.live_config()
            with patch.dict("os.environ",{"LGD_TRIAL_SMS_ALLOW_PAID":"true"}):
                with self.assertRaises(HTTPException): provider.live_config()
                with patch.dict("os.environ",{"LGD_TRIAL_SMS_DAILY_SEND_LIMIT":"10"}):
                    self.assertEqual(provider.live_config().daily_limit,10)

    @patch.object(provider,"_post")
    def test_provider_start_binding(self, post):
        post.return_value={"sid":SID,"service_sid":CONFIG.service_sid,"to":NUMBER,"status":"pending"}
        self.assertEqual(provider._start(CONFIG,NUMBER),SID)
        post.assert_called_once_with(CONFIG,"Verifications",{"To":NUMBER,"Channel":"sms"})
        post.return_value["to"]="+33612345679"
        with self.assertRaises(HTTPException): provider._start(CONFIG,NUMBER)

    @patch.object(provider,"_post")
    def test_provider_approved_requires_match(self, post):
        post.return_value={"sid":SID,"service_sid":CONFIG.service_sid,"to":NUMBER,"status":"approved","valid":True}
        self.assertTrue(provider._check(CONFIG,NUMBER,SID,"123456"))
        post.return_value["valid"]=False
        self.assertFalse(provider._check(CONFIG,NUMBER,SID,"123456"))
        post.return_value["sid"]="VE"+"d"*32
        with self.assertRaises(HTTPException): provider._check(CONFIG,NUMBER,SID,"123456")

    @patch.object(provider,"live_config",return_value=CONFIG)
    @patch.object(phone,"_secret",return_value=b"x"*32)
    @patch.object(provider,"_start")
    def test_budget_limit_before_provider(self, start, _secret, _config):
        factory=MagicMock()
        db=factory.return_value.__enter__.return_value
        db.execute.return_value.scalar_one.return_value=False
        db.execute.return_value.mappings.return_value.one.return_value={
            "total":10,"phone_count":0,"activation_count":0,"ip_count":0,"recent":0,"other_recent":0}
        with self.assertRaises(HTTPException) as ctx:
            phone.start_trial_sms(factory,activation_id=1,phone=NUMBER,trusted_ip="8.8.8.8")
        self.assertEqual(ctx.exception.status_code,429)
        start.assert_not_called()

    @patch.object(provider,"live_config",return_value=CONFIG)
    @patch.object(phone,"_secret",return_value=b"x"*32)
    @patch.object(provider,"_start")
    def test_preexisting_grant_no_sms(self, start, _secret, _config):
        factory=MagicMock()
        db=factory.return_value.__enter__.return_value
        db.execute.return_value.scalar_one.return_value=True
        with self.assertRaises(HTTPException) as ctx:
            phone.start_trial_sms(factory,activation_id=1,phone=NUMBER,trusted_ip="8.8.8.8")
        self.assertEqual(ctx.exception.status_code,403)
        start.assert_not_called()

    @patch.object(provider,"live_config",return_value=CONFIG)
    @patch.object(phone,"_secret",return_value=b"x"*32)
    @patch.object(provider,"_start")
    def test_reservation_transaction_exits_before_provider_call(self, start, _secret, _config):
        factory=MagicMock()
        db=factory.return_value.__enter__.return_value
        tx=db.begin.return_value
        db.execute.return_value.scalar_one.side_effect=[False,17]
        db.execute.return_value.mappings.return_value.one.return_value={
            "total":0,"phone_count":0,"activation_count":0,"ip_count":0,"recent":0,"other_recent":0}
        def verify_order(*args):
            tx.__exit__.assert_called_once_with(None,None,None)
            raise HTTPException(503,detail="Mock timeout")
        start.side_effect=verify_order
        with self.assertRaises(HTTPException):
            phone.start_trial_sms(factory,activation_id=1,phone=NUMBER,trusted_ip="8.8.8.8")
        start.assert_called_once()

    @patch.object(provider,"live_config",return_value=CONFIG)
    @patch.object(phone,"_secret",return_value=b"x"*32)
    def test_unapproved_phone_not_granted(self, _secret, _config):
        db=MagicMock()
        db.execute.return_value.scalar_one_or_none.return_value=None
        with self.assertRaises(HTTPException):
            phone.reserve_verified_phone(db,activation_id=1,attempt_id=2,phone=NUMBER)
        self.assertEqual(db.execute.call_count,1)
        db.commit.assert_not_called()

    @patch.object(provider,"live_config",return_value=CONFIG)
    @patch.object(phone,"_secret",return_value=b"x"*32)
    def test_verified_phone_unique_and_no_commit(self, _secret, _config):
        db=MagicMock()
        db.execute.return_value.scalar_one_or_none.side_effect=[2,None]
        with self.assertRaises(HTTPException) as ctx:
            phone.reserve_verified_phone(db,activation_id=1,attempt_id=2,phone=NUMBER)
        self.assertEqual(ctx.exception.status_code,403)
        self.assertNotIn(NUMBER,str(db.execute.call_args_list))
        db.commit.assert_not_called()


if __name__=="__main__":
    unittest.main()
