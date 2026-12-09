# SPDX-FileCopyrightText: 2026 Jeffrey Orlin
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
The token vault's endpoints, under `/auth/vault`: passphrase setup and change, unlock and lock, recovery
and reset, access requests and rotation, and the vault passkeys.

Kept apart from sign-in, two-factor and the sign-in passkeys in `routers/auth.py`, which is the other
side of the same session: those decide who the user is, these open the key the provider credentials are
encrypted under. A route that takes a secret able to open the vault carries
`transport.require_protected_vault_link` (`docs/security-model.md` → *Transport security*).
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from backend import app_config, transport
from backend.authorization import require_admin_or_local
from backend.db.control_database import (
    credentials_exports_any,
    credentials_exports_for_fingerprint,
    record_credentials_reissued,
    rename_vault_passkey,
)
from backend.db.database import get_db
from backend.routers.auth import (
    VAULT,
    PasskeyRenameRequest,
    begin_attempt,
    require_current_user,
    session_payload,
    wrong_secret,
)
from backend.runtime_config import app_name
from backend.services import app_passkey, attempt_limiter, crypto_service
from backend.services.exposure_response import REISSUED, SyncInProgress, app_secrets_to_rotate, reissue_all_credentials
from backend.services.vault_reset import revoke_all_credentials, unfinished

router = APIRouter()


class VaultPassphraseRequest(BaseModel):
    passphrase: str


class VaultChangePassphraseRequest(BaseModel):
    old_passphrase: str
    new_passphrase: str


class VaultRecoverRequest(BaseModel):
    # Both halves arrive together on purpose: recovery is one operation, so there is no window in which
    # the code has been spent and the replacement passphrase has not yet been set. See
    # `crypto_service.recover_with_code`.
    code: str
    new_passphrase: str


class VaultPasskeyPassphraseRequest(BaseModel):
    # The passkey counterpart of `VaultRecoverRequest`, and one request for the same reason: the proof
    # and the replacement travel together, so no ceremony is ever spent with no passphrase set.
    credential_id: str
    prf_output: str
    new_passphrase: str


class VaultReenrolRequest(BaseModel):
    new_passphrase: str


class VaultResetRequest(BaseModel):
    # 'lost' or 'compromised'. The two paths differ in what they can promise — only a compromised
    # passphrase can still open the vault, and only an open vault can revoke anything — and in whether
    # another member's working slot is a reason to refuse. The user is the only one who knows which.
    reason: str
    # The typed confirmation. Checked server-side as well as in the dialog because this is the one
    # irreversible operation in the app and the endpoint is reachable without it.
    confirm: str = ""


class VaultRotateRequest(BaseModel):
    # `crypto_service.ROTATION_REASONS`: 'replaced' to end someone's access, 'routine' otherwise. Only the
    # user knows which, and it decides whether backups under the old key still restore their credentials.
    reason: str


class VaultPasskeyRegisterRequest(BaseModel):
    # `prf_output` is the authenticator's PRF result for `prf_salt`, base64. It is the unlock secret
    # itself — the exact counterpart of a passphrase in the request above — and is never stored.
    credential_id: str
    prf_output: str
    prf_salt: str
    label: str | None = None


class VaultPasskeyUnlockRequest(BaseModel):
    credential_id: str
    prf_output: str


def _weak_passphrase_error(exc: crypto_service.WeakPassphrase) -> HTTPException:
    """The floor stated as data, not only as prose.

    Which part failed (`reason`), the length a client gates on, and the estimator's own advice, so a
    client can say what to change rather than parse a sentence — and a client that fell out of step with
    the server would either block a passphrase the server accepts or offer one it refuses, both of which
    look like a bug in the vault. `code` is what the UI keys on; the message is for anything that only
    shows text."""
    return HTTPException(status_code=400, detail={
        "code": "weak_passphrase",
        **exc.shortfall,
        "min_length": crypto_service.VAULT_PRODUCTION_MIN_LEN,
    })


@router.post("/passphrase-strength", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_passphrase_strength(body: VaultPassphraseRequest, request: Request):
    """Whether a passphrase being chosen clears the floor, asked while it is typed.

    The guessability half of the floor is an estimate from dictionaries that live only on the server, and
    a second estimator in the browser would disagree with it at the margin — the drift the served length
    exists to prevent. So the dialog asks here. Nothing is stored or limited: this verifies no secret, and
    the same passphrase reaches the server anyway when it is submitted."""
    require_current_user(request)
    assessment = crypto_service.passphrase_assessment(body.passphrase)
    return {"acceptable": assessment["shortfall"] is None, **assessment}


def _proof_required_error(exc: Exception) -> HTTPException:
    """The refusal that asks for a secret to be presented again.

    Its own code rather than `423 vault_locked`: the vault is open, and an unlock dialog would have
    nothing to do. The client answers this by proving — a passphrase or a passkey — and retrying.
    """
    return HTTPException(status_code=403, detail={
        "code":    "proof_required",
        "message": str(exc) or "Confirm your passphrase or passkey to change how this vault is opened",
    })


@router.post("/set-passphrase", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_set_passphrase(body: VaultPassphraseRequest, request: Request):
    # Set (or replace) this user's vault passphrase. The first passphrase in the workspace mints the
    # DEK; re-setting your own re-seals it (requires being unlocked). For anyone else this is an
    # *enrollment* — the slot is written and waits for a member to grant it, which the response reports
    # as `vault_access_pending` rather than as a failure.
    user = require_current_user(request)
    try:
        crypto_service.set_passphrase(user["id"], body.passphrase)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "The vault could not be opened")
    # Before the ValueError arm below, which it subclasses — reversed, the typed body would never be sent.
    except crypto_service.WeakPassphrase as exc:
        raise _weak_passphrase_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"user": session_payload(user)}


@router.get("/credentials-backups")
def vault_credentials_backups(request: Request):
    """Credentials backups written against the wrapping the vault has *now* — the ones a passphrase
    change is about to strand, newest first.

    Only these, never the full export history: a backup taken under a previous passphrase was already
    stranded by an earlier change, and repeating that is noise at the moment a user is being asked to
    weigh a decision. An empty list is not "no backups exist" — it is "none that this change would
    break, as far as anything recorded knows" — which is why the dialog keeps a general caution for
    files that predate this record.
    """
    user = require_current_user(request)
    fingerprint = crypto_service.current_wrapped_dek_fingerprint(user["id"])
    exports = credentials_exports_for_fingerprint(fingerprint) if fingerprint else []
    return {"backups": [{"exported_at": e["exported_at"]} for e in exports]}


@router.post("/change-passphrase", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_change_passphrase(body: VaultChangePassphraseRequest, request: Request):
    user = require_current_user(request)
    begin_attempt(VAULT, user["id"])
    try:
        crypto_service.change_passphrase(user["id"], body.old_passphrase, body.new_passphrase)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "No vault passphrase is set")
    except crypto_service.IncorrectSecret as exc:
        raise wrong_secret(VAULT, user["id"], HTTPException(status_code=400, detail=str(exc)))
    except crypto_service.WeakPassphrase as exc:
        raise _weak_passphrase_error(exc)
    except ValueError as exc:
        # An empty new passphrase.
        raise HTTPException(status_code=400, detail=str(exc))
    attempt_limiter.succeeded(VAULT, user["id"])
    return {"user": session_payload(user)}


@router.post("/unlock", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_unlock(body: VaultPassphraseRequest, request: Request):
    user = require_current_user(request)
    begin_attempt(VAULT, user["id"])
    try:
        crypto_service.unlock(user["id"], body.passphrase)
    except crypto_service.VaultAccessPending as exc:
        # The passphrase was right; there is simply nothing granted to it yet.
        attempt_limiter.succeeded(VAULT, user["id"])
        raise _access_pending_error(exc)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "No vault passphrase is set")
    except crypto_service.IncorrectSecret as exc:
        raise wrong_secret(VAULT, user["id"], HTTPException(status_code=400, detail=str(exc)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    attempt_limiter.succeeded(VAULT, user["id"])
    return {"user": session_payload(user)}


@router.post("/lock")
def vault_lock(request: Request):
    user = require_current_user(request)
    crypto_service.lock(user["id"])
    return {"user": session_payload(user)}


@router.post("/developer/mark-passphrases-unchecked")
def vault_mark_passphrases_unchecked(request: Request):
    """Developer options: mark every member's passphrase as not yet checked under the current strength
    rule and lock every session (`crypto_service.mark_passphrases_unchecked`). Every member's, so
    administrator-only."""
    if not app_config.developer_options_enabled():
        raise HTTPException(status_code=404, detail="Developer options are not enabled")
    require_admin_or_local(request)
    user = require_current_user(request)
    marked = crypto_service.mark_passphrases_unchecked()
    return {"marked": marked, "user": session_payload(user)}


# --- Recovery: the rung between "ask another member" and "destroy it" -----------------------------
#
# On a multi-user workspace a forgotten passphrase was already survivable — another member re-enrols the
# stuck user and no credential moves. A single-user install had nothing between that and the destructive
# reset below, which is the gap a recovery code closes.

RESET_CONFIRM_PHRASE = "RESET VAULT"


@router.post("/recovery-code", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_issue_recovery_code(request: Request):
    """Mint a recovery code, replacing any current one, and return it **once**.

    The only response that ever carries the code in the clear: it is stretched into a KEK and stored as a
    slot, never as anything the server can read back, so a user who loses it regenerates rather than
    retrieves. Requires the vault unlocked, like enrollment and rotation, because the code has to carry
    the DEK and only an unlocked member holds it.
    """
    user = require_current_user(request)
    try:
        code = crypto_service.issue_recovery_code(user["id"])
    except crypto_service.ProofRequired as exc:
        raise _proof_required_error(exc)
    except crypto_service.VaultLocked:
        raise HTTPException(status_code=423, detail={
            "code":    "vault_locked",
            "message": "Unlock the vault to issue a recovery code.",
        })
    return {"recovery_code": code, "user": session_payload(user)}


@router.post("/recover", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_recover(body: VaultRecoverRequest, request: Request):
    """Open the vault with a recovery code and set a new passphrase, in one step.

    One request rather than unlock-then-change so there is no window in which the code has been consumed
    and no replacement passphrase exists yet — the failure that would otherwise leave a user with neither.
    The DEK is unchanged, so nothing is re-encrypted and **no connection needs re-linking**; a fresh code
    comes back, so forgetting the replacement is not a return to the dead end.
    """
    user = require_current_user(request)
    begin_attempt(VAULT, user["id"])
    try:
        code = crypto_service.recover_with_code(user["id"], body.code, body.new_passphrase)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail={
            "code":    "no_recovery_code",
            "message": str(exc) or "No recovery code has been issued for this vault.",
        })
    # Before the ValueError arm it subclasses, exactly as in `set-passphrase` — reversed, the typed body
    # carrying the two numbers the dialog gates on would never be sent.
    except crypto_service.WeakPassphrase as exc:
        raise _weak_passphrase_error(exc)
    except crypto_service.IncorrectSecret:
        # Deliberately not echoed back with its internal wording ("incorrect passphrase"), which would
        # send the user looking for the wrong field.
        raise wrong_secret(VAULT, user["id"], HTTPException(status_code=400, detail={
            "code":    "bad_recovery_code",
            "message": "That recovery code was not recognized.",
        }))
    except ValueError as exc:
        # An empty new passphrase.
        raise HTTPException(status_code=400, detail=str(exc))
    attempt_limiter.succeeded(VAULT, user["id"])
    return {"recovery_code": code, "user": session_payload(user)}


# --- The destructive reset ------------------------------------------------------------------------

@router.post("/passkey/set-passphrase", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_passkey_set_passphrase(body: VaultPasskeyPassphraseRequest, request: Request):
    """Prove with a passkey and set a new passphrase, in one step.

    The passkey sibling of `/vault/recover`, and the answer to a gap the ladder had: a passkey opened
    the vault but could not replace the passphrase, so a passkey holder who had forgotten theirs had to
    lock themselves out on purpose to reach a recovery code. It also serves a passkey-only member
    setting a *first* passphrase, which `set-passphrase` no longer does.

    The DEK is unchanged, so nothing is re-encrypted and **no connection needs re-linking**.
    """
    user = require_current_user(request)
    try:
        owner_id = crypto_service.set_passphrase_with_passkey(
            body.credential_id, body.prf_output, body.new_passphrase,
        )
    except crypto_service.VaultAccessPending as exc:
        raise _access_pending_error(exc)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "That passkey is not registered")
    # Before the ValueError arm it subclasses, exactly as in `set-passphrase`.
    except crypto_service.WeakPassphrase as exc:
        raise _weak_passphrase_error(exc)
    except ValueError:
        # A wrong PRF output is the only ValueError `_open_slot` raises here, and its internal wording
        # ("incorrect passphrase") would send the user looking at the wrong thing entirely.
        raise HTTPException(status_code=400, detail={
            "code":    "bad_passkey",
            "message": "That passkey did not open the vault.",
        })
    if owner_id != user["id"]:
        # Same rule as the passkey unlock: the credential opened someone else's slot, and a signed-in
        # user must not end up operating the vault as a different identity.
        crypto_service.lock(owner_id)
        raise HTTPException(status_code=403, detail="That passkey belongs to a different user")
    return {"user": session_payload(user)}


@router.post("/reenrol", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_reenrol(body: VaultReenrolRequest, request: Request):
    """Ask to be let back in: replace an unopenable passphrase slot with a pending one.

    The rung for a member whose access is intact but whose secret is gone. Nothing here can seal the
    DEK — nothing here can reach it — so the new slot opens nothing until an unlocked member approves
    it, at which point the DEK is unchanged and no data source is reconnected.
    """
    user = require_current_user(request)
    try:
        crypto_service.request_reenrolment(user["id"], body.new_passphrase)
    except crypto_service.VaultLocked as exc:
        # Nobody else could ever grant it, so this would be a self-brick rather than a request.
        raise HTTPException(status_code=409, detail={
            "code":    "no_one_can_grant",
            "message": str(exc),
        })
    except crypto_service.WeakPassphrase as exc:
        raise _weak_passphrase_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"user": session_payload(user)}


@router.get("/reset-preview")
def vault_reset_preview(request: Request):
    """Everything the reset dialog must say *before* the user commits, gathered in one call.

    Assembled server-side because it is one decision: what it costs, and — first — the free alternatives
    that mean it should not happen at all. A client stitching this together from four endpoints could
    render the warning while still waiting on the rung that makes it unnecessary.
    """
    user = require_current_user(request)
    with get_db() as conn:
        connections = conn.execute("SELECT COUNT(*) FROM connection").fetchone()[0]
    return {
        "connections": connections,
        # The ladder's rungs, in the order the dialog must offer them. Each is a reason *not* to reset —
        # a reason, not a bar: the reset proceeds if the user says none of them apply.
        #
        # Named rather than counted. "Somebody else can open this vault" is not something a user can act
        # on; "frances can" is, and the whole content of this rung is who to go and ask.
        "other_members_can_unlock": [
            {"user_id": m["user_id"], "display_name": m["display_name"]}
            for m in crypto_service.vault_members() if m["user_id"] != user["id"]
        ],
        # The caller's *own* other ways in, which are the rung above asking anyone else at all — and the
        # one most easily forgotten, since somebody reaching this dialog is thinking about the passphrase.
        "own_passkeys": [p for p in crypto_service.user_passkey_slots(user["id"]) if not p["pending"]],
        "has_recovery_code": crypto_service.has_recovery_code(user["id"]),
        # Not limited to the current passphrase: a backup taken under a *previous* one is precisely the one
        # that still opens, which is the opposite of what the passphrase-change warning wants.
        "credentials_backups": crypto_service.credentials_backups_by_passphrase(),
        "confirm_phrase": RESET_CONFIRM_PHRASE,
    }


@router.post("/reset")
def vault_reset(body: VaultResetRequest, request: Request):
    """Destroy the vault and every credential sealed under it. Irreversible.

    **Admin-gated**, unlike unlocking or granting: those need the DEK and are therefore self-limiting,
    while this destroys shared workspace state and is exactly the control the model's "admin gates
    settings, not data" rule is about. Transactions, accounts, mappings and coverage are untouched —
    only the two encrypted columns are lost, and the connection rows that carry the expensive state
    survive so a re-link lands back on them.

    The compromise path revokes first and reports per connection rather than aborting: the credentials are
    being cleared regardless, so a provider that refuses leaves the user with something to finish, not a
    reason to stop. It runs locked as well, when nothing can be revoked and every connection is reported
    for the user to finish (`vault_reset`); a connection whose credential needs the app secret is never revoked.

    **Another member holding a slot does not block this.** It is a redirect the dialog leads with, by
    name, and a consequence reported back (`also_locked_out`) — not a refusal. See the note above
    `reset_vault` for why the block was removed.
    """
    user = require_admin_or_local(request)
    if body.confirm.strip().upper() != RESET_CONFIRM_PHRASE:
        raise HTTPException(status_code=400, detail={
            "code":    "confirmation_required",
            "message": f"Type {RESET_CONFIRM_PHRASE} to confirm.",
        })
    if body.reason not in ("lost", "compromised"):
        raise HTTPException(status_code=400, detail="Say whether the passphrase was lost or compromised")

    revocations: list[dict] = []
    app_secrets: list[dict] = []
    if body.reason == "compromised":
        revocations = revoke_all_credentials(user)
        app_secrets = app_secrets_to_rotate()

    # Who else this is about to lock out, captured before the slots are deleted — afterwards there is no
    # way to say whose access was destroyed, and it is the one consequence the caller cannot see coming
    # from their own screen.
    others = [m["display_name"] for m in crypto_service.vault_members() if m["user_id"] != user["id"]]
    try:
        result = crypto_service.reset_vault(user["id"], reason=body.reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        **result,
        "revocations": revocations,
        "unfinished": unfinished(revocations),
        "app_secrets_to_rotate": app_secrets,
        "also_locked_out": others,
        "user": session_payload(user),
    }


@router.post("/erase")
def vault_erase(request: Request):
    """Delete a vault that holds nothing, so the next passphrase starts a new one
    (`crypto_service.erase_empty_vault`). Admin-gated like the reset, since it ends every member's access;
    refused with 409 while a credential or app secret is stored."""
    user = require_admin_or_local(request)
    others = [m["display_name"] for m in crypto_service.vault_members() if m["user_id"] != user["id"]]
    try:
        crypto_service.erase_empty_vault()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"also_locked_out": others, "user": session_payload(user)}


@router.post("/reissue-credentials")
def vault_reissue_credentials(request: Request):
    """Respond to an exposed database without destroying anything: replace every connection's credential
    where its provider can, and report what is left for the user to do at each provider.

    Not admin-gated — it is the authority of connecting or syncing, and it cannot grant anyone anything: the
    connections keep working and only a copied credential stops. It needs the vault open, both to read each
    credential and to seal its replacement. See `services/exposure_response.py`.
    """
    user = require_current_user(request)
    locked = HTTPException(status_code=423, detail={
        "code":    "vault_locked",
        "message": "Unlock the vault so each credential can be replaced at its provider.",
    })
    if not crypto_service.is_unlocked(user["id"]):
        raise locked
    try:
        outcomes = reissue_all_credentials(user)
    except crypto_service.VaultLocked:
        # The vault locked part-way. Whatever was already reissued is stored, and running this again
        # simply reissues those once more.
        raise locked
    except SyncInProgress as exc:
        raise HTTPException(status_code=409, detail={"code": "sync_running", "message": str(exc)})
    # For the backup task (`routers/tasks.py` → `_backup_due_task`), only when something was replaced.
    if any(o["outcome"] == REISSUED for o in outcomes):
        record_credentials_reissued()
    return {
        "outcomes": outcomes,
        "app_secrets_to_rotate": app_secrets_to_rotate(),
        # A credentials backup made before now restores the credentials just retired, so the connections
        # it brings back would fail at their next sync. Worth a new one, and the result screen says so.
        "has_credentials_backups": bool(credentials_exports_any()),
    }


def _access_pending_error(exc: Exception) -> HTTPException:
    """A correct secret against a slot nobody has approved yet.

    Coded rather than folded into the generic locked/refused arms because it is the one vault failure a
    user cannot act on alone, and the two neighbouring stories both send them somewhere useless — "wrong
    passphrase" invites retyping something that was never wrong, and "vault locked" invites unlocking a
    slot that has nothing in it."""
    return HTTPException(status_code=409, detail={
        "code":    "vault_access_pending",
        "message": str(exc) or "Vault access has not been approved yet.",
    })


# --- Vault access: enrollment, grant, revoke, rotate ----------------------------------------------
#
# Granting is deliberately **not** admin-gated: it is the same authority as connecting or syncing a data
# source (any member with the vault open), and gating it on admin would mean a household's only unlocked
# member could be unable to let anyone else in. Admin still governs *accounts*; this governs credentials.

@router.get("/access-requests")
def vault_access_requests(request: Request):
    """Who is waiting for vault access. Readable by any signed-in user — it names people already in the
    workspace and carries no key material — so the UI can show a waiting user their own request as well
    as show a member the queue."""
    require_current_user(request)
    return {"requests": crypto_service.pending_access_requests()}


@router.get("/members")
def vault_members(request: Request):
    """Who can open the vault. Readable by any signed-in user, like the request queue: it names people
    already in the workspace and carries no key material, and "who holds the credentials" is a question
    a household member is entitled to an answer to."""
    require_current_user(request)
    with get_db() as conn:
        # Whether anything is sealed under the vault, which decides whether it can be erased outright
        # (`/vault/erase`) or only reset.
        holds_secrets = crypto_service.holds_stored_secrets(conn)
    return {"members": crypto_service.vault_members(), "holds_secrets": holds_secrets}


@router.post("/access-requests/{slot_id}/approve")
def vault_approve_access(slot_id: str, request: Request):
    user = require_current_user(request)
    try:
        granted = crypto_service.grant_access(user["id"], slot_id)
    except crypto_service.ProofRequired as exc:
        raise _proof_required_error(exc)
    except crypto_service.VaultLocked:
        raise HTTPException(status_code=423, detail={
            "code":    "vault_locked",
            "message": "Unlock the vault to approve access for someone else.",
        })
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"granted": granted, "requests": crypto_service.pending_access_requests()}


@router.post("/access/{user_id}/revoke")
def vault_revoke_access(user_id: str, request: Request):
    """Remove someone's vault access. Admin-gated, unlike granting: this is the removal half of user
    management, and it is the one direction that can be performed against a person who is not present.
    Perimeter-off installs fall through the usual `require_admin_or_local` seam — with no sign-in there
    is no admin boundary to enforce, since anyone can already select any identity."""
    admin = require_admin_or_local(request)
    if admin.get("id") == user_id:
        # Revoking your own last slot is the "remove my only unlock method" footgun wearing another
        # label, and there is no recovery path behind it.
        raise HTTPException(status_code=400, detail="Use Vault settings to manage your own unlock methods")
    crypto_service.revoke_access(user_id)
    return {"ok": True}


@router.post("/rotate")
def vault_rotate(body: VaultRotateRequest, request: Request):
    """Replace the workspace key and re-encrypt every stored credential under it.

    Not admin-gated, for the same reason approving is not: it needs the DEK, and only an unlocked member
    has it. What it *does* need is for revocations to have happened first — rotation re-seals for the
    slots that remain, so removing access and then rotating is the order that ends a departed member's
    reach."""
    user = require_current_user(request)
    if body.reason not in crypto_service.ROTATION_REASONS:
        raise HTTPException(status_code=400, detail="Say whether the key is replaced to end someone's access")
    try:
        result = crypto_service.rotate_dek(user["id"], reason=body.reason)
    except crypto_service.VaultLocked:
        raise HTTPException(status_code=423, detail={
            "code":    "vault_locked",
            "message": "Unlock the vault to replace its key.",
        })
    except crypto_service.VaultDecryptError:
        raise HTTPException(status_code=409, detail={
            "code":    "vault_rotation_blocked",
            "message": "A stored credential could not be read with the current key, so it cannot be "
                       "re-encrypted. Reconnect the affected connection, then try again.",
        })
    # Every credentials backup made before now is under the key just retired. After a replacement that
    # ends someone's access its credentials are not restored (`crypto_service.UNTRUSTED_RETIREMENTS`), so
    # the result panel says a new one is needed; after a routine one they still are.
    return {"result": result, "user": session_payload(user),
            "has_credentials_backups": body.reason in crypto_service.UNTRUSTED_RETIREMENTS
            and bool(credentials_exports_any())}


# --- Passkey slots (WebAuthn PRF) -----------------------------------------------------------------
#
# The browser runs the ceremony; the backend only ever sees the PRF output, which it treats exactly as
# it treats a passphrase (see `crypto_service` for why no assertion is verified). What the backend does
# own is the two preconditions the browser can only report as opaque failures (`transport.passkey_context`).

@router.get("/passkey/params")
def vault_passkey_params(request: Request):
    """Everything the browser needs to run a registration or unlock ceremony.

    The registration salt is minted per call and echoed back by the client on register, rather than
    stored ahead of time: a salt only becomes meaningful once a credential exists to pair it with, and a
    ceremony the user abandons should leave nothing behind.
    """
    user = require_current_user(request)
    context = transport.passkey_context(request)
    # Labelled as the vault's, because a device shows one passkey list per host and sign-in keeps its own
    # passkeys there too; see `app_passkey.passkey_account_names`. The handle stays the account id: it is
    # what every existing vault passkey was registered under, and sign-in is the one that moved off it.
    user_name, display_name = app_passkey.passkey_account_names(user, "vault")
    return {
        **context,
        "user_handle":   user["id"],
        "user_name":     user_name,
        "display_name":  display_name,
        # The sign-in ceremony's `rp_name` too, so a device names both kinds of passkey for this host the
        # same way. From the server rather than the interface, whose name is fixed when it is built.
        "rp_name":       app_name(),
        "register_salt": crypto_service.new_passkey_salt(),
        # Registered credentials, so `get()` can scope itself and the UI can list what exists.
        "credentials":   crypto_service.passkey_credentials(user["id"]),
    }


@router.post("/passkey/register", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_passkey_register(body: VaultPasskeyRegisterRequest, request: Request):
    user = require_current_user(request)
    context = transport.passkey_context(request)
    if not context["available"]:
        raise HTTPException(status_code=400, detail="Passkeys need an HTTPS connection to a named host")
    try:
        result = crypto_service.register_passkey_slot(
            user["id"], credential_id=body.credential_id, prf_output=body.prf_output,
            prf_salt=body.prf_salt, rp_id=context["rp_id"], label=body.label,
        )
    except crypto_service.ProofRequired as exc:
        raise _proof_required_error(exc)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=423, detail={
            "code": "vault_locked", "message": str(exc) or "Unlock the vault first",
        })
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"passkey": result, "user": session_payload(user)}


@router.post("/passkey/unlock", dependencies=[Depends(transport.require_protected_vault_link)])
def vault_passkey_unlock(body: VaultPasskeyUnlockRequest, request: Request):
    user = require_current_user(request)
    try:
        owner_id, _ = crypto_service.unlock_with_passkey(
            body.credential_id, body.prf_output, rp_id=transport.passkey_context(request)["rp_id"],
        )
    except crypto_service.VaultAccessPending as exc:
        raise _access_pending_error(exc)
    except crypto_service.VaultLocked as exc:
        raise HTTPException(status_code=409, detail=str(exc) or "That passkey is not registered")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if owner_id != user["id"]:
        # The credential opened a slot belonging to someone else. Its DEK was cached against its owner,
        # so nothing leaks to this session — but a signed-in user must not end up operating the vault as
        # a different identity, so this is refused rather than quietly honoured.
        crypto_service.lock(owner_id)
        raise HTTPException(status_code=403, detail="That passkey belongs to a different user")
    return {"user": session_payload(user)}


@router.patch("/passkey/{slot_id}")
def vault_passkey_rename(slot_id: str, body: PasskeyRenameRequest, request: Request):
    """Rename one of this user's vault passkeys, as this install shows it. Unlike adding or removing one it
    changes no way into the vault, so it asks for no recent proof."""
    user = require_current_user(request)
    if not rename_vault_passkey(user["id"], slot_id, body.label.strip() or None):
        raise HTTPException(status_code=404, detail="No such passkey")
    return {"user": session_payload(user)}


@router.delete("/passkey/{slot_id}")
def vault_passkey_remove(slot_id: str, request: Request):
    user = require_current_user(request)
    try:
        crypto_service.remove_slot(user["id"], slot_id)
    except crypto_service.ProofRequired as exc:
        raise _proof_required_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"user": session_payload(user)}


@router.delete("/recovery-code")
def vault_discard_recovery_code(request: Request):
    """Delete the recovery code without minting a replacement.

    The counterpart to the `POST` that issues one, which always *replaces* — so invalidating a code that
    was written down could only be expressed as replace-and-forget, leaving `vault_has_recovery_code`
    true and the recovery ladder offering a rung the user deliberately does not have.
    """
    user = require_current_user(request)
    try:
        crypto_service.discard_recovery_code(user["id"])
    except crypto_service.ProofRequired as exc:
        raise _proof_required_error(exc)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"user": session_payload(user)}
