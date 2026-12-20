import io, json, re, uuid, zipfile
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image
from fastapi import FastAPI, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
app = FastAPI(title="VIS Image Studio")
app.mount("/assets", StaticFiles(directory=str(BASE)), name="assets")

def parse_vis(text):
    result = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^(VIS[-_ ]?\d+)\\s*[|:—-]\\s*(.+)$", line, re.I)
        if match:
            vis = match.group(1).upper().replace("_", "-").replace(" ", "-")
            result.append({"vis": vis, "request": match.group(2).strip()})
    return result

@app.get("/", response_class=HTMLResponse)
async def home():
    return (BASE / "index.html").read_text(encoding="utf-8")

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

@app.post("/download-zip")
async def download_zip(payload: dict):
    items = payload.get("items", [])
    if not isinstance(items, list) or len(items) > 200:
        raise HTTPException(400, "Provide up to 200 VIS entries.")
    manifest, files, used = [], {}, set()
    for item in items:
        vis = str(item.get("vis", "")).strip()
        url = str(item.get("url", "")).strip()
        source = str(item.get("source", "")).strip()
        entry = {"vis": vis, "filename": None, "status": "failed",
                 "width": None, "height": None, "direct_image_url": url,
                 "source_page_url": source}
        try:
            parsed = urlparse(url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise ValueError("Only HTTPS image URLs are accepted.")
            response = requests.get(
                url, timeout=25, allow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0 VIS-Image-Studio"}
            )
            response.raise_for_status()
            data = response.content
            if not data or len(data) > 25 * 1024 * 1024:
                raise ValueError("Empty image or file exceeds 25 MB.")
            image = Image.open(io.BytesIO(data))
            image.verify()
            image = Image.open(io.BytesIO(data))
            fmt = (image.format or "").upper()
            extensions = {"JPEG":"jpg", "PNG":"png", "WEBP":"webp",
                          "GIF":"gif", "BMP":"bmp", "TIFF":"tif"}
            if fmt not in extensions:
                raise ValueError("Unsupported or unrecognized image format.")
            filename = f"{vis}.{extensions[fmt]}"
            if not re.fullmatch(r"VIS-\d+\\.(jpg|png|webp|gif|bmp|tif)", filename):
                raise ValueError("VIS name must look like VIS-001.")
            if filename in used:
                raise ValueError("Duplicate VIS filename.")
            used.add(filename)
            files[filename] = data
            entry.update(filename=filename, status="downloaded",
                         width=image.width, height=image.height)
        except Exception as exc:
            entry["error"] = str(exc)
        manifest.append(entry)

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
    output.seek(0)
    return StreamingResponse(
        output, media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="VIS_IMAGE_COLLECTION.zip"'}
    )
