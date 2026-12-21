# One Wardroom for an organization

People sign in with the organization's own accounts. Each has private threads and memory, and can make
[namespaces](ARCHITECTURE.md#namespaces-and-owners) where they and their agents work with others. A local install needs none of this
and is not changed by it.

## Not ready for real use yet

* **Everybody's agents use one model credential**, the one an administrator saves in Settings.
* **Hosted apps are new.** The way into one was tried by hand in Chrome on one machine, with static apps and without TLS, and in automatic tests with
  stand-ins for containers. No service app has run on a shared install with Docker yet.
* **Little tried.** Signing in was tried by hand with Keycloak 26.8 and encryption with Vault 2.2, each on one machine; no other provider, and no
  organization's own setup.
* Sign-in and encryption have been reviewed by other AI agents, hosted apps by nobody but the one that wrote them, and none of it by a person. What they found is fixed, or listed here as a step or a limit.

## Set it up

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
7. Give it Docker or Podman, and run `ops/firewall.sh` on the host: without that, the sandboxes of different people can reach each other.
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

* **Back up the key store, separately from the database.** Neither is of use without the other. Keep its copies for a short time only: they
  are what would bring back a thread that was deleted.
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

### The recovery kit

If the key in Vault is lost, nothing in Wardroom could be read again. The kit is the way back. It is a second key to everything, split into
five shares on paper, of which any three together make it. All commands are run in `core/`, in a terminal, with Wardroom's settings.

1. **Make it:** `python -m wardroom.recovery_kit create`, with the five holders present. Each is shown one share, alone, writes it down and types it
   in again. Then set `WARDROOM_RECOVERY_KEY` to what it prints, and start Wardroom.
2. **Practise:** `python -m wardroom.recovery_kit practise`, with three holders. It goes through a whole recovery on a copy of the keys, opens everything
   with them, and changes nothing in use. Wardroom can be running. Repeat it every year, and when a holder changes.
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

## Hosted apps

An app belongs to the namespace of the thread that deployed it, and its members can open it. On the **Apps** page, the owner of that thread
or a manager of the namespace can also let in people by their email address or name, or everybody who can sign in to Wardroom.
**An app cannot be opened to the internet**, to people without an account here, or to other programs.

What to set up:

1. **A domain of its own for apps**, registered separately from Wardroom's: `apps.example.net` for `wardroom.example.org`, and not
   `apps.example.org`. Apps run code that agents wrote. On a common domain a browser would send Wardroom's cookies along with what an app's page asks for.
2. **A wildcard name and certificate**: `*.apps.example.net` leads to a proxy with TLS, which passes it on to Stoa at `127.0.0.1:7800`. The proxy has to
   leave the `Host` header as it is, pass WebSockets on, and keep no copies of answers.
3. `WARDROOM_APPS_URL=https://apps.example.net`, and the other `WARDROOM_` variables, for **both** services. The launcher does that; where they
   are started separately, see to it.
4. **A Linux host with Docker** for apps with a server of their own. Elsewhere only static ones work, and previews do not. Run `ops/firewall.sh`
   there, or sandboxes may be able to reach apps past the check of who may open them.

If the address is missing, the app host is away or was started with other settings, or the network lets apps reach each other, nothing is
hosted, and the Apps page and agents say why. If `WARDROOM_APPS_URL` is wrong, Wardroom does not start and says so.
To see that the proxy works, open `https://anything.apps.example.net`: “Nothing is hosted here” comes from Stoa.

| Setting (Settings → Limits) | Default | |
|---|---|---|
| Apps per namespace, and per person | 20, 10 | A person's count is of what their threads deployed, in all namespaces. |
| Memory per app | 512 MB | And one processor. A change counts from the app's next start. |
| Disk per app | 2048 MB | Three releases, `/data`, and what it writes elsewhere. It is looked at about every half minute, so an app can go over it for a moment; then it is stopped. |
| Unused apps stop after | 240 minutes | The next visit starts them again, which takes some seconds. What an app does by itself in between, such as a daily job, does not happen. |

* **Previews** of a server in a sandbox can be opened by the members of the thread's namespace, and by nobody else.
* **Access ends within about five seconds** when somebody signs out, is disabled, leaves the namespace or is taken off the list, also
  for what is open at the time. It ends with the Wardroom session, too: whoever only uses an app is sent to sign in again after 8 hours, which most
  providers do without asking.
* **An app learns who its visitors are only if that is turned on for it.** It then gets `X-Wardroom-Name` and `X-Wardroom-Email`, both
  percent-encoded, and `X-Wardroom-Email-Verified` (`yes` or `no`) with every request.
* **When a thread is deleted**, its apps stay with the namespace, where a manager can delete them. **When somebody leaves**, so do theirs. **When somebody is
  disabled**, the apps in their private namespace stop and are closed to everybody, and come back with them. When a namespace's key is destroyed, its
  apps are deleted with their data.
* **Not encrypted:** an app's files, its data, the command that starts it and its variables, all in Stoa's folder. Its name and description are.
  The folder is in no backup of Wardroom's.
* **An app can reach the internet.** The policy for sandboxes does not hold for apps, so an agent that may deploy can send data out that way.
  Where that is not acceptable, leave `WARDROOM_APPS_URL` unset.
* **Apps are one site to a browser.** Stoa refuses what one asks of another. An app can still set cookies for all of them, which others may trip over: one
  that keeps a login of its own should give that cookie a name beginning with `__Host-`. Apps have no service workers here.

## What to expect

* **Sessions** end after 8 hours without use, and after 24 hours in any case. A page that is only open does not count as use.
* **Administrators** manage people, credentials and limits. They see names and spending (in full under
  **Usage**), not anybody's threads. Only they
  change which sites sandboxes may reach. A change of group
  counts from the person's next sign-in.
* **To remove somebody**, disable them in **Settings → People**. They are signed out at once, their agents pause and
  their sandboxes stop. A namespace they alone managed gets its longest-standing member as manager. Also remove them at
  the provider; that alone lets a session they already have go on for up to a day.
* **Agents of somebody away for 30 days** pause, and go on when that person signs in.
* **Each person** can have 6 agents at work and spend $500 a day, unless an administrator changes that in **Settings → Limits**.
* **Threads from before**, when the install was a local one, are set aside: nobody can open them, and they come back if you make it a
  local one again.
* **Run one copy of the service.** It keeps its database on its own disk.
