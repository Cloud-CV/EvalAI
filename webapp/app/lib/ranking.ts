type TableRow = {
  rank: number;
  team: string;
  scores: unknown[];
  submitted?: string;
  seconds?: number | null;
};
export type SortKey = 'rank' | 'team' | 'submitted' | 'seconds' | number;
export function displayValue(value: unknown): string {
  if (Array.isArray(value)) return value.map(displayValue).join(', ') || '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if ((typeof value === 'string' && value) || typeof value === 'number') return String(value);
  return '—';
}
function numeric(x: unknown) {
  if (typeof x !== 'number' && (typeof x !== 'string' || !x.trim())) return null;
  const n = Number(x);
  return Number.isFinite(n) ? n : null;
}
export function scoreText(value: unknown, error: unknown, precision: number) {
  const places = Math.min(20, Math.max(0, Math.trunc(precision)));
  const score = numeric(value),
    uncertainty = numeric(error);
  if (score === null) return typeof value === 'string' && value ? value : '—';
  return score.toFixed(places) + (uncertainty === null ? '' : ' ± ' + uncertainty.toFixed(places));
}
type RankedSplit = {
  id: number;
  is_multi_metric_leaderboard: boolean;
  show_scores_on_leaderboard: boolean;
  leaderboard_schema: { labels: string[]; default_order_by: string };
};
/** Resolve the split and metric in a leaderboard address. Either can be private or missing. */
export function chooseRanking<T extends RankedSplit>(
  splits: T[],
  id: string | undefined,
  metric: string | null | undefined,
) {
  const split = id ? splits.find((s) => String(s.id) === id) : splits[0];
  const schema = split?.leaderboard_schema;
  const order = metric || schema?.default_order_by;
  const available =
    split &&
    order &&
    Array.isArray(schema?.labels) &&
    schema.labels.includes(order) &&
    (order === schema.default_order_by ||
      (split.is_multi_metric_leaderboard && split.show_scores_on_leaderboard));
  return { split, order: available ? order : undefined };
}
export const rankingPath = (challenge: number, split: number, metric: string) =>
  'next/challenges/' + challenge + '/rankings/' + split + '/?metric=' + encodeURIComponent(metric);
export function metricLink(path: string, split: number, metric: string, featured: boolean) {
  const query = featured || metric === '.' || metric === '..' || metric.includes('/');
  return path + '/' + split + (query ? '?metric=' : '/') + encodeURIComponent(metric);
}
export function sortRanks<T extends TableRow>(items: T[], field: SortKey, descending: boolean) {
  const value = (row: T) => (typeof field === 'number' ? numeric(row.scores[field]) : row[field]);
  return [...items].sort((a, b) => {
    const av = value(a),
      bv = value(b);
    if (av == null && bv == null) return a.rank - b.rank;
    if (av == null) return 1;
    if (bv == null) return -1;
    const diff =
      typeof av === 'number' && typeof bv === 'number'
        ? av - bv
        : String(av).localeCompare(String(bv));
    return (descending ? -diff : diff) || a.rank - b.rank;
  });
}
