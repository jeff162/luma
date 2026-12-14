# A server that brings its own HTTPS proxy

## What it is

A LAN server needs a reverse proxy in front of it for HTTPS. Today that means installing Caddy: from the
distribution's packages on Linux, with a site file Luma prints and `sudo` to put it in place, or by
downloading `caddy.exe` and putting it beside `luma.exe` on Windows. This project ships Caddy inside every
build and runs it in server mode with nothing to install or configure, on a port of its own, so a server
on Linux, macOS or Windows reaches HTTPS with no step that needs root and no Caddy knowledge.

An installation that already has a web server in front of Luma turns the bundled one off and keeps
printing the site file for its own, as now.

**Where it stands:** not started. The design below is agreed; the macOS check under *Open questions* comes
first.

**Done when:**

- A fresh server-mode start on Linux, as an ordinary user with no `.env`, serves HTTPS at
  `https://<name>.local:8012` from the Caddy inside the build, and stops it on exit.
- The same holds on Windows and on macOS (Apple Silicon included) from the downloaded build.
- Turning the bundled proxy off starts no Caddy, and `--caddyfile` still prints a site file for a proxy
  installed separately.
- Every address Luma shows or advertises carries the port: the mDNS advertisement, the help, the README,
  and the certificate-install steps.
- An installation that ran a `caddy` beside the executable keeps its certificate authority after the
  change, so devices that already trust it are not asked to install a new certificate.

## The design

What exists to build on is the proxy kept beside the executable (`backend/managed_proxy.py`;
`docs/operations.md` → *LAN server*): Luma already writes the site file from its own settings, starts and
stops Caddy with the server, keeps its admin API private, and replaces a copy a killed run left behind.
The mytv project does the whole of this (`server/caddy.ts`, `scripts/fetchCaddy.js` there) and is the
reference implementation.

- **Caddy is in every build.** A pinned version, fetched with its published checksums and refused on a
  mismatch, with its licence and the notices of the Go modules compiled into it added to
  `THIRD-PARTY-LICENSES.txt` (`docs/releasing.md` → *What the kit carries besides the program*). The
  container image keeps its separate Caddy service and does not run the bundled one.
- **On by default in server mode behind a proxy, with a setting to turn it off.** Off is for an
  installation whose own web server or Caddy serves Luma. No other condition changes: a desktop start and
  a server bound to the network directly (`FRONTEND_HOST`) start no proxy today and still do not, so an
  installation that never used a proxy is unaffected.
- **Its own port, 8012 by default, never 443.** The point is that the user does nothing: a port above 1024
  needs no root and no `setcap` on Linux, and it leaves 443 to whatever else has it, Tailscale's HTTPS
  among them. It sits beside Luma's 8010 and 8011. Like the other ports it is set only from the
  environment, since it is needed before the app exists.
- **No port 80.** The bundled site file carries `auto_https disable_redirects`, otherwise Caddy also opens
  80 to redirect HTTP, which an ordinary user cannot open on Linux and which an address with a port never
  uses (mytv's `buildBundledCaddyfile` has the same reasoning).
- **The port goes everywhere an address does:** the site address, the startup check that the proxy is up
  and the refusal when its port is taken (`managed_proxy.HTTPS_PORT` today), the mDNS advertisement
  (`mdns.HTTPS_PORT`, which takes 443 on trust today), and the addresses in the help, the README and the
  certificate-install steps. The proxy's own port is also what tells Luma's Caddy apart from something
  else on the machine, so "something already holds 443, leave it alone" becomes the same check on
  Luma's port.
- **Caddy's data in Luma's data folder,** through the site file's `storage` option, so the certificate
  authority moves with the databases. An installation whose proxy kept its authority in Caddy's default
  folder has it copied across on the first start; a new authority would raise the changed-fingerprint
  task and make every device install a new certificate (`docs/operations.md` → *The proxy's
  certificate*).

The upgrade itself is a one-time change of address for an installation that already ran a proxy beside
the executable (443 to 8012). A server behind a separately installed Caddy on 443 keeps working, since
devices still reach that Caddy; the bundled one would also start on its own port until it is turned off.
No marker in `.env` is needed to hold existing installations back: an ordinary installation has no
`.env`, and the conditions above already confine the change to installations that run a proxy.

## Open questions

- **macOS loads the bundled executable.** The builds are ad-hoc signed, not notarized, and on Apple
  Silicon an unsigned binary will not load (`docs/releasing.md` → *macOS specifics*). Confirm that the
  bundle's `codesign --deep` signature covers a Caddy placed inside the `.app`, and that it runs from a
  quarantined download.
- **The name of the off setting**, and whether it lives in the control database as well as the
  environment, so Settings can show and change it.
