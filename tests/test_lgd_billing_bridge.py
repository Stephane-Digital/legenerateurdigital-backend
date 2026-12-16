import unittest
from unittest.mock import patch
from fastapi import HTTPException
from services import lgd_billing_bridge as bridge

class BridgeTests(unittest.TestCase):
    def test_authentication_precedes_parsing(self):
        with patch.object(bridge.signed, "authenticate", side_effect=HTTPException(401)), patch.object(bridge.signed, "parse_event") as parse:
            with self.assertRaises(HTTPException):
                bridge.capture_candidate("trial", b"{}", {})
            parse.assert_not_called()

    def test_catalogue_mismatch(self):
        with patch.dict("os.environ", {"LGD_BILLING_BRIDGE_MODE":"capture-v1"}), patch.object(bridge.signed, "authenticate", return_value=({}, "m", "d")), patch.object(bridge.signed, "_plan_map", return_value={}), patch.object(bridge.signed, "parse_event") as parse:
            with self.assertRaises(HTTPException):
                bridge.capture_candidate("sale", b"{}", {})
            parse.assert_not_called()

    def test_trial_candidate_only(self):
        with patch.dict("os.environ", {"LGD_BILLING_BRIDGE_MODE":"capture-v1"}), patch.object(bridge.signed, "authenticate", return_value=({}, "m", "d")), patch.object(bridge.signed, "parse_event", return_value="candidate"):
            self.assertEqual(bridge.capture_candidate("trial", b"{}", {}), ("candidate", "m", "d"))
