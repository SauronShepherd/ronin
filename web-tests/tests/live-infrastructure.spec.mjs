import { test, expect } from '@playwright/test';
import { installLiveApiProxy, liveConfigurationReady } from './live-support.mjs';
import { assertCorrelation, expectStatus, liveApi, liveId, liveResourceRegistry } from './live-fixtures.mjs';

test('live infrastructure creates, persists, reads, and removes an isolated project', async ({ page }) => {
  test.skip(!liveConfigurationReady(), 'requires run_live_product_qualification.ps1');
  const calls = installLiveApiProxy(page);
  const api = liveApi(page);
  const workspace = encodeURIComponent(process.env.RONIN_LIVE_WORKSPACE);
  const project = liveId('e2e-lifecycle');
  const registry = liveResourceRegistry();
  const manifest = {
    schema: 'ronin.project/v1',
    project: {
      id: project,
      name: 'Live isolated lifecycle',
      repositories: [{ adapter_id: 'git', alias: 'code', default_ref: 'main', role: 'primary', subdirectory: null, sync_policy: 'manual', uri: 'https://git.example.test/live.git' }],
      execution: { requirements: [], resolution: 'strict', runtime: { adapter_id: 'python', profile_id: '3.11' } },
    },
  };
  try {
    await expectStatus(api.post(`/v1/workspaces/${workspace}/projects`, manifest), 200);
    registry.track(async () => { await expectStatus(api.delete(`/v1/workspaces/${workspace}/projects/${encodeURIComponent(project)}`), 200); });
    const read = await expectStatus(api.get(`/v1/workspaces/${workspace}/projects/${encodeURIComponent(project)}`), 200);
    expect(read.payload.project?.id ?? read.payload.id).toBe(project);
    assertCorrelation(calls, call => call.path.includes(`/projects/${encodeURIComponent(project)}`), 'project lifecycle');
  } finally {
    await registry.cleanup();
  }
});
