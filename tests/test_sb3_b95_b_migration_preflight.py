"""Offline-only checks of the B.9.5 B preparation contract."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.preprod import sb3_b95_b_migration_preflight as prep

ROOT = Path(__file__).resolve().parents[1]


class MigrationPreparationTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = prep.load_snapshot()
        self.mounts = prep.inspect_candidate((ROOT / "main.py").read_bytes())

    def plan(self, snapshot=None, mounts=None):
        return prep.assess(self.snapshot if snapshot is None else snapshot,
                           self.mounts if mounts is None else mounts)

    def test_exact_snapshot_and_baseline(self):
        self.assertEqual(prep.canonical_digest(self.snapshot), prep.SNAPSHOT_DIGEST)
        self.assertEqual(self.plan()["baseline"], prep.BASELINE)
        self.assertEqual(self.snapshot["baseline"]["local_controls_pass"], 16)

    def test_every_decision_is_inert(self):
        report = self.plan()
        self.assertEqual(report["status"], "preparation_only")
        self.assertEqual(report["decision"], "NO_GO_ACTIVATION")
        self.assertEqual(report["rights"], "disabled")
        for key in ("activation_allowed", "provider_write_allowed", "production_change_allowed"):
            self.assertIs(report[key], False)

    def test_exact_mounts_and_no_legacy_remount(self):
        self.assertEqual(self.mounts, {"legacy": False, "alternate": False, "v2": True})
        with self.assertRaises(prep.InvalidPlan):
            self.plan(mounts={"legacy": True, "alternate": False, "v2": True})

    def test_modified_candidate_source_is_rejected(self):
        raw = (ROOT / "main.py").read_bytes()
        with self.assertRaises(prep.InvalidPlan):
            prep.inspect_candidate(raw + b"\n# drift\n")

    def test_five_existing_automation_paths(self):
        self.assertEqual(self.plan()["legacy_automation_destinations"], 5)
        self.assertEqual(self.snapshot["systeme"]["workflows"]["items"][0]["triggers"][1]["tag_id"], 2010931)

    def test_complete_continuity_contract_has_no_apply(self):
        c = self.plan()["continuity"]
        self.assertEqual(set(c), {"trial_opt_in", "sale", "initial_payment", "renewal",
                                  "payment_failure", "cancel_request", "effective_cancellation",
                                  "legacy_diagnostic"})
        self.assertTrue(all(v["apply_now"] is False for v in c.values()))
        self.assertNotEqual(c["cancel_request"]["required_evidence"], c["effective_cancellation"]["required_evidence"])
        self.assertEqual(c["initial_payment"]["native_notice"], c["renewal"]["native_notice"])

    def test_no_reuse_of_existing_catalog_or_allocated_test_ids(self):
        for field, value in (("price_plan_id", 3309682), ("step_id", 22927242),
                             ("funnel_id", 6294704), ("price_plan_id", 900001)):
            doc = copy.deepcopy(self.snapshot)
            doc["draft"][field] = value
            with self.assertRaises(prep.InvalidPlan):
                self.plan(doc)

    def test_no_enabled_flags_or_live_payment(self):
        for field in ("activation_enabled", "payment_enabled", "webhook_connected",
                      "auto_deploy", "rights_enabled"):
            doc = copy.deepcopy(self.snapshot)
            doc["draft"][field] = True
            with self.assertRaises(prep.InvalidPlan):
                self.plan(doc)
        doc = copy.deepcopy(self.snapshot)
        doc["draft"]["payment_methods"] = ["stripe:card"]
        with self.assertRaises(prep.InvalidPlan):
            self.plan(doc)

    def test_no_fake_attestations(self):
        doc = copy.deepcopy(self.snapshot)
        doc["gates"] = dict.fromkeys(doc["gates"], True)
        with self.assertRaises(prep.InvalidPlan):
            self.plan(doc)

    def test_no_provider_inventory_drift_accepted(self):
        for field in ("rules", "workflows", "funnels", "price_plans"):
            doc = copy.deepcopy(self.snapshot)
            doc["systeme"][field]["has_more"] = True
            with self.assertRaises(prep.InvalidPlan):
                self.plan(doc)

    def test_current_payment_discrepancy_and_provider_blockers(self):
        reasons = self.plan()["blockers"]
        for reason in ("account_wide_webhook_delivery_not_isolated",
                       "payment_settings_readback_discrepancy",
                       "sandbox_payment_method_not_exposed_in_eur",
                       "systeme_stripe_test_binding_unattested",
                       "cross_provider_immutable_payment_link_missing",
                       "native_subscription_inventory_and_ids_unattested"):
            self.assertIn(reason, reasons)

    def test_malformed_snapshot_fails_closed(self):
        for raw in (b'{"gate":false,"gate":true}', b'{"a":NaN}', b'[]', b'\xff', b'x' * 65537):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "snapshot.json"
                path.write_bytes(raw)
                with self.assertRaises(prep.InvalidPlan):
                    prep.load_snapshot(path)

    def test_cli_expected_no_go_exit_and_no_activation_option(self):
        script = ROOT / "scripts/preprod/sb3_b95_b_migration_preflight.py"
        run = subprocess.run([sys.executable, str(script)], cwd=ROOT, capture_output=True, check=False)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(json.loads(run.stdout)["decision"], "NO_GO_ACTIVATION")
        run = subprocess.run([sys.executable, str(script), "--activate"], cwd=ROOT, capture_output=True, check=False)
        self.assertEqual(run.returncode, 2)
        self.assertFalse(json.loads(run.stdout)["activation_allowed"])


if __name__ == "__main__":
    unittest.main()
