# OpenRouter image processing

Single-image descriptions and slide detection/description jobs share provider
selection in `backend/ai_provider.py`. The ASU prompt is unchanged. Set
`AI_PROVIDER=openrouter`, `ACCESSFLOW_OPENROUTER_API_KEY`, and
`OPENROUTER_VISION_MODEL=openai/gpt-4o` on the backend only. Legacy chart/graph
calls also use this selection and privacy preferences; set `LLM_MODEL_EDGES`
and `LLM_MODEL_SUMMARY` to `openai/gpt-4o` when switching existing deployments.
An explicit provider never falls back to the other provider on error. Without
`AI_PROVIDER`, an OpenRouter key takes precedence, otherwise Gemini is selected.

## Privacy boundaries

Requests enforce `provider.data_collection=deny`, are pinned to `OpenAI`, and
disable provider fallbacks. They do not enable plugins or web search. Images
are sent as inline data rather than public image URLs. Errors exposed by the
new adapter never contain request bodies, images, or credentials.

No-training is not zero-retention. The key tested on December 2, 2026 returned
HTTP 404 for GPT-4o with ZDR required, and succeeded with no-training routing.
`OPENROUTER_REQUIRE_ZDR=1` is available for accounts with an eligible endpoint;
it must fail rather than retry with weaker privacy preferences.

Before production use, the account owner must check OpenRouter settings:

- Turn off Private Input & Output Logging in Observability settings.
- Turn off OpenRouter Use of Inputs/Outputs in Privacy settings.
- If requiring ZDR, choose ZDR only to exclude Safety Retention endpoints.
- Review organization-level guardrails, permissions, and the applicable terms.

After that review, set `OPENROUTER_ACCOUNT_PRIVACY_CONFIRMED=1` to display the
administrator-confirmed account settings in the upload and public About notices.
This flag records an administrator attestation; it is not an automated policy audit.

These account preferences cannot be verified from an inference key alone by
this integration. Provider routing controls do not override OpenRouter's own
logging/reuse settings. OpenRouter retains request metadata; safety review and
legal exceptions can apply. This app also stores uploaded/cropped images and
generated descriptions for its normal review and sharing functionality. The
upload notice therefore does not claim zero storage, legal certification, or
an absolute guarantee against misuse.

The public `/ai/privacy` endpoint reports non-secret runtime configuration with
`Cache-Control: no-store`. The upload notice is conditional: Gemini deployments
or unavailable configuration must not display OpenRouter-specific assurances.

References verified December 2, 2026:

- https://openrouter.ai/docs/guides/privacy/data-collection
- https://openrouter.ai/docs/guides/features/zdr
- https://openrouter.ai/docs/guides/routing/provider-selection
- https://openrouter.ai/docs/guides/features/structured-outputs

## Local testing

Keep keys in an ignored backend environment file with mode 600, never in frontend
`VITE_*` variables or source control. Restart the web process and workers after
changing providers. Load `.env.openrouter.local` explicitly for a local test;
it is not automatically loaded by standard `load_dotenv()` startup.

Run `python -m unittest discover -s tests` without real keys. The OpenRouter
tests mock the SDK and assert routing constraints, image payloads, unchanged
ASU text, response validation, safe errors, and no Gemini fallback.
