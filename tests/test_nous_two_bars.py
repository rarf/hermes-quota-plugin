"""Nous wallet amounts are independent of any quota denominator."""
import unittest
from types import SimpleNamespace as NS

from quota_providers.nous import account_to_result


def account(balance: object = "5", monthly: object = "22",
            purchased: object = "0", rollover: object = "0"):
    return NS(
        logged_in=True, source="account_api", fresh=True,
        paid_service_access_info=NS(total_usable_credits=balance,
                                    subscription_credits_remaining=balance,
                                    purchased_credits_remaining=purchased),
        subscription=NS(plan="Test", monthly_credits=monthly, credits_remaining=balance,
                        rollover_credits=rollover, current_period_end="2030-02-01"),
    )


class NousBalanceTests(unittest.TestCase):
    def test_provider_confirmed_grant_only_wallet(self):
        for balance in (5, 5.0, "5", "5.0000000001"):
            with self.subTest(balance=balance):
                result = account_to_result(account(balance))
                self.assertEqual(len(result.windows), 1)
                window = result.windows[0]
                self.assertEqual(window.label, "Money")
                self.assertEqual(window.reset_at, "2030-02-01")
                assert window.used_percent is not None
                self.assertAlmostEqual(window.used_percent, (22 - float(balance)) / 22 * 100)
                self.assertEqual(result.account_balances[0].total_balance, str(balance))

    def test_unknown_denominator_still_shows_usd(self):
        for monthly in (None, "", 0, -1, True, "NaN", "Infinity"):
            with self.subTest(monthly=monthly):
                result = account_to_result(account(monthly=monthly))
                self.assertEqual(result.windows, [])
                self.assertEqual(result.account_balances[0].total_balance, "5")

    def test_top_up_and_rollover_do_not_supply_a_denominator(self):
        for overrides in ({"purchased": "2"}, {"purchased": None}, {"rollover": "3"},
                          {"rollover": None}, {"balance": "25"}):
            with self.subTest(overrides=overrides):
                result = account_to_result(account(**overrides))
                self.assertEqual(result.windows, [])
                self.assertEqual(result.account_balances[0].currency, "USD")
        result = account_to_result(account(purchased="2"))
        self.assertEqual(result.account_balances[0].topped_up_balance, "2")

    def test_monthly_grant_requires_matching_remaining_components(self):
        acct = account()
        acct.subscription.credits_remaining = 4
        self.assertEqual(account_to_result(acct).windows, [])

    def test_zero_debt_and_sub_cent_values_are_preserved(self):
        for supplied, expected in ((0, "0"), ("-2.123456789", "-2.123456789"), ("5e-6", "0.000005")):
            with self.subTest(supplied=supplied):
                self.assertEqual(account_to_result(account(supplied)).account_balances[0].total_balance, expected)

    def test_missing_and_invalid_total_is_not_summed_from_components(self):
        for balance in (None, "", True, "x", "NaN", "Infinity", float("inf")):
            with self.subTest(balance=balance):
                acct = account(balance, purchased="2")
                acct.paid_service_access_info.subscription_credits_remaining = "5"
                result = account_to_result(acct)
                self.assertEqual(result.windows, [])
                self.assertEqual(result.account_balances, [])

    def test_stale_account_and_jwt_claims_do_not_count_as_current_usage(self):
        for source, fresh in (("account_api", False), ("jwt", True)):
            with self.subTest(source=source, fresh=fresh):
                acct = account()
                acct.source, acct.fresh = source, fresh
                result = account_to_result(acct)
                self.assertEqual(result.unavailable_reason, "fetch-error")
                self.assertEqual(result.account_balances, [])
                self.assertEqual(result.windows, [])


if __name__ == "__main__":
    unittest.main()
