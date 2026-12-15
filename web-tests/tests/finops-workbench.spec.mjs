import { test, expect } from '@playwright/test';

test.use({ timezoneId: 'UTC' });

test('FinOps workbench inherits context and keeps measure selection explicit', async ({ page }) => {
  await page.route('**/v1/workspaces/team-a/finops/budgets', async route => {
    await route.fulfill({ json: { items: [{ id: 'monthly', state: 'active' }] } });
  });
  await page.goto('./?workspace=team-a&project=project-z#finops');
  await expect(page.locator('#finops-form [name="workspace"]')).toHaveValue('team-a');
  await expect(page.locator('.workspace-hero')).toContainText('runtime spend');
  await page.getByRole('button', { name: 'Load budgets' }).click();
  await expect(page.locator('#finops-result')).toContainText('monthly');
});

test('FinOps workbench retries the last bounded request', async ({ page }) => {
  let attempts = 0;
  await page.route('**/v1/workspaces/default/finops/budgets', async route => {
    attempts += 1;
    if (attempts === 1) {
      await route.fulfill({ status: 503, json: { error: { message: 'Ledger is warming up.' } } });
      return;
    }
    await route.fulfill({ json: { items: [{ id: 'monthly', state: 'active' }] } });
  });
  await page.goto('./#finops');
  await page.getByRole('button', { name: 'Load budgets' }).click();
  await expect(page.locator('#finops-result')).toContainText('FinOps operation failed');
  await page.getByRole('button', { name: 'Retry this request' }).click();
  await expect(page.locator('#finops-result')).toContainText('monthly');
  expect(attempts).toBe(2);
});

test('FinOps workbench converts local period inputs to canonical UTC instants', async ({ page }) => {
  let requestUrl = '';
  await page.route('**/v1/workspaces/team-a/finops/usage**', async route => {
    requestUrl = route.request().url();
    await route.fulfill({ json: { items: [{ id: 'usage-1' }] } });
  });
  await page.goto('./?workspace=team-a#finops');
  await page.locator('#finops-form [name="period_start"]').fill('2026-11-11T10:00');
  await page.locator('#finops-form [name="period_end"]').fill('2026-11-11T11:00');
  await page.getByRole('button', { name: 'Load usage' }).click();
  await expect(page.locator('#finops-result')).toContainText('usage-1');
  expect(requestUrl).toMatch(/period_start=2026-11-11T10%3A00%3A00\.000000Z/);
  expect(requestUrl).toMatch(/period_end=2026-11-11T11%3A00%3A00\.000000Z/);
});
