"""
An account's type is one of a fixed set, because rules, wallet pairing and balances each act on particular ones
and would silently do nothing for a type they have not heard of.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from backend.db.database import get_db
from backend.services.account_balances import NORMAL_BALANCE_SIDE
from backend.services.account_types import ACCOUNT_TYPES, provider_account_type
from backend.tests._api_client import api_client

FRONTEND_LIST = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "accountTypes.js"


class AccountTypeTests(unittest.TestCase):
    def test_the_backend_and_the_interface_list_the_same_types(self):
        text = FRONTEND_LIST.read_text(encoding="utf-8").split("export const ACCOUNT_TYPES = [")[1].split("\n]")[0]
        self.assertEqual(set(re.findall(r"value: '(\w+)'", text)), set(ACCOUNT_TYPES))
        self.assertLessEqual(set(NORMAL_BALANCE_SIDE), set(ACCOUNT_TYPES))

    def test_an_unknown_type_is_refused_wherever_an_account_is_made_or_edited(self):
        with api_client() as (client, _path):
            account_id = client.post("/api/accounts", json={"name": "Everyday", "type": "savings"}).json()["id"]
            answers = [
                client.post("/api/accounts", json={"name": "Second", "type": "banana"}),
                client.patch(f"/api/accounts/{account_id}", json={"type": "banana"}),
                client.post("/api/import-export/profiles", json={
                    "name": "Source", "column_map": {}, "new_account": {"name": "Third", "type": "banana"}}),
            ]
            self.assertEqual([a.status_code for a in answers], [400, 400, 400], [a.text for a in answers])
            with get_db() as conn:
                self.assertEqual([r["type"] for r in conn.execute("SELECT type FROM account")], ["savings"])

    def test_a_providers_own_type_is_read_as_the_nearest_one(self):
        # The provider's word is not the user's to correct, so an account is still made.
        self.assertEqual([provider_account_type(t) for t in ("credit", "brokerage", "novel", None)],
                         ["credit", "investment", "other", None])


if __name__ == "__main__":
    unittest.main()
