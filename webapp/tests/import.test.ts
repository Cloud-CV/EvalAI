import { afterEach, expect, it, vi } from 'vitest';
import { importFile, readsInBrowser, validateFile } from '../app/lib/import';

afterEach(() => vi.unstubAllGlobals());

it('accepts the original EvalAI browser limit and directs larger predictions to the CLI', () => {
  const input = new File(['[]'], 'predictions.json');
  const limit = 400 * 1024 * 1024;
  Object.defineProperty(input, 'size', { value: limit, configurable: true });
  expect(validateFile(input, '.json')).toBe(input);
  Object.defineProperty(input, 'size', { value: limit + 1 });
  expect(() => validateFile(input, '.json')).toThrow('CLI');
});

it('reads links in the browser only from sites that allow it, and never fetches others', async () => {
  const fetching = vi.fn();
  vi.stubGlobal('fetch', fetching);
  vi.stubGlobal('window', { location: { origin: 'https://eval.ai' } });
  for (const link of [
    'https://raw.githubusercontent.com/a/b/main/predictions.json',
    'https://storage.googleapis.com/bucket/predictions.json',
    'https://eval.ai/examples/predictions.json',
  ])
    expect(readsInBrowser(link), link).toBe(true);
  for (const link of [
    'https://eval.ai/api/next/session/',
    'https://raw.githubusercontent.com.example.test/predictions.json',
    'http://raw.githubusercontent.com/a/b/main/predictions.json',
    'https://example.test/predictions.json',
  ]) {
    expect(readsInBrowser(link), link).toBe(false);
    await expect(importFile(link)).rejects.toThrow('local file');
  }
  expect(() => readsInBrowser('predictions.json')).toThrow('file URL');
  expect(fetching).not.toHaveBeenCalled();
});
