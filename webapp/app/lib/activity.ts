import { inProgress } from './entries';

export const activityLabels = {
  finished: 'Finished',
  in_progress: 'In progress',
  failed: 'Failed',
  other: 'Other',
} as const;
export type ActivityGroup = keyof typeof activityLabels;
export const groups = Object.keys(activityLabels) as ActivityGroup[];
export function activityTotals(counts: Record<string, number>) {
  const values = { finished: 0, in_progress: 0, failed: 0, other: 0, total: 0 };
  for (const [state, n] of Object.entries(counts)) {
    const key =
      state === 'finished' || state === 'failed'
        ? state
        : inProgress(state)
          ? 'in_progress'
          : 'other';
    values[key] += n;
    values.total += n;
  }
  return values;
}
