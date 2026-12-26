import { defineConfig } from '@playwright/test';
// These tests create accounts, change visibility and approve disposable drafts.
// Pin all browser and outbox operations to the dedicated QA project.
const qa = 'http://127.0.0.1:5182';
const project = process.env.COMPOSE_PROJECT_NAME || 'evalai-next-qa';
if (
  (process.env.PLAYWRIGHT_BASE_URL && process.env.PLAYWRIGHT_BASE_URL !== qa) ||
  !/^evalai-next-qa(?:-[a-f0-9]{16})?$/.test(project) ||
  (process.env.NEXTWEB_PORT && process.env.NEXTWEB_PORT !== '8012')
)
  throw Error('Run the isolated browser suite with npm run qa:test.');
process.env.COMPOSE_PROJECT_NAME = project;
process.env.NEXTWEB_PORT = '8012';
process.env.NEXTWEB_SITE_PORT = '5182';
const browser = process.env.EVALAI_BROWSER || 'chromium';
if (browser !== 'chromium' && browser !== 'firefox' && browser !== 'webkit')
  throw Error('EVALAI_BROWSER must be chromium, firefox or webkit.');
export default defineConfig({
  testDir: 'tests/browser',
  workers: 1,
  retries: 0,
  timeout: 30_000,
  expect: { timeout: 7000 },
  use: {
    baseURL: qa,
    browserName: browser,
    channel:
      browser === 'chromium'
        ? process.env.PLAYWRIGHT_CHANNEL || (process.platform === 'darwin' ? 'chrome' : undefined)
        : undefined,
    viewport: { width: 1440, height: 960 },
    reducedMotion: 'reduce',
    screenshot: 'off',
  },
});
