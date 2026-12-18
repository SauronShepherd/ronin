import { test, expect } from '@playwright/test';

test('Performance Studio submits a normalized run and renders the report', async ({ page }) => {
  await page.route('**/api/v1/performance/analyze', async route => {
    const body = route.request().postDataJSON();
    expect(body.run.run_id).toBe('demo-run');
    await route.fulfill({ json: { score: 0.91, series: { stages: [] }, issues: [] } });
  });
  await page.goto('./#performance');
  await page.locator('#performance-run').fill('{"run_id":"demo-run","stages":[]}');
  await page.getByRole('button', { name: 'Analyze performance' }).click();
  await expect(page.locator('#performance-result')).toContainText('0.91');
});

test('Performance Studio retries a failed analysis without losing the run JSON', async ({ page }) => {
  let attempts = 0;
  await page.route('**/api/v1/performance/analyze', async route => {
    attempts += 1;
    expect(route.request().postDataJSON().run.run_id).toBe('retry-run');
    if (attempts === 1) {
      await route.fulfill({ status: 503, json: { error: { code: 'performance_unavailable', message: 'Performance service is warming up.' } } });
      return;
    }
    await route.fulfill({ json: { score: 0.77, series: { stages: [] }, issues: [] } });
  });
  await page.goto('./#performance');
  await page.locator('#performance-run').fill('{"run_id":"retry-run","stages":[]}');
  await page.getByRole('button', { name: 'Analyze performance' }).click();
  await expect(page.locator('#performance-error')).toContainText('Performance service is warming up.');
  await page.getByRole('button', { name: 'Retry analysis', exact: true }).click();
  await expect(page.locator('#performance-result')).toContainText('0.77');
  expect(attempts).toBe(2);
});

test('Debugger Studio creates a session and sets a breakpoint', async ({ page }) => {
  await page.route('**/v1/data-engineering/debugger/**', async route => {
    await route.fulfill({ json: { status: 'ok', session_id: 'studio-debug' } });
  });
  await page.goto('./#debugger');
  await page.getByRole('button', { name: 'Create session' }).click();
  await expect(page.locator('#debugger-result')).toContainText('studio-debug');
  await page.locator('#debugger-cell').fill('cell-1');
  await page.getByRole('button', { name: 'Set breakpoint' }).click();
  await expect(page.locator('#debugger-result')).toContainText('"status": "ok"');
});

test('Debugger Studio retries session creation without losing the selected session', async ({ page }) => {
  let attempts = 0;
  await page.route('**/v1/data-engineering/debugger/sessions**', async route => {
    attempts += 1;
    expect(route.request().postDataJSON().session_id).toBe('retry-debug');
    if (attempts === 1) {
      await route.fulfill({ status: 503, json: { error: { code: 'debugger_unavailable', message: 'Debugger service is warming up.' } } });
      return;
    }
    await route.fulfill({ json: { status: 'ok', session_id: 'retry-debug' } });
  });
  await page.goto('./#debugger');
  await page.locator('#debugger-session').fill('retry-debug');
  await page.getByRole('button', { name: 'Create session', exact: true }).click();
  await expect(page.locator('#debugger-result')).toContainText('Debugger service is warming up.');
  await page.getByRole('button', { name: 'Retry session creation', exact: true }).click();
  await expect(page.locator('#debugger-result')).toContainText('retry-debug');
  expect(attempts).toBe(2);
});

test('Debugger Studio inherits the active shell workspace', async ({ page }) => {
  let requested = '';
  await page.route('**/v1/data-engineering/debugger/sessions**', async route => {
    requested = route.request().url();
    await route.fulfill({ json: { status: 'ok', session_id: 'team-debug' } });
  });
  await page.goto('./?workspace=team-a&project=project-z#debugger');
  await page.locator('#debugger-session').fill('team-debug');
  await page.getByRole('button', { name: 'Create session', exact: true }).click();
  await expect(page.locator('#debugger-result')).toContainText('team-debug');
  expect(new URL(requested).searchParams.get('workspace_id')).toBe('team-a');
});

test('Cloud Studio validates a target and generates a reviewable plan', async ({ page }) => {
  let requested = '';
  await page.route('**/v1/cloud-studio/**', async route => {
    requested = route.request().url();
    await route.fulfill({ json: { status: 'ok', resources: [] } });
  });
  await page.goto('./?workspace=team-a#cloud');
  await page.getByRole('button', { name: 'Validate target' }).click();
  await expect(page.locator('#cloud-result')).toContainText('"status": "ok"');
  await page.getByRole('button', { name: 'Generate plan' }).click();
  await expect(page.locator('#cloud-result')).toContainText('resources');
  expect(new URL(requested).searchParams.get('workspace_id')).toBe('team-a');
});

test('Cloud Studio retries target validation without losing the target JSON', async ({ page }) => {
  let attempts = 0;
  await page.route('**/v1/cloud-studio/validate*', async route => {
    attempts += 1;
    expect(new URL(route.request().url()).searchParams.get('workspace_id')).toBe('default');
    expect(route.request().postDataJSON()).toEqual({ provider: 'local', resources: [] });
    if (attempts === 1) {
      await route.fulfill({ status: 503, json: { error: { code: 'cloud_unavailable', message: 'Cloud validator is warming up.' } } });
      return;
    }
    await route.fulfill({ json: { status: 'ok', resources: [] } });
  });
  await page.goto('./#cloud');
  await page.getByRole('button', { name: 'Validate target', exact: true }).click();
  await expect(page.locator('#cloud-result')).toContainText('Cloud validator is warming up.');
  await page.getByRole('button', { name: 'Retry validation', exact: true }).click();
  await expect(page.locator('#cloud-result')).toContainText('"status": "ok"');
  expect(attempts).toBe(2);
});

test('Workspace and project Studio journey covers environment, Bundle and archive actions', async ({ page }) => {
  let archived = false;
  await page.route('**/v1/workspaces', async route => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ id: 'workspace-journey', name: 'Journey', description: 'P1-006' });
      await route.fulfill({ json: { id: 'workspace-journey', name: 'Journey', status: 'active' } });
      return;
    }
    await route.fulfill({ json: { items: [{ id: 'workspace-journey', name: 'Journey', status: 'active' }] } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects', async route => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ project: { id: 'project-journey', name: 'Project Journey' } });
      await route.fulfill({ json: { project: { id: 'project-journey', name: 'Project Journey' } } });
      return;
    }
    await route.fulfill({ json: { items: archived ? [] : [{ id: 'project-journey', name: 'Project Journey' }] } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects/project-journey/environments/local/bindings', async route => {
    expect(route.request().method()).toBe('PUT');
    expect(route.request().postDataJSON()).toEqual({ project_id: 'project-journey', environment_id: 'local', bindings: { runtime: 'local' } });
    await route.fulfill({ json: { status: 'bound', environment_id: 'local' } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects/project-journey/pipelines/main/runs', async route => {
    expect(route.request().postDataJSON()).toMatchObject({ revision_key: 'main/working', ir_digest: 'a'.repeat(64), runtime: 'local-preview' });
    await route.fulfill({ status: 201, json: { id: 'pipeline-run-1', state: 'queued' } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects/project-journey/permissions', async route => {
    await route.fulfill({ json: { project_id: 'project-journey', permissions: { 'project.read': { allowed: true }, 'project.write': { allowed: true } } } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects/project-journey/bundle/archive', async route => {
    await route.fulfill({ json: { media_type: 'application/vnd.ronin.bundle+zip', content_base64: 'UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==' } });
  });
  await page.route('**/v1/workspaces/workspace-journey/projects/project-journey/archive', async route => {
    expect(route.request().method()).toBe('POST');
    archived = true;
    await route.fulfill({ json: { id: 'project-journey', status: 'archived' } });
  });

  await page.goto('./#workspaces');
  await expect(page.locator('.workspace-hero')).toContainText('Make the operating boundary explicit');
  await expect(page.locator('.workspace-mode-nav')).toContainText('Observe');
  await expect(page.locator('.workspace-mode-nav')).toContainText('Govern');
  await page.locator('#workspace-create-id').fill('workspace-journey');
  await page.locator('#workspace-create-name').fill('Journey');
  await page.locator('#workspace-create-description').fill('P1-006');
  await page.getByRole('button', { name: 'Create' }).click();
  await page.getByRole('link', { name: 'Open projects' }).click();
  await expect(page.locator('.project-hero')).toContainText('Build inside a governed project');
  await expect(page.locator('.project-mode-nav')).toContainText('Author');
  await expect(page.locator('.project-mode-nav')).toContainText('Govern');
  await expect(page.locator('#project-list')).toContainText('project-journey');
  await page.getByRole('button', { name: 'Use context' }).click();
  await expect(page).toHaveURL(/workspace=workspace-journey.*project=project-journey/);
  await expect(page.locator('.context-bar')).toContainText('project-journey');
  await page.locator('#project-manifest').fill('{"project":{"id":"project-journey","name":"Project Journey"}}');
  await page.getByRole('button', { name: 'Create project' }).click();
  await page.locator('#project-environment-form input[name="project_id"]').fill('project-journey');
  await page.locator('#project-environment-form textarea[name="bindings"]').fill('{"bindings":{"runtime":"local"}}');
  await page.getByRole('button', { name: 'Replace environment binding' }).click();
  await expect(page.locator('#project-environment-result')).toContainText('bound');
  await page.locator('#project-operation-form input[name="project_id"]').fill('project-journey');
  await page.locator('#project-operation-form textarea[name="operation"]').fill(JSON.stringify({ revision_key: 'main/working', ir_digest: 'a'.repeat(64), runtime: 'local-preview', parameters: { pipeline: { config: { name: 'main' }, nodes: [], edges: [] } } }));
  await page.getByRole('button', { name: 'Run governed pipeline' }).click();
  await expect(page.locator('#project-operation-result')).toContainText('pipeline-run-1');
  await page.locator('#project-permissions-form input[name="project_id"]').fill('project-journey');
  await page.getByRole('button', { name: 'Inspect permissions' }).click();
  await expect(page.locator('#project-permissions-result')).toContainText('project.read');
  await page.getByRole('button', { name: 'Download Bundle' }).click();
  await expect(page.locator('#project-journey-result')).toContainText('Downloaded project-journey.roninbundle');
  page.once('dialog', dialog => dialog.accept());
  await page.getByRole('button', { name: 'Archive', exact: true }).click();
  await expect(page.locator('#project-list')).toContainText('No active projects');
});

test('Notebook Studio edits, creates and executes a bounded notebook', async ({ page }) => {
  let saved = false;
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/notebooks', async route => {
    if (route.request().method() === 'POST') {
      expect(route.request().postDataJSON()).toEqual({ id: 'new-notebook', document: { schema: 'ronin.notebook/v1', cells: [] }, source_revision: null, execution_binding: null, parameter_schema: [] });
      await route.fulfill({ json: { id: 'new-notebook', revision: 1, document: { schema: 'ronin.notebook/v1', cells: [] } } });
      return;
    }
    await route.fulfill({ json: { items: [{ id: 'etl', revision: saved ? 2 : 1 }] } });
  });
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/notebooks/etl', async route => {
    if (route.request().method() === 'PUT') {
      expect(route.request().postDataJSON().expected_revision).toBe(1);
      saved = true;
      await route.fulfill({ json: { id: 'etl', revision: 2, document: route.request().postDataJSON().document } });
      return;
    }
    await route.fulfill({ json: { id: 'etl', revision: 1, runtime: 'local', document: { schema: 'ronin.notebook/v1', cells: [{ id: 'cell-1', source: 'SELECT 1' }] } } });
  });
  await page.route('**/v1/jobs', async route => {
    expect(route.request().postDataJSON().target).toBe('notebook:etl');
    await route.fulfill({ json: { id: 'job-notebook-1', state: 'queued' } });
  });
  await page.route('**/v1/jobs/job-notebook-1/cancel', async route => {
    expect(route.request().method()).toBe('POST');
    await route.fulfill({ json: { id: 'job-notebook-1', state: 'cancelling' } });
  });
  await page.route('**/v1/jobs/job-notebook-1', async route => {
    await route.fulfill({ json: { id: 'job-notebook-1', state: 'succeeded' } });
  });
  await page.route('**/v1/jobs/job-notebook-1/results', async route => {
    await route.fulfill({ json: { items: [{ cell_id: 'cell-1', state: 'succeeded' }] } });
  });

  await page.goto('./#notebooks');
  await page.getByRole('button', { name: 'etl (r1)' }).click();
  await expect(page.locator('.notebook-cell')).toHaveCount(1);
  await page.locator('.notebook-cell-source').fill('SELECT 3');
  await page.getByRole('button', { name: 'Add cell' }).click();
  await expect(page.locator('.notebook-cell')).toHaveCount(2);
  await page.locator('.notebook-cell').nth(1).getByRole('button', { name: 'Remove' }).click();
  await expect(page.locator('.notebook-cell')).toHaveCount(1);
  const documentField = page.locator('#notebook-editor textarea[name="document"]');
  await documentField.fill('{"schema":"ronin.notebook/v1","cells":[{"id":"cell-1","source":"SELECT 2"}]}');
  await page.locator('#notebook-editor [data-notebook-action="save"]').click();
  await expect(page.locator('#notebook-result')).toContainText('"revision": 2');
  await page.locator('#notebook-editor input[name="id"]').fill('new-notebook');
  await page.locator('#notebook-editor input[name="revision"]').fill('1');
  await documentField.fill('{"schema":"ronin.notebook/v1","cells":[]}');
  await page.getByRole('button', { name: 'Create' }).click();
  await expect(page.locator('#notebook-result')).toContainText('new-notebook');
  await page.locator('#notebook-editor input[name="id"]').fill('etl');
  await page.locator('#notebook-editor input[name="revision"]').fill('2');
  await documentField.fill('{"schema":"ronin.notebook/v1","cells":[{"id":"cell-1","source":"SELECT 2"}]}');
  await page.getByRole('button', { name: 'Run all cells' }).click();
  await expect(page.locator('#notebook-run')).toContainText('succeeded');
  await page.getByRole('button', { name: 'Cancel run' }).click();
  await expect(page.locator('#notebook-run')).toContainText('cancelling');
});

test('Run detail keeps lifecycle actions and evidence review explicit', async ({ page }) => {
  await page.route('**/v1/jobs/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/events')) {
      await route.fulfill({ json: { items: [{ sequence: 1, attempt_id: 'attempt-1', attempt_sequence: 1, kind: 'completed', occurred_at: '2026-11-07T10:00:00.000000Z', message: 'Run completed' }], next_since: '1' } });
      return;
    }
    if (path.endsWith('/evidence')) {
      await route.fulfill({ json: { items: [{ version: 1, cell_id: 'cell-1', role: 'result', digest_algorithm: 'sha256', digest: 'a'.repeat(64), media_type: 'application/json', size_bytes: 128, availability: 'available', reason: null }] } });
      return;
    }
    const id = path.split('/').pop();
    await route.fulfill({ json: { id, state: id === 'job-terminal' ? 'succeeded' : 'running', project_id: 'examples/demo', created_at: '2026-11-07T09:59:00Z', updated_at: '2026-11-07T10:00:00Z' } });
  });

  await page.goto('./#run/job-terminal');
  await expect(page.getByRole('button', { name: 'Review evidence' })).toBeVisible();
  await expect(page.getByRole('heading', { name: /Run completed/ })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Cancel run' })).toHaveCount(0);
  await page.getByRole('button', { name: 'Review evidence' }).click();
  await expect(page.getByRole('heading', { name: 'Evidence health' })).toBeVisible();
  await expect(page.locator('#run-panel')).toContainText('result');
  await expect(page.locator('#run-panel')).toContainText('aaaaaaaaaaaa…');
  await page.getByRole('tab', { name: 'Events' }).click();
  await expect(page.locator('#run-panel')).toContainText('attempt-1');
  await expect(page.locator('#run-panel')).toContainText('Run completed');

  await page.goto('./#run/job-active');
  await expect(page.getByRole('button', { name: 'Cancel run' })).toBeVisible();
});

test('Runs explorer keeps scope, health counts, and reset action explicit', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => sessionStorage.setItem('ronin.session', 'static-test-token'));
  await page.route('**/v1/jobs**', async route => {
    const url = new URL(route.request().url());
    expect(url.searchParams.get('project')).toBe('examples/demo');
    await route.fulfill({ json: { items: [
      { id: 'job-running', state: 'running', project_id: 'examples/demo', created_at: '2026-11-08T09:00:00Z', updated_at: '2026-11-08T09:02:00Z' },
      { id: 'job-success', state: 'succeeded', project_id: 'examples/demo', created_at: '2026-11-08T08:00:00Z', updated_at: '2026-11-08T08:01:00Z' },
      { id: 'job-failed', state: 'failed', project_id: 'examples/demo', created_at: '2026-11-08T07:00:00Z', updated_at: '2026-11-08T07:03:00Z' },
    ] } });
  });

  await page.goto('./#runs');
  await expect(page.locator('#run-project')).toHaveValue('examples/demo');
  await expect(page.getByRole('heading', { name: 'Recent runs' })).toBeVisible();
  await page.getByRole('button', { name: 'Refresh runs' }).click();
  await expect(page.getByRole('heading', { name: 'Recent runs' })).toBeVisible();
  await expect(page.locator('.run-list-summary')).toContainText('3');
  await expect(page.locator('.run-list-summary')).toContainText('active');
  await expect(page.locator('.run-list-summary')).toContainText('succeeded');
  await expect(page.locator('.run-list-summary')).toContainText('needs review');
  await expect(page.locator('#run-result')).toContainText('examples/demo');
  const mainWidth = await page.locator('#main').evaluate(element => ({ client: element.clientWidth, scroll: element.scrollWidth }));
  expect(mainWidth.scroll).toBe(mainWidth.client);
  await page.getByRole('button', { name: 'Clear' }).click();
  await expect(page.locator('#run-result')).toContainText('Choose a project to inspect its runs.');
});

test('default shell context is the same context used by Runs', async ({ page }) => {
  const requestedProjects = [];
  await page.route('**/v1/jobs**', async route => {
    const project = new URL(route.request().url()).searchParams.get('project');
    requestedProjects.push(project);
    await route.fulfill({ json: { items: [] } });
  });

  await page.goto('./#runs');
  await expect(page.locator('.context-bar')).toContainText('default');
  await expect(page.locator('.context-bar')).toContainText('examples/demo');
  await expect(page.locator('#run-project')).toHaveValue('examples/demo');
  await expect(page.locator('#run-result')).toContainText('Connect a server to inspect its runs.');
  expect(requestedProjects).toEqual([]);
});

test('Runs explorer follows launch context and refreshes when the context changes', async ({ page }) => {
  const requestedProjects = [];
  await page.addInitScript(() => sessionStorage.setItem('ronin.session', 'static-test-token'));
  await page.route('**/v1/jobs**', async route => {
    const url = new URL(route.request().url());
    const project = url.searchParams.get('project');
    requestedProjects.push(project);
    await route.fulfill({ json: { items: [{ id: `run-${project}`, state: 'succeeded', project_id: project, created_at: '2026-11-08T09:00:00Z', updated_at: '2026-11-08T09:01:00Z' }] } });
  });

  await page.goto('./?workspace=team-a&project=project-z#runs');
  await expect(page.locator('#run-project')).toHaveValue('project-z');
  await expect(page.getByRole('heading', { name: 'Recent runs' })).toBeVisible();
  await expect(page.locator('#run-result')).toContainText('project-z');

  await page.locator('.context-change').click();
  await page.locator('#context-form [name="project"]').fill('project-next');
  await page.locator('#context-form button[type="submit"]').click();
  await expect(page.locator('#run-project')).toHaveValue('project-next');
  await expect(page.locator('#run-result')).toContainText('project-next');
  expect(requestedProjects).toEqual(['project-z', 'project-next']);
});

test('Ingestion Studio pages source discovery and keeps sync preview controls', async ({ page }) => {
  await page.route('**/v1/platform/connectors', async route => {
    await route.fulfill({ json: { items: [] } });
  });
  const discoveryRequests = [];
  let discoveryAttempts = 0;
  await page.route('**/v1/platform/connectors/discover**', async route => {
    expect(new URL(route.request().url()).searchParams.get('workspace_id')).toBe('default');
    const body = route.request().postDataJSON();
    discoveryRequests.push(body);
    discoveryAttempts += 1;
    if (discoveryAttempts === 1) {
      await route.fulfill({ status: 503, json: { detail: 'provider temporarily unavailable' } });
      return;
    }
    if (!body.cursor) {
      await route.fulfill({ json: {
        schema: 'ronin.connector-discovery/v1',
        items: [{ asset_ref: 'conn-1::public.orders' }],
        count: 1,
        has_more: true,
        next_cursor: 'opaque-page-two',
      } });
      return;
    }
    await route.fulfill({ json: {
      schema: 'ronin.connector-discovery/v1',
      items: [{ asset_ref: 'conn-1::public.users' }],
      count: 1,
      has_more: false,
      next_cursor: null,
    } });
  });
  await page.route('**/v1/platform/connectors/plan**', async route => {
    expect(new URL(route.request().url()).searchParams.get('workspace_id')).toBe('default');
    expect(route.request().postDataJSON().checkpoint_identity).toBe('preview-1');
    await route.fulfill({ json: { plan: { mode: 'snapshot' }, checkpoint: { present: false } } });
  });
  await page.route('**/v1/platform/connectors/preview**', async route => {
    expect(new URL(route.request().url()).searchParams.get('workspace_id')).toBe('default');
    await route.fulfill({ json: { preview: 'source preview ok' } });
  });
  await page.route('**/v1/platform/connectors/checkpoint-health**', async route => {
    expect(new URL(route.request().url()).searchParams.get('workspace_id')).toBe('default');
    expect(route.request().postDataJSON()).toEqual({ checkpoint_identity: 'preview-1' });
    await route.fulfill({ json: { identity: 'preview-1', present: false } });
  });
  await page.goto('./#ingestion');
  await expect(page.locator('.ing-hero')).toContainText('Move source data with a clear decision at every step.');
  await expect(page.locator('.ing-mode-nav')).toContainText('Discover');
  await expect(page.locator('.ing-mode-nav')).toContainText('Observe');
  await expect(page.locator('#ingestion-observe')).toContainText('Keep evidence with the outcome');
  await page.locator('[name="connection_ref"]').fill('conn-1');
  await page.getByRole('button', { name: 'Discover assets' }).click();
  await expect(page.locator('#ingestion-discovery-status')).toContainText('Discovery failed');
  await page.getByRole('button', { name: 'Retry discovery page' }).click();
  await expect(page.locator('#ingestion-discovery-status')).toContainText('Page 1 loaded');
  await expect(page.locator('#ingestion-discovery-result')).toContainText('public.orders');
  await page.getByRole('button', { name: 'Load next page' }).click();
  await expect(page.locator('#ingestion-discovery-status')).toContainText('discovery complete');
  await expect(page.locator('#ingestion-discovery-result')).toContainText('public.users');
  expect(discoveryRequests).toEqual([
    { connector_id: 'postgresql', connection_ref: 'conn-1', page_size: 100 },
    { connector_id: 'postgresql', connection_ref: 'conn-1', page_size: 100 },
    { connector_id: 'postgresql', connection_ref: 'conn-1', page_size: 100, cursor: 'opaque-page-two' },
  ]);
  await page.getByRole('button', { name: 'Preview source' }).click();
  await expect(page.locator('#ingestion-preview-result')).toContainText('source preview ok');
  await page.getByRole('button', { name: 'Plan sync' }).click();
  await expect(page.locator('#ingestion-preview-result')).toContainText('snapshot');
  await page.getByRole('button', { name: 'Checkpoint health' }).click();
  await expect(page.locator('#ingestion-preview-result')).toContainText('preview-1');
});

test('Ingestion Studio submits and monitors a scoped durable connector sync', async ({ page }) => {
  await page.route('**/v1/platform/connectors', route => route.fulfill({ json: { items: [] } }));
  let submitted;
  await page.route('**/v1/platform/connectors/syncs?**', async route => {
    submitted = route.request();
    expect(submitted.headers()['idempotency-key']).toMatch(/^ingestion-/);
    await route.fulfill({ status: 201, json: { id: 'job-sync-42', state: 'queued' } });
  });
  await page.route('**/v1/platform/connectors/syncs/job-sync-42/status?**', async route => {
    const url = new URL(route.request().url());
    expect(url.searchParams.get('workspace_id')).toBe('default');
    expect(url.searchParams.get('project_id')).toBe('examples/demo');
    await route.fulfill({ json: {
      job: { id: 'job-sync-42', state: 'succeeded' },
      events: { items: [{ kind: 'worker.attempt.succeeded' }], next_since: null },
      evidence: { items: [{ digest: 'evidence-digest' }] },
      lineage: { status: 'available', items: [{ source: { asset_id: 'source-orders', version: 'v3' }, target: { asset_id: 'curated-orders', version: 'sha256:' + 'a'.repeat(64) }, operation: 'write', mode: 'observed', execution_ref: 'run-sync-42' }], truncated: false },
    } });
  });
  await page.goto('./#ingestion');
  const definition = {
    id: 'orders-sync', connector_id: 'postgres', connection_ref: 'conn-1',
    asset_ref: 'conn-1::public.orders', destination_ref: 'asset://warehouse/orders',
    checkpoint_identity: 'orders-v1', mode: 'incremental',
    source_revision_ref: { asset_id: 'source-orders', version: 'v3' },
    destination_asset_id: 'curated-orders',
  };
  await page.locator('#ingestion-definition').fill(JSON.stringify(definition));
  await page.getByRole('button', { name: 'Run durable sync' }).click();
  await expect(page.locator('#ingestion-sync-status')).toContainText('submitted');
  await expect(page.locator('#ingestion-sync-status')).toContainText('succeeded');
  await expect(page.locator('#ingestion-sync-evidence')).toContainText('worker.attempt.succeeded');
  await expect(page.locator('#ingestion-sync-evidence')).toContainText('evidence-digest');
  await expect(page.locator('#ingestion-sync-lineage')).toContainText('run-sync-42', { timeout: 5000 });
  expect(submitted.postDataJSON()).toEqual({ project_id: 'examples/demo', definition });
});

test('Ingestion Studio requires governed refs before submitting a durable sync', async ({ page }) => {
  await page.route('**/v1/platform/connectors', route => route.fulfill({ json: { items: [] } }));
  let submitted = false;
  await page.route('**/v1/platform/connectors/syncs?**', async route => {
    submitted = true;
    await route.fulfill({ status: 201, json: { id: 'unexpected', state: 'queued' } });
  });
  await page.goto('./#ingestion');
  await page.locator('#ingestion-definition').fill(JSON.stringify({
    id: 'orders-sync', connector_id: 'postgres', connection_ref: 'conn-1',
    asset_ref: 'conn-1::public.orders', destination_ref: 'asset://warehouse/orders',
    checkpoint_identity: 'orders-v1', mode: 'snapshot',
  }));
  await page.getByRole('button', { name: 'Run durable sync' }).click();
  await expect(page.locator('#ingestion-sync-status')).toContainText('requires an existing governed source revision and destination asset');
  expect(submitted).toBe(false);
});

test('Ingestion Studio stops requesting discovery pages when cancelled', async ({ page }) => {
  await page.route('**/v1/platform/connectors', route => route.fulfill({ json: { items: [] } }));
  let requestStarted;
  const started = new Promise(resolve => { requestStarted = resolve; });
  let releaseRequest;
  const pendingResponse = new Promise(resolve => { releaseRequest = resolve; });
  await page.route('**/v1/platform/connectors/discover**', async route => {
    requestStarted();
    await pendingResponse;
    try {
      await route.fulfill({ json: {
        schema: 'ronin.connector-discovery/v1',
        items: [],
        count: 0,
        has_more: false,
        next_cursor: null,
      } });
    } catch {
      // The browser intentionally aborts this in-flight read-only request.
    }
  });
  await page.goto('./#ingestion');
  await page.locator('[name="connection_ref"]').fill('conn-1');
  await page.getByRole('button', { name: 'Discover assets' }).click();
  await started;
  await page.getByRole('button', { name: 'Stop discovery' }).click();
  await expect(page.locator('#ingestion-discovery-status')).toContainText('Stopped this request.');
  await expect(page.getByRole('button', { name: 'Load next page' })).toBeDisabled();
  releaseRequest();
});

test('Ingestion Studio rejects a malformed discovery page', async ({ page }) => {
  await page.route('**/v1/platform/connectors', route => route.fulfill({ json: { items: [] } }));
  await page.route('**/v1/platform/connectors/discover**', route => route.fulfill({ json: {
    schema: 'ronin.connector-discovery/v1',
    items: [],
    count: 1,
    has_more: false,
    next_cursor: null,
  } }));
  await page.goto('./#ingestion');
  await page.locator('[name="connection_ref"]').fill('conn-1');
  await page.getByRole('button', { name: 'Discover assets' }).click();
  await expect(page.locator('#ingestion-discovery-status')).toContainText('invalid page');
  await expect(page.getByRole('button', { name: 'Load next page' })).toBeDisabled();
});

test.skip('Migration Studio creates one session per submit', async ({ page }) => {
  let createCount = 0;
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/migration/sessions', async route => {
    if (route.request().method() === 'POST') {
      createCount += 1;
      await route.fulfill({ json: { id: 'migration-once', state: 'created' } });
      return;
    }
    await route.fulfill({ json: { items: [] } });
  });
  await page.goto('./#migration');
  await page.getByRole('button', { name: 'Create session' }).click();
  await expect(page.locator('#migration-cockpit-control-result')).toContainText('migration-once');
  expect(createCount).toBe(1);
});

test.skip('Migration Studio keeps an unqualified review state visually gated', async ({ page }) => {
  let inventoryAttempts = 0;
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/migration/sessions', async route => {
    inventoryAttempts += 1;
    if (inventoryAttempts === 1) {
      await route.fulfill({ status: 503, json: { detail: 'migration inventory temporarily unavailable' } });
      return;
    }
    await route.fulfill({ json: { items: [] } });
  });
  await page.goto('./#migration');
  await expect(page.getByRole('button', { name: 'Retry session inventory' })).toBeVisible();
  await page.getByRole('button', { name: 'Retry session inventory' }).click();
  const qualification = page.locator('.migration-kpi').nth(4).locator('.goodtxt');
  await expect(qualification).toHaveText('REVIEW');
  await expect(qualification).toHaveCSS('color', 'rgb(149, 96, 31)');
  expect(inventoryAttempts).toBe(2);
});

test.skip('Migration Studio inventories the selected workspace and project', async ({ page }) => {
  const requested = [];
  await page.route('**/v1/workspaces/*/projects/*/migration/sessions', async route => {
    requested.push(new URL(route.request().url()).pathname);
    await route.fulfill({ json: { items: [] } });
  });
  await page.goto('./#migration');
  await page.locator('#migration-cockpit-workspace').fill('team-a');
  await page.locator('#migration-cockpit-project').fill('project-z');
  await page.getByRole('button', { name: 'Refresh' }).click();
  await expect(page.locator('#migration-cockpit-sessions')).toContainText('No sessions yet');
  expect(requested).toContain('/v1/workspaces/team-a/projects/project-z/migration/sessions');
});

test.skip('Migration Studio follows the active shell context in its control forms', async ({ page }) => {
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/migration/sessions', route => route.fulfill({ json: { items: [] } }));
  await page.goto('./#migration');
  await expect(page.locator('#migration-cockpit-workspace')).toBeVisible();
  await page.evaluate(() => {
    globalThis.roninStudioContext = { workspace: 'workspace-shell', project: 'project-shell' };
    window.dispatchEvent(new CustomEvent('ronin-context-change', { detail: globalThis.roninStudioContext }));
  });
  await expect(page.locator('#migration-cockpit-workspace')).toHaveValue('workspace-shell');
  await expect(page.locator('#migration-cockpit-project')).toHaveValue('project-shell');
});

test.skip('Migration Studio submits only measured promotion evidence once', async ({ page }) => {
  const promotionRequests = [];
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/migration/sessions', async route => {
    await route.fulfill({ json: { items: [{
      id: 'migration-promote',
      state: 'ready',
      inventory_digest: 'inventory-digest',
      scope_digest: 'scope-digest',
      blueprint_digest: 'blueprint-digest',
    }] } });
  });
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/migration/sessions/migration-promote/promote', async route => {
    promotionRequests.push(await route.request().postDataJSON());
    await route.fulfill({ json: {
      decision: { promoted: true, reason: 'measured evidence accepted' },
      evidence: { schema: 'ronin.migration.optimization-evidence/v1' },
    } });
  });

  await page.goto('./#migration', { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: 'Inspect', exact: true }).click();
  await page.getByRole('button', { name: 'Optimize safely', exact: true }).click();
  await expect(page.locator('#migration-promotion-input')).toBeVisible();
  expect(promotionRequests).toHaveLength(0);

  const baseline = {
    name: 'measured-baseline',
    warmup_runs: 1,
    measured_runs: 3,
    durations_ms: [12, 10, 11],
    median_ms: 11,
    fingerprint: 'baseline-fingerprint',
  };
  const candidate = {
    name: 'measured-candidate',
    warmup_runs: 1,
    measured_runs: 3,
    durations_ms: [9, 8, 10],
    median_ms: 9,
    fingerprint: 'candidate-fingerprint',
  };
  await page.locator('#migration-baseline-json').fill(JSON.stringify(baseline));
  await page.locator('#migration-candidate-json').fill(JSON.stringify(candidate));
  await page.locator('#migration-semantic-pass').check();
  await page.locator('#migration-quality-pass').check();
  await page.getByRole('button', { name: 'Evaluate promotion', exact: true }).click();

  await expect.poll(() => promotionRequests.length).toBe(1);
  expect(promotionRequests[0]).toMatchObject({
    candidate_id: 'measured-candidate',
    baseline,
    candidate,
    semantic_passed: true,
    quality_passed: true,
  });
  expect(JSON.stringify(promotionRequests[0])).not.toContain('cockpit-demo-runtime');
  await expect(page.locator('#migration-cockpit-console')).toContainText('approved');
});

test('SQL Studio sends one workspace-scoped request per submit', async ({ page }) => {
  let queryCount = 0;
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/sql/query', async route => {
    queryCount += 1;
    expect(route.request().postDataJSON()).toMatchObject({
      sql: 'SELECT 1 AS value',
      max_rows: 1000,
      timeout_ms: 5000,
      max_result_bytes: 1048576,
    });
    await route.fulfill({ json: { columns: [{ name: 'value' }], rows: [[1]], row_count: 1 } });
  });
  await page.goto('./#sql');
  await page.getByRole('button', { name: 'Run SQL' }).click();
  await expect(page.locator('#sql-result')).toContainText('row_count');
  expect(queryCount).toBe(1);
});

test('SQL Studio initializes from the active shell context', async ({ page }) => {
  await page.goto('./#sql');
  await page.evaluate(() => {
    globalThis.roninStudioContext = { workspace: 'workspace-shell', project: 'project-shell' };
    window.dispatchEvent(new CustomEvent('ronin-context-change', { detail: globalThis.roninStudioContext }));
  });
  await expect(page.locator('#sql-workspace')).toHaveValue('workspace-shell');
  await expect(page.locator('#sql-project')).toHaveValue('project-shell');
});

test('SQL Studio keeps execution limits behind progressive disclosure', async ({ page }) => {
  await page.goto('./#sql');
  const advanced = page.locator('.sql-advanced');
  await expect(advanced).toBeVisible();
  await expect(advanced).not.toHaveAttribute('open', '');
  await expect(page.locator('#sql-max-rows')).toBeHidden();
  await advanced.locator('summary').click();
  await expect(advanced).toHaveAttribute('open', '');
  await expect(page.locator('#sql-max-rows')).toBeVisible();
  await expect(page.locator('#sql-timeout-ms')).toHaveValue('5000');
});

test('Data Engineering Studio executes a bounded read-only SQL query', async ({ page }) => {
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/sql/query', async route => {
    const body = route.request().postDataJSON();
    expect(body.sql).toBe('SELECT 1 AS value');
    expect(body.max_rows).toBe(1000);
    expect(body.timeout_ms).toBe(5000);
    expect(body.max_result_bytes).toBe(1048576);
    expect(body.dialect).toBeUndefined();
    await route.fulfill({ json: { columns: [{ name: 'value', type_name: 'INTEGER' }], rows: [[1]], row_count: 1 } });
  });
  await page.goto('./#data');
  await page.getByRole('button', { name: 'Execute bounded query' }).click();
  await expect(page.locator('#de-sql-result')).toContainText('INTEGER');
  await expect(page.locator('#de-sql-result')).toContainText('[\n    1\n  ]');
  await page.getByRole('button', { name: 'Export CSV' }).click();
  await expect(page.locator('#de-sql-result')).toHaveText('value\n1');
  await page.locator('#de-sql-save-name').fill('daily-value');
  await page.getByRole('button', { name: 'Save current query' }).click();
  await page.locator('#de-sql-form textarea[name="sql"]').fill('SELECT changed');
  await page.getByRole('button', { name: 'daily-value', exact: true }).click();
  await expect(page.locator('#de-sql-form textarea[name="sql"]')).toHaveValue('SELECT 1 AS value');
  await expect(page.locator('#de-sql-history')).toContainText('local: SELECT 1 AS value');
  await page.locator('#de-sql-form textarea[name="sql"]').fill('SELECT changed');
  await page.getByRole('button', { name: 'local: SELECT 1 AS value', exact: true }).click();
  await expect(page.locator('#de-sql-form textarea[name="sql"]')).toHaveValue('SELECT 1 AS value');
  await page.goto('./#home');
  await page.goto('./#data');
  await expect(page.locator('#de-sql-history')).toContainText('local: SELECT 1 AS value');
});

test('Data Engineering Studio visual pipeline editor synchronizes nodes, edges and history', async ({ page }) => {
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/pipelines/main/revisions', async route => {
    const body = route.request().postDataJSON();
    expect(body.project_name).toBe('examples/demo');
    expect(body.pipeline_documents[0].name).toBe('main.json');
    await route.fulfill({ json: { pipeline_id: 'main', revision: 1, source_digest: 'digest-1' }, status: 201 });
  });
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/pipelines/main/revisions/1', async route => {
    await route.fulfill({ json: { pipeline_id: 'main', revision: 1, pipeline: { runtime: 'local-preview', pipeline: { nodes: [{ id: 'loaded', operator: { name: 'loaded.source' }, ports: [{ name: 'out', direction: 'output' }, { name: 'in', direction: 'input' }] }], edges: [] } } } });
  });
  await page.route('**/v1/workspaces/default/workflow-runs/run-1', async route => {
    await route.fulfill({ json: { id: 'run-1', state: 'succeeded', evidence_digest: 'evidence-1', lineage_id: 'lineage-1' } });
  });
  await page.goto('./#data');
  await expect(page.locator('#de-pipeline-visual')).toBeVisible();
  await page.locator('#de-node-id').fill('source');
  await page.locator('#de-node-operator').fill('csv.read');
  await page.getByRole('button', { name: 'Add node' }).click();
  await page.locator('#de-node-id').fill('sink');
  await page.locator('#de-node-operator').fill('parquet.write');
  await page.getByRole('button', { name: 'Add node' }).click();
  await page.locator('#de-node-id').fill('source');
  await page.locator('#de-node-operator').fill('csv.read.v2');
  await page.getByRole('button', { name: 'Configure node' }).click();
  await expect(page.locator('#de-pipeline-form textarea[name="pipeline"]')).toHaveValue(/csv\.read\.v2/);
  await page.locator('#de-edge-from').selectOption('source');
  await page.locator('#de-edge-to').selectOption('sink');
  await page.getByRole('button', { name: 'Connect nodes', exact: true }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('2 node(s), 1 edge(s)');
  await page.locator('#de-edge-from').selectOption('source');
  await page.locator('#de-edge-to').selectOption('sink');
  await page.getByRole('button', { name: 'Connect nodes', exact: true }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('Edge already exists');
  await page.locator('#de-edge-from').selectOption('sink');
  await page.locator('#de-edge-to').selectOption('source');
  await page.getByRole('button', { name: 'Connect nodes', exact: true }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('Connection would create a pipeline cycle');
  await page.locator('#de-edge-from').selectOption('source');
  await page.locator('#de-edge-to').selectOption('sink');
  await page.locator('#de-edge-port').fill('missing');
  await page.getByRole('button', { name: 'Connect nodes', exact: true }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('Target port does not exist: sink.missing');
  await expect(page.locator('#de-pipeline-form textarea[name="pipeline"]')).toHaveValue(/csv\.read/);
  await page.locator('body').press('Control+Z');
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('2 node(s), 0 edge(s)');
  await page.locator('body').press('Control+Shift+Z');
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('2 node(s), 1 edge(s)');
  await page.locator('#de-edge-from').selectOption('source');
  await page.locator('#de-edge-to').selectOption('sink');
  await page.locator('#de-edge-port').fill('in');
  await page.getByRole('button', { name: 'Disconnect nodes' }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('2 node(s), 0 edge(s)');
  await page.locator('#de-edge-from').selectOption('source');
  await page.locator('#de-edge-to').selectOption('sink');
  await page.getByRole('button', { name: 'Connect nodes', exact: true }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('2 node(s), 1 edge(s)');
  await page.getByRole('button', { name: 'Save revision' }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('digest-1');
  await page.getByRole('button', { name: 'Load revision' }).click();
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('loaded.source');
  await expect(page.locator('#de-pipeline-visual-result')).toContainText('1 node(s), 0 edge(s)');
  await page.locator('#de-pipeline-form input[name="run_id"]').fill('run-1');
  await page.getByRole('button', { name: 'Inspect run' }).click();
  await expect(page.locator('#de-pipeline-result')).toContainText('evidence-1');
  await expect(page.locator('#de-pipeline-result')).toContainText('lineage-1');
});
