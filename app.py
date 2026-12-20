import io, json, re, socket, ipaddress, zipfile, time
from pathlib import Path
from urllib.parse import urlparse, urljoin

import requests
from PIL import Image
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
app = FastAPI(title="VIS Image Studio")
app.mount("/assets", StaticFiles(directory=str(BASE)), name="assets")
APP_VERSION = "0.6.0"
UA = "VIS-Image-Studio/0.6 (image research and archiving)"
MAX_IMAGE_BYTES = 25 * 1024 * 1024


def parse_vis(text):
    result, seen = [], set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(VIS[-_ ]?\d+)\s*(?:[|:—-]\s*|\s+)(.+)$", line, re.I)
        if match:
            vis = match.group(1).upper().replace("_", "-").replace(" ", "-")
            if vis not in seen:
                result.append({"vis": vis, "request": match.group(2).strip()})
                seen.add(vis)
    return result


def safe_public_url(url):
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise ValueError("Only public HTTPS URLs are accepted.")
    try:
        infos = socket.getaddrinfo(p.hostname, 443, type=socket.SOCK_STREAM)
        addresses = {ipaddress.ip_address(info[4][0]) for info in infos}
        if not addresses or any(not ip.is_global for ip in addresses):
            raise ValueError("URL resolves to a non-public network address.")
    except socket.gaierror:
        raise ValueError("Could not resolve image host.")
    return p


def safe_fetch(url, max_redirects=5):
    current = url
    for _ in range(max_redirects + 1):
        safe_public_url(current)
        response = requests.get(current, timeout=(8, 25), allow_redirects=False,
                                stream=True, headers={"User-Agent": UA})
        if response.is_redirect or response.is_permanent_redirect:
            target = response.headers.get("location")
            response.close()
            if not target:
                raise ValueError("Redirect had no destination.")
            current = urljoin(current, target)
            continue
        response.raise_for_status()
        chunks, total = [], 0
        for chunk in response.iter_content(65536):
            total += len(chunk)
            if total > MAX_IMAGE_BYTES:
                response.close()
                raise ValueError("Image exceeds 25 MB.")
            chunks.append(chunk)
        response.close()
        return b"".join(chunks), current
    raise ValueError("Too many redirects.")


@app.get("/", response_class=HTMLResponse)
async def home():
    from fastapi.responses import Response
    return HTMLResponse((BASE / "index.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/version")
async def version():
    return {"app": "VIS Image Studio", "version": APP_VERSION, "image_search": "Openverse"}


@app.post("/parse")
async def parse(text: str = Form("")):
    items = parse_vis(text)
    return {"items": items, "count": len(items)}


@app.post("/upload-txt")
async def upload_txt(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".txt"):
        raise HTTPException(400, "Please upload a TXT file.")
    raw = (await file.read()).decode("utf-8-sig", errors="replace")
    items = parse_vis(raw)
    return {"items": items, "count": len(items)}


@app.post("/search-images")
async def search_images(payload: dict):
    query = str(payload.get("query", "")).strip()
    if not query or len(query) > 400:
        raise HTTPException(400, "Enter an image search request (maximum 400 characters).")
    # Openverse is a free discovery source for openly licensed media; it is not a people-identity verifier.
    try:
        response = requests.get("https://api.openverse.org/v1/images/",
            params={"q": query, "page_size": 12, "mature": "false"},
            timeout=(8, 20), headers={"User-Agent": UA})
        response.raise_for_status()
        data = response.json()
    except requests.RequestException:
        raise HTTPException(502, "Image search is temporarily unavailable. Please retry later.")
    except ValueError:
        raise HTTPException(502, "Image search returned an invalid response.")
    candidates = []
    for item in data.get("results", []):
        image_url = item.get("url")
        page_url = item.get("foreign_landing_url") or item.get("detail_url")
        if not image_url or not page_url:
            continue
        candidates.append({
            "title": item.get("title") or "Untitled image",
            "thumbnail": item.get("thumbnail") or image_url,
            "url": image_url,
            "source": page_url,
            "creator": item.get("creator") or "Unknown creator",
            "provider": item.get("provider") or item.get("source") or "Openverse",
            "license": item.get("license") or "Unspecified",
            "license_url": item.get("license_url"),
            "width": item.get("width"), "height": item.get("height")
        })
    return {"query": query, "count": len(candidates), "provider": "Openverse", "candidates": candidates}


@app.post("/download-zip")
async def download_zip(payload: dict):
    items = payload.get("items", [])
    if not isinstance(items, list) or len(items) > 200:
        raise HTTPException(400, "Provide up to 200 VIS entries.")
    manifest, files, used = [], {}, set()
    for item in items:
        vis = str(item.get("vis", "")).strip().upper()
        url = str(item.get("url", "")).strip()
        source = str(item.get("source", "")).strip()
        classification = str(item.get("classification", "unreviewed"))
        entry = {"vis": vis, "filename": None, "status": "failed", "classification": classification,
                 "width": None, "height": None, "direct_image_url": url, "source_page_url": source}
        try:
            if not re.fullmatch(r"VIS-\d+", vis):
                raise ValueError("VIS name must look like VIS-001.")
            if classification not in {"authentic_verified", "contextual_alternative"}:
                raise ValueError("Choose and confirm an image classification before downloading.")
            if not source.startswith("https://"):
                raise ValueError("A source-page HTTPS URL is required.")
            data, final_url = safe_fetch(url)
            image = Image.open(io.BytesIO(data))
            image.verify()
            image = Image.open(io.BytesIO(data))
            fmt = (image.format or "").upper()
            extensions = {"JPEG":"jpg", "PNG":"png", "WEBP":"webp", "GIF":"gif", "BMP":"bmp", "TIFF":"tif"}
            if fmt not in extensions:
                raise ValueError("Unsupported or unrecognized image format.")
            filename = f"{vis}.{extensions[fmt]}"
            if filename in used:
                raise ValueError("Duplicate VIS filename.")
            used.add(filename)
            files[filename] = data
            entry.update(filename=filename, status="downloaded", width=image.width, height=image.height,
                         final_image_url=final_url, bytes=len(data))
        except Exception as exc:
            entry["error"] = str(exc)
        manifest.append(entry)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
    output.seek(0)
    return StreamingResponse(output, media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="VIS_IMAGE_COLLECTION.zip"'})
