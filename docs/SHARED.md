# One Wardroom for an organization

People sign in with the organization's own accounts. Each has private threads and memory, and can make
[namespaces](ARCHITECTURE.md#namespaces-and-owners) where they and their agents work with others. A local install needs none of this
and is not changed by it.

## Not ready for real use yet

* **Content is not encrypted.** Whoever can read the server's disk or its backups can read every thread. Encryption is the next step.
* **Everybody's agents use one model credential**, the one an administrator saves in Settings.
* **No app hosting or previews.** Apps have no owners yet.
* **Never tried with a real identity provider**, only with the one in the tests, which speaks the same protocol.
* The sign-in has had one independent review, by another AI agent and not by a person. What it found is fixed.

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

5. Give it Docker or Podman, and run `ops/firewall.sh` on the host: without that, the sandboxes of different people can reach each other.
   On a shared install code runs in containers only.

| Also | |
|---|---|
| `WARDROOM_SANDBOX_IMAGES` | Images that agents may use besides the default one, separated by commas. |
| `WARDROOM_LEAVE_SHARED` | `1`, for one start, makes a local install of the database again. Without it Wardroom does not start when `WARDROOM_OIDC_ISSUER` has gone missing. |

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
