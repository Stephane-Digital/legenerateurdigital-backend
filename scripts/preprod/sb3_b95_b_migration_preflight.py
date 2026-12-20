"""B.9.5 B -- immutable, offline preparation report (NOT a runtime gate).

No network, database, environment credentials, provider operations, deployment,
ingress, entitlements, or activation interface. A manifest is a record of what
was observed, never proof supplied by an HTTP client or permission to apply.
Every invocation is a NO-GO for activation and production changes.
"""
from pathlib import Path
import ast
import hashlib
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = ROOT / "docs/sb3-b9-5-b-migration-snapshot.json"
MAX_SNAPSHOT_BYTES = 65536
# Canonical JSON digest of the sanitized read-only observation, not a signature
# of provider data. Any changed fact requires review and a new snapshot revision.
SNAPSHOT_DIGEST = "4839aa15dd3470201292e0aeb9dda5b152ba8f4105ca753a3daf9f6b82a3f599"
BASELINE = "9f5c81eccab0ff77ec3fe5e47a2b1a095e21a0bc"
BASELINE_MAIN_BLOB = "2afd1774cb728c11969073f28e0e3eb42f36977c"
ROUTE_MODULES = {
    "routes.systemeio_webhook": "legacy",
    "routes.systeme_webhooks": "alternate",
    "routes.systemeio_secure_webhooks": "v2",
}
EXPECTED_MOUNTS = {"legacy": False, "alternate": False, "v2": True}
# These are planned transitions, not executable rights decisions or inferred
# provider evidence. The existing B9.5 A ingress remains unchanged.
CONTINUITY = {
    "trial_opt_in": ("CONTACT_OPT_IN", "exact_trial_source_and_verified_optin_instant",
                     "one_existing_trial_or_new_pending_with_trial_shield"),
    "sale": ("SALE_NEW", "exact_catalog_order_item_customer",
             "capture_only_until_payment_verified"),
    "initial_payment": ("SUBSCRIPTION_PAYMENT_SUCCESSFUL", "immutable_provider_payment_link_and_period",
                        "verified_pending_or_existing_account_without_double_activation"),
    "renewal": ("SUBSCRIPTION_PAYMENT_SUCCESSFUL", "bound_subscription_and_verified_new_period",
                "one_reset_for_new_paid_period_never_for_baseline_or_replay"),
    "payment_failure": ("SUBSCRIPTION_PAYMENT_FAILED", "bound_subscription_and_actual_payment_state",
                        "notice_only_no_grant_reset_or_automatic_cancellation"),
    "cancel_request": ("none_request_only", "authenticated_customer_request_and_existing_binding",
                       "await_real_effective_cancellation_no_quota_change"),
    "effective_cancellation": ("SALE_CANCELED", "bound_subscription_and_verified_effective_at",
                               "revoke_once_at_authorized_effective_date_preserve_history"),
    "legacy_diagnostic": ("none_diagnostic_only", "authorized_operator_diagnostic",
                          "review_only_no_entitlement"),
}
GATE_REASONS = {
    "prod_deployed_identity": "deployed_production_sha_and_mounts_unattested",
    "prod_compatible_intake_certified": "production_compatible_signed_intake_not_certified",
    "authoritative_trial_evidence": "trial_source_and_optin_instant_not_attested",
    "authoritative_payment_and_period_evidence": "real_payment_period_and_binding_not_attested",
    "authoritative_cancellation_evidence": "effective_cancellation_proof_not_attested",
    "rollback_without_unsafe_ingress_certified": "safe_rollback_and_continuity_not_certified",
    "provider_scoped_delivery": "account_wide_webhook_delivery_not_isolated",
    "stripe_sandbox_binding": "systeme_stripe_test_binding_unattested",
    "immutable_payment_link": "cross_provider_immutable_payment_link_missing",
    "isolated_test_runtime_tls": "dedicated_test_runtime_and_tls_not_attested",
    "operator_activation_go": "activation_not_authorized",
}


class InvalidPlan(ValueError):
    """Fixed non-sensitive validation failure."""


def _pairs(values):
    out = {}
    for key, value in values:
        if key in out:
            raise InvalidPlan("duplicate_json_key")
        out[key] = value
    return out


def _nonfinite(_):
    raise InvalidPlan("nonfinite_json")


def load_snapshot(path=SNAPSHOT):
    try:
        with Path(path).open("rb") as f:
            raw = f.read(MAX_SNAPSHOT_BYTES + 1)
        if not raw or len(raw) > MAX_SNAPSHOT_BYTES:
            raise InvalidPlan("snapshot_size_invalid")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs,
                           parse_constant=_nonfinite)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise InvalidPlan("snapshot_unreadable") from None
    if not isinstance(value, dict):
        raise InvalidPlan("snapshot_not_object")
    return value


def canonical_digest(value):
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("ascii")
        return hashlib.sha256(encoded).hexdigest()
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise InvalidPlan("snapshot_not_canonical") from None


def observed_mounts(source):
    """AST inspection only; do not import main.py (it may open a database)."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        raise InvalidPlan("main_source_invalid") from None
    aliases = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module in ROUTE_MODULES:
            for name in node.names:
                if name.name == "router":
                    aliases[name.asname or name.name] = ROUTE_MODULES[node.module]
    result = dict.fromkeys(ROUTE_MODULES.values(), False)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "include_router" and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "app" and node.args and isinstance(node.args[0], ast.Name)
                and node.args[0].id in aliases):
            result[aliases[node.args[0].id]] = True
    return result



def inspect_candidate(raw):
    """Check exact committed source bytes before statically examining mounts."""
    if not isinstance(raw, bytes):
        raise InvalidPlan("candidate_source_not_bytes")
    digest = hashlib.sha1(b"blob " + str(len(raw)).encode("ascii") + b"\0" + raw).hexdigest()
    if digest != BASELINE_MAIN_BLOB:
        raise InvalidPlan("candidate_main_blob_changed_requires_review")
    try:
        return observed_mounts(raw.decode("utf-8"))
    except UnicodeError:
        raise InvalidPlan("candidate_source_unreadable") from None

def assess(snapshot, mounts):
    # This revision is a frozen read-only report. Never transform manually
    # asserted green flags into an authorization to change provider or LT state.
    if canonical_digest(snapshot) != SNAPSHOT_DIGEST:
        raise InvalidPlan("snapshot_changed_requires_review")
    if mounts != EXPECTED_MOUNTS:
        raise InvalidPlan("candidate_mount_map_changed_requires_review")
    if snapshot["baseline"]["commit"] != BASELINE:
        raise InvalidPlan("unexpected_baseline")
    provider = snapshot["systeme"]
    draft = snapshot["draft"]
    if (snapshot["schema"] != "lgd.sb3.b95b.preparation.v1"
            or snapshot["source_refs"]["deployed_sha"] is not None
            or snapshot["stripe"]["livemode"] is not False
            or provider["account"] != "shared_current"
            or provider["price_plans"]["one_euro_eur_count"] != 0
            or provider["price_plans"]["has_more"] is not False
            or provider["funnels"]["has_more"] is not False
            or provider["rules"]["has_more"] is not False
            or provider["workflows"]["has_more"] is not False):
        raise InvalidPlan("snapshot_scope_invalid")
    if any(draft[k] is not None for k in ("funnel_id", "step_id", "offer_id", "product_id", "price_plan_id", "contact_id")):
        raise InvalidPlan("draft_ids_must_remain_unallocated")
    if (draft["status"] != "offline_only" or type(draft["cents"]) is not int or draft["cents"] != 100
            or draft["currency"] != "eur" or draft["recurrence"] != "monthly"
            or draft["trial_period"] != 0 or draft["affiliate_commission"] != 0
            or any(draft[k] != [] for k in ("resources", "payment_methods", "tags", "automation_rules", "workflows"))
            or any(draft[k] is not False for k in ("activation_enabled", "webhook_connected", "payment_enabled", "auto_deploy", "rights_enabled"))):
        raise InvalidPlan("draft_not_inert")
    if set(snapshot["gates"]) != set(GATE_REASONS) or any(v is not False for v in snapshot["gates"].values()):
        raise InvalidPlan("unverified_gates_must_remain_closed")

    routes = provider["rules"]["items"]
    workflows = provider["workflows"]["items"]
    legacy_calls = sum(item["active"] and "send_webhook" in item["actions"] for item in routes)
    legacy_calls += sum(item["active"] and "send_webhook" in item.get("actions", []) for item in workflows)
    blockers = [GATE_REASONS[key] for key in GATE_REASONS]
    if provider["payment"]["reported_funnel_methods"] != provider["payment"]["previous_report_methods"]:
        blockers.append("payment_settings_readback_discrepancy")
    if "sandbox-payment" not in provider["payment"]["available_methods"]:
        blockers.append("sandbox_payment_method_not_exposed_in_eur")
    if provider["native"]["actual_subscription_ids_attested"] is not True:
        blockers.append("native_subscription_inventory_and_ids_unattested")

    return {
        "status": "preparation_only",
        "decision": "NO_GO_ACTIVATION",
        "rights": "disabled",
        "production_change_allowed": False,
        "provider_write_allowed": False,
        "activation_allowed": False,
        "baseline": BASELINE,
        "legacy_automation_destinations": legacy_calls,
        "candidate_mounted_routes": mounts,
        "continuity": {
            name: {"native_notice": event, "required_evidence": evidence,
                   "future_contract": contract, "apply_now": False}
            for name, (event, evidence, contract) in CONTINUITY.items()
        },
        "blockers": blockers,
    }


def main():
    # Deliberately no --apply / --enable / external-manifest or secret arguments.
    if len(sys.argv) != 1:
        print(json.dumps({"status": "invalid_arguments", "activation_allowed": False,
                          "rights": "disabled"}))
        return 2
    try:
        plan = assess(load_snapshot(), inspect_candidate((ROOT / "main.py").read_bytes()))
    except (InvalidPlan, OSError, UnicodeError):
        print(json.dumps({"status": "invalid_or_changed_plan", "activation_allowed": False,
                          "rights": "disabled"}))
        return 2
    print(json.dumps(plan, ensure_ascii=True, sort_keys=True))
    return 2  # preparation deliberately cannot authorize any action


if __name__ == "__main__":
    sys.exit(main())
