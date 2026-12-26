import { defineConfig } from '@playwright/test';
import standard from './playwright.config';

export default defineConfig({
  ...standard,
  testDir: 'tests/screens',
  timeout: 150_000,
  outputDir: '.local/visual-test-results',
});
