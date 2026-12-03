# EVLI on Vercel

**Read this first.** Vercel runs your code as short-lived serverless functions. Each instance has a **temporary** private disk (`/tmp`) that is
wiped when it goes idle or you redeploy, and different instances do not share it. EVLI stores its data in a SQLite file, so on Vercel:

| Works exactly as now | Different on Vercel |
|---|---|
| All pages, roles, permissions, imports, QR scan pages, reports (PDF/Excel), dashboards | **Data is not permanent.** Use it for a demo, trial or review, not for the real register |
| Sign-in, lock-out, CSRF, audit trail | Uploads over **4.5 MB** are refused by Vercel (photos, imports) |
| Appearance, font and colour settings | No automatic backups, e-mail queue or monitor (Vercel does not run background programs) |

## Deploy (about 5 minutes)

1. Put this folder in a **private** GitHub repository (or use the Vercel CLI: `vercel`).
2. In Vercel: **Add New > Project**, pick the repository and leave the defaults. The framework should show **Flask** (it finds `api/index.py`). Do not add rewrites or a build command.
3. **Settings > Environment Variables**, add:
   * `EVLI_SECRET_KEY` : a long random text (32+ characters), the same for every deployment of this site
   * `EVLI_INITIAL_ADMIN_PASSWORD` : first password for user `admin` (8+ characters, upper and lower case, a number)
4. **Deploy**. Open the address, sign in as `admin`, set a new password, and set up the authenticator app when asked (same as on your PC).

If a setting is missing, the site shows a plain page that tells you which one to add. Nothing breaks.

### Optional: start with your own data
Copy a database file to `seed/evli.db` before deploying. It is loaded into each new instance. **Anything in `seed/` is uploaded to Vercel**, so only
use a copy you are happy to host online, and turn on Vercel **Deployment Protection** so strangers cannot open it. Never upload `secret.key`, `mail.key` or backups.

## Real use (permanent data)
For the live register use a host with a permanent disk, running the same program as on your PC (`run.py`): a small VPS, or Render / Railway / Fly.io with a
persistent volume, with `EVLI_DATA_ROOT` pointing at the volume. Or keep it on the property computer, which also keeps the local-network QR scanning. Ask and a
container (Dockerfile) setup can be prepared. Moving EVLI to Vercel for real use would need the database changed to a hosted one (for example Turso or Postgres), which is a larger change.

Files: `api/index.py` (entry point), `vercel.json`, `.vercelignore`, `.python-version`, `seed/`. Local Windows use does not use any of them.

## If the build fails
* `FLASK_ENTRYPOINT_NOT_FOUND ... does not define a top-level "app"`: use the current `api/index.py` (it contains the line `app = Flask(__name__, ...)`).
* Pages show 404 or `/api/index`: remove any `rewrites` from `vercel.json`; the current file has none.
* The site shows "EVLI needs two settings": add the two environment variables above and redeploy.
