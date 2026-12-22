import { defineConfig, devices } from '@playwright/test';
import net from 'node:net';
import path from 'node:path';

const externalBaseURL = process.env.RONIN_STUDIO_E2E_URL;
const inheritedStaticServerURL = process.env.RONIN_STATIC_SERVER_URL;
const liveSpecPattern = /(?:product-live|live-runs|ingestion-live|live-infrastructure)\.spec\.mjs$/;
const coverageSpecPattern = /coverage-critical\.spec\.mjs$/;
const visualSnapshotSpecPattern = /visual-snapshots\.spec\.mjs$/;
const inheritedStaticServerPort = inheritedStaticServerURL
  ? Number(new URL(inheritedStaticServerURL).port)
  : undefined;
const reserveAvailablePort = () =>
  new Promise((resolve, reject) => {
    const probe = net.createServer();
    probe.unref();
    probe.once('error', reject);
    probe.listen(0, '127.0.0.1', () => {
      const address = probe.address();
      if (!address || typeof address === 'string') {
        probe.close();
        reject(new Error('Could not determine the reserved static-server port.'));
        return;
      }
      probe.close(error => (error ? reject(error) : resolve(address.port)));
    });
  });
const staticServerPort = externalBaseURL
  ? undefined
  : inheritedStaticServerPort || (await reserveAvailablePort());
const localBaseURL = inheritedStaticServerURL || `http://127.0.0.1:${staticServerPort}/web/`;
const baseURL = externalBaseURL || localBaseURL;
if (!externalBaseURL && !inheritedStaticServerURL) {
  // route-traversal.spec.mjs needs to distinguish expected static API 404s from
  // real failures while the Playwright webServer is started after config load.
  process.env.RONIN_STATIC_SERVER_URL = localBaseURL;
}
const slowMo = Number(process.env.RONIN_UI_SLOW_MO_MS || 0);
const outputDir = path.resolve(process.env.PLAYWRIGHT_OUTPUT_DIR || 'test-results');
const htmlOutputDir = path.resolve(process.env.PLAYWRIGHT_HTML_OUTPUT_DIR || `${outputDir}-html`);
const isWithin = (parent, candidate) => {
  const relative = path.relative(parent, candidate);
  return relative === '' || (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative));
};
if (isWithin(outputDir, htmlOutputDir) || isWithin(htmlOutputDir, outputDir)) {
  throw new Error('Playwright HTML report and test artifact directories must not overlap.');
}
const reporters = [
  // Stream each completed case so long browser runs show progress in the
  // terminal. HTML and optional JUnit reports still retain full evidence.
  ['line'],
  [
    'html',
    {
      outputFolder: htmlOutputDir,
      open: 'never',
    },
  ],
];
if (process.env.PLAYWRIGHT_JUNIT_OUTPUT_FILE) {
  reporters.push([
    'junit',
    { outputFile: path.resolve(process.env.PLAYWRIGHT_JUNIT_OUTPUT_FILE) },
  ]);
}

const projects = [
  { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
  {
    name: 'chromium-mobile-touch',
    testIgnore: [liveSpecPattern, coverageSpecPattern],
    use: { ...devices['Pixel 5'] },
  },
];

// Firefox/WebKit are opt-in so the default feedback lane remains the reviewed
// Chromium desktop/mobile matrix. Release-style browser qualification must set
// this flag explicitly and select the resulting projects in its command.
if (process.env.RONIN_BROWSER_MATRIX === '1') {
  projects.push(
    {
      name: 'firefox',
      testIgnore: [coverageSpecPattern, visualSnapshotSpecPattern],
      use: { ...devices['Desktop Firefox'] },
    },
    {
      name: 'webkit',
      testIgnore: [coverageSpecPattern, visualSnapshotSpecPattern],
      use: { ...devices['Desktop Safari'] },
    },
  );
}

export default defineConfig({
  testDir: './tests',
  // Include browser/page fixture startup in the budget on slower local hosts.
  timeout: 60_000,
  fullyParallel: true,
  forbidOnly: true,
  retries: Number(process.env.PLAYWRIGHT_RETRIES || 0),
  // Live product qualification overrides this to one worker because journeys
  // mutate shared seeded state. Static tests may opt into more workers.
  workers: Number(process.env.PLAYWRIGHT_WORKERS || 2),
  outputDir,
  reporter: reporters,
  use: {
    baseURL,
    headless: !process.env.PWDEBUG,
    // Keep first-failure evidence without retaining successful-run media.
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'retain-on-failure',
    launchOptions: { slowMo },
  },
  projects,
  webServer: process.env.RONIN_STUDIO_E2E_URL
    ? undefined
    : {
        command: 'python static_server.py',
        url: localBaseURL,
        env: { RONIN_STATIC_PORT: String(staticServerPort) },
        stdout: 'pipe',
        // Always start a fresh static server so stale processes cannot mask a bad build.
        reuseExistingServer: false,
        timeout: 30_000,
      },
});
