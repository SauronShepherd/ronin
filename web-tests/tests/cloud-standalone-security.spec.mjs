import { test, expect } from '@playwright/test';

test('Cloud Studio rejects hostile imported snapshots before rendering', async ({ page }) => {
  await page.goto('./cloud-studio.html');
  const hostile = {
    resources: [{
      id: 'bucket',
      type: 'aws.s3.bucket',
      name: '"><img src=x onerror=alert(1)>',
      properties: {},
    }],
    edges: [],
  };
  await page.locator('#file').setInputFiles({
    name: 'hostile.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(hostile)),
  });

  await expect(page.locator('#status')).toContainText('Import failed');
  await expect(page.locator('.node')).toHaveCount(0);
  await expect(page.locator('img')).toHaveCount(0);
});

test('Cloud Studio renders a valid imported snapshot as text nodes', async ({ page }) => {
  await page.goto('./cloud-studio.html');
  const snapshot = {
    resources: [{ id: 'bucket', type: 'aws.s3.bucket', name: 'assets', properties: {} }],
    edges: [],
  };
  await page.locator('#file').setInputFiles({
    name: 'valid.json',
    mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(snapshot)),
  });

  await expect(page.locator('.node')).toHaveCount(1);
  await expect(page.locator('.node b')).toHaveText('S3 bucket · assets');
  await expect(page.locator('.node small')).toHaveText('bucket');
  await expect(page.locator('#status')).toHaveText('Imported 1 resources');
});
