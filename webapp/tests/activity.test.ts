import { expect, it } from 'vitest';
import { activityTotals } from '../app/lib/activity';
import { day, instant } from '../app/lib/model';

it('renders original EvalAI timestamps and handles a text response when the phase is empty', () => {
  const empty = 'You dont have any submissions in this challenge phase!';
  expect(instant('2026-12-16T09:02:11.986215Z')).toBe('Dec 16, 2026 · 09:02 UTC');
  expect(instant(empty)).toBe('—');
  expect(instant(undefined)).toBe('—');
  expect(day(empty)).toBe('—');
});

it('uses every EvalAI job state exactly once and handles new statuses and empty phases', () => {
  expect(activityTotals({})).toEqual({
    finished: 0,
    failed: 0,
    in_progress: 0,
    other: 0,
    total: 0,
  });
  expect(
    activityTotals({
      finished: 3,
      failed: 2,
      queued: 1,
      running: 1,
      resuming: 1,
      submitted: 1,
      submitting: 1,
      cancelled: 1,
      archived: 1,
      partially_evaluated: 1,
      extended_state: 1,
    }),
  ).toEqual({ finished: 3, failed: 2, in_progress: 5, other: 4, total: 14 });
});
