# VIS Image Studio 2.0.1

A FastAPI application for documentary image research, unique candidate allocation, human review, and complete ZIP packaging.

## Core rule

**One VIS = one unique image.** A complete ZIP is all-or-nothing: every expected VIS must have exactly one image, each image must download as a valid supported image file, and exact or visually similar duplicates block ZIP creation.

## Search sources

The research engine queries these public collections through their documented APIs:

1. Openverse image search API.
2. Wikimedia Commons MediaWiki Action API.
3. Library of Congress photographs JSON API.

Search providers are isolated. A provider failure or rate limit is recorded and does not stop the other providers from returning results. Provider cooldowns and request spacing reduce repeated pressure on public services. Search results are candidates only; they are not evidence of a person's identity. Automatic recommendations require a minimum metadata match score; lower-scoring results may still be shown for human review but are not auto-recommended.

Each VIS card also offers a direct Google Images search link for supplementary human research. The app does not scrape Google Images, bypass CAPTCHAs, evade robots restrictions, or bypass provider access controls. No paid API key is required for the three configured sources, although each source may apply its own availability and rate limits.

## Workflow

1. Paste VIS requests or upload a TXT file.
2. Parse and check the VIS identifiers.
3. Start one background research job for all VIS requests.
4. The server searches the three providers and ranks candidates using text relevance and available image dimensions.
5. The server allocates unique direct-image URL candidates across VIS requests for the top recommendations. Candidate ranking is not identity verification.
6. Review each candidate, open its original source page, and select exactly one image for each VIS.
7. Classify it as an unverified candidate, a human-verified authentic image, or a contextual alternative.
8. Create the complete ZIP. The server downloads every selected file, validates image content and dimensions, computes SHA-256 and perceptual hashes, and blocks the entire ZIP if any VIS is missing, any download fails, or duplicates are detected.

## ZIP contents

- `VIS-001.jpg` (one image per VIS; extension follows the actual file format)
- `manifest.json` (source URLs, attribution, classification, file dimensions, byte count, SHA-256 and perceptual hash)
- `quality_report.json` (coverage and duplicate-check result)
- `README.txt` (documentary integrity notes)

Image bytes are stored without resizing or recompression. Downloads are limited to 25 MB per image and 500 MB total per ZIP; each project supports up to 100 VIS requests. The final ZIP is not generated if the complete quality gate fails.

## Important integrity rules

- **Authentic-person-photo first:** for any VIS that calls for the missing person, search first for an authentic photograph of the actual person. Only a human may classify it as authentic after independent identity verification; metadata relevance or visual resemblance is never proof.
- **Closest truthful alternative second:** if no authentic photograph can be verified, use the closest genuinely relevant non-person contextual image that fits the exact caption (such as the actual home, workplace, street, building, document, object or case-related setting). Clearly label it “Contextual alternative — not the missing person.”
- Never use a lookalike, unrelated person, actor, model, stock portrait or AI-generated person as a substitute for the missing person.
- A contextual alternative must not imply that it depicts the missing person, CCTV, an actual event or evidence.
- A successful image-file check proves that the downloaded file is a valid supported image; it does not prove identity, relevance, copyright ownership, or permission to reuse it.
- The 64-bit pHash duplicate check (Hamming distance threshold 8) is an automated similarity safeguard. It can flag near-identical images; a human should review any borderline case.
- If the sources do not return a suitable unique candidate, the VIS remains unresolved. The app does not invent an image or silently reuse another VIS image.

## Reliability and security

- Per-provider request spacing and cooldowns for rate limits and access errors.
- Bounded retry for transient network and server errors; short 429 retries only when the provider explicitly permits a brief wait; no infinite retry loops. 403/404 and CAPTCHA-style HTML responses are reported rather than bypassed.
- Short-lived in-memory search cache.
- Background research jobs with progress polling.
- Browser-side session recovery for the TXT and selected candidates.
- HTTPS-only image downloads, public-IP checks, redirect revalidation, 25 MB per-image and 500 MB per-ZIP limits, content checks, Pillow verification and pixel-count limits. ZIPs are assembled from temporary disk files to avoid keeping the entire project in application memory.
- ZIP creation is all-or-nothing; failures are returned as structured issues. Images are staged on temporary disk files and the ZIP is streamed to the browser, avoiding a full-project memory copy.

## API routes

- `GET /` — application interface.
- `GET /version` — version and feature list.
- `GET /healthz` — service health.
- `GET /providers` — provider status and cooldowns.
- `POST /parse` — parse VIS lines.
- `POST /upload-txt` — upload and parse a TXT file.
- `POST /search-images` — search all configured providers for one query.
- `POST /research-jobs` — start automatic research for all VIS requests.
- `GET /research-jobs/{job_id}` — poll job progress and results.
- `POST /download-zip` — validate and package a complete one-image-per-VIS ZIP.

## Deployment

Render build command:

```bash
pip install -r requirements.txt
```

Render start command / Procfile:

```bash
uvicorn app:app --host 0.0.0.0 --port $PORT
```

Python 3.11 or newer is recommended. Each research job and complete ZIP supports up to 100 VIS requests. The research-job registry and provider cooldowns are process-local memory. A server restart clears active jobs; the browser retains the TXT and saved selections, but a cleared research job must be started again.

## Local checks

```bash
python -m py_compile app.py tests/test_core.py
python -m pytest -q
node --check app.js
```

`app.js` is browser JavaScript, so use a JavaScript syntax checker such as `node --check app.js` when Node.js is available.
