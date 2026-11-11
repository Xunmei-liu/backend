# Short-term demo

Use `demo/free-hosting` in both forks. The frontend branch includes slide uploads and the contrast changes; the upstream PRs do not need to be merged.

## Supabase login

Create a separate Free project for demo accounts. Use asymmetric JWT signing (ES256 or RS256), which the backend verifies through JWKS. Disable new user signups and create test users in Authentication > Users. Students opening published permalinks do not need accounts.

Keep the project URL and publishable key for the frontend. Do not use a service-role key there.

## Render backend

Create a Blueprint from `Xunmei-liu/backend`, branch `demo/free-hosting`, using `render.yaml`. Confirm both the web service and PostgreSQL database show **Free**. No paid worker or disk is required.

Supply these environment variables in Render, not in Git:

| Variable | Value |
| --- | --- |
| `SUPABASE_URL` | Demo project's URL |
| `CORS_ORIGINS` | Exact frontend origin, such as `https://your-demo.vercel.app` |
| `GEMINI_API_KEY` | Google AI Studio API key |
| `GOOGLE_CREDENTIALS` | Service-account JSON for Google Cloud Vision OCR |

The Blueprint connects PostgreSQL automatically. Startup applies migrations before starting one API process with its worker thread. PDFs, crops, descriptions and queued jobs use the database; temporary processing files remain disposable. It does not copy the local demo database.

## Vercel frontend

Import `Xunmei-liu/frontend` into a separate Hobby project. Set its production branch to `demo/free-hosting`, framework to Vite, Node.js to 22.x, build command to `npm run build`, and output directory to `dist`. Keep the existing `vercel.json` rewrite so permalink refreshes work.

Set `VITE_API_URL` to the Render HTTPS URL, plus `VITE_SUPABASE_URL` and `VITE_SUPABASE_ANON_KEY` from the demo Supabase project. Do not set `VITE_AUTH_MODE=dev`. Redeploy after changing build-time variables.

Use the stable Vercel origin in Render's `CORS_ORIGINS`, Supabase's Site URL, and the allowed redirect `https://your-demo.vercel.app/auth/callback`. Check deployment protection before sharing with participants.

## Before sharing

- Sign in with a test account and upload a small, non-sensitive PDF.
- Keep the results page open while processing. Review each crop and description.
- Save an edit, then open and refresh its permalink in a signed-out browser.
- Restart the backend and confirm the saved image and description remain available. Interrupted processing may need Retry.
- Try a full upload on Render and inspect memory usage. The 512 MB tier may not fit the existing PyTorch model; a local build is not proof it will.

Render Free sleeps after 15 idle minutes. Its free PostgreSQL database has 1 GB storage and expires after 30 days. Export needed results before expiry. The service and database are free, but Gemini and Google Cloud Vision can still incur usage charges. Use small test decks and disable the service after interviews. Do not upgrade plans without approval.

References: [Render Free](https://render.com/docs/free), [Blueprints](https://render.com/docs/blueprint-spec).
