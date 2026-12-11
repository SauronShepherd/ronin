import { get, post, put } from './api.js';
import { esc, json, page } from './dom.js';
import {
  clearQueryFluxResultState,
  executeQueryFlux,
  getLoadedQueryFluxResult,
  getQueryFluxResultState,
  loadQueryFluxCapabilities,
  loadQueryFluxNextPage,
  updateQueryProfileControls,
} from './queryflux-studio.js';

const sample = '{"runtime":"local-preview","pipeline":{"nodes":[],"edges":[]}}';
const pipelineHistory = [];
let pipelineHistoryIndex = -1;
const SQL_HISTORY_KEY = 'ronin.data-engineering.sql-history.v1';
let sqlHistory = [];
const SQL_SAVED_KEY = 'ronin.data-engineering.saved-queries.v1';
let savedSql = [];
let lastSqlResult = null;
function dataEngineeringWorkspace() {
  const formValue = document.querySelector('#de-sql-form [name="workspace"]')?.value;
  return String(formValue || globalThis.roninStudioContext?.workspace || 'default').trim() || 'default';
}
try { const stored = JSON.parse(localStorage.getItem(SQL_HISTORY_KEY) || '[]'); if (Array.isArray(stored)) sqlHistory = stored.filter(entry => entry && typeof entry.sql === 'string' && typeof entry.profile === 'string').slice(0, 10); } catch { sqlHistory = []; }
try { const stored = JSON.parse(localStorage.getItem(SQL_SAVED_KEY) || '[]'); if (Array.isArray(stored)) savedSql = stored.filter(entry => entry && typeof entry.name === 'string' && typeof entry.sql === 'string' && typeof entry.profile === 'string').slice(0, 20); } catch { savedSql = []; }
function pipelineDocument() {
  const field = document.querySelector('#de-pipeline-form [name="pipeline"]');
  if (!field) throw new Error('Pipeline editor is not available');
  const documentValue = JSON.parse(field.value);
  if (!documentValue.pipeline || !Array.isArray(documentValue.pipeline.nodes) || !Array.isArray(documentValue.pipeline.edges)) throw new Error('Pipeline JSON must contain pipeline.nodes and pipeline.edges');
  return { field, documentValue };
}
function recordPipelineHistory() {
  const { field } = pipelineDocument();
  pipelineHistory.splice(pipelineHistoryIndex + 1);
  pipelineHistory.push(field.value);
  pipelineHistoryIndex = pipelineHistory.length - 1;
}
function renderPipelineEditor() {
  const out = document.querySelector('#de-pipeline-visual-result');
  if (!out) return;
  try {
    const { documentValue } = pipelineDocument();
    const nodes = documentValue.pipeline.nodes;
    const edges = documentValue.pipeline.edges;
    out.innerHTML = `<strong>${nodes.length} node(s), ${edges.length} edge(s)</strong><div class="toolbar">${nodes.map(node => `<button class="button" type="button" data-action="de-node-remove" data-node-id="${esc(node.id)}">Remove ${esc(node.id)}</button>`).join(' ') || '<span class="muted">No nodes yet.</span>'}</div><pre class="code">${esc(json({ nodes, edges }))}</pre>`;
  } catch (error) { out.textContent = `Visual editor error: ${error.message}`; }
}
function addPipelineEditor() {
  const view = document.querySelector('#view');
  if (!view || !view.querySelector('#de-pipeline-form') || view.querySelector('#de-pipeline-visual')) return;
  const panel = document.createElement('section');
  panel.id = 'de-pipeline-visual';
  panel.className = 'panel';
  panel.innerHTML = '<h2>Pipeline visual editor</h2><p class="muted">Edit nodes and typed edges while keeping the canonical JSON representation synchronized.</p><div class="grid three"><label>Node ID<input class="field" id="de-node-id" value="node-1"></label><label>Node operator<input class="field" id="de-node-operator" value="source"></label><label>Node port<input class="field" id="de-node-port" value="out"></label></div><div class="grid three"><label>From node<select class="field" id="de-edge-from"></select></label><label>To node<select class="field" id="de-edge-to"></select></label><label>To port<input class="field" id="de-edge-port" value="in"></label></div><div class="toolbar"><button class="button" type="button" data-action="de-node-add">Add node</button><button class="button" type="button" data-action="de-node-update">Configure node</button><button class="button" type="button" data-action="de-edge-connect">Connect nodes</button><button class="button" type="button" data-action="de-edge-disconnect">Disconnect nodes</button><button class="button" type="button" data-action="de-visual-undo">Undo</button><button class="button" type="button" data-action="de-visual-redo">Redo</button><button class="button primary" type="button" data-action="de-save-revision">Save revision</button><button class="button" type="button" data-action="de-load-revision">Load revision</button></div><div id="de-pipeline-visual-result" class="code" aria-live="polite">No visual edit requested.</div>';
  (view.querySelector('#de-pipeline-workbench') || view).append(panel);
  recordPipelineHistory();
  renderPipelineEditor();
  refreshPipelineEdgeSelectors();
}
function base64(value) { const bytes = new TextEncoder().encode(value); let binary = ''; for (const byte of bytes) binary += String.fromCharCode(byte); return btoa(binary); }
function showPipelineRunEvidence(out, runId, data) {
  out.textContent = '';
  const heading = document.createElement('strong');
  heading.textContent = `Pipeline run ${runId}: ${data.state || data.status || 'unknown'}`;
  const evidence = document.createElement('p');
  evidence.textContent = `Evidence: ${data.evidence_digest || data.evidence?.digest || 'not available yet'} · Lineage: ${data.lineage_id || data.lineage?.id || 'not available yet'}`;
  const details = document.createElement('pre');
  details.className = 'code';
  details.textContent = json({
    run_id: data.run_id || data.id || runId,
    attempt: data.attempt || data.attempt_id || null,
    input_asset_refs: data.input_asset_refs || data.inputs || [],
    output_asset_refs: data.output_asset_refs || data.outputs || [],
    ir_digest: data.ir_digest || null,
    runtime: data.runtime || null,
    provider: data.provider || data.provider_id || null,
    qualification: data.qualification || data.qualification_status || null,
    artifact_evidence: data.artifact_evidence || data.artifacts || [],
    evidence_digest: data.evidence_digest || data.evidence?.digest || null,
    lineage_id: data.lineage_id || data.lineage?.id || null,
  });
  out.append(heading, evidence, details);
}
function showQueryEvidence(out, data) { const evidence = data?.query_evidence; if (!evidence || typeof evidence !== 'object') { renderLocalSqlResult(out, data); return; } const routing_trace = evidence.routing_trace || {}; const provider_version = evidence.provider_version || null; out.textContent = ''; renderLocalSqlResult(out, { ...data, query_evidence: { ...evidence, routing_trace, provider_version } }, evidence); }
function renderLocalSqlResult(out, data, evidence = data?.query_evidence) {
  const columns = (data?.columns || []).map(column => typeof column === 'string' ? column : column?.name).filter(Boolean); const rows = Array.isArray(data?.rows) ? data.rows : [];
  const heading = document.createElement('div'); heading.className = 'de-result-summary'; heading.textContent = `${rows.length} row${rows.length === 1 ? '' : 's'} loaded · ${data?.row_count ?? rows.length} total · ${evidence?.selected_engine || 'Local SQL'} · ${data?.status || 'succeeded'}`;
  out.append(heading);
  if (columns.length) {
    const wrap = document.createElement('div'); wrap.className = 'table-wrap'; const table = document.createElement('table');
    const cell = (value) => esc(value === null || value === undefined ? '' : typeof value === 'object' ? JSON.stringify(value) : value);
    table.innerHTML = `<thead><tr>${columns.map(column => `<th scope="col">${esc(column)}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${columns.map((_, index) => `<td>${cell(row?.[index])}</td>`).join('')}</tr>`).join('')}</tbody>`;
    wrap.append(table); out.append(wrap); }
  const raw = document.createElement('details'); raw.className = 'de-sql-raw'; raw.innerHTML = `<summary>Advanced: raw result and query evidence</summary><pre class="code"></pre>`;
  raw.querySelector('pre').textContent = json(data); out.append(raw);
}
function csvField(value) {
  const text = value === null || value === undefined ? '' : typeof value === 'object' ? JSON.stringify(value) : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}
function refreshPipelineEdgeSelectors() {
  const { documentValue } = pipelineDocument();
  for (const id of ['#de-edge-from', '#de-edge-to']) { const select = document.querySelector(id); if (select) select.innerHTML = documentValue.pipeline.nodes.map(node => `<option value="${esc(node.id)}">${esc(node.id)}</option>`).join(''); }
}
function createsCycle(edges, source, target) {
  const next = new Map();
  for (const edge of edges) { if (!next.has(edge.source)) next.set(edge.source, []); next.get(edge.source).push(edge.target); }
  if (!next.has(source)) next.set(source, []);
  next.get(source).push(target);
  const seen = new Set();
  const visiting = new Set();
  function visit(node) { if (visiting.has(node)) return true; if (seen.has(node)) return false; visiting.add(node); for (const child of next.get(node) || []) if (visit(child)) return true; visiting.delete(node); seen.add(node); return false; }
  return [...next.keys()].some(visit);
}
function render() {
  if (location.hash.slice(1) !== 'data') return;
  const view = document.querySelector('#view');
  if (!view) return;
  view.innerHTML = `
    ${page('Data Engineering', 'PIPELINES')}
    <section class="de-hero panel">
      <div>
        <p class="eyebrow">DATA PLANE · DECISION WORKBENCH</p>
        <h2>Shape, query and ship data with evidence attached.</h2>
        <p>Choose the smallest useful move: inspect the runtime, explore a bounded result, or compose a durable pipeline. Scope and limits stay visible before execution.</p>
      </div>
      <div class="de-hero-aside">
        <span class="status blue">Draft → preview → run</span>
        <p>Every operation remains workspace/project scoped and produces an explicit result or an honest blocking state.</p>
      </div>
    </section>
    <div class="de-mode-nav" role="group" aria-label="Data Engineering workbench modes">
      <a class="de-mode-card" href="#de-sql-workbench"><span class="de-mode-index">01</span><strong>Query</strong><span>Explore a bounded result or inspect its local plan.</span></a>
      <a class="de-mode-card" href="#de-pipeline-workbench"><span class="de-mode-index">02</span><strong>Compose</strong><span>Validate, version and connect a governed pipeline.</span></a>
      <a class="de-mode-card" href="#de-ops-workbench"><span class="de-mode-index">03</span><strong>Observe</strong><span>Check runtime health before committing work.</span></a>
    </div>
    <section class="de-ops-workbench panel" id="de-ops-workbench">
      <div class="de-section-heading"><div><span class="de-section-index">03 · OBSERVE</span><h2>Know the operating boundary</h2><p>Runtime health and provider capabilities are evidence, not decoration.</p></div><span class="de-boundary">workspace · project · runtime</span></div>
      <div class="toolbar de-ops-actions"><button class="button" data-action="de-health">Health</button><button class="button" data-action="de-runtimes">Runtimes</button><span class="de-action-note">Start here when a query or pipeline is blocked.</span></div>
      <pre id="de-health-result" class="code" aria-live="polite">No health check requested.</pre>
    </section>
    <section class="de-workbench panel" id="de-sql-workbench">
      <div class="de-section-heading"><div><span class="de-section-index">01 · QUERY</span><h2>Explore a bounded dataset</h2><p>Use local SQL or QueryFlux, then keep result pages and query evidence together.</p></div><span class="de-boundary">read-only · bounded · exportable</span></div>
      <form id="de-sql-form" class="de-sql-form">
        <div class="grid three"><label>Workspace<input class="field" name="workspace" value="${esc(globalThis.roninStudioContext?.workspace || 'default')}" required></label><label>Project<input class="field" name="project" value="${esc(globalThis.roninStudioContext?.project || 'examples/demo')}" required></label><label>Profile<select class="field" name="profile"><option value="local">Local</option><option value="queryflux">QueryFlux</option></select></label></div>
        <label>SQL<textarea class="field sql-editor" name="sql" rows="6" required>SELECT 1 AS value</textarea></label>
        <div class="de-form-actions"><p class="de-form-note">The selected profile controls routing, paging and available explain evidence.</p><div><button class="button primary" data-action="de-sql-execute" type="button">Execute bounded query</button><button class="button" data-action="de-sql-export" type="button">Export CSV</button></div></div>
      </form>
      <pre id="de-sql-result" class="code" aria-live="polite">No SQL operation requested.</pre>
    </section>
    <section class="de-workbench panel" id="de-pipeline-workbench">
      <div class="de-section-heading"><div><span class="de-section-index">02 · COMPOSE</span><h2>Compose a durable pipeline</h2><p>Keep the editable document, revision identity and run evidence in one operator flow.</p></div><span class="de-boundary">versioned · reviewable · reversible</span></div>
      <form id="de-pipeline-form" class="de-pipeline-form">
        <div class="grid three"><label>Workspace<input class="field" name="workspace" value="${esc(globalThis.roninStudioContext?.workspace || 'default')}" required></label><label>Project<input class="field" name="project" value="${esc(globalThis.roninStudioContext?.project || 'examples/demo')}" required></label><label>Pipeline<input class="field" name="pipeline_id" value="main" required></label><label>Revision<input class="field" name="revision" type="number" min="1"></label><label>Compare revision<input class="field" name="compare_revision" type="number" min="1"></label><label>Revision key<input class="field" name="revision_key" value="main/working"></label><label>IR digest<input class="field" name="ir_digest" minlength="64" maxlength="64"></label><label>Runtime<input class="field" name="runtime" value="local-preview"></label><label>Run ID<input class="field" name="run_id"></label></div>
        <label>Pipeline JSON<textarea class="field sql-editor" name="pipeline" rows="8">${sample}</textarea></label>
        <div class="de-form-actions"><p class="de-form-note">Validate before preview; save a revision before running anything durable.</p><div><button class="button primary" data-action="de-validate" type="button">Validate</button><button class="button" data-action="de-preview" type="button">Preview</button><button class="button" data-action="de-run" type="button">Run pipeline</button><button class="button" data-action="de-run-inspect" type="button">Inspect run</button></div></div>
        <details class="de-advanced"><summary>Revision and recovery actions</summary><div class="toolbar"><button class="button" data-action="de-pipelines" type="button">List pipelines</button><button class="button" data-action="de-revisions" type="button">List revisions</button><button class="button" data-action="de-compare" type="button">Compare revisions</button><button class="button" data-action="de-revision" type="button">Get revision</button><button class="button" data-action="de-archive" type="button">Archive pipeline</button></div></details>
      </form>
      <pre id="de-pipeline-result" class="code" aria-live="polite">No pipeline operation requested.</pre>
    </section>`;
  addSqlContractFields();
  addSqlHistoryPanel();
}
function addSqlContractFields() {
  const grid = document.querySelector('#de-sql-form .grid.three');
  if (!grid || grid.querySelector('[name="max_rows"]')) return;
  grid.insertAdjacentHTML('beforeend', '<label data-queryflux-only hidden>Translation policy<select class="field" name="translation_policy"><option value="native_only">Native only</option></select></label><label data-sql-local-only>Execution time limit (ms)<input class="field" name="timeout_ms" type="number" min="1" max="60000" value="5000" required></label><label>Maximum rows<input class="field" name="max_rows" type="number" min="1" max="10000" value="1000" required></label><label>Maximum result size (bytes)<input class="field" name="max_result_bytes" type="number" min="1" max="10485760" value="1048576" required></label><label data-sql-local-only>Maximum explain plan size (bytes)<input class="field" name="max_explain_bytes" type="number" min="1" max="1048576" value="262144" required></label><label data-queryflux-only hidden>QueryFlux engine<select class="field" name="queryflux_engine" required></select></label><label data-queryflux-only hidden>QueryFlux page size<input class="field" name="page_size" type="number" min="1" max="10000" value="100" required></label>');
  const execute = document.querySelector('#de-sql-form [data-action="de-sql-execute"]');
  if (execute && !document.querySelector('#de-sql-form [data-action="de-sql-explain"]')) {
    execute.insertAdjacentHTML(
      'afterend',
      '<button class="button" data-action="de-sql-explain" data-sql-local-only type="button">Explain query plan</button>',
    );
  }
  const result = document.querySelector('#de-sql-result');
  if (result && !document.querySelector('#de-queryflux-next-page')) {
    const next = document.createElement('button');
    next.id = 'de-queryflux-next-page';
    next.className = 'button';
    next.type = 'button';
    next.dataset.action = 'de-queryflux-next-page';
    next.textContent = 'Load next results page';
    next.hidden = true;
    result.insertAdjacentElement('afterend', next);
  }
  updateQueryProfileControls();
}

function renderSqlHistory() {
  const history = document.querySelector('#de-sql-history');
  if (!history) return;
  history.innerHTML = sqlHistory.map((entry, index) => `<button class="button" type="button" data-sql-history-index="${index}">${esc(entry.profile)}: ${esc(entry.sql.slice(0, 48))}</button>`).join(' ') || '<span class="muted">No saved queries in this session.</span>';
}
function addSqlHistoryPanel() {
  const form = document.querySelector('#de-sql-form');
  if (!form || document.querySelector('#de-sql-history')) return;
  const panel = document.createElement('div');
  panel.className = 'panel';
  panel.innerHTML = '<h3>Saved queries and history</h3><div class="toolbar"><input class="field" id="de-sql-save-name" placeholder="Query name"><button class="button" type="button" data-action="de-sql-save">Save current query</button></div><div id="de-sql-saved" class="toolbar" aria-live="polite"></div><div id="de-sql-history" class="toolbar" aria-live="polite"></div>';
  form.insertAdjacentElement('afterend', panel);
  renderSavedSql();
  renderSqlHistory();
}
function syncDataEngineeringContext(context = globalThis.roninStudioContext || {}) { for (const form of ['#de-sql-form', '#de-pipeline-form']) { const workspace = document.querySelector(`${form} [name="workspace"]`); const project = document.querySelector(`${form} [name="project"]`); if (workspace && context.workspace) workspace.value = context.workspace; if (project && context.project) project.value = context.project; } }
function renderSavedSql() { const out = document.querySelector('#de-sql-saved'); if (out) out.innerHTML = savedSql.map((entry, index) => `<button class="button" type="button" data-sql-saved-index="${index}">${esc(entry.name)}</button>`).join(' ') || '<span class="muted">No saved queries.</span>'; }

document.addEventListener('change', event => { if (event.target.matches('#de-sql-form [name="profile"]')) updateQueryProfileControls(); });
window.addEventListener('ronin-context-change', event => { if (location.hash.slice(1) === 'data') { window.setTimeout(render, 0); return; } syncDataEngineeringContext(event.detail); });
document.addEventListener('click', async event => {
  const action = event.target.closest('[data-action]')?.dataset.action;
  const historyIndex = event.target.closest('[data-sql-history-index]')?.dataset.sqlHistoryIndex;
  if (historyIndex !== undefined) { const entry = sqlHistory[Number(historyIndex)]; if (entry) { const form = document.querySelector('#de-sql-form'); form.querySelector('[name="sql"]').value = entry.sql; form.querySelector('[name="profile"]').value = entry.profile; form.querySelector('[name="translation_policy"]').value = entry.translation_policy || 'native_only'; updateQueryProfileControls(); } return; }
  const savedIndex = event.target.closest('[data-sql-saved-index]')?.dataset.sqlSavedIndex;
  if (savedIndex !== undefined) { const entry = savedSql[Number(savedIndex)]; if (entry) { const form = document.querySelector('#de-sql-form'); form.querySelector('[name="sql"]').value = entry.sql; form.querySelector('[name="profile"]').value = entry.profile; form.querySelector('[name="translation_policy"]').value = entry.translation_policy || 'native_only'; updateQueryProfileControls(); } return; }
  if (!action || !action.startsWith('de-')) return;
  if (action === 'de-load-revision') {
    const out = document.querySelector('#de-pipeline-visual-result');
    try {
      const data = new FormData(document.querySelector('#de-pipeline-form'));
      const revision = String(data.get('revision') || '').trim();
      if (!revision) throw new Error('Enter a revision number before loading');
      const result = await get(`/v1/workspaces/${encodeURIComponent(data.get('workspace'))}/projects/${encodeURIComponent(data.get('project'))}/pipelines/${encodeURIComponent(data.get('pipeline_id'))}/revisions/${encodeURIComponent(revision)}`);
      const documentValue = result.pipeline || result.document || result;
      if (!documentValue.pipeline || !Array.isArray(documentValue.pipeline.nodes)) throw new Error('Revision response does not contain a pipeline document');
      document.querySelector('#de-pipeline-form [name="pipeline"]').value = JSON.stringify(documentValue);
      pipelineHistory.splice(0, pipelineHistory.length, JSON.stringify(documentValue));
      pipelineHistoryIndex = 0;
      renderPipelineEditor();
      refreshPipelineEdgeSelectors();
      out.textContent = `${json(result)}\n${documentValue.pipeline.nodes.length} node(s), ${documentValue.pipeline.edges.length} edge(s)`;
    } catch (error) { out.textContent = `Pipeline revision load failed: ${error.message}`; }
    return;
  }
  if (action === 'de-save-revision') {
    const out = document.querySelector('#de-pipeline-visual-result');
    try {
      const { documentValue } = pipelineDocument();
      const data = new FormData(document.querySelector('#de-pipeline-form'));
      const project = String(data.get('project')).trim();
      const pipelineId = String(data.get('pipeline_id')).trim();
      if (!project || !pipelineId) throw new Error('Project and pipeline ID are required');
      const result = await post(`/v1/workspaces/${encodeURIComponent(data.get('workspace'))}/projects/${encodeURIComponent(project)}/pipelines/${encodeURIComponent(pipelineId)}/revisions`, {
        project_name: project,
        project_yaml_base64: base64(`name: ${project}\n`),
        pipeline_documents: [{ name: `${pipelineId}.json`, content_base64: base64(JSON.stringify(documentValue)) }],
        expected_revision: Number(data.get('revision') || 0),
      });
      if (result.revision) document.querySelector('[name="revision"]').value = result.revision;
      out.textContent = json(result);
    } catch (error) { out.textContent = `Pipeline revision save failed: ${error.message}`; }
    return;
  }
  if (['de-node-add', 'de-node-update', 'de-edge-connect', 'de-edge-disconnect', 'de-node-remove', 'de-visual-undo', 'de-visual-redo'].includes(action)) {
    try {
      const { field, documentValue } = pipelineDocument();
      if (action === 'de-visual-undo' || action === 'de-visual-redo') {
        const next = pipelineHistoryIndex + (action === 'de-visual-undo' ? -1 : 1);
        if (next < 0 || next >= pipelineHistory.length) throw new Error('No visual edit available');
        pipelineHistoryIndex = next;
        field.value = pipelineHistory[pipelineHistoryIndex];
      } else if (action === 'de-node-add') {
        const id = document.querySelector('#de-node-id').value.trim();
        const operator = document.querySelector('#de-node-operator').value.trim();
        const port = document.querySelector('#de-node-port').value.trim();
        if (!id || !operator || !port) throw new Error('Node ID, operator and port are required');
        if (documentValue.pipeline.nodes.some(node => node.id === id)) throw new Error(`Node already exists: ${id}`);
        documentValue.pipeline.nodes.push({ id, operator: { name: operator }, ports: [{ name: port, direction: 'output' }, { name: 'in', direction: 'input' }] });
        field.value = JSON.stringify(documentValue);
      } else if (action === 'de-node-update') {
        const id = document.querySelector('#de-node-id').value.trim();
        const operator = document.querySelector('#de-node-operator').value.trim();
        const port = document.querySelector('#de-node-port').value.trim();
        const node = documentValue.pipeline.nodes.find(candidate => candidate.id === id);
        if (!node) throw new Error(`Node does not exist: ${id}`);
        if (!operator || !port) throw new Error('Node operator and port are required');
        node.operator = { name: operator };
        node.ports = [{ name: port, direction: 'output' }, { name: 'in', direction: 'input' }];
        field.value = JSON.stringify(documentValue);
      } else if (action === 'de-node-remove') {
        const id = event.target.closest('[data-node-id]').dataset.nodeId;
        documentValue.pipeline.nodes = documentValue.pipeline.nodes.filter(node => node.id !== id);
        documentValue.pipeline.edges = documentValue.pipeline.edges.filter(edge => edge.from?.node !== id && edge.to?.node !== id && edge.source !== id && edge.target !== id);
        field.value = JSON.stringify(documentValue);
      } else if (action === 'de-edge-disconnect') {
        const from = document.querySelector('#de-edge-from').value;
        const to = document.querySelector('#de-edge-to').value;
        const port = document.querySelector('#de-edge-port').value.trim();
        const remaining = documentValue.pipeline.edges.filter(edge => !(edge.source === from && edge.target === to && (!port || edge.target_port === port)));
        if (remaining.length === documentValue.pipeline.edges.length) throw new Error('Connection does not exist');
        documentValue.pipeline.edges = remaining;
        field.value = JSON.stringify(documentValue);
      } else {
        const from = document.querySelector('#de-edge-from').value;
        const to = document.querySelector('#de-edge-to').value;
        const port = document.querySelector('#de-edge-port').value.trim();
        if (!from || !to || !port || from === to) throw new Error('Choose two distinct nodes and a target port');
        const targetNode = documentValue.pipeline.nodes.find(node => node.id === to);
        if (!targetNode?.ports?.some(candidate => candidate.name === port && candidate.direction === 'input')) throw new Error(`Target port does not exist: ${to}.${port}`);
        if (documentValue.pipeline.edges.some(edge => edge.source === from && edge.target === to && edge.target_port === port)) throw new Error('Edge already exists');
        if (documentValue.pipeline.edges.some(edge => edge.target === to && edge.target_port === port)) throw new Error(`Target port is already connected: ${to}.${port}`);
        if (createsCycle(documentValue.pipeline.edges, from, to)) throw new Error('Connection would create a pipeline cycle');
        documentValue.pipeline.edges.push({ source: from, source_port: 'out', target: to, target_port: port });
        field.value = JSON.stringify(documentValue);
      }
      if (action !== 'de-visual-undo' && action !== 'de-visual-redo') recordPipelineHistory();
      renderPipelineEditor();
      refreshPipelineEdgeSelectors();
    } catch (error) { document.querySelector('#de-pipeline-visual-result').textContent = `Visual editor error: ${error.message}`; }
    return;
  }
  const out = document.querySelector(action === 'de-health' || action === 'de-runtimes' ? '#de-health-result' : action.startsWith('de-sql-') ? '#de-sql-result' : '#de-pipeline-result');
  try {
    if (action === 'de-sql-retry') {
      document.querySelector('[data-action="de-sql-execute"]')?.click();
      return;
    }
    if (action === 'de-sql-save') { const name = document.querySelector('#de-sql-save-name').value.trim(); const form = document.querySelector('#de-sql-form'); const sql = form.querySelector('[name="sql"]').value; const profile = form.querySelector('[name="profile"]').value; const dialect = form.querySelector('[name="dialect"]')?.value || ''; const translation_policy = form.querySelector('[name="translation_policy"]')?.value || 'native_only'; if (!name || !sql.trim()) throw new Error('Query name and SQL are required'); savedSql = [{ name, sql, profile, dialect, translation_policy }, ...savedSql.filter(entry => entry.name !== name)].slice(0, 20); localStorage.setItem(SQL_SAVED_KEY, JSON.stringify(savedSql)); renderSavedSql(); document.querySelector('#de-sql-result').textContent = `Saved query: ${name}`; return; }
    if (action === 'de-queryflux-capabilities') {
      await loadQueryFluxCapabilities();
      return;
    }
    if (action === 'de-queryflux-next-page') {
      await loadQueryFluxNextPage();
      lastSqlResult = getLoadedQueryFluxResult();
      return;
    }
    if (action === 'de-health') out.textContent = json(await get(`/v1/data-engineering/health?workspace_id=${encodeURIComponent(dataEngineeringWorkspace())}`));
    else if (action === 'de-sql-export') {
      if (getQueryFluxResultState()?.nextCursor) {
        throw new Error('Load every QueryFlux results page before exporting the complete CSV.');
      }
      if (!lastSqlResult) throw new Error('Execute a query before exporting its results.');
      const columns = (lastSqlResult.columns || []).map(column => typeof column === 'string' ? column : column.name);
      const rows = lastSqlResult.rows || [];
      out.textContent = [columns.map(csvField).join(','), ...rows.map(row => row.map(csvField).join(','))].join('\r\n');
    }
    else if (action === 'de-sql-explain') {
      const form = document.querySelector('#de-sql-form');
      const data = new FormData(form);
      if (data.get('profile') !== 'local') throw new Error('EXPLAIN is only available for Local SQL.');
      const workspace = encodeURIComponent(data.get('workspace'));
      const project = encodeURIComponent(data.get('project'));
      out.textContent = 'Explaining bounded query plan…';
      const result = await post(
        `/v1/workspaces/${workspace}/projects/${project}/sql/explain`,
        {
          sql: data.get('sql'),
          max_bytes: Number(data.get('max_explain_bytes')),
          timeout_ms: Number(data.get('timeout_ms')),
        },
      );
      out.textContent = json(result);
    }
    else if (action === 'de-sql-execute') {
      const form = document.querySelector('#de-sql-form');
      const data = new FormData(form);
      const profile = String(data.get('profile'));
      clearQueryFluxResultState();
      lastSqlResult = null;
      const nextPageButton = document.querySelector('#de-queryflux-next-page');
      if (nextPageButton) nextPageButton.hidden = true;
      out.textContent = 'Executing bounded query…';
      if (profile === 'queryflux') {
        lastSqlResult = await executeQueryFlux(data, out);
      } else {
        const workspace = encodeURIComponent(data.get('workspace'));
        const project = encodeURIComponent(data.get('project'));
        const result = await post(`/v1/workspaces/${workspace}/projects/${project}/sql/query`, { sql: data.get('sql'), max_rows: Number(data.get('max_rows')), timeout_ms: Number(data.get('timeout_ms')), max_result_bytes: Number(data.get('max_result_bytes')) });
        lastSqlResult = result;
        showQueryEvidence(out, result);
      }
      const entry = { sql: String(data.get('sql')), profile, dialect: String(data.get('dialect') || ''), translation_policy: String(data.get('translation_policy') || 'native_only') };
      sqlHistory = [entry, ...sqlHistory.filter(item => item.sql !== entry.sql || item.profile !== entry.profile || item.dialect !== entry.dialect || item.translation_policy !== entry.translation_policy) ].slice(0, 10);
      localStorage.setItem(SQL_HISTORY_KEY, JSON.stringify(sqlHistory));
      renderSqlHistory();
    }
    else if (action === 'de-runtimes') out.textContent = json(await get(`/v1/data-engineering/runtimes?workspace_id=${encodeURIComponent(dataEngineeringWorkspace())}`));
    else if (action === 'de-run' || action === 'de-run-inspect') { const data = new FormData(document.querySelector('#de-pipeline-form')); const workspace = encodeURIComponent(data.get('workspace')); const project = encodeURIComponent(data.get('project')); const pipeline = encodeURIComponent(data.get('pipeline_id')); if (action === 'de-run') { const parameters = JSON.parse(data.get('pipeline')); const result = await post(`/v1/workspaces/${workspace}/projects/${project}/pipelines/${pipeline}/runs`, { revision_key: data.get('revision_key'), ir_digest: data.get('ir_digest'), runtime: data.get('runtime'), parameters: { pipeline: parameters } }); if (result.id) document.querySelector('[name="run_id"]').value = result.id; out.textContent = json(result); } else { const runId = String(data.get('run_id') || '').trim(); if (!runId) throw new Error('Enter a workflow run ID'); showPipelineRunEvidence(out, runId, await get(`/v1/workspaces/${workspace}/workflow-runs/${encodeURIComponent(runId)}`)); } }
    else if (action === 'de-archive') { const data = new FormData(document.querySelector('#de-pipeline-form')); if (!confirm(`Archive pipeline ${data.get('pipeline_id')}?`)) return; out.textContent = json(await post(`/v1/workspaces/${encodeURIComponent(data.get('workspace'))}/projects/${encodeURIComponent(data.get('project'))}/pipelines/${encodeURIComponent(data.get('pipeline_id'))}/archive`, {})); }
    else if (action === 'de-pipelines' || action === 'de-revisions' || action === 'de-revision' || action === 'de-compare') { const data = new FormData(document.querySelector('#de-pipeline-form')); const projectBase = `/v1/workspaces/${encodeURIComponent(data.get('workspace'))}/projects/${encodeURIComponent(data.get('project'))}/pipelines`; const base = `${projectBase}/${encodeURIComponent(data.get('pipeline_id'))}/revisions`; const revision = String(data.get('revision') || ''); const compareRevision = String(data.get('compare_revision') || ''); if ((action === 'de-revision' && !revision) || (action === 'de-compare' && (!revision || !compareRevision))) throw new Error('Enter both revision numbers'); const compareUrl = `${base}/compare?left_revision=${encodeURIComponent(revision)}&right_revision=${encodeURIComponent(compareRevision)}`; out.textContent = json(await get(action === 'de-pipelines' ? projectBase : action === 'de-revision' ? `${base}/${encodeURIComponent(revision)}` : action === 'de-compare' ? compareUrl : base)); }
    else { const body = JSON.parse(new FormData(document.querySelector('#de-pipeline-form')).get('pipeline')); const result = await post(`/v1/data-engineering/pipelines/${action === 'de-validate' ? 'validate' : 'preview'}`, body); if (action === 'de-validate' && result.ir_digest) document.querySelector('[name="ir_digest"]').value = result.ir_digest; out.textContent = json(result); }
  } catch (error) { if (action === 'de-sql-execute') out.innerHTML = `<div class="error"><strong>Data Engineering operation failed.</strong><p>${esc(error.message)}</p><button class="button" type="button" data-action="de-sql-retry">Retry this query</button></div>`; else out.textContent = `Data Engineering operation failed: ${error.message}`; }
});
setTimeout(() => { window.addEventListener('hashchange', render); if (location.hash.slice(1) === 'data') { render(); addPipelineEditor(); } }, 0);

setTimeout(addSqlHistoryPanel, 0);
window.addEventListener('hashchange', addSqlHistoryPanel);
window.addEventListener('hashchange', addPipelineEditor);
document.addEventListener('keydown', event => {
  if (location.hash.slice(1) !== 'data' || !document.querySelector('#de-pipeline-visual')) return;
  const target = event.target;
  if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || target instanceof HTMLSelectElement || target.isContentEditable) return;
  if (!(event.ctrlKey || event.metaKey)) return;
  if (event.key.toLowerCase() === 'z') {
    event.preventDefault();
    document.querySelector(`[data-action="de-visual-${event.shiftKey ? 'redo' : 'undo'}"]`)?.click();
  } else if (event.key.toLowerCase() === 'y') {
    event.preventDefault();
    document.querySelector('[data-action="de-visual-redo"]')?.click();
  }
});
