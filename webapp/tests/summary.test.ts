import { expect, test } from 'vitest';
import { summary } from '../app/lib/seo';
import { catalogPage, pageLinks } from '../app/lib/discovery';

test('summaries are plain text and end between words', () => {
  expect(summary('<p>Label&nbsp;roads &amp;\n <b>vehicles</b></p>')).toBe('Label roads & vehicles');
  expect(summary(null)).toBe('');
  const long = summary('evaluation '.repeat(60));
  expect(long.length).toBeLessThanOrEqual(160);
  expect(long).toMatch(/evaluation…$/);
  expect(summary('x'.repeat(500))).toHaveLength(160);
});
test('every catalog page can be reached from links', () => {
  const all = Array.from({ length: 502 }, (_, i) => ({
    id: i + 1,
    title: 'Challenge ' + i,
    creator: { team_name: 'Host' },
    domain: null,
    domain_name: null,
    list_tags: null,
    start_date: '2020-01-01T00:00:00Z',
    end_date: '2021-01-01T00:00:00Z',
  }));
  const found = new Set<number>();
  const queue = [1];
  const visited = new Set(queue);
  for (let n = queue.shift(); n; n = queue.shift()) {
    const page = catalogPage(all, new URLSearchParams({ page: String(n) }));
    expect(page).toMatchObject({ current: n, total: 42, count: 502, upcoming: false });
    expect(page.totals).toEqual({ all: 502, present: 0, future: 0, past: 502 });
    for (const c of page.items) found.add(c.id);
    for (const next of pageLinks(n, page.total))
      if (next && !visited.has(next)) {
        visited.add(next);
        queue.push(next);
      }
  }
  expect(found.size).toBe(502);
  expect(pageLinks(1, 1)).toEqual([1]);
  expect(pageLinks(6, 42)).toEqual([1, null, 5, 6, 7, null, 42]);
  expect(pageLinks(2, 4)).toEqual([1, 2, 3, 4]);
});
