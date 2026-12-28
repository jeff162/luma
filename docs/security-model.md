# Security model

The assumptions the security design rests on: what is defended, what is deliberately not, and the
conditions under which a decision here has to be reopened. This is the **maintainer** record. It is
written to be read before changing anything that touches credentials, the login perimeter, transport, or
backups, including "I am only adding a provider".

**Other surfaces describe security too, each for a different reader.**

| Surface | Audience | What it holds |
| --- | --- | --- |
| `README.md` → *Security* | someone deciding whether to run Luma | the model in plain terms: what protects what, what a leak means |
| `SECURITY.md` | someone reporting a vulnerability | reporting route, supported versions, what is in scope, and the deliberate design properties that are **not** vulnerabilities |
| `architecture.md` → *Identity, access & deployment model* / *Token vault & transport security* | someone changing the code | how the pieces fit together and the contracts between them |
| the module docstrings (`services/crypto_service.py`, `transport.py`, `http_hardening.py`, `authorization.py`, `services/sign_in_sessions.py`, `services/app_passkey.py`, `services/attempt_limiter.py`) | someone changing that module | the mechanism as built |

This document holds the reasoning underneath, so a premise is abandoned deliberately rather than by
accident.

## Contents

- [What is defended, and what is deliberately not](#what-is-defended-and-what-is-deliberately-not)
- [Other websites in the same browser](#other-websites-in-the-same-browser)
- [Known vulnerabilities in what ships](#known-vulnerabilities-in-what-ships)
- [Reading and deleting outside the data directory](#reading-and-deleting-outside-the-data-directory)
- [Rendering documents a user supplied](#rendering-documents-a-user-supplied)
- [Text from others in a spreadsheet](#text-from-others-in-a-spreadsheet)
- [A client's text in the server log](#a-clients-text-in-the-server-log)
- [What the vault encrypts](#what-the-vault-encrypts)
- [Revocation](#revocation)
  - [Responding to an exposure](#responding-to-an-exposure)
- [Identity and the network perimeter](#identity-and-the-network-perimeter)
- [Passkeys and the second factor](#passkeys-and-the-second-factor)
- [Secret custody](#secret-custody)
- [Enrollment, grant, revocation and rotation](#enrollment-grant-revocation-and-rotation)
- [Authorizing a change to how the vault opens](#authorizing-a-change-to-how-the-vault-opens)
- [Transport security](#transport-security)
- [Secrets in backup and export](#secrets-in-backup-and-export)
- [Recovery and compromise response](#recovery-and-compromise-response)
- [Best practices](#best-practices)
- [Obstacles](#obstacles)
- [Open](#open)

---

## What is defended, and what is deliberately not

The whole model follows from one premise: **the machine it runs on and the network it answers on are
controlled by the operator and closed to the public.** That is usually a personal machine or a box on a
home LAN, but the premise is those properties rather than the address — a private cloud instance nobody
else holds an account on or a route to satisfies it just as well, while a shared desktop or an instance
published to the internet does not.

- **The ledger is plaintext at rest, and that is accepted.** Transactions, categories, rules, tags,
  mappings and import history sit unencrypted in SQLite. Protecting them at rest would need pervasive
  field encryption or whole-database encryption, and both are out of scope.
- **The login perimeter is network-access control.** It governs who can reach a *running* instance.
- **The server is trusted, and the crypto runs server-side.** The unlock secret reaches the backend,
  which derives the KEK, unseals the DEK and uses it. This defends **theft of the data at rest**, not a
  compromised *running* host — someone who owns the box can read the ledger off disk anyway. **What is
  given up is more than the ledger, though:** while a user is unlocked the DEK sits in process memory, so an
  attacker on the box reaches the provider credentials too. No passphrase floor defends that; what bounds
  it is how briefly the vault is open (*An unlock lasts one task*).
- **The app reads and writes only its own data directory, with one declared exception**: a watched import
  folder (*Reading and deleting outside the data directory*).
- **The backend is assumed not to be public-internet facing.** If an operator exposes it, the app
  password becomes far more load-bearing than this model assumes. That is the operator's call.

The property the vault does buy is narrow: **a leaked database is not a leaked credential.** No live
unlock secret ⇒ no KEK ⇒ nothing opens.

## Other websites in the same browser

The browser that opens the app also opens arbitrary websites, so a page elsewhere is an attacker the app
meets on every topology, including a loopback install with sign-in off, where nothing else stands in the
way. Each defence closes a different way in (`backend/http_hardening.py`):

- **A request addressed to a name that is not this server's is refused.** This stops DNS rebinding, where a
  page points its own domain at 127.0.0.1 and its requests then reach a loopback install. Only names no
  public DNS could serve are answered without being listed; any other goes in `ALLOWED_HOSTS`.
- **The session cookie is `SameSite=Strict`**, so no request another site starts carries it. It costs
  nothing, because the interface loads without the cookie and every request it then makes is same-site.
- **A cookie set over HTTPS is never sent back over plain HTTP.**
- **The app can be framed only by itself**, so another page cannot overlay it to steer clicks.
- **A page runs only the app's own script and Plaid Link's**, a second line behind React's escaping should
  markup ever reach the page.
- **Ledger data stays out of the browser's disk cache, and a followed link sends no address of the app's.**
- **There are no generated API pages.** FastAPI's would sit outside `/api`, where the sign-in check never
  reaches.

**HSTS is deliberately not sent.** A LAN install's HTTPS rests on a `.local` name and a certificate from its
own proxy's authority. Telling browsers to refuse plain HTTP to that name for months would turn a change of
proxy into a lock-out, for little gain on a network the model already assumes is the operator's.

## Known vulnerabilities in what ships

The Python and npm packages an install receives are audited for published vulnerabilities on every push, and
so before every release (the *Dependency audit* job in `.github/workflows/ci.yml`), on Linux and on Windows,
since some packages are installed only there. A newly published
advisory fails the build until the pin moves. One with no fixed release may be skipped by name, with the
reason it cannot be reached written beside it. Development tooling is left out, since it never reaches an
install. The parsers of files from outside, Pillow for images and pypdf for PDFs, are where advisories
cluster, so they are the ones to move first.

## Reading and deleting outside the data directory

**A watched import folder is the one exception to the app touching only its own files.** A data source names a
directory, and the server lists it, reads the files that source takes and, if the source is set to, deletes
the ones it imported. The installation's own `imports/` folder is inside the app's data, so watching it
reaches nothing outside.

**What is defended:**

- **Setting the path is admin-or-local**: a directory on the server is configuration of the installation,
  not ledger data a member edits.
- **On an installation other devices can reach, where the folder may be is the operator's choice**, limited to
  `imports/` and the folders named in `WATCH_FOLDER_ROOTS`. An administrator in the app need not have a shell
  on the machine, and with sign-in off the admin check passes everyone.
- **Every path that touches the disk is checked against those roots**, with symbolic links resolved, so
  neither a link inside a root nor a folder saved before the roots changed reaches outside them
  (`operations.md` → *Watched folders on a server*).
- **A file is deleted only while Luma can prove it holds the contents** (`data-model.md` → *Watched import
  folders*).

**What is not.** An installation only this computer can open has no such limit unless the setting is given:
there, whoever can open the app is at the machine. Inside the roots nothing is narrower, and the roots are
the operator's to choose; nothing stops naming `/`.

**The folder picker is the same capability, not a wider one.** It lists a directory's subfolders and the files
the source would take, behind the same gate and roots, and creates nothing. Naming that path and scanning it
already does more. What it adds is reach without intent: it lists directories nobody named.

**The condition to reopen this.** If the login perimeter ever admits an account class that is neither
administrator nor trusted operator (a guest, a read-only sharer, an API token with narrowed scope),
"admin-or-local" stops describing who can point the server at a directory. The delete needs re-grading
before that class exists, and the picker is the first thing to withhold from it.

## Rendering documents a user supplied

Stored and pasted HTML usually comes from an email, which is content written by a third party.

- **Third-party markup never runs script or loads anything**, whether it is a stored document
  (`backend/routers/documents.py`) or a paste being reviewed (`frontend/src/lib/pastedHtmlPreview.js`).
- **The preview frame has `allow-same-origin`, so it must never have `allow-scripts`.** Same origin lets the
  app read back edits made in place, and it is safe only because no script runs in the frame. The two
  together would give the markup the app's origin and let it lift its own sandbox.
- **A stored image is opened only by the decoder for the type its bytes were identified as**
  (`IMAGE_DECODERS` in `services/documents.py`), so a file cannot choose which of Pillow's parsers reads it.

## Text from others in a spreadsheet

Merchant names, raw descriptions and payment notes are largely written by someone else, and a spreadsheet
runs a cell that looks like a formula, which can fetch addresses or, in older Excel, start programs. **So any
export a spreadsheet may open writes such text so that it is read as text** (`spreadsheet_safe` in
`routers/import_export/backup.py`, mirrored in `frontend/src/lib/transactionShare.js`). So does
every copied table, in the rich-text form as well as the plain one, because a spreadsheet offered both
generally takes the rich one. Numbers are left alone, since a negative amount has to stay a number.

## A client's text in the server log

A request can put its own text in the server log, and some of it before anyone signs in: the address of a
refused request, and a browser's report that a view failed to load (`routers/diagnostics.py`). **Such text
reaches the log file as one capped line of printable characters, and is rate-limited**, so it cannot forge
entries, or quickly push the real errors out of a log of limited size. A browser's report is also marked as
client-reported, so it cannot pass for the server's own failure.

A file that fails to import from a watched folder is logged as an error, and whoever can write to the folder
chose its name and contents. **Its name is cleaned the same way, and nothing quoted from it can open an entry
of its own**, tracebacks included.

## What the vault encrypts

**The credential's reach is not known, and cannot be.** Luma only reads transaction data, but what the
credential is *authorized* for is the provider's to decide — it may, and often does, reach account and
routing numbers, identity, or the ability to move money. **So every provider credential is treated as
though it carries full account and identity access**, and protected with one unconditional passphrase
floor.

Exactly two columns are encrypted under the workspace DEK — the per-connection credential and the
app-level provider secret. **The second is the wider of the two**: it is not scoped to one connection, so
its loss reaches every connection made under it and the ability to authorize more. Both are registered in
`crypto_service.ENCRYPTED_COLUMNS`. Rotation and reset are driven off that registry, so **an encrypted
column that is not registered is silently unreachable by both**; a test fails on an `*_enc` column missing
from it. The backup names each column itself, because a restore matches each table's rows in its own way,
and a test fails on a registered column it does not carry and restore. Add the registration in the same
change as the column.

## Revocation

**Revoking on disconnect is housekeeping, not containment.** Where an adapter declares
`revokes_on_disconnect`, Disconnect can end the account connection at the provider, so nothing is left
linked there that is no longer used. It retires nothing a copy of the database could use: a credential
that needs the app secret is retired by rotating the secret (*Responding to an exposure*). So user-facing
copy states the choice and gives no security reason for it. A provider with no revocation call is an
ordinary supported case, and its Disconnect only removes the connection here.

**A restored install shares its account connections with the install it came from.** The credential is
the token itself, so revoking a connection on either install ends it on both. Every removal therefore offers
revoking beside removing from this install only, and the Sync log records which was chosen.

**A refused revocation keeps the connection until the user removes it anyway.** A refusal may pass, so
disconnect stops and shows the provider's answer. Some never pass: the app credentials moved to another
environment, or the provider account ended. So the refusal offers removal without revoking, and the Sync
log records the disconnect as not revoked.

**A revocation made at the provider is not announced.** Luma finds out only when a request is refused. An
adapter reports a refusal that a reconnect can repair as such, so the card shows **reconnect needed** rather
than a run of generic sync failures; which refusals those are is the provider's to define
(`building-a-connector.md`). For a provider with no revocation call, the refusal is the only notice there
will ever be.

### Responding to an exposure

**How a leaked credential is retired is the provider's to define, so each step follows that provider's
documentation.** Whether a credential can be replaced without the user authorizing again, and whether an
old secret dies when a new one is issued, are read from the provider and recorded as adapter capabilities
where code acts on them. A new provider's exposure handling is designed from its own documentation, never
by analogy with an existing one.

**Containment is replacing the provider connection credential.** The two providers differ in what that
is, because they differ in who owns the link to the institution:

- **Plaid**: the app's operator holds one app secret, and the app holds a token per account connection. A
  token is usable only together with the secret, so once the old secret is deleted every copied token is
  useless. **The old secret keeps working until it is deleted on the provider's dashboard**, so the step is
  rotate, enter the new one, then delete the old one. Existing connections then sync again without being
  re-linked. Reissuing the tokens as well is hygiene that covers an old secret not yet deleted, so
  user-facing copy recommends nothing about the account connections.
- **SimpleFIN**: each person holds their own credential to the bridge, and the links to institutions are
  managed in SimpleFIN's portal, outside the app. Containment is revoking that credential at the provider
  and connecting again with a new one.

**With the vault open, the response replaces rather than revokes** (*Respond to an exposure*,
`services/exposure_response.py`): each credential is reissued where the provider can, so the copied ones die
while every connection keeps syncing, and the rest is returned as steps for the user. It does not replace the
vault reset, which remains the only route for a **forgotten** passphrase: there nothing can be decrypted, so
nothing can be sent to a provider.

**The app secret is always left to the user, on either path**, since only the provider's dashboard can retire
it. It is listed whenever one is stored, since a secret never saved was never exposed.

## Identity and the network perimeter

**Login is an authentication perimeter, not an authorization system.** Its only job is to keep *non-users*
out. Once inside, every user sees and edits the same data, and no data route checks role. A check at the
data layer would have no scoping model behind it to enforce.

**Admin gates the install and the perimeter, not the ledger** (`backend/authorization.py`): what configures
the installation or decides who can get in, what replaces the workspace wholesale, what decides who can read
a backup, and what acts on the database files for everyone at once. With sign-in protection off there is no
role to hold, and the gate passes everyone. **Clearing the refused rows that imports keep is the one ledger
operation held to it**: it cannot be undone, and it removes what every member's imports kept rather than one
member's work. No test can judge whether a new route belongs behind the gate, so adding a route includes
deciding it.

**"Password optional" is a workspace property, never per-user.** The data is shared, so if one identity
has a password and another does not, anyone on the LAN picks the passwordless one and reads the same
ledger. **Accepted cost: with sign-in on, an account that has no password yet can be claimed by anyone who
knows its username**, who then chooses its password. The alternative is a secret handed over outside the app
before each person's first sign-in. An administrator closes the gap for an account by giving it a starting
password, and somebody else's claim shows when its owner cannot sign in.

**A protection that can be switched off must not destroy the state needed to switch it back on.**
Disabling sign-in leaves password hashes dormant rather than discarding them, so re-enabling is never a
migration.

**Three concepts look like one and are not. Do not couple them.**

- *A user identity* scopes **per-person UI preferences** and carries that person's own **app-access
  credential**. It confers nothing about the vault.
- *A vault access grant* is what lets a person open the vault. The data sources are shared and visible to
  everyone; the grant confers the ability to **use** them (connect, sync, refresh, disconnect, reveal an
  app secret), because each has to decrypt a stored credential first.
- *An app password* is **network-access control**. It establishes who is at the browser, never authority
  over encrypted data.

A trusting household can therefore be entirely passwordless and still need vault grants, so **no design
may assume a member has an app password.** The vault is orthogonal to the perimeter in both directions.

**An unlock belongs to the browser session that presented the secret, not to the identity.** Picking an
identity takes no credential while sign-in protection is off, so an unlock filed under the user alone
would be inherited by anyone picking that name on another browser, and with it the authority to add a passkey
of their own to the owner's vault access. With sign-in on, sharing would let a stolen app password reach the
vault while its owner was unlocked elsewhere.

**An unlock lasts one task, and the server ends it.** The key leaves memory after a few minutes without use
(`UNLOCK_TTL_SECONDS`), whether or not anyone asks for it again. Closing Vault settings and signing out drop
it sooner, but those are requests from a browser, which can fail or never be sent, so nothing rests on them.

- **Only using the key extends the window.** Checking whether the vault is open does not, or a page that shows
  the state would keep it open.
- **A running sync keeps the key until it finishes**, except that revoking someone's access or rotating the key
  still takes effect inside it.
- **Work that cannot be repeated is not started on an unlock about to end** (`extend_unlock`) **and keeps the
  key until its result is stored** (`unlock_held`), so the vault cannot lock between spending a single-use
  token and storing what it bought. Revoking someone's access or rotating the key takes effect here too, as
  in a sync, and then the connection has to be linked again.

Because the vault is usually locked, a refused request asks for the unlock and then is sent again; work the
user has already done is never dropped for it.

**A session is a row the server can delete, not only a cookie it can verify** (`sign_in_session`, one row per
signed-in browser). A signature shows only that the server once issued the cookie, so without the row a copy
taken earlier stays good whatever its owner does. The row holds a digest of the session id, never the id: the
signing secret is normally in the same database, so a copy of the file must not also supply an id that a row
would accept. **Every sign-in path starts its session through `sign_in_sessions.start`**; a cookie made any
other way is refused. The rows are this machine's and are not in a backup.

**A sign-in part-way through is a row too** (`pending_sign_in`), so what should end it does: finishing it,
setting the account's password, disabling the account, or a pause for wrong codes. A passkey sign-in has no
account to hang a row on until it succeeds, so the server remembers each challenge that signed somebody in for
as long as it could be presented again (`services/app_passkey.py`).

**A sign-in password guards the network door and nothing else.** Guessing it means asking the server, which
limits attempts, and a copy of the files needs no password, since the ledger in it is in the clear. So how
strong it must be is the operator's policy. "Strong" there and in the vault's passphrase rule is one
estimator (`backend/password_strength.py`), so the app has a single meaning of it.

**A two-factor recovery code signs in once in place of an authenticator code** (`user_recovery_code`, one row
per code, holding a hash and when it was used). It is much shorter than a vault recovery code because only the
server can check it, and the server limits attempts. The rows travel in a backup's accounts part, and turning
two-factor off removes them. They open nothing in the vault.

**Every secret a person types is limited against guessing** (`services/attempt_limiter.py`): sign-in
passwords, authenticator and two-factor recovery codes, and the vault passphrase and recovery code. A new
route that checks one takes the limiter too; no test catches one that does not. Limits are **per account**,
because behind a reverse proxy every request arrives from one address. Nor does the time a refusal takes
reveal which usernames exist.

Left out, each for a reason:

- **Passkeys**, which cannot be guessed. Sign-in by passkey stays open while the password is paused, which
  gives the owner a way in.
- **The code that confirms two-factor setup**, checked against a secret the same session was just given. Setup
  is refused while two-factor is on, so replacing an authenticator means turning it off with its current code.
- **The administrator password a restore of the accounts asks for**, which whoever holds the file can test
  offline anyway.
- **Guessing across many names.** A global limit would let one caller pause everyone's sign-in.

**Accepted cost: anyone who knows a username can keep that account's password sign-in paused.** A
registered passkey is the way around it.

**A lost sign-in is recovered from the files, with no other credential** (`--reset-password`,
`backend/account_recovery.py`). Sign-in is a perimeter around data the files hold in the clear, so whoever
can run a console tool against the databases can already read the ledger. **The vault is the boundary it does
not cross**: a slot opens only with its own secret.

**Pairing a ledger with a control database is the same kind of action** (`--adopt-ledger`,
`backend/ledger_adoption.py`). It decides which ledger an installation's sign-ins open, so it is a console
tool and never a page: the page a refused start serves is reached before anyone signs in, and it shows the
paths and the command only to a browser on the server itself (`operations.md` → *When the two databases
do not belong together*).

## Passkeys and the second factor

**A passkey signs in, and it also stands in for the authenticator code.** That holds only because user
verification is *required*: the authenticator demands a biometric or a PIN, so the passkey proves possession
**and** something inherent or known. Relax `_USER_VERIFICATION` in `services/app_passkey.py` and sign-in
silently becomes possession alone.

**The convenience is the security argument.** What pushes a household into turning sign-in off is
friction, so a login that costs a fingerprint makes keeping the perimeter **on** cheaper than switching it
off. Measuring only credential strength misses this.

**A passkey is never the only credential.** A bare-IP host can never register one (*Obstacles*), so the
password remains the floor and every account keeps one.

**The two passkey features must not become one.** The vault's passkeys open encrypted credentials; these
cross the login perimeter. They keep separate endpoints, storage (`app_passkey` and `vault_slot`) and
copy. Merging the ceremonies would make signing in imply vault authority, the coupling *Do not couple
them* forbids. A user who holds both is prompted twice, deliberately.

**The two kinds stay distinct on the device too.** A device keeps one passkey list per host name, shared by
both kinds and by every other Luma database served there. So neither kind can replace the other, sign-in
offers only its own, and each is labelled as what it is (`services/app_passkey.py`). Before sign-in this
reveals how many sign-in passkeys exist, which is not what the perimeter protects.

**Sign-in passkeys work on more devices than vault passkeys**, which need the PRF extension.

**Adding a login passkey takes the account's password**, as changing the password does. It signs in on its own
from then on, so a session left open must not be enough to add one.

**Removing a login passkey takes no proof.** Nothing is stranded and the password still opens the account,
and the likeliest reason to remove one is a lost device. A gate demanding it would fire exactly when it
must not.

## Secret custody

A row of `vault_slot` is one way for one member to open the vault: their passphrase, a passkey or a recovery code.
It is in the control database and travels in a backup's accounts part. A slot with no sealed DEK belongs to someone
waiting to be let in (*Enrollment, grant, revocation and rotation*). The mechanism is in
`services/crypto_service.py`.

**A slot holds a keypair, not a wrapped DEK, so that nothing secret ever moves between people.** Anyone
holding the DEK can seal it for anyone else from their public key alone. A wrap made from someone's own secret
could be made only *by* them, so access could not be granted and the key could not be rotated.

**The passphrase floor is unconditional: there is no weak tier and no test-mode exemption.** A
conditional floor has to be right at every gate that guards it and stay right as providers are added; an
unconditional one cannot be got wrong. It is also a rule a user can hold. So **connecting a live data
source always requires a vault passphrase, even on a passwordless install.**

**The floor is length and how guessable the passphrase is**, because the attack it faces is offline, where no
attempt limit applies and the work per guess is the whole defence. The estimate and the key stretching follow
published guidance that moves, so checking them against it is a release step (`releasing.md` → *Reviewing the
vault's cryptography*).

**A passphrase can be judged, and its protection strengthened, only while it is in hand**, so both happen when
it is typed to unlock. A tightened rule therefore reaches a passphrase only when it is next typed, and a backup
already written keeps the protection it was written with. A passphrase that fails the current rule:

- **keeps opening the vault.** Refusing the unlock would stop that member syncing over a passphrase nobody has
  shown to be exposed.
- **blocks connecting a data source** until its owner, the only person who can, changes it.
- **is left out of an unencrypted backup**, as is one not yet judged under the current rule (*Secrets in backup
  and export*). An encrypted backup carries it.

**The vault is only as strong as its weakest slot**, which is why the floor is an all-slots property and a
high-entropy recovery code does not compensate for a weak passphrase.

**One stored secret is readable back on request; the other never is.** An app-level credential is one the
operator already reads on the provider's dashboard, and a reveal answers a real diagnostic: does what Luma
holds match it. A per-connection credential has no such counterpart and no reason a human would read it.
Three properties keep that exception narrow:

- It is a **separate call**, never a field on a status payload.
- It **reuses the decryption path a sync takes**, so there is one way a stored credential becomes
  plaintext.
- It takes **no second challenge when the vault is already unlocked**, the same boundary sync, disconnect and
  refresh have.

**There is no escrow and no required fallback.** Losing every way in costs the data-source connections,
which are re-linkable; the ledger is untouched. But **"no escrow" is not "no exit"**: the app still owes
that user a way forward (*Recovery and compromise response*).

## Enrollment, grant, revocation and rotation

**The person who wants access enrolls first, and a member who holds the DEK approves.** Enrolling writes a
keypair with no sealed DEK. A grant addressed to a published public key has **no window in which a third party
could claim it**, so there are no bearer codes, expiries or single-use rules. Standing at the same machine and
approving later are the same flow.

**Removing a slot is not enough for a hostile departure.** The member may have seen the DEK while
unlocked. The response is **remove access, then rotate**, in that order, because rotation re-seals for the
slots present when it runs. Rotation cannot undo past access, so a hostile departure also implies
re-linking the affected sources.

**Removing the last member resets the vault.** Deleting the only user who can open it, or revoking their
access, would leave ciphertext nobody can read and a vault that a new passphrase can only join pending, with
nobody to approve it. The key is retired as `lost`: nobody here holds it, so the backups carrying it stay
the way back. The removal is warned about and never refused; the confirmation names the consequence and the
way to keep the credentials, which is to have that user approve someone else first.

**Throughout a rotation every row is readable under one of two keys.** The slots and the ciphertext are in
different databases, so it cannot be one transaction, and an interrupted rotation is resumed, never started
again (`rotate_dek`). Every slot moves to both keys at once, and one written before the rotation finishes gets
both. A member whose slot is still in the legacy format stops a rotation before it starts, since only their
own unlock can convert it.

## Authorizing a change to how the vault opens

> Any method that opens the vault must also be able to set a new passphrase, and **only a method that
> proves itself at that moment** may add or replace one.

An unlocked vault is *not* sufficient authority. Minting a passphrase, a passkey, a recovery code or a
grant seals the real DEK into a new slot, converting **transient** access (someone at an unlocked machine)
into **durable, independent** access that survives lock and the owner's own attempts to get back in.
**The line is whether authority is derived from a cached DEK rather than proven.**

- **A proof counts only for the user it belongs to, and that is checked before the slot is opened.** A
  signed-in user presenting someone else's passkey is refused, and the refusal changes nothing of the
  owner's.
- **A refused change leaves nothing behind**, the proof included: a correct old secret offered with
  a passphrase below the floor starts no proof window.
- **Removals need the same gate as additions.** Stripping every passkey and the recovery code grants
  nothing, but it leaves the owner one forgotten passphrase from rebuilding every connection.
- **Proof lasts a few minutes** (`PROOF_TTL_SECONDS`), because a secret demanded at every boundary gets
  answered by choosing a shorter one.
- **The proof belongs to the session that presented the secret**, exactly like the unlock.
- **The proof's life is absolute, not sliding.** One renewed by ordinary decryption would never expire.

Four changes take no proof, each for a reason:

- **Asking to be let in again after losing every secret** (`request_reenrolment`). It replaces the member's
  passphrase slot with one waiting for approval, and there is nothing left to prove with. It is refused when
  no other active member could approve it, since that would lose the vault. Accepted cost: someone at that member's
  session can put them back to waiting. It grants nothing, and another member approves them again.
- **An administrator revoking a member's access.** It takes access away and gives none, and the admin gate
  stands in for the proof, because the administrator need not be a vault member.
- **Erasing a vault that holds nothing.** With no credential and no app secret stored there is nothing to
  revoke or reconnect, and every backup still restores. It is admin-gated, because it ends everyone's access,
  and it retires the key as `lost`, since nothing was exposed.
- **Rotating the key.** It needs the vault open and seals the new key only to slots that already hold the old
  one, so nobody gains a way in.

A vault reset takes none either; what it requires instead is in *Recovery and compromise response*.

## Transport security

**TLS is a property of the deployment topology, not a mode the app toggles.** The backend always speaks
plain HTTP; a networked deployment terminates TLS at a reverse proxy, and loopback needs none.

**Topology is detected per request, not chosen**, because the same install is loopback from its own box
and networked from another. **Where a request came from is read from the connection, never from what the
request claims**: the `Host` header is the client's to write (`backend/transport.py`).

**Provider secrets and vault secrets are enforced; the rest is recommended.** Running plain HTTP on a
network is a statement of trust in that network, so the app shows what it costs where it is met (passkeys
report themselves unavailable, and a dismissible *Set up HTTPS* task appears once there is a sign-in to
protect) and refuses nothing else. HTTPS is recommended once sign-in is on because the session cookie is a
bearer token on every request, so protecting only the login exchange would protect nothing.

**The server refuses any request from another device over plain HTTP that carries, or would return, one of
these:**

- **A provider's secret** (`transport.require_protected_link`), including opening the Link session that leads
  to one.
- **A secret that opens the vault** (`transport.require_protected_vault_link`): a passphrase, a recovery code
  or a passkey's output. `test_transport.py` finds every route with a field named for one and fails if it is
  not gated. A route that only returns one, or names it something else, has to be added there by hand.

The interface refuses first, before a secret is typed, since a refusal after the request has been sent is
too late for the secret in it.

**A vault secret never crosses the network unencrypted.** The passphrase is held to a strength rule
because it guards the key the provider credentials are encrypted under, in the database and in every copy
and backup of it; one read off the network makes that rule pointless. An unlock belongs to the browser
session that made it, so on a plain-HTTP install **the vault opens only from a browser on the server**, and
connecting, syncing, refreshing accounts and anything else that needs the vault open is done there. The ledger
itself is unaffected and is used from any device.

The other choice is to let the passphrase through, so that such an install can sync from any device. That
trades the vault's protection for a convenience HTTPS already provides. Someone building from source who
wants it sets `transport.VAULT_OVER_PLAIN_HTTP`; it is a constant and not a setting, so no shipped build and
no `.env` line turns the protection off. Provider secrets stay refused either way.

**What the refusal leaves out:**

- **Sign-in.** Recommended, never required.
- **A backup file, in both directions.** The credentials in one are ciphertext under the vault key, and what it
  holds in the clear is protected by encrypting the file, as at rest.
- **An encrypted backup's private key and its passphrase**, which cross when the server generates a key pair and
  when an encrypted backup is restored. An install with no provider may have no other reason to set up HTTPS,
  and its ledger already crosses in the clear. Two consequences are accepted: whoever captures the key can read
  any other backup encrypted to it, and a vault passphrase that fails the strength rule, which only encrypted
  backups carry, is then the only protection left on the credentials in one. Neither crosses the network when
  the browser is on the server.
- **Finishing a Link repair, syncing, refreshing accounts, disconnecting.** No secret travels between the
  browser and the server, so none is refused on its own account; each needs the vault open.

**Passkeys make the host name load-bearing, and the failure is silent.** WebAuthn needs a secure context
and a **domain** name:

- Hand the browser `localhost`, **never** `127.0.0.1`, or every passkey is disabled with nothing visible to
  explain why. The port plays no part, so changing it does not invalidate a registered passkey.
- On a LAN, **mDNS and HTTPS are the pair that makes passkeys reachable**; neither works without the
  other.

Both are detected on the server and returned as *stated reasons*, because the answer is "use a passphrase on
this connection" and a raw browser exception would never show that.

**Every way of running the app listens to its own machine unless told otherwise.** A backend run from
source serves the whole application, so a wide bind should be chosen (`BACKEND_HOST`).

**Trusting the proxy's certificate is trusting the server machine, not one address.** A device that
trusts the proxy's authority accepts anything it signs, for any site name, and its private key sits on the
server. That is the cost of a certificate nobody outside the network had to issue, which is why the
hand-out states it and offers removal steps and a fingerprint. A publicly issued certificate for an owned
domain avoids the trade.

**Whoever reaches the proxy's admin API can use that authority**, since a configuration can have the proxy
issue a certificate for any name, a bank's included. Caddy's default address is a loopback port, which keeps
the network out and lets in every program and account on the machine. So where the address is the
installation's to choose, only the server can open it (`services/proxy_admin.py`). A proxy installed
separately belongs to whoever installed it, and the checklist reports what they chose (*Best practices*).

## Secrets in backup and export

**The vault's design splits a backup in two.** The credential ciphertext lives in the data DB and the key
material that opens it in the control DB. That split *is* the property that a leaked database is not a leaked
credential, so ciphertext copied without the slots is **dead on arrival** anywhere else. So the credentials
and the vault slots that open them ride one part of a backup, the accounts part, and are restored together.

**The data part carries each connection's non-secret half, and nothing in it opens anything**
(`data-model.md` → *Backups*). An unencrypted data backup reveals which institutions are linked, which its
transactions already reveal.

**What the accounts part holds falls into two groups, protected for different reasons.**

- **The perimeter's material**: password hashes, two-factor secrets, the sign-in setting. It lets someone
  sign in to the running app, which matters only to someone who can also reach it over the network, and
  whoever holds a full backup already holds the ledger the perimeter guards. So it is protected the way the
  ledger is: by encrypting the backup, which is the owner's choice.
- **The credentials.** Protected by the vault slots that travel with them. A backup is kept somewhere the
  app cannot see, and anyone holding it can guess at its slots offline without limit. The file is as hard
  to break as its weakest slot.

**A backup carries every member's slots that hold up.** Recovery codes and passkeys always go in, since
neither can be guessed. Passphrases depend on whether the backup is encrypted:

- **Unencrypted:** a passphrase goes in only when it has been validated against the current strength rule
  and passes. Nothing else stands between the file and offline guessing. One not typed since the rule
  changed is left out until it is.
- **Encrypted:** every passphrase goes in. Guessing at one first needs the backup's private key, which is
  stored apart from the backup. Protecting that key is the owner's job, as protecting a passphrase is.

After a restore, every member with a slot in the file opens the vault as before, so recovery from a backup
does not depend on the one person who took it. Members without one ask for access again.

**When the credentials cannot travel, they are left out and the backup is written.** That happens when
the file would carry no way into the vault. The ledger cannot be got back once lost, and a credential can be
re-linked, so a backup of the ledger never waits on the vault. The backup surface shows this before the file
is made, along with any passphrase an unencrypted backup would leave out.

**A passkey carries the host name it was registered under, in the clear**, because it answers at no other name
and a restore has to be able to show which one it needs. A restore leaves out a passkey whose name this install
is never opened at, and says so before anything changes. The names it is opened at are the rows of
`served_host`, recorded as signed-in pages are opened. They describe this machine and are not in a backup. A
name comes from the browser, and the most a false one can do is keep a passkey nobody can use.

**A restore of the accounts replaces them; it never merges.** A merge would have to decide, person by
person, whose password and second factor win, and a merged vault would hold two keys for one set of
credentials. Replacing has one answer on every target, and since the slots are adopted as they were, nothing
is re-encrypted and no secret is asked for.

**Restore must never cost the operator their way in.** So a file that turns sign-in on is restored only
with the password of an administrator in it, checked against the file before anything changes. Everyone
is signed out, because the identities their sessions were checked against have been replaced.

**The backup keys travel with the accounts.** They decide who can read a backup, which is the perimeter's
concern rather than the ledger's, and a list left behind costs a keypair that has to be generated and
distributed again.

**An encrypted backup names its keys in the clear**, so someone restoring it can work out *which* private
key to find before they hold one. Keys are therefore named for what they are, not for who or where. A
passkey's label is in the clear in an unencrypted backup in the same way. `SECURITY.md` states the first as a
scope item.

## Recovery and compromise response

**The ladder is ordered by cost**, and the UI offers it in sequence rather than presenting destruction as
the only answer:

1. Another member re-enrolling the stuck user moves nothing.
2. A recovery code sets a new passphrase **against the same DEK**, so nothing is re-linked. A fresh code is
   issued on the way out, and a failure part way leaves the old one working.
3. Restoring a backup's accounts part puts the vault back as it was, opened by the passphrase or recovery code
   in force when *it* was taken.
4. Only then, reset.

**A backup is a way back without asking only from a lost passphrase or a routine key replacement.**
After a reset for a compromised passphrase, or a key replaced to end someone's access, a backup's
credentials are exposed or under a key someone who should no longer read them knew. A restore asks before
putting them back, and the reset dialog stops offering those backups. Replacing the key asks which kind
of replacement it is, as a reset asks lost or compromised; only the user knows.

**Withholding is the default, not a bar.** Whoever can restore can also stop the app, delete both
databases and restore the same file, which puts the credentials back with nothing to check, so a refusal
would protect nothing. The record of retired keys (`retired_vault_key`, the keys this vault stopped using, each
with the reason) is local: it is not in a backup and outlives every restore, since restoring an old file is
what it is there to catch. That has two limits:

- An old file restored on another install is not caught. Revoking at the provider covers that.
- An install restored from another, which then replaced the key, holds a record against that other system's
  backups while that system still uses the key. Restoring them anyway forgets the record, since the key is
  this vault's again.

**Losing the passphrase costs the ability to keep syncing, not ledger data**, and the reset dialog leads
with that.

**Reset must not delete connections.** Mappings, per-account coverage and sync history are the expensive
state to rebuild, and none of it is lost with the credential. Reset clears the encrypted columns and flags
every connection for reconnection.

**Reset asks *lost or compromised*.** Revoking a credential requires decrypting it, so a forgotten
passphrase is exactly the case where **no revocation is possible for any provider**. A compromise reset
revokes on the way out when the vault is open. It runs locked too, listing those credentials for the user
instead: an exposure can coincide with a forgotten passphrase, and the reset must not wait on an unlock that
cannot happen. When the vault can still be opened, *Respond to an exposure* needs no reset at all.

**An account connection whose credential needs the app secret is never revoked by a reset.** Replacing the
secret already contains it (*Responding to an exposure*). Revoking it would add only a re-link at the bank, and
would end it for every other system sharing it. The result lists the app secret to replace.

**A reset reports per-connection outcomes rather than aborting.** Disconnect keeps the local connection
when revocation fails so the user can retry; reset cannot, since clearing is the point, so it names the
connections the user has to finish by hand.

**A reset ends every member's access**, because there is one DEK per workspace, and the dialog states it. It
is admin-gated and takes a typed phrase in place of proof, because it exists for a vault nobody can open.

**Changing the passphrase and replacing the vault key are not interchangeable.** They retire different
artifacts, and after a leaked file both are needed. `SECURITY.md` → *What a compromise would mean* is the
statement of record.

## Best practices

**The practices an installation is compared against**, in Settings → *Security checklist*
(`services/security_checklist.py`). The checklist reports each one that applies as met, not met or, where only
the operator can judge it, as information. It refuses nothing: every practice here is one an operator may
decide against for their own network. Adding a practice means adding it here and to the checklist together,
and a practice is added only where the server can tell whether it is met.

- **Sign-in is required once other devices can connect.** The perimeter is what keeps non-users out
  (*Identity and the network perimeter*). Whether it is needed depends on who is on the network, so sign-in
  off is reported as information. Where only its own computer can open the installation, the practice is not
  applied.
- **Other devices connect over HTTPS.** Without it the session cookie and every typed secret that is not
  refused cross the network readable, and passkeys are unavailable (*Transport security*). Plain HTTP with no
  proxy is a supported setup, so it is an ordinary *not met*. **A network bind beside a proxy in use is
  elevated**, because devices can skip the proxy and bypass protection the operator set up.
- **Only the server's account can reach the proxy's admin API.** Anyone who reaches it can have the proxy
  issue certificates devices trust (*Transport security*). Whether a loopback port is enough depends on what
  else runs on the server, so it is reported as information.
- **The server is opened by name.** A browser allows passkeys only on a domain, never on an IP address
  (*Obstacles*), and without passkeys the password is the only factor most people will use.
- **The vault passphrase meets the strength rule, backups carry the vault as it is now, devices trust
  the proxy's current certificate, and the running copy is the latest release.** Each of these is also
  a task, and the checklist takes its reading from the task so the two never disagree.

---

## Obstacles

What a second attempt hits, whether or not it is planned.

- **No transaction spans the control and data databases.** Rotation, reset, and any future operation that
  changes key material and ciphertext together has to be ordered so every intermediate state is readable.
- **A restore of the accounts writes both databases**, so it is ordered: the credentials first, then the
  people and the vault in one transaction. An interruption between leaves credentials under a key the
  vault does not hold yet, and restoring the same file again completes it, since every step replaces.
- **WebAuthn's two preconditions are the browser's, not the app's.** A bare-IP host can never register a
  passkey however it is served. Any LAN passkey story needs a name *and* HTTPS.
- **Re-linking may land on a new connection row**, depending on how a provider derives its handle. See
  `building-a-connector.md` → where the connection handle comes from, before promising a user that a
  re-link is transparent.

---

## Open

- **An administrator requiring a second factor**, once the setup step a password-only account passes
  through at sign-in is designed.
  → [`backlog/require-second-factor.md`](backlog/require-second-factor.md)
