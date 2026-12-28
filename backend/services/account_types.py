# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The account types there are. Rules, wallet pairing and balances each act on particular ones, and do nothing for a
type they have not heard of, so an unknown one is refused rather than stored. The interface lists the same types
(`frontend/src/lib/accountTypes.js`).
"""

from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

ACCOUNT_TYPES = ("credit", "depository", "p2p", "paypal", "amazon", "investment", "savings", "loan", "other")

# A provider's words for a type listed above.
_PROVIDER_NAMES = {"brokerage": "investment"}


def require_account_type(value: str) -> str:
    """The type, refused unless it is one of `ACCOUNT_TYPES`."""
    account_type = value.strip()
    if account_type not in ACCOUNT_TYPES:
        raise HTTPException(status_code=400, detail=f'Unknown account type "{account_type}".')
    return account_type


def provider_account_type(value: Optional[str]) -> Optional[str]:
    """The type to store for one a data connection reports, or None where it reports none. A type the app does not
    have is `other`, since refusing it would leave the account's transactions nowhere to go."""
    reported = (value or "").strip().lower()
    if not reported:
        return None
    reported = _PROVIDER_NAMES.get(reported, reported)
    return reported if reported in ACCOUNT_TYPES else "other"
