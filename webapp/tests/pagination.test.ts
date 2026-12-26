import { test, expect, vi } from 'vitest';
import { allPages } from '../app/lib/api';
test('follows Django PageNumberPagination while keeping calls on the app origin', async () => {
  const fetcher = vi.fn(async (path: string) => {
    if (path === '/api/challenges/featured/?page=2')
      return Response.json({ count: 2, next: null, results: ['B'] });
    if (path === '/api/challenges/featured/')
      return Response.json({
        count: 2,
        next: 'http://django:8000/api/challenges/featured/?page=2',
        results: ['A'],
      });
    return Response.json({}, { status: 404 });
  });
  vi.stubGlobal('fetch', fetcher);
  try {
    expect(await allPages('challenges/featured/')).toEqual(['A', 'B']);
  } finally {
    vi.unstubAllGlobals();
  }
});
