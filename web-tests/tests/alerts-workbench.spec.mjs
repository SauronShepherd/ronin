import { test, expect } from '@playwright/test';

test('Alerts workbench inherits the active workspace and keeps actions grouped', async ({ page }) => {
  await page.route('**/v1/workspaces/team-a/alerts/rules', async route => {
    await route.fulfill({ json: { items: [{ id: 'orders-late', state: 'firing', severity: 'high', metric: 'latency' }] } });
  });
  await page.goto('./?workspace=team-a&project=project-z#alerts');
  await expect(page.locator('#alerts-form [name="workspace"]')).toHaveValue('team-a');
  await expect(page.locator('.alerts-hero')).toContainText('governed decision');
  await page.getByRole('button', { name: 'List rules' }).click();
  await expect(page.locator('#alerts-result')).toContainText('orders-late');
});

test('Alerts workbench retries the last operation without losing scope', async ({ page }) => {
  let attempts = 0;
  await page.route('**/v1/workspaces/default/alerts/instances', async route => {
    attempts += 1;
    if (attempts === 1) {
      await route.fulfill({ status: 503, json: { error: { message: 'Alert index is warming up.' } } });
      return;
    }
    await route.fulfill({ json: { items: [{ id: 'orders-late', state: 'firing' }] } });
  });
  await page.goto('./#alerts');
  await page.getByRole('button', { name: 'List states' }).click();
  await expect(page.locator('#alerts-result')).toContainText('Alert operation failed');
  await page.getByRole('button', { name: 'Retry this operation' }).click();
  await expect(page.locator('#alerts-result')).toContainText('orders-late');
  await expect(page.locator('#alerts-result table')).toContainText('State');
  await expect(page.locator('#alerts-result table')).toContainText('firing');
  expect(attempts).toBe(2);
});

test('Alerts workbench renders provider values as text instead of HTML', async ({ page }) => {
  const hostile = '<img src=x onerror=window.__roninXss=true> & <script>window.__roninXss=true</script>';
  await page.route('**/v1/workspaces/default/alerts/rules', async route => {
    await route.fulfill({ json: { items: [{ id: hostile, state: hostile, severity: 'high', metric: hostile }] } });
  });
  await page.goto('./#alerts');
  await page.getByRole('button', { name: 'List rules' }).click();

  await expect(page.locator('#alerts-result')).toContainText(hostile);
  await expect(page.locator('#alerts-result img')).toHaveCount(0);
  await expect(page.locator('#alerts-result script')).toHaveCount(0);
  expect(await page.evaluate(() => globalThis.__roninXss)).toBeUndefined();
});

test('Alerts workbench explains evaluation and acknowledgement before raw evidence', async ({ page }) => {
  await page.route('**/v1/workspaces/default/alerts/evaluate', async route => {
    await route.fulfill({ json: { rule_id: 'orders-late', changed: true, metric: { value: 12 }, state: { status: 'firing' } } });
  });
  await page.route('**/v1/workspaces/default/alerts/acknowledge', async route => {
    await route.fulfill({ json: { rule_id: 'orders-late', state: { status: 'firing', acknowledged_at: '2026-11-11T10:00:00Z' } } });
  });
  await page.goto('./#alerts');
  await page.locator('#alerts-form [name="rule_id"]').fill('orders-late');
  await page.getByRole('button', { name: 'Evaluate rule' }).click();
  await expect(page.locator('.alert-decision-summary')).toContainText('firing');
  await expect(page.locator('.alerts-raw')).not.toHaveAttribute('open', '');
  await page.locator('#alerts-form [name="fingerprint"]').fill('fingerprint-1');
  await page.getByRole('button', { name: 'Acknowledge alert' }).click();
  await expect(page.locator('.alert-decision-summary')).toContainText('acknowledged');
});
