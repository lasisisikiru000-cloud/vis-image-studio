'use strict';

const $ = (id) => document.getElementById(id);
const STORAGE_KEY = 'vis-image-studio-v2-session';
const state = {
  requests: [],
  researchResults: [],
  selectedByVis: {},
  providerSummary: {},
  parseDuplicates: [],
  parseIgnored: 0,
  dirty: false,
  jobId: null,
  researchRunning: false,
  pollTimer: null,
};

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[char]));
}

function setStatus(message, type = '') {
  const el = $('parseStatus');
  el.textContent = message;
  el.className = `status ${type}`.trim();
}

function saveSession() {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({
      text: $('visText').value,
      requests: state.requests,
      selectedByVis: state.selectedByVis,
      providerSummary: state.providerSummary,
      parseDuplicates: state.parseDuplicates,
      parseIgnored: state.parseIgnored,
      dirty: state.dirty,
      researchResults: state.researchResults,
      jobId: state.jobId,
    }));
  } catch (_) {
    // The app remains usable when browser storage is unavailable or full.
  }
}

function restoreSession() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null');
    if (!saved) return;
    $('visText').value = saved.text || '';
    state.requests = Array.isArray(saved.requests) ? saved.requests : [];
    state.selectedByVis = saved.selectedByVis && typeof saved.selectedByVis === 'object' ? saved.selectedByVis : {};
    state.providerSummary = saved.providerSummary && typeof saved.providerSummary === 'object' ? saved.providerSummary : {};
    state.parseDuplicates = Array.isArray(saved.parseDuplicates) ? saved.parseDuplicates : [];
    state.parseIgnored = Number(saved.parseIgnored || 0);
    state.dirty = Boolean(saved.dirty);
    state.researchResults = Array.isArray(saved.researchResults) ? saved.researchResults : [];
    state.jobId = saved.jobId || null;
    renderProviderSummary(state.providerSummary);
    renderRequests();
    renderResults();
    updateCoverage();
    if (state.dirty) setStatus('TXT changed. Press “Read VIS requests” before searching or creating a ZIP.');
    if (state.jobId) pollResearchJob(state.jobId, true);
  } catch (_) {
    // Ignore an invalid saved browser session.
  }
}

async function readJsonResponse(response) {
  let data = {};
  try { data = await response.json(); } catch (_) { data = {}; }
  if (!response.ok) {
    const detail = data.detail;
    let message = 'The request could not be completed.';
    if (typeof detail === 'string') message = detail;
    else if (detail && typeof detail === 'object') {
      message = detail.message || detail.error || JSON.stringify(detail);
    } else if (data.message) message = data.message;
    const error = new Error(message);
    error.payload = detail && typeof detail === 'object' ? detail : null;
    error.status = response.status;
    throw error;
  }
  return data;
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return readJsonResponse(response);
}

function getResearchForVis(vis) {
  return state.researchResults.find((item) => item.vis === vis) || null;
}

function renderRequests() {
  const root = $('requestList');
  if (!state.requests.length) {
    root.innerHTML = '';
    $('researchBtn').disabled = true;
    return;
  }
  root.innerHTML = state.requests.map((item) => {
    const result = getResearchForVis(item.vis);
    const selected = state.selectedByVis[item.vis];
    let label = 'Waiting for search';
    if (selected) label = 'Image selected';
    else if (result?.status === 'CANDIDATE_FOUND') label = 'Candidates found';
    else if (result?.status === 'NO_UNIQUE_CANDIDATE') label = 'Needs more research';
    return `<div class="request-row"><strong>${escapeHtml(item.vis)}</strong><span>${escapeHtml(item.request)}</span><small class="request-state">${escapeHtml(label)}</small></div>`;
  }).join('');
  $('researchBtn').disabled = state.researchRunning || state.dirty || state.parseDuplicates.length > 0 || state.parseIgnored > 0 || state.requests.length > 100 || !state.requests.length;
}

async function readRequests(text = $('visText').value) {
  setStatus('Reading VIS requests…');
  try {
    const data = await postJson('/parse', { text });
    state.requests = data.requests || [];
    state.parseDuplicates = data.duplicates || [];
    state.parseIgnored = Number(data.ignored_lines || 0);
    state.dirty = false;
    state.researchResults = [];
    state.selectedByVis = {};
    state.providerSummary = {};
    $('providerSummary').hidden = true;
    $('providerSummary').innerHTML = '';
    state.jobId = null;
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.researchRunning = false;
    $('results').innerHTML = '<p class="empty-state">Press “Find images for all VIS” to start the research.</p>';
    $('researchProgress').hidden = true;
    renderRequests();
    updateCoverage();
    const duplicateText = data.duplicates?.length ? ` Duplicate IDs ignored: ${[...new Set(data.duplicates)].join(', ')}.` : '';
    if (!state.requests.length) {
      setStatus('No valid VIS image requests were found. Check that each line starts with VIS-001, VIS-002, etc.', 'error');
    } else if (state.requests.length > 100) {
      setStatus('This version supports up to 100 VIS requests per complete ZIP. Split the TXT into smaller projects.', 'error');
    } else if (state.parseDuplicates.length || state.parseIgnored) {
      const ignoredText = state.parseIgnored ? ` ${state.parseIgnored} VIS-like line(s) could not be read.` : '';
      setStatus(`Please correct the TXT before searching.${duplicateText}${ignoredText}`, 'error');
    } else {
      setStatus(`${state.requests.length} VIS request(s) found.`, 'success');
    }
    saveSession();
  } catch (error) {
    setStatus(error.message, 'error');
  }
}

function setProgress(completed, total, message) {
  $('researchProgress').hidden = false;
  $('progressText').textContent = message || 'Researching VIS requests…';
  $('progressCount').textContent = `${completed} / ${total}`;
  $('progressBar').style.width = `${total ? Math.min(100, Math.round((completed / total) * 100)) : 0}%`;
}

async function startResearch() {
  if (!state.requests.length || state.researchRunning) return;
  if (state.dirty || state.parseDuplicates.length || state.parseIgnored || state.requests.length > 100) {
    setStatus('Read and correct the TXT before starting research. Each VIS must be unique, have an image request, and the project must contain no more than 100 VIS requests.', 'error');
    return;
  }
  state.researchRunning = true;
  state.researchResults = [];
  state.selectedByVis = {};
  state.providerSummary = {};
  $('providerSummary').hidden = true;
  $('providerSummary').innerHTML = '';
  renderRequests();
  renderResults();
  updateCoverage();
  setProgress(0, state.requests.length, 'Starting multi-source image research…');
  setStatus('Searching every VIS. Keep this page open while the research runs.');
  try {
    const data = await postJson('/research-jobs', {
      requests: state.requests,
      candidates_per_vis: 8,
    });
    state.jobId = data.job_id;
    saveSession();
    await pollResearchJob(state.jobId, false);
  } catch (error) {
    state.researchRunning = false;
    renderRequests();
    setStatus(error.message, 'error');
  }
}

function renderProviderSummary(summary) {
  const root = $('providerSummary');
  const entries = Object.entries(summary || {});
  if (!entries.length) {
    root.hidden = true;
    root.innerHTML = '';
    return;
  }
  root.hidden = false;
  root.innerHTML = entries.map(([name, details]) => {
    const errors = Array.isArray(details.errors) ? details.errors.join(' · ') : '';
    return `<div class="provider-result"><strong>${escapeHtml(name)}</strong>${escapeHtml(details.status || 'Checked')} · ${Number(details.searches || 0)} search(es)${errors ? `<span class="provider-error">${escapeHtml(errors)}</span>` : ''}</div>`;
  }).join('');
}

async function pollResearchJob(jobId, restoring) {
  if (!jobId) return;
  try {
    const response = await fetch(`/research-jobs/${encodeURIComponent(jobId)}`);
    const job = await readJsonResponse(response);
    state.researchRunning = ['queued', 'running'].includes(job.status);
    setProgress(job.completed || 0, job.total || state.requests.length, job.message || 'Researching…');
    renderRequests();
    if (job.status === 'completed') {
      state.researchResults = job.results || [];
      state.providerSummary = job.provider_summary || {};
      renderProviderSummary(state.providerSummary);
      state.researchRunning = false;
      state.jobId = null;
      renderRequests();
      renderResults();
      updateCoverage();
      const coverage = job.coverage || { found: 0, total: state.requests.length, unresolved: state.requests.length };
      setStatus(job.message || `Research complete: ${coverage.found} of ${coverage.total} unique candidates found.`, coverage.unresolved ? '' : 'success');
      $('progressText').textContent = job.message || 'Research complete.';
      $('progressCount').textContent = `${job.completed || 0} / ${job.total || 0}`;
      saveSession();
      return;
    }
    if (job.status === 'failed') {
      state.researchRunning = false;
      state.jobId = null;
      renderRequests();
      setStatus(job.message || 'Research stopped. Please try again.', 'error');
      saveSession();
      return;
    }
    saveSession();
    state.pollTimer = setTimeout(() => pollResearchJob(jobId, false), 1800);
  } catch (error) {
    state.researchRunning = false;
    state.jobId = null;
    renderRequests();
    setStatus(restoring ? 'The previous research session expired after a server restart. Your TXT and saved selections remain on this device; start the search again.' : error.message, 'error');
    saveSession();
  }
}

function selectedOwner(identityKey) {
  for (const [vis, item] of Object.entries(state.selectedByVis)) {
    if (item && item.identity_key === identityKey) return vis;
  }
  return null;
}

function selectCandidate(vis, identityKey) {
  const result = getResearchForVis(vis);
  const candidate = result?.candidates?.find((item) => item.identity_key === identityKey);
  if (!candidate) return;
  const owner = selectedOwner(identityKey);
  if (owner && owner !== vis) {
    setStatus(`That image is already assigned to ${owner}. Choose a different image for ${vis}.`, 'error');
    return;
  }
  state.selectedByVis[vis] = {
    ...candidate,
    vis,
    classification: state.selectedByVis[vis]?.identity_key === identityKey
      ? state.selectedByVis[vis].classification
      : 'Unverified candidate',
  };
  renderRequests();
  renderResults();
  updateCoverage();
  saveSession();
  setStatus(`${vis} now has one selected image. Review the source and classification before creating the ZIP.`, 'success');
}

function clearSelection(vis) {
  delete state.selectedByVis[vis];
  renderRequests();
  renderResults();
  updateCoverage();
  saveSession();
}

function changeClassification(vis, classification) {
  if (!state.selectedByVis[vis]) return;
  state.selectedByVis[vis].classification = classification;
  saveSession();
}

function renderCandidate(candidate, vis) {
  const owner = selectedOwner(candidate.identity_key);
  const selected = state.selectedByVis[vis]?.identity_key === candidate.identity_key;
  const recommended = Boolean(candidate.recommended);
  const title = candidate.title || 'Untitled image';
  const provider = candidate.provider || 'Image collection';
  const creator = candidate.creator || 'Unknown creator';
  const license = candidate.license || 'Check source page';
  const dimensions = candidate.width && candidate.height ? `${candidate.width} × ${candidate.height}` : 'Dimensions not supplied';
  const buttonText = selected ? 'Selected for this VIS' : owner && owner !== vis ? `Already assigned to ${owner}` : 'Use this image';
  const disabled = Boolean(owner && owner !== vis);
  return `<article class="candidate ${recommended ? 'recommended' : ''}">
    <img loading="lazy" src="${escapeHtml(candidate.thumbnail || candidate.image_url)}" alt="Candidate image for ${escapeHtml(vis)}" referrerpolicy="no-referrer" onerror="this.style.opacity='.25';this.alt='Preview unavailable; source link may still be checked';">
    <div class="candidate-body">
      ${recommended ? '<div class="recommended-label">TOP UNIQUE RECOMMENDATION</div>' : ''}
      <strong class="candidate-title">${escapeHtml(title)}</strong>
      <small class="candidate-meta">${escapeHtml(provider)} · ${escapeHtml(creator)}<br>${escapeHtml(license)} · ${escapeHtml(dimensions)}</small>
      <span class="candidate-score">Match score: ${Number(candidate.match_score || 0)} / 100 · Candidate ranking only</span>
      <p><a class="source-link" href="${escapeHtml(candidate.source_page || '#')}" target="_blank" rel="noopener noreferrer">Open original source page</a></p>
      <button class="button ${selected ? 'button-success' : 'button-primary'}" data-use-vis="${escapeHtml(vis)}" data-use-candidate="${escapeHtml(candidate.identity_key)}" ${disabled ? 'disabled' : ''}>${escapeHtml(buttonText)}</button>
    </div>
  </article>`;
}

function renderResults() {
  const root = $('results');
  if (!state.requests.length) {
    root.innerHTML = '<p class="empty-state">Read your VIS requests to begin.</p>';
    return;
  }
  if (!state.researchResults.length) {
    if (state.researchRunning) {
      root.innerHTML = '<p class="empty-state">Research is running. The VIS results will appear when the search finishes.</p>';
    } else {
      root.innerHTML = '<p class="empty-state">No research results yet. Press “Find images for all VIS”.</p>';
    }
    return;
  }
  const byVis = new Map(state.researchResults.map((item) => [item.vis, item]));
  root.innerHTML = state.requests.map((request) => {
    const result = byVis.get(request.vis) || { status: 'NO_UNIQUE_CANDIDATE', candidates: [] };
    const selected = state.selectedByVis[request.vis];
    const found = result.status === 'CANDIDATE_FOUND' || (result.candidates || []).length > 0;
    const badge = selected ? '<span class="state-pill found">Image selected</span>' : found ? '<span class="state-pill found">Candidates found</span>' : '<span class="state-pill missing">Needs more research</span>';
    const selectedBox = selected ? `<div class="selected-box">
      <img src="${escapeHtml(selected.thumbnail || selected.image_url)}" alt="Selected image for ${escapeHtml(request.vis)}" referrerpolicy="no-referrer">
      <div>
        <strong>Selected image for ${escapeHtml(request.vis)}</strong>
        <p>${escapeHtml(selected.title || 'Untitled image')} · ${escapeHtml(selected.provider || '')}</p>
        <div class="selected-controls">
          <select data-classification-vis="${escapeHtml(request.vis)}" aria-label="Image classification for ${escapeHtml(request.vis)}">
            <option ${selected.classification === 'Unverified candidate' ? 'selected' : ''}>Unverified candidate</option>
            <option ${selected.classification === 'Authentic image — identity verified by human' ? 'selected' : ''}>Authentic image — identity verified by human</option>
            <option ${selected.classification === 'Contextual alternative — not the missing person' ? 'selected' : ''}>Contextual alternative — not the missing person</option>
          </select>
          <button class="text-button" data-clear-vis="${escapeHtml(request.vis)}">Remove selection</button>
        </div>
      </div>
    </div>` : '';
    const candidates = (result.candidates || []).map((candidate) => renderCandidate(candidate, request.vis)).join('');
    const empty = !candidates ? '<p class="muted">No unique candidate was found for this VIS yet. Try a more specific or alternative search below.</p>' : '';
    return `<section class="vis-result">
      <div class="vis-result-head"><h3>${escapeHtml(request.vis)}</h3>${badge}</div>
      <p class="vis-request">${escapeHtml(request.request)}</p>
      ${selectedBox}
      ${empty}
      <div class="candidate-grid">${candidates}</div>
      <div class="more-search">
        <input id="moreQuery-${escapeHtml(request.vis)}" type="text" maxlength="500" value="${escapeHtml(request.request)}" aria-label="Search terms for ${escapeHtml(request.vis)}">
        <button class="button button-primary" data-search-more="${escapeHtml(request.vis)}">Search more for this VIS</button>
      </div>
      <p><a class="source-link" href="https://www.google.com/search?tbm=isch&amp;q=${encodeURIComponent(request.request)}" target="_blank" rel="noopener noreferrer">Open Google Images search for ${escapeHtml(request.vis)}</a></p>
    </section>`;
  }).join('');

  root.querySelectorAll('[data-use-vis]').forEach((button) => {
    button.addEventListener('click', () => selectCandidate(button.dataset.useVis, button.dataset.useCandidate));
  });
  root.querySelectorAll('[data-clear-vis]').forEach((button) => {
    button.addEventListener('click', () => clearSelection(button.dataset.clearVis));
  });
  root.querySelectorAll('[data-classification-vis]').forEach((select) => {
    select.addEventListener('change', () => changeClassification(select.dataset.classificationVis, select.value));
  });
  root.querySelectorAll('[data-search-more]').forEach((button) => {
    button.addEventListener('click', () => searchMore(button.dataset.searchMore));
  });
}

async function searchMore(vis) {
  const input = $(`moreQuery-${vis}`);
  const query = input?.value?.trim();
  if (!query) {
    setStatus(`Enter search terms for ${vis}.`, 'error');
    return;
  }
  const button = $('results').querySelector(`[data-search-more="${vis}"]`);
  if (button) {
    button.disabled = true;
    button.textContent = 'Searching…';
  }
  try {
    const data = await postJson('/search-images', { query, page_size: 16 });
    let result = getResearchForVis(vis);
    if (!result) {
      result = { vis, request: query, status: 'NO_UNIQUE_CANDIDATE', candidates: [] };
      state.researchResults.push(result);
    }
    const existing = new Set((result.candidates || []).map((item) => item.identity_key));
    for (const candidate of (data.results || [])) {
      if (!existing.has(candidate.identity_key)) {
        result.candidates.push({ ...candidate, recommended: false });
        existing.add(candidate.identity_key);
      }
    }
    result.candidates.sort((a, b) => Number(b.match_score || 0) - Number(a.match_score || 0));
    if (result.candidates.length) result.status = 'CANDIDATE_FOUND';
    renderResults();
    renderRequests();
    saveSession();
    setStatus(`${vis}: ${data.results?.length || 0} additional candidate(s) returned. Review them and choose one unique image.`, 'success');
  } catch (error) {
    setStatus(`${vis}: ${error.message}`, 'error');
  } finally {
    const current = $('results').querySelector(`[data-search-more="${vis}"]`);
    if (current) {
      current.disabled = false;
      current.textContent = 'Search more for this VIS';
    }
  }
}

function updateCoverage() {
  const total = state.requests.length;
  const selected = state.requests.filter((item) => Boolean(state.selectedByVis[item.vis])).length;
  const percent = total ? Math.round((selected / total) * 100) : 0;
  $('selectedCount').textContent = `${selected} of ${total} images selected`;
  $('coverageStatus').textContent = total
    ? (selected === total ? 'Every VIS has one selected image. Final file and duplicate checks are still required.' : `${total - selected} VIS request(s) still need a unique image.`)
    : 'No VIS requests loaded.';
  $('coverageMark').textContent = `${percent}%`;
  $('zipBtn').disabled = !total || selected !== total || state.researchRunning || state.dirty || state.parseDuplicates.length > 0 || state.parseIgnored > 0 || total > 100;
}

function renderZipIssues(issues) {
  const root = $('zipIssues');
  if (!issues || !issues.length) {
    root.innerHTML = '';
    return;
  }
  root.innerHTML = issues.map((issue) => {
    const vis = issue.vis ? `${issue.vis}: ` : '';
    const other = issue.also_assigned_to ? ` It is also assigned to ${issue.also_assigned_to}.` : '';
    return `<div class="issue"><strong>${escapeHtml(vis)}${escapeHtml(issue.type || 'Quality check')}</strong>${escapeHtml(issue.message || 'Please review this image.')}${escapeHtml(other)}${issue.source_page ? ` <a href="${escapeHtml(issue.source_page)}" target="_blank" rel="noopener noreferrer">Open source</a>` : ''}</div>`;
  }).join('');
}

async function createZip() {
  if ($('zipBtn').disabled) return;
  $('zipBtn').disabled = true;
  $('zipBtn').textContent = 'Verifying every image…';
  renderZipIssues([]);
  try {
    const items = state.requests.map((request) => {
      const selected = state.selectedByVis[request.vis];
      return {
        vis: request.vis,
        image_url: selected.image_url,
        source_page: selected.source_page || '',
        thumbnail: selected.thumbnail || '',
        title: selected.title || '',
        creator: selected.creator || '',
        license: selected.license || '',
        license_url: selected.license_url || '',
        provider: selected.provider || '',
        classification: selected.classification || 'Unverified candidate',
      };
    });
    const response = await fetch('/download-zip', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_vis: state.requests.map((item) => item.vis), items }),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const detail = data.detail || {};
      const issues = detail.issues || [];
      renderZipIssues(issues);
      const message = detail.message || (typeof detail === 'string' ? detail : 'ZIP verification failed.');
      throw new Error(message);
    }
    const blob = await response.blob();
    const objectUrl = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = 'VIS_Image_Studio_2.0.1_complete.zip';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(objectUrl), 30000);
    setStatus('Complete ZIP created. All VIS requests passed file and duplicate checks.', 'success');
  } catch (error) {
    setStatus(error.message, 'error');
  } finally {
    $('zipBtn').textContent = 'Verify all images and create complete ZIP';
    updateCoverage();
  }
}

$('readBtn').addEventListener('click', () => readRequests());
$('txtFile').addEventListener('change', async (event) => {
  const file = event.target.files?.[0];
  if (!file) return;
  if (!file.name.toLowerCase().endsWith('.txt')) {
    setStatus('Please choose a .txt file.', 'error');
    return;
  }
  $('visText').value = await file.text();
  await readRequests();
});
$('researchBtn').addEventListener('click', startResearch);
$('zipBtn').addEventListener('click', createZip);
$('visText').addEventListener('input', () => {
  state.dirty = true;
  renderRequests();
  updateCoverage();
  setStatus('TXT changed. Press “Read VIS requests” before searching or creating a ZIP.');
  saveSession();
});

async function checkService() {
  try {
    const response = await fetch('/version');
    const data = await readJsonResponse(response);
    $('serviceStatus').textContent = response.ok && data.version === '2.0.1'
      ? 'Service online · v2.0.1'
      : `Version mismatch · ${data.version || 'unknown'}`;
  } catch (_) {
    $('serviceStatus').textContent = 'Service status unavailable';
  }
}

restoreSession();
checkService();
if (!state.requests.length) updateCoverage();
