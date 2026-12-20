'use strict';
const $ = (id) => document.getElementById(id);
let requests = [];
let selected = [];
let activeVis = null;
function status(message, bad=false) { const el=$('parseStatus'); el.textContent=message; el.className=bad?'status error':'status'; }
function escapeHtml(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function renderRequests() {
  $('requestList').innerHTML = requests.map((r,i)=>`<div class="request"><strong>${escapeHtml(r.vis)}</strong><span>${escapeHtml(r.request)}</span><button class="small" data-search="${i}">Search this VIS</button></div>`).join('');
  $('requestList').querySelectorAll('[data-search]').forEach(b=>b.addEventListener('click',()=>searchFor(Number(b.dataset.search))));
  $('searchArea').innerHTML = requests.length ? '<p>Select “Search this VIS” beside a request.</p>' : '<p class="muted">Read your VIS requests first.</p>';
}
async function readRequests(text=$('visText').value) {
  status('Reading requests…');
  try { const r=await fetch('/parse',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text})}); const d=await r.json(); if(!r.ok) throw new Error(d.detail||'Could not parse requests'); requests=d.requests||[]; selected=[]; updateSelected(); renderRequests(); status(`${requests.length} VIS request(s) found.`); }
  catch(e){status(e.message,true);}
}
$('readBtn').addEventListener('click',()=>readRequests());
$('txtFile').addEventListener('change',async e=>{const f=e.target.files[0]; if(!f)return; $('visText').value=await f.text(); await readRequests();});
function searchFor(index) {
  const item=requests[index]; if(!item)return; activeVis=item.vis;
  $('searchArea').innerHTML=`<p><strong>${escapeHtml(item.vis)}</strong> — ${escapeHtml(item.request)}</p><div class="searchrow"><input id="queryInput" value="${escapeHtml(item.request)}" maxlength="300"><button id="searchBtn">Search images</button></div>`;
  $('searchBtn').addEventListener('click',()=>runSearch($('queryInput').value));
  runSearch(item.request);
}
async function runSearch(query) {
  if(!query.trim())return;
  $('results').innerHTML='<p class="muted">Searching Openverse…</p>';
  try { const r=await fetch('/search-images',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({query,page_size:12})}); const d=await r.json(); if(!r.ok)throw new Error(d.detail||'Search failed'); renderResults(d.results||[]); }
  catch(e){$('results').innerHTML=`<p class="error">${escapeHtml(e.message)}</p>`;}
}
function renderResults(items) {
  if(!items.length){$('results').innerHTML='<p>No results found. Try a more specific request.</p>';return;}
  $('results').innerHTML=items.map((x,i)=>`<article class="candidate"><img loading="lazy" src="${escapeHtml(x.thumbnail)}" alt=""><div class="candidateBody"><strong>${escapeHtml(x.title)}</strong><small>Creator: ${escapeHtml(x.creator)} · Licence: ${escapeHtml(x.license)} · ${escapeHtml(x.width||'?')}×${escapeHtml(x.height||'?')}</small><p><a href="${escapeHtml(x.source_page)}" target="_blank" rel="noopener">Open source page</a></p><label><input type="checkbox" data-index="${i}"> Select for ${escapeHtml(activeVis||'VIS')}</label><label class="classification">Classification <select data-class="${i}"><option>Unverified candidate</option><option>Authentic image — identity verified by human</option><option>Contextual alternative — not the missing person</option></select></label></div></article>`).join('');
  $('results').querySelectorAll('input[type=checkbox]').forEach(cb=>cb.addEventListener('change',()=>{const x=items[Number(cb.dataset.index)]; if(cb.checked){const classification=$(`dummy${cb.dataset.index}`);const sel=$('results').querySelector(`[data-class="${cb.dataset.index}"]`); selected=selected.filter(s=>!(s.vis===activeVis&&s.image_url===x.image_url));selected.push({...x,vis:activeVis,classification:sel.value});}else selected=selected.filter(s=>!(s.vis===activeVis&&s.image_url===x.image_url));updateSelected();}));
  $('results').querySelectorAll('select[data-class]').forEach(sel=>sel.addEventListener('change',()=>{const x=items[Number(sel.dataset.class)];const found=selected.find(s=>s.vis===activeVis&&s.image_url===x.image_url);if(found)found.classification=sel.value;}));
}
function updateSelected(){ $('selectedCount').textContent=`${selected.length} image(s) selected.`; $('zipBtn').disabled=!selected.length; }
$('zipBtn').addEventListener('click',async()=>{
  $('zipBtn').disabled=true; $('zipBtn').textContent='Preparing ZIP…';
  try { const r=await fetch('/download-zip',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({items:selected.map(x=>({vis:x.vis,image_url:x.image_url,source_page:x.source_page,title:x.title,creator:x.creator,license:x.license,classification:x.classification}))})}); if(!r.ok){let d={};try{d=await r.json()}catch{} throw new Error(d.detail||'ZIP creation failed');} const blob=await r.blob(); const url=URL.createObjectURL(blob); const a=document.createElement('a');a.href=url;a.download='VIS_Image_Studio_images.zip';document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url); status('ZIP created. Check manifest.json inside it for any failed downloads.'); }
  catch(e){status(e.message,true);} finally{$('zipBtn').disabled=!selected.length;$('zipBtn').textContent='Download selected images as ZIP';}
});
fetch('/version').then(r=>r.json()).then(d=>{if(d.version!=='0.7.0')status('Warning: app version mismatch.');}).catch(()=>status('Could not verify app version.',true));
