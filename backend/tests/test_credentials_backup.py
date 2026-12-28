"""
The credentials a backup carries: ciphertext, and the vault slots that open it.

The export copies ciphertext, so it needs no open vault, and it carries the key material beside it, since the
ciphertext lives in the data DB and the key that opens it in the control DB and a file with only one half
restores nowhere. The invariant these tests defend is narrow and absolute: **no usable secret ever appears in
the file.** Restoring one is in `test_accounts_backup.py`.
"""

from __future__ import annotations

import io
import json
import base64
import unittest
import zipfile

from backend.db.database import get_db
from backend.routers.import_export.backup import ACCOUNTS_CREDENTIALS_MEMBER
from backend.services import crypto_service as cs
from backend.tests._api_client import STRONG_PASSPHRASE, api_client, exported_credentials, in_browser_session

PASSPHRASE = STRONG_PASSPHRASE
OTHER_PASSPHRASE = "a-different-strong-passphrase"
TOKEN = "access-sandbox-TEST-TOKEN"
APP_SECRET = "app-secret-value"


class CredentialsBackupTests(unittest.TestCase):
    def setUp(self):
        cs.lock_all()

    def tearDown(self):
        cs.lock_all()

    # ---- fixtures -------------------------------------------------------

    def _user_id(self, client) -> str:
        return client.get("/api/auth/status").json()["user"]["id"]

    def _seed(self, client) -> str:
        """A vaulted install holding one connection credential and one app-level provider secret."""
        client.post("/api/auth/vault/set-passphrase", json={"passphrase": PASSPHRASE})
        user_id = self._user_id(client)
        with in_browser_session(client):
            credential, credential_enc = cs.encrypt_connection_credential(
                {"id": user_id}, "plaid", "ext-1", TOKEN,
            )
        with get_db() as conn:
            conn.execute(
                "INSERT INTO connection (id, provider, external_id, credential, credential_enc, institution)"
                " VALUES ('conn-1', 'plaid', 'ext-1', ?, ?, 'Northgate Bank')",
                (credential, credential_enc),
            )
        client.post("/api/providers/plaid/config", json={"client_id": "cid", "secret": APP_SECRET})
        return user_id

    def _export(self, client) -> dict:
        """The credentials and slots a backup taken now carries."""
        return exported_credentials(client)

    # ---- the reported bug -----------------------------------------------

    def test_export_succeeds_with_the_vault_locked(self):
        # The bug, at its source. Nothing here needs the DEK — the export copies ciphertext — so a locked
        # vault must not be an error, and there is no 423 for the UI to mishandle in the first place.
        with api_client() as (client, _):
            self._seed(client)
            client.post("/api/auth/vault/lock")
            payload = self._export(client)

        self.assertTrue(payload["connections"][0]["credential_enc"])
        self.assertTrue(payload["vault_slots"][0]["wrapped_private_key"])
        self.assertTrue(payload["vault_slots"][0]["sealed_dek"])

    # ---- knowing which backups a passphrase change would strand ----------

    def test_an_export_is_recorded_against_the_wrapping_it_carried(self):
        # A credentials backup outlives the app's memory of it: change the passphrase and the DEK is
        # rewrapped, leaving the file restorable only with the old passphrase, permanently. The record is
        # what lets the change dialog name the file by date rather than issue a caution about backups
        # in general.
        with api_client() as (client, _):
            self._seed(client)
            self.assertEqual(client.get("/api/auth/vault/credentials-backups").json()["backups"], [],
                             "nothing is at stake before an export is taken")
            self._export(client)
            backups = client.get("/api/auth/vault/credentials-backups").json()["backups"]
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0]["exported_at"])

    def test_changing_the_passphrase_drops_the_backup_out_of_the_at_stake_list(self):
        # The other side of the same fact, and the reason the lookup matches on the fingerprint rather
        # than listing every export: once the change has happened, that file is already stranded, and
        # warning about it at the *next* change would be noise at the moment a decision is being weighed.
        with api_client() as (client, _):
            self._seed(client)
            self._export(client)
            r = client.post("/api/auth/vault/change-passphrase",
                            json={"old_passphrase": PASSPHRASE, "new_passphrase": OTHER_PASSPHRASE})
            self.assertEqual(r.status_code, 200, r.text)
            backups = client.get("/api/auth/vault/credentials-backups").json()["backups"]
        self.assertEqual(backups, [])

    def test_the_record_holds_no_key_material(self):
        # It only ever answers "same wrapping?", so it must not be a place the wrap, the DEK or the
        # passphrase can be read back out of.
        with api_client() as (client, _):
            self._seed(client)
            payload = self._export(client)
            user_id = self._user_id(client)
            fingerprint = cs.current_wrapped_dek_fingerprint(user_id)
        self.assertEqual(fingerprint, cs.exported_slots_fingerprint(payload["vault_slots"]))
        self.assertNotIn(payload["vault_slots"][0]["wrapped_private_key"], fingerprint)
        self.assertNotIn(PASSPHRASE, fingerprint)

    def test_the_fingerprint_tracks_the_wrapping_a_change_replaces(self):
        # Which field it is taken over is load-bearing, and the two candidates disagree exactly here:
        # a passphrase change rewraps the slot's private key and leaves the DEK's seal byte-identical.
        # Fingerprinting the seal would report "nothing changed" after precisely the event this record
        # exists to detect, silently keeping stranded backups on the at-stake list forever.
        with api_client() as (client, _):
            self._seed(client)
            before = self._export(client)
            client.post("/api/auth/vault/change-passphrase",
                        json={"old_passphrase": PASSPHRASE, "new_passphrase": OTHER_PASSPHRASE})
            after = self._export(client)
        self.assertEqual(before["vault_slots"][0]["sealed_dek"], after["vault_slots"][0]["sealed_dek"])
        self.assertNotEqual(
            cs.exported_slots_fingerprint(before["vault_slots"]),
            cs.exported_slots_fingerprint(after["vault_slots"]),
        )

    def test_no_usable_secret_appears_anywhere_in_the_file(self):
        # The invariant the whole format change exists for. Asserted over the serialized bytes rather
        # than field-by-field, so a secret added to a new field in future still trips it.
        with api_client() as (client, _):
            self._seed(client)
            payload = self._export(client)

        serialized = json.dumps(payload)
        self.assertNotIn(TOKEN, serialized)
        self.assertNotIn(APP_SECRET, serialized)
        self.assertEqual(payload["connections"][0]["credential"], "")
        self.assertEqual(payload["provider_configs"][0]["secret"], "")
        # client_id is semi-public and deliberately stays readable.
        self.assertEqual(payload["provider_configs"][0]["client_id"], "cid")

    # ---- every way the exporter opens the vault -------------------------
    #
    # A file carries each member's passphrase, recovery code and passkey slots, so whichever of those
    # secrets survives the loss of the machine reopens it.

    SITE = "https://luma.local"
    PRF = base64.b64encode(b"\x5a" * 32).decode()

    def _seed_with_every_method(self, client) -> str:
        """The usual seed, plus a recovery code and a passkey registered at `SITE`. Returns the code."""
        self._seed(client)
        code = client.post("/api/auth/vault/recovery-code").json()["recovery_code"]
        r = client.post("/api/auth/vault/passkey/register", json={
            "credential_id": "cred-1", "prf_output": self.PRF, "prf_salt": "c2FsdA==", "label": "Laptop",
        })
        self.assertEqual(r.status_code, 200, r.text)
        return code

    def test_the_file_carries_the_exporters_recovery_code_and_passkeys(self):
        with api_client(base_url=self.SITE) as (client, _):
            self._seed_with_every_method(client)
            payload = self._export(client)
        methods = [s["method"] for s in payload["vault_slots"]]
        self.assertEqual(methods, ["passphrase", "recovery", "passkey"])
        recovery, passkey = payload["vault_slots"][1], payload["vault_slots"][2]
        self.assertTrue(recovery["issued_at"], "so a restore can say which kept code opens it")
        self.assertEqual(passkey["rp_id"], "luma.local", "so a restore elsewhere can name where it works")

    def test_a_passkey_host_carried_as_a_digest_by_an_older_file_still_matches(self):
        # Files already in people's backup folders carry a salted digest of the host instead of its name.
        salt = b"\x07" * 16
        older = {"method": "passkey", "site": {"salt": base64.b64encode(salt).decode(),
                                               "digest": cs._site_digest(salt, "luma.local")}}
        self.assertEqual(cs.exported_passkey_answers_at(older, {"localhost", "luma.local"}), "luma.local")
        self.assertFalse(cs.exported_passkey_registered_elsewhere(older, {"luma.local"}))
        self.assertTrue(cs.exported_passkey_registered_elsewhere(older, {"localhost"}))

    # ---- the passphrase a file carries -----------------------------------

    def _left_out(self, client):
        """Why an unencrypted backup leaves this user's passphrase out, or None."""
        status = client.get("/api/import-export/backup/status").json()
        own = next((p for p in status["passphrases_left_out"] if p["own"]), None)
        return own and own["code"]

    def test_no_backup_carries_a_passphrase_that_fails_the_current_rule(self):
        # An unencrypted file is open to offline guessing wherever it is kept, so a passphrase in it is
        # held to the rule in force, judged at the last unlock, the only moment it can be. With no other
        # way in, the backup is still written, without the credentials.
        from unittest import mock

        with api_client() as (client, _):
            with mock.patch.object(cs, "passphrase_shortfall", return_value=None):
                client.post("/api/auth/vault/set-passphrase", json={"passphrase": "passwordpassword1234"})
            client.post("/api/auth/vault/lock")
            client.post("/api/auth/vault/unlock", json={"passphrase": "passwordpassword1234"})

            self.assertEqual(self._left_out(client), "weak_passphrase")
            r = client.get("/api/import-export/backup")
            self.assertEqual(r.status_code, 200, r.text)
            with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
                self.assertNotIn(ACCOUNTS_CREDENTIALS_MEMBER, zf.namelist())
            tasks = client.get("/api/tasks").json()
            self.assertIn("vault_passphrase_change", [t["id"] for t in tasks["tasks"]])

    def test_a_passphrase_not_yet_checked_under_the_current_rule_is_asked_for_by_a_dismissable_task(self):
        # Nothing is known to be wrong, so the reminder can be put away; an unencrypted backup still leaves
        # the passphrase out until it is typed, whether or not it is.
        from backend.db import control_database as cdb

        with api_client() as (client, _):
            self._seed(client)
            with cdb.get_control_db() as conn:
                conn.execute("UPDATE vault_slot SET strength_basis = 'rule-1'")
            self.assertTrue(client.get("/api/auth/status").json()["user"]["vault_passphrase_needs_check"])
            task = next(t for t in client.get("/api/tasks").json()["tasks"] if t["id"] == "vault_passphrase_check")
            self.assertEqual(client.post(f"/api/tasks/dismiss/{task['dismiss_key']}").status_code, 200)
            self.assertNotIn("vault_passphrase_check", [t["id"] for t in client.get("/api/tasks").json()["tasks"]])
            self.assertEqual(self._left_out(client), "passphrase_unchecked")

            client.post("/api/auth/vault/lock")
            client.post("/api/auth/vault/unlock", json={"passphrase": PASSPHRASE})
            self.assertFalse(client.get("/api/auth/status").json()["user"]["vault_passphrase_needs_check"])
            self.assertIsNone(self._left_out(client))

    def test_the_developer_tool_puts_a_passphrase_in_the_state_a_rule_change_leaves_it_in(self):
        # Its only use is exercising the check, so it is tested by the check working against it: if what it
        # writes stopped reading as unchecked, the tool would succeed and change nothing. Absent unless
        # developer options are on, since it touches every member's slot.
        from unittest import mock
        from backend import app_config

        with api_client() as (client, _):
            self._seed(client)
            path = "/api/auth/vault/developer/mark-passphrases-unchecked"
            with mock.patch.object(app_config, "developer_options_enabled", return_value=False):
                self.assertEqual(client.post(path).status_code, 404)
            self.assertIsNone(self._left_out(client))

            with mock.patch.object(app_config, "developer_options_enabled", return_value=True):
                r = client.post(path)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()["user"]["vault_passphrase_needs_check"])
            # As the restart that brings a rule change does.
            self.assertFalse(r.json()["user"]["vault_unlocked"])
            self.assertEqual(self._left_out(client), "passphrase_unchecked")

            client.post("/api/auth/vault/unlock", json={"passphrase": PASSPHRASE})
            self.assertIsNone(self._left_out(client))


if __name__ == "__main__":
    unittest.main()
