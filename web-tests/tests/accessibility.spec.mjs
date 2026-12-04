import { test, expect } from '@playwright/test';
import AxeBuilder from '@axe-core/playwright';
import routes from '../../web/routes.json' with { type: 'json' };

test.use({ video: 'off' });

for (const route of routes) {
  test(`${route.id} has no serious accessibility violations`, async ({ page }) => {
    test.setTimeout(60_000);
    await page.goto(`./#${route.id}`, { waitUntil: 'domcontentloaded' });
    const results = await new AxeBuilder({ page }).analyze();
    expect(
      results.violations.filter((item) => ['critical', 'serious'].includes(item.impact)),
    ).toEqual([]);
  });
}

test('open command palette has an accessible combobox state', async ({ page }) => {
  await page.goto('./#home', { waitUntil: 'load' });
  await page.locator('.command-open').click();

  const search = page.locator('#ronin-command-search');
  await expect(search).toBeFocused();
  await expect(search).toHaveAttribute('role', 'combobox');
  await expect(search).toHaveAttribute('aria-expanded', 'true');
  await expect(search).toHaveAttribute('aria-activedescendant', /ronin-command-/);
  await expect(page.locator('#ronin-command-list')).not.toHaveAttribute('aria-activedescendant');

  const results = await new AxeBuilder({ page }).include('.command-palette').analyze();
  expect(results.violations.filter((item) => ['critical', 'serious'].includes(item.impact))).toEqual([]);

  await page.keyboard.press('Escape');
  await expect(search).toHaveAttribute('aria-expanded', 'false');
  await expect(page.locator('.command-open')).toBeFocused();
});

test('open confirmation dialog has an accessible name and description', async ({ page }) => {
  await page.route('**/v1/workspaces/default/environments', async route => {
    await route.fulfill({ json: { items: [{ id: 'local', name: 'Local', description: 'Developer runtime', state: 'active' }] } });
  });
  await page.goto('./#environments', { waitUntil: 'load' });
  await page.getByRole('button', { name: 'Pause', exact: true }).click();

  const dialog = page.locator('#confirm-dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toHaveAttribute('aria-labelledby', 'confirm-title');
  await expect(dialog).toHaveAttribute('aria-describedby', 'confirm-copy');
  await expect(dialog.locator('button').first()).toBeFocused();

  const results = await new AxeBuilder({ page }).include('#confirm-dialog').analyze();
  expect(results.violations.filter((item) => ['critical', 'serious'].includes(item.impact))).toEqual([]);

  await page.keyboard.press('Escape');
  await expect(dialog).not.toBeVisible();
});
