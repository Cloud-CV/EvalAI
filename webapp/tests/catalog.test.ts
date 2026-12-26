import { expect, test } from 'vitest';
import { listPage } from '../app/lib/discovery';
test('paged results keep a stable order and clamp obsolete page numbers', () => {
  const items = Array.from({ length: 32 }, (_, i) => i + 1);
  expect(listPage(items, '2', 12)).toEqual({ total: 3, current: 2, items: items.slice(12, 24) });
  expect(listPage(items, '10', 12).items).toEqual(items.slice(24));
  for (const input of ['-1', '', 'one', '1.5', null])
    expect(listPage(items, input, 12).current).toBe(1);
  expect(listPage([], '3', 12)).toEqual({ total: 0, current: 1, items: [] });
});
