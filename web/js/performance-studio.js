import {post} from './api.js';

const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const view = () => document.querySelector('#view');
let lastPerformancePayload = null;
const number = value => {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : 0;
};

// Performance is part of routes.json and is rendered by the primary rail.
// This module only owns the Performance Studio view.
function addNavigation() {}

function renderReport(report) {
  const stages = Array.isArray(report?.series?.stages) ? report.series.stages.slice(0, 100) : [];
  const max = Math.max(...stages.map(stage => number(stage?.duration_ms)), 1);
  const bars = stages.map((stage, index) => {
    const duration = number(stage?.duration_ms);
    const shuffle = number(stage?.shuffle_bytes);
    const spill = number(stage?.spill_bytes);
    const width = Math.max(1, 320 * duration / max);
    const y = 24 + index * 30;
    return `<text x="0" y="${y + 12}">${esc(stage?.id)}</text><rect x="100" y="${y}" width="${width}" height="16" fill="var(--blue)"></rect><text x="${Math.min(440, 106 + width)}" y="${y + 12}">${esc(duration)} ms · shuffle ${esc(shuffle)} B · spill ${esc(spill)} B</text>`;
  }).join('');
  const metadata = report.analysis_metadata || {};
  const warnings = Array.isArray(metadata.warnings) ? metadata.warnings.slice(0, 20) : [];
  const evidence = metadata.partial || warnings.length
    ? `<aside class="error" role="status"><strong>Partial evidence</strong>${warnings.length ? `<ul>${warnings.map(warning => `<li>${esc(warning)}</li>`).join('')}</ul>` : ''}</aside>`
    : '';
  const practices = Array.isArray(report.best_practices) ? report.best_practices.slice(0, 20) : [];
  const recommendations = practices.length
    ? `<details><summary>Recommendations (${practices.length})</summary><ul>${practices.map(item => `<li><strong>${esc(item?.title)}</strong> <span class="muted">(${esc(item?.when)})</span></li>`).join('')}</ul></details>`
    : '';
  return `<div class="panel"><h2>Analysis result</h2><p>Score: <strong>${esc(report.score)}</strong></p>${evidence}<svg viewBox="0 0 720 ${Math.max(64, 24 + stages.length * 30)}" role="img" aria-label="Stage duration, shuffle and spill chart"><title>Stage performance</title>${bars}</svg>${recommendations}<details><summary>Findings (${report.issues?.length || 0})</summary><pre class="code">${esc(JSON.stringify(report.issues || [], null, 2))}</pre></details></div>`;
}

export function renderPerformance() {
  if (location.hash !== '#performance') return;
  addNavigation();
  const target = view();
  if (!target) return;
  target.innerHTML = '<div class="page-heading"><div><p class="eyebrow">RUNTIME INTELLIGENCE</p><h1 id="view-title">Performance Studio</h1><p class="muted">Analyze a normalized run and inspect stage bottlenecks.</p></div></div><div class="panel"><form id="performance-form"><label for="performance-run">Normalized run JSON</label><textarea class="field sql-editor" id="performance-run" rows="12" required>{"run_id":"demo","stages":[]}</textarea><label for="performance-baseline">Baseline JSON (optional)</label><textarea class="field sql-editor" id="performance-baseline" rows="6"></textarea><button class="button primary" type="submit">Analyze performance</button></form><pre id="performance-error" class="error" aria-live="polite" hidden></pre></div><div id="performance-result" aria-live="polite"></div>';
}

document.addEventListener('submit', async event => {
  if (event.target.id !== 'performance-form') return;
  event.preventDefault();
  const error = document.querySelector('#performance-error');
  const result = document.querySelector('#performance-result');
  try {
    const payload = {run: JSON.parse(document.querySelector('#performance-run').value)};
    const baseline = document.querySelector('#performance-baseline').value.trim();
    if (baseline) payload.baseline = JSON.parse(baseline);
    lastPerformancePayload = payload;
    const button = event.target.querySelector('button[type="submit"]');
    if (button) {
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
    }
    result.innerHTML = '<p class="muted">Analyzing…</p>';
    error.textContent = '';
    error.hidden = true;
    result.innerHTML = renderReport(await post('/api/v1/performance/analyze', payload));
  } catch (exception) {
    error.innerHTML = `Analysis failed: ${esc(exception.message)} <button class="button" type="button" data-performance-retry>Retry analysis</button>`;
    error.hidden = false;
    result.innerHTML = '';
  } finally {
    const button = event.target.querySelector('button[type="submit"]');
    if (button) {
      button.disabled = false;
      button.removeAttribute('aria-busy');
    }
  }
});

document.addEventListener('click', event => {
  if (!event.target.closest('[data-performance-retry]') || !lastPerformancePayload) return;
  const form = document.querySelector('#performance-form');
  if (!form) return;
  form.requestSubmit();
});

new MutationObserver(() => {
  addNavigation();
  if (location.hash === '#performance' && !document.querySelector('#performance-form')) {
    renderPerformance();
  }
}).observe(document.body, {childList: true, subtree: true});
window.addEventListener('hashchange', () => setTimeout(renderPerformance, 0));
addNavigation();
renderPerformance();
