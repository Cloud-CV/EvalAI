import { Heading, PageMeta } from '../ui/heading';
import { Link, type LoaderFunctionArgs, useLoaderData, useSearchParams } from 'react-router';
import { ArrowRight, LayoutGrid, List, SlidersHorizontal } from 'lucide-react';
import { useState } from 'react';
import { allPages, catalogPath, useList, useSession } from '../lib/api';
import { prefetch } from '../lib/visitor.server';
import { type ChallengeSummary, domainLabel } from '../lib/model';
import { catalogPage, pageLinks, periods } from '../lib/discovery';
import { type Index, useIndex } from '../features/saved';
import { ChallengeCard } from '../ui/cards';
import { Workspace } from '../ui/shell';
import { catalogEndpoint } from '../ui/search';
import { Failure, Loading, Empty } from '../ui/common';

type Row = ChallengeSummary & Partial<Index[number]>;
export const handle = { public: true };
export const loader = ({ context, request }: LoaderFunctionArgs) =>
  prefetch(context, async (read) => {
    const [rows, counts] = await Promise.all([
      allPages<ChallengeSummary>(catalogEndpoint, undefined, read),
      read<Index>('next/index/'),
    ]);
    const params = new URL(request.url).searchParams;
    // Send this page's cards only. The browser loads the full list for search and filters.
    const page = catalogPage(
      rows.map((c) => ({ ...c, ...counts[c.id] })),
      params,
    );
    return { search: params.toString(), page };
  });
export const clientLoader = () => null;
export default function Catalog() {
  const served = useLoaderData<{
    search: string;
    page: ReturnType<typeof catalogPage<Row>>;
  } | null>();
  const listing = useList<ChallengeSummary>(catalogEndpoint);
  const { data: user } = useSession(),
    [params, set] = useSearchParams(),
    [filters, toggle] = useState(false);
  const index = useIndex();
  const all = (listing.data ?? []).map((c) => ({ ...c, ...index.data?.[c.id] }));
  const page =
    listing.data && index.data
      ? catalogPage(all, params)
      : served?.search === params.toString()
        ? served.page
        : null;
  const pagePath = (n: number) => {
    const q = new URLSearchParams(params);
    if (n > 1) q.set('page', String(n));
    else q.delete('page');
    return catalogPath + (q.size ? '?' + q : '');
  };
  const change = (k: string, v: string) => {
    const q = new URLSearchParams(params);
    if (v) q.set(k, v);
    else q.delete(k);
    if (k !== 'page') q.delete('page');
    set(q);
  };
  const list = params.get('layout') === 'list';
  const options = {
    domain: new Map(all.map((c) => [c.domain ?? '', domainLabel(c)])),
    host: new Map(all.map((c) => [c.creator.team_name, c.creator.team_name])),
    tag: new Map(all.flatMap((c) => (c.list_tags ?? []).map((t) => [t, t] as const))),
  };
  return (
    <Workspace>
      <PageMeta
        title="AI challenges"
        description="Browse ongoing, upcoming and past AI challenges in computer vision, language, audio and more. Compare results on public leaderboards."
        path={catalogPath + (page && page.current > 1 ? '?page=' + page.current : '')}
      />
      <div className="between wrap">
        <Heading title={'Challenges' + (page && page.current > 1 ? ' – Page ' + page.current : '')}>
          Challenges
        </Heading>
        {user && (
          <Link to="/web/hosted-challenges">
            My hosted challenges <ArrowRight size={17} />
          </Link>
        )}
      </div>
      <p className="subtitle">Find a benchmark by title, organizer, domain or tag.</p>
      <div className="tabs toolbar">
        <div className="tab-list">
          {Object.entries(periods)
            .filter(([k]) => k !== 'future' || page?.upcoming || params.get('period') === 'future')
            .map(([key, label]) => (
              <button
                key={key}
                aria-pressed={(params.get('period') || 'all') === key}
                onClick={() => change('period', key === 'all' ? '' : key)}
              >
                {label}
                <small>{page?.totals[key as keyof typeof periods] ?? 0}</small>
              </button>
            ))}
        </div>
        <div className="row">
          <button
            type="button"
            className="btn small"
            onClick={() => toggle(!filters)}
            aria-expanded={filters}
          >
            <SlidersHorizontal size={17} />
            Filters
          </button>
          <div className="switch">
            <button aria-label="Grid" aria-pressed={!list} onClick={() => change('layout', '')}>
              <LayoutGrid size={18} />
            </button>
            <button aria-label="List" aria-pressed={list} onClick={() => change('layout', 'list')}>
              <List size={18} />
            </button>
          </div>
        </div>
      </div>
      {filters && (
        <div className="filter-box">
          {Object.entries(options).map(([key, values]) => (
            <label key={key}>
              {key === 'host' ? 'Organizer' : key === 'domain' ? 'Domain' : 'Tag'}
              <select value={params.get(key) || ''} onChange={(e) => change(key, e.target.value)}>
                <option value="">Any</option>
                {Array.from(values).map(([v, label]) =>
                  v ? (
                    <option value={v} key={v}>
                      {label}
                    </option>
                  ) : null,
                )}
              </select>
            </label>
          ))}
          {['from', 'until'].map((k) => (
            <label key={k}>
              {k === 'from' ? 'Active from' : 'Until'}
              <input
                type="date"
                value={params.get(k) || ''}
                onChange={(e) => change(k, e.target.value)}
              />
            </label>
          ))}
          <button className="link" onClick={() => set({})}>
            Clear all
          </button>
        </div>
      )}
      <div className="count between wrap">
        <div className="row wrap">
          {user && (
            <div className="switch">
              {(
                [
                  ['', 'All challenges'],
                  ['joined', 'Joined'],
                  ['starred', 'Starred'],
                ] as const
              ).map(([value, label]) => (
                <button
                  key={value}
                  aria-pressed={(params.get('collection') || '') === value}
                  onClick={() => change('collection', value)}
                >
                  {label}
                </button>
              ))}
            </div>
          )}
          <b aria-live="polite">
            {page?.count ?? 0} challenge{page?.count === 1 ? '' : 's'}
            {params.get('q') ? ' for “' + params.get('q') + '”' : ''}
          </b>
        </div>
        <label>
          Sort by{' '}
          <select
            aria-label="Sort by"
            value={params.get('sort') || ''}
            onChange={(e) => change('sort', e.target.value)}
          >
            <option value="">Recommended</option>
            <option value="deadline">Deadline</option>
            <option value="teams">Most teams</option>
            <option value="name">Title</option>
            <option value="new">Newest</option>
          </select>
        </label>
      </div>
      {!page ? (
        listing.error || index.error ? (
          <Failure
            error={listing.error || index.error}
            retry={() => {
              listing.refetch();
              index.refetch();
            }}
          />
        ) : (
          <Loading />
        )
      ) : page.count ? (
        <div className={list ? 'card-list' : 'card-grid'}>
          {page.items.map((c) => (
            <ChallengeCard data={c} team={params.get('team')} key={c.id} />
          ))}
        </div>
      ) : (
        <Empty title="No matching challenges">
          <button className="btn" onClick={() => set({})}>
            Clear filters
          </button>
        </Empty>
      )}
      {page && page.total > 1 && (
        <nav className="actions" aria-label="Challenge pages">
          {page.current > 1 && (
            <Link className="btn small" to={pagePath(page.current - 1)}>
              Previous
            </Link>
          )}
          {pageLinks(page.current, page.total).map((n, i) =>
            n === null ? (
              <span key={'gap' + i}>…</span>
            ) : (
              <Link
                key={n}
                className={n === page.current ? 'btn small primary' : 'btn small'}
                aria-label={'Page ' + n}
                aria-current={n === page.current ? 'page' : undefined}
                to={pagePath(n)}
              >
                {n}
              </Link>
            ),
          )}
          {page.current < page.total && (
            <Link className="btn small" to={pagePath(page.current + 1)}>
              Next
            </Link>
          )}
        </nav>
      )}
    </Workspace>
  );
}
