export const periods = {
  all: 'All',
  present: 'Ongoing',
  future: 'Upcoming',
  past: 'Past',
} as const;
type Searchable = {
  id: number;
  title: string;
  creator: { team_name: string };
  domain: string | null;
  domain_name: string | null;
  list_tags: string[] | null;
  start_date: string;
  end_date: string;
  short_description?: string | null;
  team_count?: number;
  joined?: boolean;
  starred?: boolean;
};
export function period(c: Pick<Searchable, 'start_date' | 'end_date'>, now = Date.now()) {
  if (Date.parse(c.start_date) > now) return 'future';
  if (Date.parse(c.end_date) < now) return 'past';
  return 'present';
}
export function findChallenges<T extends Searchable>(
  all: T[],
  params: URLSearchParams,
  now = Date.now(),
) {
  const terms = (params.get('q') || '').trim().toLowerCase().split(/\s+/);
  const when = params.get('period'),
    domain = params.get('domain'),
    tag = params.get('tag'),
    host = params.get('host');
  const from = params.get('from'),
    until = params.get('until');
  const rank = { present: 0, future: 1, past: 2 };
  return all
    .filter((c) => {
      if (when && when !== 'all' && period(c, now) !== when) return false;
      if (
        (params.get('collection') === 'joined' && !c.joined) ||
        (params.get('collection') === 'starred' && !c.starred)
      )
        return false;
      if (domain && c.domain !== domain) return false;
      if (tag && !c.list_tags?.includes(tag)) return false;
      if (host && c.creator.team_name !== host) return false;
      if ((from && c.end_date.slice(0, 10) < from) || (until && c.start_date.slice(0, 10) > until))
        return false;
      const text = [
        c.title,
        c.creator.team_name,
        c.domain_name,
        c.domain,
        c.short_description,
        ...(c.list_tags ?? []),
      ]
        .join(' ')
        .toLowerCase();
      return terms.every((term) => text.includes(term));
    })
    .sort((a, b) => {
      switch (params.get('sort')) {
        case 'name':
          return a.title.localeCompare(b.title);
        case 'deadline':
          return Date.parse(a.end_date) - Date.parse(b.end_date);
        case 'new':
          return b.id - a.id;
        case 'teams':
          return (b.team_count ?? 0) - (a.team_count ?? 0);
        default:
          return rank[period(a, now)] - rank[period(b, now)] || b.id - a.id;
      }
    });
}
/** One page of the catalog, computed the same way on the server and in the browser. */
export function catalogPage<T extends Searchable>(all: T[], params: URLSearchParams) {
  const shown = findChallenges(all, params);
  const totals = {} as Record<keyof typeof periods, number>;
  for (const key of Object.keys(periods) as (keyof typeof periods)[]) {
    const query = new URLSearchParams(params);
    query.set('period', key);
    totals[key] = findChallenges(all, query).length;
  }
  return {
    ...listPage(shown, params.get('page'), 12),
    count: shown.length,
    totals,
    upcoming: all.some((c) => period(c) === 'future'),
  };
}
/** Page numbers to link to. A null marks a gap. */
export function pageLinks(current: number, total: number) {
  const near = [1, current - 1, current, current + 1, total].filter((n) => n >= 1 && n <= total);
  return [...new Set(near)].flatMap((n, i, all) => (i && n - all[i - 1] > 1 ? [null, n] : [n]));
}
export function listPage<T>(results: T[], value: string | null, size: number) {
  const total = Math.ceil(results.length / size);
  const page = Number(value);
  const current = Math.max(1, Math.min(total, Number.isSafeInteger(page) ? page : 1));
  return { total, current, items: results.slice((current - 1) * size, current * size) };
}
