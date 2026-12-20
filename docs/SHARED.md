# One Wardroom for an organization

People sign in with the organization's own accounts. Each has private threads and memory, and can make
[namespaces](ARCHITECTURE.md#namespaces-and-owners) where they and their agents work with others. A local install needs none of this
and is not changed by it.

## Not ready for real use yet

* **There is no recovery kit yet.** Whoever loses the organization key or the key store loses everything. That is the next step.
* **Everybody's agents use one model credential**, the one an administrator saves in Settings.
* **No app hosting or previews.** Apps have no owners yet.
* **Little tried.** Signing in was tried by hand with Keycloak 26.8 and encryption with Vault 2.2, each on one machine; no other provider, and no
  organization's own setup.
* Sign-in and encryption have been reviewed by other AI agents, and not by a person. What they found is fixed, or listed here as a step or a limit.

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
6. Give it Docker or Podman, and run `ops/firewall.sh` on the host: without that, the sandboxes of different people can reach each other.
   On a shared install code runs in containers only.

| Also | |
|---|---|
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
| `WARDROOM_KEY_STORE` | The file with the encrypted keys (default `keys/keys.db` in the data directory). |
| `WARDROOM_KEY_FILE` | With `file`: the organization key (default `keys/organization.json` in the data directory). |

* **Back up the key store, separately from the database.** Neither is of use without the other. Keep its copies for a short time only: they
  are what would bring back a thread that was deleted.
* **The people who run Vault should not be Wardroom administrators.** Somebody who is both can read everything.
* **If a stored value is damaged**, whoever opens it is told, and the agents of that namespace rest until it is put right or the thread is
  deleted. Everybody else goes on. If there is no better copy, stop Wardroom and run `python -m wardroom.sealing repair` in `core/`. It moves what
  cannot be read to the folder `unreadable`, as it is, and puts placeholders in its place.
* **If you put back an older key store**, Wardroom notices that keys are missing and does not start. Put the newest one back. If it is lost,
  start once with the setting that the message names: it goes on without what those keys open.
* **If Vault is away**, people can work for up to an hour with what is open. Then pages say so and agents pause, and both go on by
  themselves when it is back.
* **Not encrypted:** who is in which namespace, times, states, models, costs, which sites sandboxes contacted, sandbox names, people's names
  and addresses, the install's own settings such as the network policy and the model endpoint, and the files in live workspaces, which sandboxes have to read. Put the data directory on an encrypted disk.
* **The model provider** gets the content of every request, as before.

A local install can use the same settings. Turning encryption on converts what is there at the next start; copies from before remain in
`backups` for 30 days. To go back, stop Wardroom and run `python -m wardroom.sealing decrypt` in `core/`, then remove the settings.
If something is damaged, it says what before changing anything, and `repair` has to come first.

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
* **Each person** can have 6 agents at work and spend $100 a day, unless an administrator changes that in **Settings → Limits**.
* **Threads from before**, when the install was a local one, are set aside: nobody can open them, and they come back if you make it a
  local one again.
* **Run one copy of the service.** It keeps its database on its own disk.
