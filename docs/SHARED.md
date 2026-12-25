# One Wardroom for an organization

People sign in with the organization's own accounts. Each has private threads and memory, and can make
[namespaces](ARCHITECTURE.md#namespaces-and-owners) where they and their agents work with others. A local install needs none of this
and is not changed by it.

## Not ready for real use yet

* **Hosted apps are new.** The way into one was tried by hand in Chrome on one machine, with static apps, with and without TLS, and in automatic tests with
  stand-ins for containers. No service app has run on a shared install with Docker yet, nor has the trial that comes before one starts.
* **Little tried.** Signing in was tried by hand with Keycloak 26.8 and encryption with Vault 2.2, each on one machine; no other provider, and no
  organization's own setup.
* **Supervised access was tried with security keys in software only**, not with a real key in a real browser, and its log outside Wardroom only
  with a stand-in on this machine.
* Sign-in, encryption, hosted apps and supervised access have been reviewed by other AI agents, and none of it by a person. What they found is fixed, or listed here as a step or a limit.

## Set it up

`./wardroom install --for others` (`.\wardroom.ps1 install -For others` on Windows) asks for the settings below, tries each part before going on, and
keeps them in `shared.json` in Wardroom's data folder, readable by you alone. Secrets are never typed: you name the files that hold them. It can be
stopped and run again. `./wardroom recovery create`, `practise` and `restore` then run the [recovery kit](#the-recovery-kit) with these settings.
Variables set in the environment come before that file, so you can do without it. What each part is:

1. Put a proxy with TLS in front of Wardroom, which listens on `127.0.0.1:7700`. It has to pass the `Host` header on unchanged and must
   not buffer `/api/events`.
2. Register Wardroom with your OpenID Connect provider as a web application that uses the authorization code flow. The redirect
   address is `https://<your address>/auth/callback`.
3. Have the provider put the user's groups in the **ID token**, and choose the group whose members will be administrators.
4. Start Wardroom with these variables:

| Variable | |
|---|---|
| `WARDROOM_PUBLIC_URL` | The address people use, such as `https://wardroom.example.org`, without a path. |
| `WARDROOM_OIDC_ISSUER` | The provider, exactly as it names itself. Setting this is what makes an install a shared one. |
| `WARDROOM_OIDC_CLIENT_ID` | From step 2. |
| `WARDROOM_OIDC_CLIENT_SECRET_FILE` | A file holding the client secret. Leave it out if the provider gave you none. |
| `WARDROOM_OIDC_ADMIN_GROUP` | The administrators' group. Without it nobody is an administrator. |
| `WARDROOM_OIDC_GROUPS_CLAIM` | Where the groups are in the ID token (default `groups`). |
| `WARDROOM_OIDC_SCOPES` | What to ask the provider for (default `openid email profile`). Some need `groups` here too. |
| `WARDROOM_OIDC_AFTER_SIGN_OUT` | Where the provider sends people after signing out. Has to be registered with it. |

If a setting is wrong, Wardroom says which one and does not start. If somebody is not an administrator who should be, the log line of
their sign-in says what the provider sent about groups.

5. Choose where the organization key is, as described under [Encryption](#encryption). Wardroom does not start without.
6. Make a [recovery kit](#the-recovery-kit) with five people, and practise with three of them. Nobody can sign in before that.
7. Give it Docker or Podman, and run `ops/firewall.sh` on the host, which makes the networks if there are none and the rules for them: without that, the sandboxes of different people can reach each other.
   On a shared install code runs in containers only.

8. If agents are to host apps, set up an address for them, as described under [Hosted apps](#hosted-apps). Without it there are none.

| Also | |
|---|---|
| `WARDROOM_APPS_URL` | Where [hosted apps](#hosted-apps) are, such as `https://apps.example.net`. |
| `WARDROOM_SANDBOX_IMAGES` | Images that agents may use besides the default one, separated by commas. |
| `WARDROOM_LEAVE_SHARED` | `1`, for one start, makes a local install of the database again. Without it Wardroom does not start when `WARDROOM_OIDC_ISSUER` has gone missing. |

## Encryption

What people and agents write is encrypted in the database and in the history of workspaces: titles, messages, transcripts, tasks, memory,
goals and people's own settings. Each thread has a key; the namespace it is in has one that opens those; and the organization key, which
opens the namespaces', stays in HashiCorp Vault.

| Variable | |
|---|---|
| `WARDROOM_ENCRYPTION` | `vault`, or `file` for trying it out: then the organization key is a file beside the data, which protects a copied database and nothing more. |
| `WARDROOM_VAULT_URL`, `WARDROOM_VAULT_KEY` | Where Vault is, and the name of a Transit key made with `type=aes256-gcm96 derived=true`. |
| `WARDROOM_VAULT_TOKEN_FILE` | A file with a token that may `update` `transit/encrypt/<key>` and `transit/decrypt/<key>`, and nothing else. It is read again for every request, so it can be renewed. |
| `WARDROOM_VAULT_MOUNT`, `WARDROOM_VAULT_NAMESPACE`, `WARDROOM_VAULT_CA_FILE` | If they are not the usual. |
| `WARDROOM_RECOVERY_KEY` | What making the [recovery kit](#the-recovery-kit) printed. It is not a secret. |
| `WARDROOM_KEY_STORE` | The file with the encrypted keys (default `keys/keys.db` in the data directory). |
| `WARDROOM_KEY_FILE` | With `file`: the organization key (default `keys/organization.json` in the data directory). |

* **Back up the key store, separately from the database.** Neither is of use without the other. Delete its copies after 30 days: they
  are what would bring back a thread that was deleted, or the data of somebody who left. That includes copies Wardroom made beside it
  (`keys.db.before-…`).
* **The people who run Vault should not be Wardroom administrators.** Somebody who is both can read everything.
* **If a stored value is damaged**, whoever opens it is told, and the agents of that namespace rest until it is put right or the thread is
  deleted. Everybody else goes on. If there is no better copy, stop Wardroom and run `python -m wardroom.sealing repair` in `core/`. It moves what
  cannot be read to the folder `unreadable`, as it is, and puts placeholders in its place. A namespace whose key is refused is left alone. First see
  whether Vault still has every version of the key, then try a restore with the recovery kit. Only if neither helps,
  `python -m wardroom.sealing give-up <namespace>` gives it a new key, and what it had written is lost.
* **If you put back an older key store**, Wardroom notices that keys are missing and does not start. Put the newest one back. If it is lost,
  start once with the setting that the message names: it goes on without what those keys open.
* **If Vault is away**, people can work for up to an hour with what is open. Then pages say so and agents pause, and both go on by
  themselves when it is back.
* **Not encrypted:** who is in which namespace, times, states, models, costs, which sites sandboxes contacted, sandbox names, people's names
  and addresses, the install's own settings such as the network policy and the model endpoint, the files in live workspaces, which sandboxes have to read, and [hosted apps](#hosted-apps). Put the data directories of Wardroom and Stoa on an encrypted disk.
* **The model provider** gets the content of every request, as before.

A local install can use the same settings. Turning encryption on converts what is there at the next start; copies from before remain in
`backups` for 30 days. To go back, stop Wardroom and run `python -m wardroom.sealing decrypt` in `core/`, then remove the settings.
If something is damaged, it says what before changing anything, and `repair` has to come first.

### Rotating and replacing keys

The commands are `python -m wardroom.key_care …`, run in `core/` with Wardroom's settings. `list` prints the ids of all namespaces. The id
of a thread is in the address of its page.

* **The organization key, every year.** Have Vault do it: `vault write transit/keys/<key>/config auto_rotate_period=8760h`. Or do it by hand with
  `vault write -f transit/keys/<key>/rotate`. Wardroom notices within the hour, wraps every namespace key again in the background, and
  says in the log when it is done. `rewrap` does it at once. Do not raise `min_decryption_version` in Vault before the log says that, and not
  before your backups of the key store from earlier are deleted: they need the earlier version.
* **With `file`,** stop Wardroom and run `new-organization-key`. It makes a new key and moves everything under it. The earlier one is
  kept until that is done, and then only in copies beside the file. It names them; delete them together with the last backup of the key store from
  before. If it is cut off, run it again. If a namespace's key cannot be opened, no new key is made, and it says what to do first.
* **The key of a namespace:** `replace <namespace>`. Wardroom can be running. The threads in it keep their keys. If you have set up a new
  recovery kit, practise with it first: until then this is refused, because the old kit could not open the new key.
* **The key of a thread,** if somebody may have got hold of it: stop Wardroom and run `replace-thread <thread>`. Everything in the thread is
  encrypted again, the history of its workspace too. If it is cut off, nothing is lost, and the next start goes on with it. Copies of the
  database and the data directory from before can still be opened with the earlier key, so delete those you do not need. For the others the
  key store keeps the earlier key.

### The recovery kit

If the key in Vault is lost, nothing in Wardroom could be read again. The kit is the way back. It is a second key to everything, split into
five shares on paper, of which any three together make it. All commands are run in `core/`, in a terminal, with Wardroom's settings.

1. **Make it:** `python -m wardroom.recovery_kit create`, with the five holders present. Each is shown one share, alone, writes it down and types it
   in again. Then set `WARDROOM_RECOVERY_KEY` to what it prints, and start Wardroom.
2. **Practise:** `python -m wardroom.recovery_kit practise`, with three holders. It goes through a whole recovery on a copy of the keys, opens everything
   with them, and changes nothing in use. Wardroom can be running. Repeat it every year, and when a holder changes. Administrators
   find a reminder under what needs them once the last practice is more than a year old. Nobody is locked out for that.
3. **Restore,** when it has to be: set up a new key in Vault, point the settings at it, stop Wardroom, and run
   `python -m wardroom.recovery_kit restore` with three holders. It brings back every key the kit has, whatever state the content is in. If there are
   some it does not have, it names them, and asks before it gives up what they had written.

* **Three holders together can open everything,** and nobody would be told. Choose people who are not Wardroom administrators and do not run
  Vault. Shares belong on paper, in different places.
* **The kit does not replace backups.** The database and the key store are needed too.
* **Use a plain terminal** on the machine itself. Sessions that are recorded, or kept by `screen` or a container's log, would keep the shares.
* **For a new kit,** because a share was lost or a holder left, repeat steps 1 and 2. Until the new one was practised with, the old one opens
  everything from before the setting was changed. From then on its shares open nothing that is in use. With an old
  copy of the key store they still would, so delete those copies.
* An install with `WARDROOM_ENCRYPTION=file` can have a kit as well, and need not.

### Data on a PostgreSQL server

`WARDROOM_DATABASE_URL` and `WARDROOM_KEY_DATABASE_URL` keep the data and the keys in two databases on a server (PostgreSQL 16 or newer, and
`pip install -r ops/requirements-postgres.txt`). Each belongs to a user of its own if you can, and the passwords go in files that
`WARDROOM_DATABASE_PASSWORD_FILE` and `WARDROOM_KEY_DATABASE_PASSWORD_FILE` name. Begin with empty databases: an install that keeps its data in files is
not moved, and what a server has unencrypted cannot be encrypted afterwards.

* **Back them up apart**, and delete backups of the keys after 30 days, as above. Those of the data you can keep as long as you like. Destroying somebody's keys removes
  them from the database at once, but not from its backups, from the log that the server keeps for restoring to a point in time, or from free space on its disk.
  Until those are gone, whoever has them *and* the organization key can still open what those keys opened.
* **Putting a backup of the data back:** stop Wardroom, delete the folder `copy` in its data folder, restore the database, start Wardroom.
* **The organization key** is where it was: in Vault, or in a file on this machine, which then has to be backed up from here.
* **The workspaces of threads, with their history, stay on this machine**, and need a backup of their own.
* The commands for keys and the recovery kit work as before, on the machine where Wardroom last ran.

#### Web processes of their own

With the data on a server, pages can be answered by processes beside the worker, which can be started again without stopping an agent. Start
Wardroom once more with the same settings and

    WARDROOM_WORKER_URL=http://127.0.0.1:7700     where the worker is
    WARDROOM_PORT=7701                            its own

and let the proxy send browsers there. It keeps a copy of the database under `<home>/web/<port>`, which needs the same care as the data itself.
It answers the usual pages from that and hands everything else to the worker, which decides who may do what. While the worker is away, whoever
has Wardroom open can go on reading, nothing can be changed, and the page cannot be opened anew. The connection between the two is not encrypted by Wardroom: keep them on one machine or a private network.
If it does not hear from the database server for three seconds, it asks the worker for everything. Until then somebody who was signed out can
still be answered. With several web processes, have the proxy keep each browser on one of them (by its address or a cookie): a change is
waited for only by the process it went through. Update the worker and the web processes together, and stop the web processes before you go
back to an older version.
On an encrypted install it needs the keys as well: the same settings, and the same access to the organization key and the key database as the worker.

## Supervised access

An administrator reads somebody's content only through the unlock service, a second process with its own data and an address of
its own. Nothing in Wardroom itself shows an administrator anybody's threads, whatever happens here.

* **Two people.** One administrator asks for one namespace or one thread, for 15 minutes to 8 hours (an hour unless said), with a reason. Another
  approves within 24 hours, or the request lapses. The approver cannot be the one who asked, nor a member of that namespace. Both sign the exact
  request with a hardware security key that has a PIN (WebAuthn, ES256 or EdDSA, registered with attestation "none"). Passkeys that sync to other
  devices are refused, as far as they say so of themselves.
* **Keys.** The first two administrators' keys are taken as they come, while the install is set up. After that a new administrator's first key
  signs nothing until **two** other administrators vouch for it, over that very key, and they must not be linked to each other (below): so no one
  person can make an account that signs. A further key is vouched for by its owner's own key, and by nobody else: a link made that way would stay for good. Then a key signs
  nothing for another 72 hours, in which everybody has heard of it. Every registration, vouching and forgetting is told to every administrator, in
  Wardroom and by mail. One key cannot be registered to two accounts.
* **Two people, not two accounts.** Two accounts count as linked, and their two signatures as one person's, when one's keys descend from the
  other's by vouching, however far back and whichever keys were used or forgotten since; or when both were vouched for by somebody who is the
  only one who vouched for either. An approval needs two accounts that are not linked, and so does lifting the 14-day block below. Accounts
  that the same two administrators vouched for are not linked, so in a small organization where two people vouch for everybody, the others can
  still approve each other's requests. Those two cannot approve the requests of anybody they vouched for, nor be approved by them; with only
  three administrators, the third pairs with nobody.
* **The log outside comes first.** Nothing opens, no search runs and no record is shown until the log has confirmed the entry about it. Each
  entry says who asked, who approved, why, what scope, every search and every record shown, who was told and how, and when access ended.
  Entries are chained by hash. **The people who run that log see the search terms**, which can say a lot on their own.
* **Read-only.** The administrator who asked signs once more to read, and sees threads, messages, agents' transcripts, missions, tasks, decisions,
  messages between agents and, for a namespace, its memory, goals and requests; 500 at a time; and can search in them. Not people's settings, API
  keys, sessions, environment secrets, files of workspaces or events. An export has to be named in the request.
* **Everybody concerned is told**, whatever their status: in Wardroom (Settings, Who read what, and the list of what needs them) and by email,
  when access opens, with the names and addresses of both administrators as they were when they signed and the reason, and when it ends, with
  every record that was opened and how many searches were made. If a mail could not be sent, Wardroom says so.
* **Somebody disabled lately.** If a member of the namespace was disabled in the last 14 days, or an administrator whom the one asking disabled,
  an emergency unlock is refused, unless another administrator lets it go ahead with a signature, for that namespace and those people, for a
  day. That signature counts only while its signer is an active administrator not linked to the one asking by vouching. The approval of any other request names them, so that the approver signs for that too.
* **A legal hold** can delay that, with its own second signature and a case reference, for up to 90 days, renewed the same way: the approval of a
  renewal is of that renewal, its case and its days. The log shows the delay. The case reference is not put in mail.
* **An emergency**: one administrator alone, for up to an hour. Every administrator is alerted at once and the people concerned are told as usual.
  Another administrator reviews it, with a security key, within three days; until then no further emergency unlock is possible.

To run it, give it an address of its own, such as `https://unlock.wardroom.example.org`, start `python -m wardroom.unlock serve` in `core/` with
the same settings as Wardroom and the ones below, and have the proxy send that address to `127.0.0.1:7701`. Set `WARDROOM_UNLOCK_URL` for Wardroom as
well: administrators go there from Settings, Who read what. The hand-over begins on the unlock service (`/unlock/sign-in`), which puts a value in a
cookie of that browser; Wardroom's `/auth/unlock` keeps its hash with a ticket good for a minute and once, and the ticket works only where that
cookie is, so a hand-over link sent to somebody else signs nobody in. The unlock service then has a cookie of its own, which ends when its holder
signs out of Wardroom or that session runs out. Being another origin is what keeps the main web app out of it: a script on a Wardroom page, or a
Wardroom server that was taken over, cannot read its pages, call it with its cookie, or ask a security key for its signatures.

| Variable | |
|---|---|
| `WARDROOM_UNLOCK_URL` | Its own https address. Not Wardroom's host, not a host that Wardroom's is part of, and not that of hosted apps. |
| `WARDROOM_UNLOCK_LOG` | Where the log is: an `https://` address that takes `POST {seq, prev, hash, entry}` and answers `{"recorded": "<that hash>", "receipt": "…"}`; anything else does not count. `file:/path` writes a file on this machine, for trying it out only, and only with `WARDROOM_UNLOCK_LOG_TRIAL=1`: whoever runs the machine can change it. syslog is not offered, because it never says whether it kept a message; put a relay in front of it that answers as above. |
| `WARDROOM_UNLOCK_LOG_TOKEN_FILE`, `WARDROOM_UNLOCK_LOG_CA_FILE` | A bearer token for the log, and its certificate authority, if it needs them. |
| `WARDROOM_UNLOCK_VAULT_TOKEN_FILE` | The unlock service's own Vault token, with `update` on `transit/decrypt/<key>` and `transit/encrypt/<key>`. Without it, it uses Wardroom's, and Vault's log cannot tell the two apart. |
| `WARDROOM_UNLOCK_HOME`, `WARDROOM_UNLOCK_PORT` | Its data (default `unlock` in Wardroom's data folder) and port (7701). |
| `WARDROOM_SMTP_HOST`, `_PORT`, `_SECURITY`, `_FROM`, `_USER`, `_PASSWORD_FILE`, `_CA_FILE` | Mail. `_SECURITY` is `starttls` (default), `tls`, or `none` for a server on this machine. Without a host nobody gets mail, and Wardroom says so to each of them. |

* **What it protects against:** an administrator, or two of them who do not act together, reading without being on record; an approval made
  up in the database; access wider or longer than approved; a notice left out by Wardroom; a script in the main web app. **What not:**
  somebody who has taken over the Wardroom server, the unlock service or the machine: Wardroom can open every namespace's key to run agents, and
  so can whoever controls it. Run the unlock service as another system user with its own data folder and Vault token, so that a mistake in one is
  not a way into the other. It writes one table of Wardroom's database, the notices, and its code allows itself nothing else there; the file
  itself it can write as a whole, which only the system's own permissions could prevent. Vault cannot limit it to one namespace; that is its own
  code. And somebody who runs Vault and is an administrator can read everything anyway.
* **A lost security key**: whoever runs the unlock service runs `python -m wardroom.unlock forget-keys <user id> <reason>`, which the log records and
  every administrator hears of. The person registers a new one, which another administrator vouches for.
* **No key left that signs**, so that nobody can vouch: whoever runs the unlock service runs
  `python -m wardroom.unlock set-up-again <administrator id> <administrator id> <reason>`. For a day, those two and nobody else can each register
  one key, which signs 72 hours later (`--at-once`, which is on record and told, for at once). It is refused while any key still signs, or if
  the two are linked by vouching, and it is on record and told to every administrator.
* **A link by vouching made by mistake**, which keeps two people from approving each other for good:
  `python -m wardroom.unlock unlink <voucher id> <account id> <reason>`, on record and told to every administrator.
* **The hand-over asks first.** A link can bring anybody's browser to Wardroom's `/auth/unlock`; it makes nothing, but shows a page of Wardroom's
  own that names whom the unlock service will be signed in as, and only that page's form makes the ticket.
* `python -m wardroom.unlock check` says whether its own chain holds and sends the log what it has not confirmed yet.
## Hosted apps

An app belongs to the namespace of the thread that deployed it, and its members can open it. On the **Apps** page, the owner of that thread
or a manager of the namespace can also let in people by their email address or name, or everybody who can sign in to Wardroom.
**There is no setting that opens an app to the internet**, to people without an account here, or to other programs. That is about who gets in,
and not about what gets out: an app can send what it has anywhere, and so can whoever has it open.

What to set up:

1. **A domain of its own for apps**, registered separately from Wardroom's: `apps.example.net` for `wardroom.example.org`, and not
   `apps.example.org`. Apps run code that agents wrote. On a common domain a browser would send Wardroom's cookies along with what an app's page asks for.
2. **A wildcard name and certificate**: `*.apps.example.net` leads to a proxy with TLS, which passes it on to Stoa at `127.0.0.1:7800`. The proxy has to
   leave the `Host` header as it is, pass WebSockets on, and keep no copies of answers. **Pass on `*.apps.example.net` and no other name.** Stoa's own API
   answers to `localhost`. It asks for a token, and refuses what carries the headers that proxies add, but not every proxy adds them.
3. `WARDROOM_APPS_URL=https://apps.example.net`, and the other `WARDROOM_` variables, for **both** services. The launcher does that; where they
   are started separately, see to it.
4. **A Linux host with Docker, and `ops/firewall.sh`** (as root, and again after every start of the machine; `ops/provision.sh` sees to both) for apps with a
   server of their own. Elsewhere only static ones work, and previews do not. The script makes the network for apps and the rules that keep them away from the host,
   the private networks and the address where clouds keep a machine's credentials. **Without these rules an app could reach all of that,** and code
   in a sandbox could reach apps past the check of who may open them. So before a service app starts, and every ten minutes, a container on that network tries. If it gets an
   answer from any of them, or the rules are not there, no service app starts, those that run are stopped, and the Apps page says why. The trial does not know the
   machines of your network: it goes by the rules being in force, and by the host itself and some addresses not answering.

If the address is missing, the app host is away or was started with other settings, or the network lets apps reach each other, nothing is
hosted, and the Apps page and agents say why. If `WARDROOM_APPS_URL` is wrong, Wardroom does not start and says so.
To see that the proxy works, open `https://anything.apps.example.net`: “Nothing is hosted here” comes from Stoa.

| Setting (Settings → Limits) | Default | |
|---|---|---|
| Apps per namespace, per person, and altogether | 20, 10, 200 | A person's count is of what their threads deployed, in all namespaces. |
| Apps running at a time | 40 | Those with a server of their own. If there is no place, the one that was unused for longest makes way, if that is more than five minutes. |
| Memory per app | 512 MB | And one processor. A change counts from the app's next start. |
| Disk per app | 2048 MB | Three releases, `/data`, and what it writes elsewhere. It is looked at about every half minute, so an app can go over it for a moment; then it is stopped. |
| Unused apps stop after | 240 minutes | The next visit starts them again, which takes some seconds. What an app does by itself in between, such as a daily job, does not happen. |

* **Previews** of a server in a sandbox can be opened by the members of the thread's namespace, and by nobody else.
* **Access ends within about five seconds** when somebody signs out, is disabled, leaves the namespace or is taken off the list, also
  for what is open at the time. It ends with the Wardroom session, too: whoever only uses an app is sent to sign in again after 8 hours, which most
  providers do without asking.
* **An app learns who its visitors are only if that is turned on for it.** Everybody is told so by Wardroom before they open it for the first time, also if they
  come by a link, and can turn back. (The button on that page works after a second.) The app then gets `X-Wardroom-Name` and `X-Wardroom-Email`, both
  percent-encoded, and `X-Wardroom-Email-Verified` (`yes` or `no`) with every request.
* **When a thread is deleted**, its apps stay with the namespace, where a manager can delete them. **When somebody leaves**, so do theirs. **When somebody is
  disabled**, the apps in their private namespace stop and are closed to everybody, and come back with them. When their private data
  is destroyed, 90 days later, so are these apps and what they had stored.
* **Not encrypted:** an app's files, its data, the command that starts it and its variables, all in Stoa's folder. Its name and description are.
  The folder is in no backup of Wardroom's.
* **An app can reach the internet.** The policy for sandboxes does not hold for apps, so an agent that may deploy can send data out that way.
  Where that is not acceptable, leave `WARDROOM_APPS_URL` unset.
* **Apps are one site to a browser.** Stoa refuses what a page of one app asks of another, with one exception: a link, which any page can also follow by
  itself. **So an app must not change anything when it is merely opened at some address** (a plain GET). An app can also set cookies for all of them. It
  cannot get in anywhere with that or read another's, but others may trip over them: they can take the place of an app's own cookie of the same name, unless that begins with
  `__Host-`, and very many or large ones make requests fail until the browser's cookies for the apps' domain are cleared. Apps have no service workers here.
* **WebSockets** carry messages of up to 1 MB, without compression, and 12 can be open for each visitor of an app.
* **At most 150 requests can be open at a time in one app,** live connections included, 120 for one visitor in all apps, and 300 in all apps of one owner. Whoever comes after
  that is told so (`503`). If the system allows Stoa fewer than about 1,800 open files, it is less: with 1,024, which some service managers set, it is 102 for an app. Stoa's log says
  at its start how much it is. `LimitNOFILE=65536` in the unit, or the like, gives it room.
* **If the app host has apps that the database does not know,** as after an older copy of the database was put back, they are stopped, administrators are told, and they
  are deleted with their data after 30 days in which that stayed so. Once the newest database is back they are known again, and stay stopped until somebody starts them
  on the Apps page. **A Wardroom that is started by mistake with an empty data folder,** beside the right Stoa, knows none of its apps, and has stopped all of them within about a minute.

### Trying a service app and a preview for the first time

On a Linux host with Docker, behind your proxy, with everything above set up:

1. Run `sudo ops/provision.sh <user>`, or `sudo ops/firewall.sh` if Docker and the image are there. It has to name `stoa-apps` as covered.
2. Have the proxy send `https://<your address>` to `127.0.0.1:7700` and `https://*.apps.example.net` to `127.0.0.1:7800`, and start Wardroom. Open
   `https://anything.apps.example.net`: Stoa says “Nothing is hosted here”.
3. Ask a lead: “deploy a small Node server that says hello and echoes a WebSocket, as an app called hello”. It opens from the Apps page, in half a minute that
   shows memory and disk, and a second person sees “You cannot open this app” at its address until you share it with them.
4. Take the second person off again while they have it open: within five seconds nothing of it answers them.
5. Ask the lead for a preview of a server in its sandbox. You can open it, and the second person cannot.
6. Run `sudo iptables -D DOCKER-USER -s 10.87.16.0/20 -j WARDROOM-EGRESS`. Within ten minutes the app stops and the Apps page says why. Run `ops/firewall.sh` again, and
   open the app: it starts.

## What to expect

* **Sessions** end after 8 hours without use, and after 24 hours in any case. A page that is only open does not count as use.
* **Administrators** manage people, credentials and limits. They see names and spending (in full under
  **Usage**), not anybody's threads. Only they
  change which sites sandboxes may reach. A change of group
  counts from the person's next sign-in.
* **To remove somebody**, disable them in **Settings → People**. They are signed out at once, their agents pause and
  their sandboxes stop. A namespace they alone managed gets its longest-standing member as manager. Also remove them at
  the provider; that alone lets a session they already have go on for up to a day.
* **90 days after that, or a little later, their private data is destroyed:** the key of their private namespace, and with it their private threads, files, memory and
  settings, and the hosted apps of that namespace with their data. What they did in shared namespaces stays, with their name on it, and so do the figures of what they used. **People** shows the
  date, and administrators are reminded in the last week. Enabling the person again cancels it. People who were disabled before this version
  of Wardroom are counted from its first start.
  * **To keep it longer,** for a legal case, choose **Keep data** and say why. Nothing is destroyed until somebody releases the hold, and then not
    for another week. The other administrators are told of a release.
  * **Every step is on record** under **People**: who disabled, enabled, held or released whom, when, and why, and what was destroyed. Nothing in Wardroom
    changes that record. Whoever runs the machine can change the database, and with it the record. If that matters to you, keep copies of the
    service's log somewhere else: it has the same steps, without the reasons.
  * **Only time in which Wardroom was running counts.** If it was off for more than three hours, if its clock was changed, or if you put back a backup, the date
    moves on, and at least a week is left. If anything is unclear, nothing is destroyed, and the log says why. So an install that is switched
    off every night never gets there. Nor does one that is restarted more often than every 12 hours.
  * **After you put back a backup, look at People.** Whoever was enabled again or held since it was made is not any more. You have a week, and administrators are
    reminded of it. The exception is a backup that is less than three hours old, of the whole data directory, or of the database and key store if it is less than an
    hour old: that looks like an ordinary restart, and those give a person another week only once in 30 days. Then there may be no more than 12 hours. The same
    goes for a virtual machine that is put back to an earlier moment while it runs.
  * **It is final once your backups of the key store from before are deleted,** so keep those for 30 days. Until then the data can be saved from a backup of the
    database, the key store and the data directory, all from the same time. Put it back in a separate place, not over the install: it would undo
    everything that everybody has done since. Start Wardroom there with its own `WARDROOM_HOME` and address, enable the person, and have them
    take out what is needed.
  * **If they come back later,** enable them. They get a new, empty account when they next sign in.
* **Agents of somebody away for 30 days** pause, and go on when that person signs in.
* **Each person** can have 6 agents at work and spend $500 a day, unless an administrator changes that in **Settings → Limits**.
* **Whose credential pays** follows the owner of a thread. An administrator saves the organization's in **Settings → Model access**. Anybody can save an
  Anthropic API key of their own in **Settings → Your API key**, which is then used for the threads they own. An administrator can also have
  everybody bring their own; agents of people without one wait, and those people are told what to do. Limits hold whoever pays.
* **A person's key** is encrypted under a key of theirs, and no administrator can see it in Wardroom. It goes to the model endpoint. If an administrator
  changes that, or puts a proxy in between, it is not used until its owner agrees. Whoever runs the machine could still get at it, as at everything
  else in the memory of the service, so give it a spending limit in the Claude Console. When a key is removed here,
  copies of the database from before still have it, encrypted: to be sure, delete it in the Console as well.
* **A key that is refused or used up** stops its owner's agents and nobody else's, and is tried again now and then. They do not go over to the organization's credential by themselves.
* **What is unread** is each person's own. Nobody is told who has read what, and somebody new in a namespace starts with nothing unread.
* **The security watch** looks at what agents do, for signs that one is trying to get out of what it is allowed. It is on from the start and paid with the organization's credential, at most $1 a day
  unless an administrator changes that. Members of a namespace see what was found in it. Administrators see who, when, what kind and how serious, and never what it was about.
  They can pause an agent. One that is paused goes on when an administrator and the owner of its thread, or a manager of its namespace, both agree and say why. Every step is on record. Tell people that it is there: When the watch looks at an agent, a stretch of what it did in their threads is sent to the model with the organization's credential..
* **Threads from before**, when the install was a local one, are set aside: nobody can open them, and they come back if you make it a
  local one again.
* **Run one copy of the service.** It keeps its database on its own disk.
