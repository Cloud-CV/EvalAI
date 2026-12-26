import { test, expect } from 'vitest';
import { scoreText, metricLink, sortRanks, displayValue } from '../app/lib/ranking';
test('scores keep precision, zero errors, missing markers and evaluator messages', () => {
  expect(scoreText(73.249, 0, 2)).toBe('73.25 ± 0.00');
  expect(scoreText('#', null, 5)).toBe('#');
  expect(scoreText('E', undefined, 3)).toBe('E');
  expect(scoreText(null, 2, 4)).toBe('—');
  expect(scoreText({ bad: true }, null, 2)).toBe('—');
  expect(displayValue([true, false, 3, 'fast'])).toBe('Yes, No, 3, fast');
});
test('sort can change display order without changing ranks or mutating the API data', () => {
  const rows = [
    { rank: 1, team: 'Blue', scores: [1.2] },
    { rank: 2, team: 'Amber', scores: [2.5] },
    { rank: 3, team: 'Grey', scores: ['#'] },
  ];
  expect(sortRanks(rows, 'team', false).map((r) => r.rank)).toEqual([2, 1, 3]);
  expect(sortRanks(rows, 0, true).map((r) => r.rank)).toEqual([2, 1, 3]);
  expect(rows.map((r) => r.rank)).toEqual([1, 2, 3]);
});
test('metric names round trip in the signed-in and featured route formats', () => {
  expect(metricLink('/leaderboard', 14, 'mAP @50', false)).toBe('/leaderboard/14/mAP%20%4050');
  expect(metricLink('/leaderboard', 14, 'A / B', true)).toBe('/leaderboard/14?metric=A%20%2F%20B');
  expect(metricLink('/leaderboard', 14, '..', false)).toBe('/leaderboard/14?metric=..');
});
