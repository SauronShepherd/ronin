import { test, expect } from '@playwright/test';

test.describe('critical visual snapshots', () => {
  test.use({ colorScheme: 'light', locale: 'en-US' });

  test('home shell remains visually stable', async ({ page }) => {
    await page.goto('./#home', { waitUntil: 'load' });
    await expect(page).toHaveScreenshot('home-shell.png', {
      fullPage: true,
      animations: 'disabled',
      caret: 'hide',
    });
  });

  test('open command palette remains visually stable', async ({ page }) => {
    await page.goto('./#home', { waitUntil: 'load' });
    await page.locator('.command-open').click();
    await expect(page.locator('.command-palette')).toHaveScreenshot('command-palette-open.png', {
      animations: 'disabled',
      caret: 'hide',
    });
  });
});
