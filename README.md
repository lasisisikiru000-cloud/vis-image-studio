# VIS Image Studio 0.7.0


FastAPI app for parsing VIS cue requests, searching Openverse image candidates, reviewing selections, and packaging verified image downloads into a ZIP.

Deploy
------

Render should run `pip install -r requirements.txt` and start with the included Procfile.

Python runtime
--------------

The project is pinned to Python 3.12.10 via `runtime.txt`. This ensures Render uses the correct interpreter version and avoids compatibility issues with newer Python releases.

Input format
------------

One request per line, for example:

```
VIS-001: York street scene, England, 2009
VIS-002: University campus exterior, York
```

Important limitations
--------------------- 

* Search uses the Openverse public image API (not Google Images). Anonymous access is rate-limited and may be temporarily unavailable. No API credentials are bundled.
* Search results are candidates, not verified evidence. A human must manually verify identity, relevance, source and usage rights before downloading.
* Only HTTPS downloads returning a valid image file are included. Failures are recorded in `manifest.json` inside the ZIP.
* Downloads are limited to 20 MB per image and 100 selected images per ZIP. Original pixel dimensions are preserved; images are not resized.
* This app does not scrape Google Images, cannot bypass CAPTCHAs, robots restrictions or access controls.
