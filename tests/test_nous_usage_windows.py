"""Nous Plus uses the provider's gauges, not wallet or rate-limit guesses."""
import unittest
from types import SimpleNamespace as NS

from quota_providers.nous import account_to_result


RESET_MS = 1_893_456_000_123


def account(gauges, **extra):
    return NS(
        logged_in=True, source="account_api", fresh=True,
        paid_service_access_info=NS(total_usable_credits="10"),
        usage_window=NS(gauges=gauges, **extra),
    )


def gauge(id, bp, reset=None, label=""):
    return NS(id=id, used_bp=bp, resets_at_ms=reset, label=label)


class NousUsageWindowsTests(unittest.TestCase):
    def test_day_week_and_month_are_independent(self):
        result = account_to_result(account([
            gauge("day", 325, RESET_MS, "Daily"),
            gauge("week", 1750),
            gauge("month", 625, RESET_MS + 1000),
        ], auto_top_up_enabled=False, keep_going_on_credits=False))
        self.assertEqual([(w.label, w.used_percent, w.reset_at) for w in result.windows], [
            ("Today", 3.25, "2030-01-01T00:00:00.123000+00:00"),
            ("This week", 17.5, None),
            ("This month", 6.25, "2030-01-01T00:00:01.123000+00:00"),
        ])
        self.assertEqual(result.account_balances[0].total_balance, "10")
        self.assertEqual(result.details, ["Auto top-up off\u00a0\u00a0\u00a0•\u00a0\u00a0\u00a0Keep going on credits off"])

    def test_raw_gauges_keep_order_and_fallback_label(self):
        result = account_to_result(account([
            {"id": "top_tier", "used_bp": 10000, "label": "Large models"},
            {"id": "extra", "used_bp": 0, "label": " Extra allowance "},
            {"id": "unlabelled", "used_bp": 800},
        ]))
        self.assertEqual([(w.label, w.used_percent) for w in result.windows], [
            ("Large models (monthly)", 100), ("Extra allowance", 0), ("unlabelled", 8),
        ])

    def test_invalid_gauges_are_dropped_and_invalid_resets_are_omitted(self):
        result = account_to_result(account([
            gauge("day", True), gauge("week", "900"), gauge("month", -1),
            gauge("overflow", 10001), gauge("", 100), None,
            gauge("good", 750, 10**30), gauge("other", 100, "2030-01-01"),
        ]))
        self.assertEqual([(w.label, w.used_percent, w.reset_at) for w in result.windows], [
            ("good", 7.5, None), ("other", 1, None),
        ])

    def test_paused_allowance_does_not_invent_a_reset_or_fall_back_to_money(self):
        acct = account(None, paused_reason="payment_past_due", auto_top_up_enabled=False)
        acct.paid_service_access_info = NS(total_usable_credits=10, subscription_credits_remaining=10,
                                          purchased_credits_remaining=0)
        acct.subscription = NS(monthly_credits=20, credits_remaining=10, rollover_credits=0)
        result = account_to_result(acct)
        self.assertEqual(result.windows, [])
        self.assertEqual(result.details, ["Included usage paused: payment_past_due"])
        self.assertEqual(result.account_balances[0].total_balance, "10")

    def test_missing_balance_does_not_hide_reported_gauges(self):
        acct = account([gauge("day", 4500)])
        acct.paid_service_access_info = None
        result = account_to_result(acct)
        self.assertEqual(result.account_balances, [])
        self.assertEqual(result.windows[0].used_percent, 45)


if __name__ == "__main__":
    unittest.main()
