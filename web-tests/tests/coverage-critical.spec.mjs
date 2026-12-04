import { test, expect } from '@playwright/test';
import fs from 'node:fs/promises';
import path from 'node:path';

const minimumFunctionCoverage = 0.2;
const criticalModules = ['app.js', 'command-palette.js', 'studio-context.js'];

const functionCoverage = entry => {
  const functions = entry.functions || [];
  const covered = functions.filter(fn => (fn.ranges || []).some(range => range.count > 0)).length;
  return {
    functions: functions.length,
    coveredFunctions: covered,
    ratio: functions.length === 0 ? 0 : covered / functions.length,
  };
};

test('critical browser modules meet the V8 function-coverage threshold', async ({ page }) => {
  await page.coverage.startJSCoverage({ resetOnNavigation: false, reportAnonymousScripts: false });
  await page.goto('./#home', { waitUntil: 'load' });
  await page.locator('.command-open').click();
  await page.keyboard.press('Escape');
  await page.goto('./#streaming', { waitUntil: 'load' });
  const coverage = await page.coverage.stopJSCoverage();

  const modules = coverage
    .filter(entry => entry.url.includes('/web/js/'))
    .map(entry => ({
      module: path.basename(new URL(entry.url).pathname),
      url: entry.url,
      ...functionCoverage(entry),
    }));
  const selected = criticalModules.map(module => modules.find(entry => entry.module === module));
  expect(selected.every(Boolean), `missing critical coverage entries: ${criticalModules.join(', ')}`).toBe(true);
  expect(
    selected.every(entry => entry.ratio >= minimumFunctionCoverage),
    JSON.stringify({ minimumFunctionCoverage, selected }, null, 2),
  ).toBe(true);

  const output = process.env.RONIN_JS_COVERAGE_OUTPUT
    || path.join(test.info().outputDir, 'critical-v8-coverage.json');
  await fs.mkdir(path.dirname(output), { recursive: true });
  await fs.writeFile(output, JSON.stringify({
    schema: 'ronin.web-js-coverage/v1',
    threshold: minimumFunctionCoverage,
    project: test.info().project.name,
    modules: selected,
  }, null, 2));
});
