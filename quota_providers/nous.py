"""Read Nous Portal allowances and USD credits from the native account API."""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from .api_keys import amount
from .base import AccountBalance, QuotaResult, QuotaWindow, build_unavailable


# Match the labels in Hermes /usage. Keep the provider's label for new gauges.
_GAUGE_TITLES = {
    "day": "Today",
    "week": "This week",
    "month": "This month",
    "top_tier": "Large models (monthly)",
}


def _gauge_reset_iso(value) -> Optional[str]:
    if type(value) is not int or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _gauge_window(gauge) -> Optional[QuotaWindow]:
    def get(key):
        return gauge.get(key) if isinstance(gauge, dict) else getattr(gauge, key, None)

    gauge_id = get("id")
    used_bp = get("used_bp")
    if not isinstance(gauge_id, str) or not gauge_id.strip():
        return None
    if type(used_bp) is not int or not 0 <= used_bp <= 10_000:
        return None
    label = get("label")
    label = label.strip() if isinstance(label, str) else ""
    return QuotaWindow(
        label=_GAUGE_TITLES.get(gauge_id, label or gauge_id),
        used_percent=used_bp / 100,
        reset_at=_gauge_reset_iso(get("resets_at_ms")),
    )


def _credit_balance(access) -> Optional[AccountBalance]:
    total = amount(getattr(access, "total_usable_credits", None))
    if total is None:
        return None
    granted = amount(getattr(access, "subscription_credits_remaining", None))
    topped_up = amount(getattr(access, "purchased_credits_remaining", None))
    return AccountBalance(
        currency="USD",
        total_balance=format(total, "f"),
        granted_balance=format(granted, "f") if granted is not None else None,
        topped_up_balance=format(topped_up, "f") if topped_up is not None else None,
    )


def _legacy_money_window(subscription, balance: AccountBalance) -> Optional[QuotaWindow]:
    monthly = amount(getattr(subscription, "monthly_credits", None))
    remaining = amount(getattr(subscription, "credits_remaining", None))
    rollover = amount(getattr(subscription, "rollover_credits", None))
    total = Decimal(balance.total_balance)
    # The grant is a wallet denominator only when it is the entire wallet.
    # A spend cap, rollover or remaining top-up doesn't give an opening balance.
    if (monthly is not None and monthly > 0 and rollover == 0
            and balance.topped_up_balance is not None and Decimal(balance.topped_up_balance) == 0
            and balance.granted_balance is not None and Decimal(balance.granted_balance) == remaining == total
            and total <= monthly):
        used = 100.0 if total <= 0 else float((monthly - total) / monthly * 100)
        reset = getattr(subscription, "current_period_end", None)
        return QuotaWindow("Money", used, reset if isinstance(reset, str) else None)
    return None


def _claim(account, name):
    claims = getattr(account, "raw_claims", None)
    return claims.get(name) if isinstance(claims, dict) else None


def _format_rate_limit(value) -> Optional[str]:
    number = amount(value)
    if number is None or number < 0:
        return None
    number = float(number)
    if number >= 1_000_000:
        return f"{number / 1_000_000:g}M"
    if number >= 1_000:
        return f"{number / 1_000:g}k"
    return f"{number:g}"


def _free_tool_pool(account) -> list[str]:
    from dataclasses import fields, is_dataclass

    coverage = getattr(getattr(account, "tool_access", None), "coverage", None)
    if isinstance(coverage, dict):
        items = coverage.items()
    elif is_dataclass(coverage):
        items = ((f.name, getattr(coverage, f.name)) for f in fields(coverage))
    else:
        return []
    pretty = {"browser_use": "browser-use", "fal_video": "fal-video", "openai_audio": "openai-audio"}
    return sorted(pretty.get(str(k), str(k)) for k, v in items if v is True)


def account_to_result(account) -> QuotaResult:
    if getattr(account, "source", None) == "error":
        return build_unavailable("nous", "fetch-error")
    if not getattr(account, "logged_in", False):
        return build_unavailable("nous", "not-logged-in")
    if getattr(account, "source", None) != "account_api" or not getattr(account, "fresh", False):
        return build_unavailable("nous", "fetch-error")

    subscription = getattr(account, "subscription", None)
    balance = _credit_balance(getattr(account, "paid_service_access_info", None))
    result = QuotaResult(label="nous", plan=getattr(subscription, "plan", None) or None)
    if balance is not None:
        result.account_balances.append(balance)

    window = getattr(account, "usage_window", None)
    if window is not None:
        # On usage-window plans the wallet is separate from all allowances,
        # even when the response omits the gauges or reports a paused plan.
        gauges = getattr(window, "gauges", None)
        if isinstance(gauges, (list, tuple)):
            for gauge in gauges:
                row = _gauge_window(gauge)
                if row is not None:
                    result.windows.append(row)
        paused = getattr(window, "paused_reason", None)
        if isinstance(paused, str) and paused:
            result.details.append(f"Included usage paused: {paused}")
        else:
            notes = [f"{label} {'on' if value else 'off'}" for label, value in (
                ("Auto top-up", getattr(window, "auto_top_up_enabled", None)),
                ("Keep going on credits", getattr(window, "keep_going_on_credits", None)),
            ) if isinstance(value, bool)]
            if notes:
                result.details.append("\u00a0\u00a0\u00a0•\u00a0\u00a0\u00a0".join(notes))
    else:
        if balance is not None:
            money = _legacy_money_window(subscription, balance)
            if money is not None:
                result.windows.append(money)
        # Preserve the non-window plans' status/entitlement details. These
        # claims are not measured free usage or a basis for a percentage.
        spend = amount(_claim(account, "member_spend_usd"))
        if spend is not None:
            suffix = " (no cap reported)" if amount(_claim(account, "member_spend_cap_usd")) is None else ""
            result.details.append(f"Spend this period: ${spend:.2f}{suffix}")
        tier = amount(_claim(account, "subscription_tier"))
        if result.plan is None and tier is not None and tier >= 0 and tier == int(tier):
            result.plan = f"Tier {int(tier)}"
        rate_limits = []
        for claim, unit in (("rate_limit_rpm", "RPM"), ("rate_limit_tpm", "TPM"), ("rate_limit_rph", "RPH")):
            formatted = _format_rate_limit(_claim(account, claim))
            if formatted is not None:
                rate_limits.append(f"{formatted} {unit}")
        if rate_limits:
            result.details.append("Rate limits: " + " · ".join(rate_limits))
        if getattr(account, "paid_service_access", None) is False:
            if not result.has_data():
                result.plan = result.plan or "Free"
                result.details.extend(("Free tier - free models only", "Rate ceiling: 50 RPM / 500k TPM (published)"))
                pool = _free_tool_pool(account)
                if pool:
                    result.details.append("Tool pool: " + ", ".join(pool))
            elif balance is None or Decimal(balance.total_balance) <= 0:
                result.details.append("Status: access depleted - top up to restore")

    return result if result.has_data() else build_unavailable("nous", "no-data")


def fetch_nous_quota() -> QuotaResult:
    try:
        from hermes_cli.nous_account import get_nous_portal_account_info
    except ImportError:
        return build_unavailable("nous", "fetcher-unavailable")
    try:
        return account_to_result(get_nous_portal_account_info(force_fresh=True))
    except Exception:
        return build_unavailable("nous", "fetch-error")
