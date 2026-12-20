# VIS Image Studio v0.6

FastAPI app for parsing VIS requests, discovering openly licensed image candidates through the Openverse API, selecting/reviewing candidates, validating and downloading image files, and creating a ZIP with a manifest.

## Verify deployment

Open `/version`. A current deployment returns `"version": "0.6.0"`. The home page disables HTML caching and uses versioned static asset URLs.

## Run

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 10000
```

## Important limits

- Openverse searches openly licensed media; it is not a comprehensive Google Images replacement and may not index news or police photographs.
- Search results do not verify a person's identity. A human must inspect the original source page and explicitly classify each selected image.
- The app does not scrape Google Images. Google prohibits automated queries without permission.
- Image downloads are limited to public HTTPS URLs, checked across redirects, with a 25 MB limit and image-format validation.
- Before unrestricted public deployment, add authentication, per-user quotas, durable job storage, stronger DNS-rebinding protections, and operational monitoring.
