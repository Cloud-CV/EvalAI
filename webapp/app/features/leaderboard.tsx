import { Link, useNavigate, useParams, useSearchParams, useLocation } from 'react-router';
import { useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  ArrowDown,
  ArrowUp,
  ArrowUpDown,
  CheckCircle2,
  Columns3,
  Download,
  Link2,
  RefreshCw,
} from 'lucide-react';
import { challengePath, request } from '../lib/api';
import type { ChallengeView, Split } from '../lib/challenge';
import {
  chooseRanking,
  displayValue,
  metricLink,
  rankingPath,
  scoreText,
  sortRanks,
  type SortKey,
} from '../lib/ranking';
import { instant } from '../lib/model';
import { download, spreadsheet } from '../lib/files';
import { Content } from '../ui/content';
import { Away, Dialog, Failure, Loading, Empty } from '../ui/common';
import './leaderboard.css';

type Entry = {
  rank: number;
  team: string;
  team_url?: string;
  submission: number | null;
  submitted: string;
  seconds: number | null;
  scores: unknown[];
  errors: unknown[];
  method?: string;
  own: boolean;
  masked: boolean;
  verified: boolean;
  public: boolean;
  baseline: boolean;
  metadata: { name: string; value?: unknown; values?: unknown[] }[];
};
export type Results = {
  precision: number;
  descending: boolean;
  can_review: boolean;
  rows: Entry[];
};
function SplitControls({
  view,
  split,
  order,
  path,
}: {
  view: ChallengeView;
  split: Split;
  order: string;
  path: string;
}) {
  const nav = useNavigate();
  const labels = split.leaderboard_schema.labels;
  const phaseChoice = (id: number) => view.splits.find((s) => s.challenge_phase === id);
  return (
    <div className="between wrap">
      <h2>Leaderboard</h2>
      <div className="row wrap filters">
        <label>
          Phase
          <select
            value={split.challenge_phase}
            onChange={(e) => nav(path + '/' + phaseChoice(Number(e.target.value))?.id)}
          >
            {view.phases
              .filter((p) => phaseChoice(p.id))
              .map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
          </select>
        </label>
        <label>
          Data split
          <select value={split.id} onChange={(e) => nav(path + '/' + e.target.value)}>
            {view.splits
              .filter((s) => s.challenge_phase === split.challenge_phase)
              .map((s) => (
                <option key={s.id} value={s.id}>
                  {s.dataset_split_name}
                  {s.visibility !== 3 ? ' · Private' : ''}
                </option>
              ))}
          </select>
        </label>
        {split.is_multi_metric_leaderboard &&
          split.show_scores_on_leaderboard &&
          labels.length > 1 && (
            <label>
              Rank by
              <select
                value={order}
                onChange={(e) =>
                  nav(metricLink(path, split.id, e.target.value, !!view.role.featured))
                }
              >
                {labels.map((t) => (
                  <option key={t}>{t}</option>
                ))}
              </select>
            </label>
          )}
      </div>
    </div>
  );
}
export function Leaderboard({ view }: { view: ChallengeView }) {
  const { challenge: c, role, splits } = view;
  const { phaseSplitId, metric } = useParams();
  const [params] = useSearchParams();
  const path = challengePath(c.id, 'leaderboard', role.featured);
  const { split, order } = chooseRanking(splits, phaseSplitId, metric || params.get('metric'));
  if (!split)
    return (
      <Empty title="Leaderboard unavailable">
        <p>This split is private or unavailable.</p>
        {splits.length > 0 && (
          <Link className="btn" to={path}>
            View public results
          </Link>
        )}
      </Empty>
    );
  if (!order)
    return (
      <Empty title="Metric unavailable">
        <p>Check the available metrics for this split.</p>
        <Link className="btn" to={path + '/' + split.id}>
          Default leaderboard
        </Link>
      </Empty>
    );
  return (
    <div className="stack rankings">
      <SplitControls {...{ view, split, order, path }} />
      <Content html={c.leaderboard_description} />
      <Ranking key={split.id + '-' + order} view={view} split={split} metric={order} />
    </div>
  );
}

function Ranking({ view, split, metric }: { view: ChallengeView; split: Split; metric: string }) {
  const [include, setInclude] = useState(false);
  const path =
    rankingPath(view.challenge.id, split.id, metric) + (include ? '&include_private=1' : '');
  const records = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => request<Results>(path, 'GET', undefined, signal),
    refetchInterval: 10000,
    refetchIntervalInBackground: false,
  });
  if (records.isPending) return <Loading label="Loading rankings…" />;
  if (records.error) return <Failure error={records.error} retry={records.refetch} />;
  const meta = split.leaderboard_schema.metadata?.[metric];
  const direction = !records.data.descending ? 'Lower is better' : 'Higher is better';
  return (
    <>
      <div className="between wrap board-info">
        <div>
          <b>{split.show_leaderboard_by_latest_submission ? 'Latest' : 'Best'} per team</b>
          <p>
            {split.show_scores_on_leaderboard ? (
              <>
                {metric} · {direction}.
                {meta?.description &&
                  ' ' + meta.description.replace(/(Higher|Lower) is better\.\s*$/i, '')}
              </>
            ) : (
              'Scores are hidden by the host.'
            )}
          </p>
        </div>
        <div className="row wrap">
          {view.role.host && (
            <Link
              className="link"
              to={
                challengePath(view.challenge.id, 'manage') +
                '?panel=leaderboard&phase=' +
                split.challenge_phase +
                '&split=' +
                split.id
              }
            >
              Ranking settings
            </Link>
          )}
          {records.data.can_review && split.visibility === 3 && (
            <button
              className="btn small"
              aria-pressed={include}
              onClick={() => setInclude(!include)}
            >
              {include && <CheckCircle2 size={14} />}Include private entries
            </button>
          )}
          <button
            className="icon"
            aria-label="Refresh leaderboard"
            disabled={records.isFetching}
            onClick={() => records.refetch()}
          >
            <RefreshCw size={17} className={records.isFetching ? 'spin' : ''} />
          </button>
        </div>
      </div>
      <RankTable key={path} split={split} metric={metric} data={records.data} />
    </>
  );
}
type SortState = { key: SortKey; desc: boolean };
function SortHeader({
  field,
  label,
  sort,
  choose,
  children,
}: {
  field: SortKey;
  label: string;
  sort: SortState;
  choose: (field: SortKey) => void;
  children: ReactNode;
}) {
  const active = sort.key === field;
  const Icon = active ? (sort.desc ? ArrowDown : ArrowUp) : ArrowUpDown;
  return (
    <th scope="col" aria-sort={active ? (sort.desc ? 'descending' : 'ascending') : undefined}>
      <button aria-label={'Sort by ' + label} onClick={() => choose(field)}>
        {children}
        <Icon size={14} />
      </button>
    </th>
  );
}
function Details({ entry, close }: { entry: Entry; close: () => void }) {
  return (
    <Dialog title={'Submission details · ' + entry.team} onClose={close}>
      <div className="stack">
        {entry.method && <h3>{entry.method}</h3>}
        <p>{instant(entry.submitted)}</p>
        <dl className="facts">
          {entry.metadata.map((item, i) => (
            <div key={i}>
              <dt>{item.name}</dt>
              <dd>{displayValue(item.values ?? item.value)}</dd>
            </div>
          ))}
        </dl>
      </div>
    </Dialog>
  );
}
function RankTable({ split, metric, data }: { split: Split; metric: string; data: Results }) {
  const loc = useLocation(),
    nav = useNavigate();
  const rank = Number(loc.hash.match(/^#leaderboardrank-(\d+)$/)?.[1]);
  const [sort, setSort] = useState<SortState>({ key: 'rank', desc: false });
  const [page, go] = useState(() => Math.max(0, Math.floor(((rank || 1) - 1) / 25)));
  const [selected, select] = useState<number | null>(null),
    [q, query] = useState(''),
    [columnMenu, menu] = useState(false);
  const labels = split.show_scores_on_leaderboard ? split.leaderboard_schema.labels : [];
  const [hidden, hide] = useState<string[]>([]);
  const visible = labels
    .map((name, index) => ({ name, index }))
    .filter((t) => !hidden.includes(t.name));
  const metadata = data.rows.some((r) => r.metadata.length > 0);
  const rows = sortRanks(
    data.rows.filter((r) =>
      (r.team + ' ' + (r.method || '')).toLowerCase().includes(q.trim().toLowerCase()),
    ),
    sort.key,
    sort.desc,
  );
  const pages = Math.ceil(rows.length / 25),
    current = Math.max(0, Math.min(page, pages - 1));
  const active = selected ? data.rows.find((r) => r.submission === selected) : null;
  function choose(key: SortKey) {
    setSort({
      key,
      desc:
        key === sort.key
          ? !sort.desc
          : typeof key === 'number'
            ? !(
                split.leaderboard_schema.metadata?.[labels[key]]?.sort_ascending ?? !data.descending
              )
            : key === 'submitted',
    });
    go(0);
  }
  function score(entry: Entry, j: number) {
    return scoreText(entry.scores[j], entry.errors[j], data.precision);
  }
  function highlight(position: number) {
    nav(loc.pathname + loc.search + (position === rank ? '' : '#leaderboardrank-' + position), {
      replace: true,
      preventScrollReset: true,
    });
  }
  function exportResults() {
    const fields = [
      'Rank',
      'Team',
      'Method',
      'Team URL',
      'Visibility',
      'Verified',
      'Baseline',
      ...visible.map((t) => t.name),
      ...(split.show_execution_time ? ['Seconds'] : []),
      'Submitted (UTC)',
      ...(metadata ? ['Details'] : []),
    ];
    download(
      'evalai-' + split.id + '.csv',
      spreadsheet([
        fields,
        ...rows.map((r) => [
          r.rank,
          r.team,
          r.method,
          r.team_url,
          r.public ? 'Public' : 'Private',
          r.verified,
          r.baseline,
          ...visible.map((t) => score(r, t.index)),
          ...(split.show_execution_time ? [r.seconds] : []),
          r.submitted,
          ...(metadata ? [JSON.stringify(r.metadata)] : []),
        ]),
      ]),
    );
  }
  const header = (key: SortKey, label: string, caption: ReactNode) => (
    <SortHeader key={typeof key + key} field={key} label={label} sort={sort} choose={choose}>
      {caption}
    </SortHeader>
  );
  return (
    <>
      <div className="between wrap sub-tools">
        <input
          type="search"
          value={q}
          placeholder="Search teams"
          aria-label="Search teams"
          onChange={(e) => {
            go(0);
            query(e.target.value);
          }}
        />
        <div className="row wrap">
          {labels.length > 1 && (
            <button className="btn small" onClick={() => menu(true)}>
              <Columns3 size={16} />
              Metrics
            </button>
          )}
          <button className="btn small" disabled={!rows.length} onClick={exportResults}>
            <Download size={16} />
            CSV
          </button>
        </div>
      </div>
      {rows.length ? (
        <div className="table-wrap">
          <table className="ranking-table">
            <thead>
              <tr>
                {header('rank', 'rank', 'Rank')}
                {header('team', 'team', 'Team')}
                {visible.map(({ name, index }) =>
                  header(
                    index,
                    name,
                    <span title={split.leaderboard_schema.metadata?.[name]?.description}>
                      {name}
                    </span>,
                  ),
                )}
                {split.show_execution_time && header('seconds', 'seconds', 'Seconds')}
                {header('submitted', 'submitted date', 'Submitted')}
                {metadata && <th scope="col">Details</th>}
              </tr>
            </thead>
            <tbody>
              {rows.slice(current * 25, current * 25 + 25).map((r) => (
                <tr
                  key={r.rank}
                  id={'leaderboardrank-' + r.rank}
                  className={[r.own ? 'own' : '', rank === r.rank ? 'highlight' : ''].join(' ')}
                >
                  <td>
                    <button
                      className="rank-link"
                      aria-label={'Highlight rank ' + r.rank}
                      aria-pressed={rank === r.rank}
                      onClick={() => highlight(r.rank)}
                    >
                      {r.rank}
                      <Link2 size={14} />
                    </button>
                  </td>
                  <td>
                    <div className="row wrap">
                      {r.team_url ? <Away href={r.team_url}>{r.team}</Away> : <b>{r.team}</b>}
                      {r.own && <small>Your team</small>}
                      {r.baseline && <small className="tag">Baseline</small>}
                      {r.verified && (
                        <CheckCircle2 color="#1f7557" size={16} aria-label="Verified" />
                      )}
                      {!r.public && <small className="tag">Private</small>}
                    </div>
                    {r.method && (
                      <small title={r.method} className="method-label">
                        {r.method}
                      </small>
                    )}
                  </td>
                  {visible.map(({ name, index }) => (
                    <td
                      key={index}
                      className={'numeric' + (metric === name ? ' target-score' : '')}
                    >
                      {score(r, index)}
                    </td>
                  ))}
                  {split.show_execution_time && <td>{r.seconds ?? '—'}</td>}
                  <td>{instant(r.submitted)}</td>
                  {metadata && (
                    <td>
                      {r.metadata.length ? (
                        <button className="link" onClick={() => select(r.submission)}>
                          View details
                        </button>
                      ) : (
                        '—'
                      )}
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty title={q ? 'No matching teams' : 'No results yet'} />
      )}
      <div className="between sub-tools">
        <span>
          {rows.length} {rows.length === 1 ? 'entry' : 'entries'}
        </span>
        {pages > 1 && (
          <div className="row">
            <button className="btn small" disabled={!current} onClick={() => go(current - 1)}>
              Previous
            </button>
            <span>
              {current + 1} / {pages}
            </span>
            <button
              className="btn small"
              disabled={current + 1 >= pages}
              onClick={() => go(current + 1)}
            >
              Next
            </button>
          </div>
        )}
      </div>
      {active && <Details entry={active} close={() => select(null)} />}
      {columnMenu && (
        <Dialog title="Visible metrics" onClose={() => menu(false)}>
          <div className="stack">
            {labels.map((name) => (
              <label key={name} className="row">
                <input
                  type="checkbox"
                  checked={!hidden.includes(name)}
                  onChange={(e) =>
                    hide(e.target.checked ? hidden.filter((m) => m !== name) : [...hidden, name])
                  }
                />
                {name}
              </label>
            ))}
            <div className="actions">
              <button className="btn" onClick={() => hide([])}>
                Show all
              </button>
              <button className="btn primary" onClick={() => menu(false)}>
                Done
              </button>
            </div>
          </div>
        </Dialog>
      )}
    </>
  );
}
