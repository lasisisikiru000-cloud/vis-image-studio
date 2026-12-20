import io, os, re, json, zipfile, hashlib, time
import ipaddress
import socket
from typing import List, Optional
from urllib.parse import urlparse
import requests
from PIL import Image, UnidentifiedImageError
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse
from pydantic import BaseModel, Field

APP_VERSION = "0.7.0"
API = "https://api.openverse.org/v1/images/"
app = FastAPI(title="VIS Image Studio", version=APP_VERSION)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

class ParseBody(BaseModel):
    text: str = ""

class SearchBody(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    page_size: int = Field(default=12, ge=1, le=20)

class ZipItem(BaseModel):
    vis: str
    image_url: str
    source_page: str = ""
    title: str = ""
    creator: str = ""
    license: str = ""
    classification: str = "Unverified candidate"

class ZipBody(BaseModel):
    items: List[ZipItem]

VIS_RE = re.compile(r'^\s*(VIS[-_ ]?\d{1,4})\s*(?:(?:Image\s+request)\s*:|(?:\||:|—|-) )\s*(.+?)\s*$', re.I)

def parse_vis(text: str):
    rows, seen = [], set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        m = VIS_RE.match(line)
        if m:
            vis = m.group(1).upper().replace('_','-').replace(' ','-')
            if not vis.startswith('VIS-'):
                vis = 'VIS-' + vis[3:]
            if vis not in seen:
                rows.append({'vis': vis, 'request': m.group(2).strip()})
                seen.add(vis)
    return rows

def _is_safe_host(host: str) -> bool:
    """Check if a hostname resolves to a safe (public) IP address."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror:
            return False
        if not infos:
            return False
        for info in infos:
            ip_str = info[4][0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                return False
            if not ip.is_global:
                return False
        return True
    if not ip.is_global:
        return False
    return True

@app.get('/', response_class=HTMLResponse)
def home():
    with open(os.path.join(BASE_DIR, 'index.html'), encoding='utf-8') as f:
        return f.read()

@app.get('/assets/app.js')
def app_js():
    return FileResponse(os.path.join(BASE_DIR, 'app.js'), media_type='application/javascript')

@app.get('/assets/style.css')
def app_css():
    return FileResponse(os.path.join(BASE_DIR, 'style.css'), media_type='text/css')

@app.get('/version')
def version():
    return {'version': APP_VERSION, 'service': 'VIS Image Studio'}

@app.post('/parse')
def parse(body: ParseBody):
    return {'requests': parse_vis(body.text)}

@app.post('/upload-txt')
async def upload_txt(file: UploadFile = File(...)):
    if not file.filename.lower().endswith('.txt'):
        raise HTTPException(400, 'Please upload a .txt file.')
    raw = await file.read(1_000_001)
    if len(raw) > 1_000_000:
        raise HTTPException(413, 'TXT file is too large (1 MB maximum).')
    text = raw.decode('utf-8-sig', errors='replace')
    return {'text': text, 'requests': parse_vis(text)}

@app.post('/search-images')
def search_images(body: SearchBody):
    params = {'q': body.query, 'page_size': body.page_size, 'mature': 'false'}
    headers = {'User-Agent': 'VIS-Image-Studio/0.7.0 (documentary research tool)'}
    try:
        r = requests.get(API, params=params, headers=headers, timeout=(8, 25))
    except requests.RequestException as e:
        raise HTTPException(502, f'Image search service could not be reached: {e.__class__.__name__}')
    if r.status_code == 429:
        raise HTTPException(429, 'Openverse rate limit reached. Wait a little and try again.')
    if r.status_code in (401, 403):
        raise HTTPException(502, f'Openverse refused the request (HTTP {r.status_code}).')
    if not r.ok:
        raise HTTPException(502, f'Openverse search returned HTTP {r.status_code}.')
    try:
        data = r.json()
    except ValueError:
        raise HTTPException(502, 'Openverse returned an invalid response.')
    results = []
    for x in data.get('results', []):
        image_url = x.get('url') or ''
        if urlparse(image_url).scheme != 'https':
            continue
        results.append({
            'id': x.get('id'), 'title': x.get('title') or 'Untitled image',
            'thumbnail': x.get('thumbnail') or image_url, 'image_url': image_url,
            'source_page': x.get('foreign_landing_url') or x.get('detail_url') or '',
            'creator': x.get('creator') or 'Unknown', 'license': x.get('license') or 'Not stated',
            'license_version': x.get('license_version') or '', 'provider': x.get('provider') or '',
            'width': x.get('width'), 'height': x.get('height'),
        })
    return {'query': body.query, 'count': data.get('result_count', len(results)), 'results': results,
            'notice': 'Search results are candidates only. Confirm identity, relevance, rights and source before downloading.'}

def safe_download(url: str):
    p = urlparse(url)
    if p.scheme != 'https' or not p.hostname:
        raise ValueError('Only HTTPS image URLs are allowed.')
    host = p.hostname.lower()
    if host in ('localhost', '127.0.0.1', '0.0.0.0') or host.endswith('.local'):
        raise ValueError('Local destinations are not allowed.')
    if not _is_safe_host(host):
        raise ValueError('Resolved IP address is not a public/global address.')

    MAX_REDIRECTS = 3
    current_url = url
    redirect_count = 0

    while True:
        with requests.get(current_url, headers={'User-Agent':'VIS-Image-Studio/0.7.0'}, timeout=(10,30), stream=True, allow_redirects=False) as r:
            if r.status_code in (301, 302, 303, 307, 308):
                redirect_count += 1
                if redirect_count > MAX_REDIRECTS:
                    raise ValueError(f'Too many redirects (max {MAX_REDIRECTS}).')
                location = r.headers.get('Location', '')
                if not location:
                    raise ValueError('Redirect response missing Location header.')
                from urllib.parse import urljoin
                current_url = urljoin(current_url, location)
                rp = urlparse(current_url)
                if rp.scheme != 'https' or not rp.hostname:
                    raise ValueError('Redirected to a non-HTTPS URL.')
                new_host = rp.hostname.lower()
                if new_host in ('localhost', '127.0.0.1', '0.0.0.0') or new_host.endswith('.local'):
                    raise ValueError('Redirect target is a local destination.')
                if not _is_safe_host(new_host):
                    raise ValueError('Redirect target resolves to a non-public IP address.')
                continue

            r.raise_for_status()
            final = urlparse(r.url)
            if final.scheme != 'https':
                raise ValueError('Redirected to a non-HTTPS URL.')
            ctype = (r.headers.get('Content-Type') or '').lower()
            if not ctype.startswith('image/'):
                raise ValueError(f'URL did not return an image (Content-Type: {ctype or "unknown"}).')
            chunks, total = [], 0
            for chunk in r.iter_content(65536):
                if chunk:
                    total += len(chunk)
                    if total > 20 * 1024 * 1024:
                        raise ValueError('Image exceeds the 20 MB limit.')
                    chunks.append(chunk)
        break

    content = b''.join(chunks)
    try:
        im = Image.open(io.BytesIO(content))
        im.verify()
        im = Image.open(io.BytesIO(content))
        width, height = im.size
        fmt = (im.format or '').upper()
    except (UnidentifiedImageError, OSError):
        raise ValueError('Downloaded response is not a valid image file.')
    ext = {'JPEG':'jpg','PNG':'png','WEBP':'webp','GIF':'gif','TIFF':'tif','BMP':'bmp'}.get(fmt)
    if not ext:
        raise ValueError(f'Unsupported image format: {fmt or "unknown"}.')
    return content, ext, width, height

@app.post('/download-zip')
def download_zip(body: ZipBody):
    if not body.items:
        raise HTTPException(400, 'Select at least one image first.')
    if len(body.items) > 100:
        raise HTTPException(400, 'Maximum 100 images per ZIP.')
    mem = io.BytesIO()
    manifest = []
    used = set()
    with zipfile.ZipFile(mem, 'w', zipfile.ZIP_DEFLATED) as z:
        for item in body.items:
            vis = re.sub(r'[^A-Z0-9-]', '', item.vis.upper())
            if not re.fullmatch(r'VIS-\d{1,4}', vis):
                manifest.append({'vis':item.vis,'status':'FAILED','reason':'Invalid VIS identifier'})
                continue
            try:
                content, ext, w, h = safe_download(item.image_url)
                filename = f'{vis}.{ext}'
                if filename in used:
                    filename = f'{vis}_{len(used)+1}.{ext}'
                used.add(filename)
                z.writestr(filename, content)
                manifest.append({'vis':vis,'status':'DOWNLOADED','file':filename,'classification':item.classification,
                                 'dimensions':f'{w}x{h}','bytes':len(content),'sha256':hashlib.sha256(content).hexdigest(),
                                 'image_url':item.image_url,'source_page':item.source_page,'title':item.title,
                                 'creator':item.creator,'license':item.license})
            except Exception as e:
                manifest.append({'vis':vis,'status':'FAILED','reason':str(e),'image_url':item.image_url,'source_page':item.source_page})
        z.writestr('manifest.json', json.dumps({'app_version':APP_VERSION,'created_unix':int(time.time()),'items':manifest}, indent=2, ensure_ascii=False))
    mem.seek(0)
    return StreamingResponse(mem, media_type='application/zip', headers={'Content-Disposition':'attachment; filename="VIS_Image_Studio_images.zip"'})
