import { test, expect } from '@playwright/test';

test('Migration Studio is visibly marked as excluded from the initial MVP', async ({ page }) => {
  await page.goto('./#home');
  const migration = page.locator('a.nav-item[href="#migration"]');
  await expect(migration).toHaveAttribute('aria-disabled', 'true');
  await expect(migration).toContainText('planned');
  await page.goto('./#migration');
  await expect(page).toHaveURL(/#home$/);
});
