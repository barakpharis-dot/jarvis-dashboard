# The Batcave

A personal email and task dashboard. It reads a Gmail inbox, sorts each email into a category, writes a short summary, suggests tasks from action items, and shows everything on one page alongside Google Calendar.

The site used to be called "JARVIS", so the repo name and some internal names still say jarvis.

The site's address, the Supabase project, and every key live in the owner's Railway and Supabase accounts, not in this repo. **This repo should be private.** It holds code that handles school email.

---

## How it fits together

| Piece | What it does |
| --- | --- |
| **GitHub** (this repo) | Stores the code. The app is in `jarvis-starter/`. |
| **Railway** | Runs the site. Rebuilds automatically on every push to `main`. Holds the secret keys under **Variables**. Logs are under **Deployments → View logs**. |
| **Supabase** | The database (`emails`, `tasks` and a few smaller tables). Changes are made in its SQL Editor. |
| **Gmail / Google Calendar APIs** | Read and send email, move email to the Trash, and manage calendar events. Signed in through `/auth/start`. |
| **Anthropic API** | Summarizes and classifies each **new** email once. Senders listed in `KNOWN_RULE_SENDERS` skip the AI entirely. |

**Files that matter:**

- `jarvis-starter/main.py`: the server.
- `jarvis-starter/dashboard.html`: the whole page. There is only one page file now. If you upload an old `dashboard-20.html`, the site ignores it.
- `jarvis-starter/classifier.py`: the prompt that is sent to the AI.
- `jarvis-starter/gmail_client.py`: Google sign-in and reading Gmail.

### Railway variables

| Name | What it is |
| --- | --- |
| `SITE_PASSWORD` | The password for the site. **Set this.** Until it's set, the site is open to anyone with the link and shows a red warning bar. Changing it logs out every browser. |
| `ANTHROPIC_API_KEY` | Key from console.anthropic.com. Must belong to the same organization that holds the credit. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` | From Google Cloud Console. The redirect URI ends in `/auth/callback`. |
| `SUPABASE_URL`, `SUPABASE_KEY` | From Supabase → Settings → API. |
| `KNOWN_RULE_SENDERS` *(optional)* | Comma-separated sender domains that are always "promotions" and never sent to the AI, like receipts and stores. Adding more saves money. |
| `NAMED_CONTACTS` *(optional)* | `name:category` pairs that always get a fixed category. |

Railway's **Root Directory** setting must be `jarvis-starter`.

---

## Syncing

- Sync runs every 2 hours, and on demand with **Sync now**.
- Each sync looks at the newest 25 inbox emails and only sends **ones it hasn't seen before** to the AI, so each email costs one AI call, once.
- If the AI can't be reached (no credit, wrong key), the email is still saved as "other" with no summary, and the next sync tries it again.
- The page shows why a sync failed, for example "Out of Anthropic API credit" or "Google sign-in expired." The same message is available at `/sync/status`.

## Where to check when it breaks

1. **Read the message under Sync now.** It names the problem.
2. **"Google sign-in expired":** visit `/auth/start` on the site. It expires about weekly while the Google Cloud OAuth app is in "Testing" mode. Publishing the app stops this.
3. **"Out of Anthropic API credit" or "API key is wrong":** at console.anthropic.com, check that the credit and the key are in the **same organization**. A Claude.ai subscription does **not** pay for API use.
4. **Anything else:** Railway → Deployments → View logs.

---

## Known issues and to-dos

1. **Make this repo private** (GitHub → Settings → General → Danger Zone → Change visibility).
2. **Publish the Google OAuth app** so the weekly sign-in expiry stops.
3. **Finish rotating secrets** after the November incident (Google client secret, Supabase key).
4. **Update `schema.sql`.** It's out of date and is missing several tables and columns the app uses. Don't rebuild the database from it.
5. **Cheaper model (optional):** `classifier.py` uses Claude Haiku 4.5. The newer Haiku 5.5 is about a tenth of the price per email, but switching needs a library upgrade and testing.
6. **Text message syncing** (idea, not built). Wait until Supabase Row-Level Security is set up before storing texts.
7. **Optional:** turn on auto-reload in Anthropic billing so credit doesn't run out.

**Leave these "JARVIS" names alone:** calendar events the site creates contain "Added from JARVIS" in their notes, and the site uses that text to tell its own events apart. The saved light/dark setting also keeps its old name.

## Useful SQL (Supabase SQL Editor)

Newest emails (read-only):

```sql
select received_at, archived, category, source, subject
from emails order by received_at desc limit 20;
```

Count visible and hidden emails:

```sql
select archived, count(*) from emails group by archived;
```

Bring back every hidden email:

```sql
update emails set archived = false where id is not null;
```

## Privacy

The database holds emails from parents and district staff that may include student information. Don't copy that data out of Supabase or the Railway logs, and keep access limited to people the owner trusts. Check with the district before giving anyone else access.
