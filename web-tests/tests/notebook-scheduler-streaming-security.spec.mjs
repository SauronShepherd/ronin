import { test, expect } from '@playwright/test';

const hostileSvg = '"><svg/onload=alert(1)>';
const hostileImg = '"><img src=x onerror=alert(1)>';

test('Notebook Studio renders API notebook identifiers as text', async ({ page }) => {
  await page.route('**/v1/workspaces/default/projects/examples%2Fdemo/notebooks', async route => {
    await route.fulfill({ json: { items: [{ id: hostileSvg, revision: hostileImg }] } });
  });

  await page.goto('./#notebooks');
  const button = page.locator('#notebook-list button');
  await expect(button).toHaveCount(1);
  await expect(button).toContainText(hostileSvg);
  await expect(button).toContainText(hostileImg);
  expect(await button.getAttribute('data-notebook-id')).toBe(hostileSvg);
  await expect(page.locator('#notebook-list svg')).toHaveCount(0);
  await expect(page.locator('#notebook-list img')).toHaveCount(0);
});

test('Scheduler Studio renders retryable and non-retryable API errors as text', async ({ page }) => {
  await page.route('**/v1/workspaces/default/schedules', async route => {
    await route.fulfill({ status: 503, json: { error: { code: 'scheduler_unavailable', message: hostileSvg } } });
  });
  await page.route('**/v1/workspaces/default/workflows/main/runs', async route => {
    await route.fulfill({ status: 503, json: { error: { code: 'scheduler_unavailable', message: hostileImg } } });
  });

  await page.goto('./#workflows');
  await page.getByRole('button', { name: 'List schedules' }).click();
  await expect(page.locator('#scheduler-result')).toContainText(hostileSvg);
  await expect(page.locator('#scheduler-result svg')).toHaveCount(0);
  await expect(page.locator('#scheduler-result img')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Retry this observation' })).toHaveCount(1);

  await page.getByRole('button', { name: 'Run workflow' }).click();
  await expect(page.locator('#scheduler-result')).toContainText(hostileImg);
  await expect(page.locator('#scheduler-result svg')).toHaveCount(0);
  await expect(page.locator('#scheduler-result img')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Retry this observation' })).toHaveCount(0);
});

test('Streaming Studio renders health and batch API errors as text', async ({ page }) => {
  await page.route('**/v1/workspaces/ws-a/streams/events%2Fmain/health', async route => {
    await route.fulfill({ status: 503, json: { error: { code: 'stream_unavailable', message: hostileSvg } } });
  });
  await page.route('**/v1/workspaces/ws-a/streams/events%2Fmain/run', async route => {
    await route.fulfill({ status: 503, json: { error: { code: 'stream_unavailable', message: hostileImg } } });
  });

  await page.goto('./#streaming');
  await page.locator('#stream-health-form [name="workspace"]').fill('ws-a');
  await page.locator('#stream-health-form [name="stream"]').fill('events/main');
  await page.getByRole('button', { name: 'Check health' }).click();
  await expect(page.locator('#stream-health-result')).toContainText(hostileSvg);
  await expect(page.locator('#stream-health-result svg')).toHaveCount(0);
  await expect(page.locator('#stream-health-result img')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Retry health check' })).toHaveCount(1);

  await page.getByRole('button', { name: 'Run one batch' }).click();
  await expect(page.locator('#stream-health-result')).toContainText(hostileImg);
  await expect(page.locator('#stream-health-result svg')).toHaveCount(0);
  await expect(page.locator('#stream-health-result img')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Retry health check' })).toHaveCount(0);
});
