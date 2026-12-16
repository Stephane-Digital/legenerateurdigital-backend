import os
import unittest
from unittest.mock import patch
from services.lgd_billing_shield import classify, ingress_decision


def sale(plan=3309682, step=22927242):
    return {'pricePlan': {'id': plan}, 'funnelStep': {'id': step}, 'customer': {'email': 'fixture@example.invalid'}}


class ShieldTests(unittest.TestCase):
    def test_three_lgd_plans_review(self):
        for plan in (3309682, 3309684, 3309687):
            self.assertEqual(classify('SALE_NEW', sale(plan)).reason, 'verified_payment_and_idempotency_required')

    def test_foreign_sale_and_cancel(self):
        for event in ('SALE_NEW', 'SALE_CANCELED'):
            for plan in (900001, 900002):
                self.assertEqual(classify(event, sale(plan, 900003)).status, 'ignored')

    def test_unknown_plan_on_lgd_step(self):
        self.assertEqual(classify('NEW_SALE', sale(900001)).status, 'review')

    def test_lgd_plan_wrong_step(self):
        self.assertEqual(classify('NEW_SALE', sale(3309682, 900003)).status, 'review')

    def test_email_only_cancel(self):
        self.assertEqual(classify('SALE_CANCELED', {'email': 'fixture@example.invalid'}).status, 'review')

    def test_matching_plan_cancel_needs_binding(self):
        self.assertEqual(classify('SALE_CANCELED', sale()).reason, 'subscription_binding_required')

    def test_conflicting_identifiers(self):
        p = sale(); p['price_plan_id'] = 900001
        self.assertEqual(classify('NEW_SALE', p).reason, 'ambiguous_scope')

    def test_conflicting_event(self):
        p = sale(); p['type'] = 'SALE_CANCELED'
        self.assertEqual(classify('NEW_SALE', p).reason, 'ambiguous_event')

    def test_nested_automation(self):
        p = {'type': 'customer.sale.completed', 'data': {'offer_price_plan': {'id': 900001}, 'funnel_step': {'id': 900003}}}
        self.assertEqual(classify('', p).status, 'ignored')

    def test_keyword_cannot_override_event(self):
        p = sale(); p['name'] = 'trial refund gratuit'
        self.assertEqual(classify('NEW_SALE', p).reason, 'verified_payment_and_idempotency_required')

    def test_mixed_trial(self):
        self.assertEqual(classify('TRIAL_OPTIN', sale()).reason, 'mixed_trial_commercial')

    def test_trial_needs_verified_source(self):
        self.assertEqual(classify('TRIAL_OPTIN', {'funnelStep': {'id': 23758836}}).status, 'review')

    def test_malformed_and_boolean(self):
        for value in (True, '3309682', None, -1):
            self.assertEqual(classify('NEW_SALE', sale(value)).status, 'review')

    def test_unknown_event(self):
        self.assertEqual(classify('', sale()).status, 'review')

    def test_repeat_never_grants(self):
        self.assertEqual(classify('SALE_NEW', sale()), classify('SALE_NEW', sale()))
        self.assertEqual(classify('SALE_NEW', sale()).status, 'review')

    def test_modes(self):
        for mode, expected in [('off', None), ('isolated-v1', 'review'), ('typo', 'review')]:
            with patch.dict(os.environ, {'LGD_BILLING_SHIELD_MODE': mode}):
                d = ingress_decision('SALE_NEW', sale())
                self.assertEqual(d.status if d else None, expected)

    def test_historical_optin_shape(self):
        p = {'type': 'contact.optin.completed', 'data': {'funnel_step': {'id': 23758836}}}
        d = classify('CONTACT.OPTIN.COMPLETED', p)
        self.assertEqual((d.status, d.reason), ('review', 'lgd_trial_source_recognized_auth_required'))
        self.assertEqual(classify('CONTACT.OPTIN.COMPLETED', p), d)

    def test_historical_optin_invalid_ids(self):
        for value in ('23758836', True, None, 0):
            p = {'type': 'contact.optin.completed', 'data': {'funnel_step': {'id': value}}}
            self.assertEqual(classify('', p).reason, 'ambiguous_scope')

    def test_historical_optin_foreign(self):
        p = {'type': 'contact.optin.completed', 'data': {'funnel_step': {'id': 900003}}}
        self.assertEqual(classify('', p).status, 'ignored')

    def test_historical_optin_conflict(self):
        p = {'type': 'contact.optin.completed', 'funnelStepId': 900003,
             'data': {'funnel_step': {'id': 23758836}}}
        self.assertEqual(classify('', p).reason, 'ambiguous_scope')

    def test_historical_optin_mixed(self):
        p = {'type': 'contact.optin.completed', 'data': {'funnel_step': {'id': 23758836}, 'items': []}}
        self.assertEqual(classify('', p).reason, 'mixed_trial_commercial')
