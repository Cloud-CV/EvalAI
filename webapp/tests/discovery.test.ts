import { expect, test } from 'vitest';
import { findChallenges, period } from '../app/lib/discovery';

const now = Date.parse('2026-06-01T12:00:00Z');
const challenge = {
  id: 7,
  title: 'City scenes',
  domain: 'CV',
  domain_name: 'Computer Vision',
  creator: { team_name: 'Lumen' },
  list_tags: ['vision'],
  start_date: '2026-06-01T12:00:00Z',
  end_date: '2026-07-01T00:00:00Z',
};
test('one search matches hosts, tasks, and tags across past, present, and future', () => {
  const all = [
    challenge,
    { ...challenge, id: 8, start_date: '2026-06-18' },
    { ...challenge, id: 9, start_date: '2024-05-01', end_date: '2024-06-01' },
  ];
  expect(findChallenges(all, new URLSearchParams('q=LUMEN'), now).map((c) => c.id)).toEqual([
    7, 8, 9,
  ]);
  expect(
    findChallenges(all, new URLSearchParams('q=vision&period=past'), now).map((c) => c.id),
  ).toEqual([9]);
  expect(
    findChallenges(all, new URLSearchParams('q=city&domain=CV&period=future'), now).map(
      (c) => c.id,
    ),
  ).toEqual([8]);
  expect(period(challenge, now)).toBe('present');
});
