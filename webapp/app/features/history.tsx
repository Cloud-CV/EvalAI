import { useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { useQuery, useMutation } from '@tanstack/react-query';
import {
  ArrowRight,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Download,
  Ellipsis,
  Plus,
  RefreshCw,
} from 'lucide-react';
import { allPages, challengePath, request, useResource } from '../lib/api';
import { phaseQuery, refresh, type Phase, type ChallengeView } from '../lib/challenge';
import { scoreText } from '../lib/ranking';
import { instant } from '../lib/model';
import { download, spreadsheet } from '../lib/files';
import {
  challengeApiPath,
  teamName,
  inProgress,
  refreshPeriod,
  displayed,
  evaluated,
  methodFields,
  getFile,
  fileTypes,
  type FileKind,
  type Entry,
  type Registration,
} from '../lib/entries';
import { Dialog, Empty, Failure, Loading, Away } from '../ui/common';
import { MethodFields, usePhase } from './entry-fields';
import './entries.css';

type HistoryProps = { view: ChallengeView; all: boolean };
type DetailProps = HistoryProps & {
  phase: Phase;
  entry: Entry;
  previous?: number;
  onClose: () => void;
};
type Page = { results: Entry[]; count: number; next: string | null; previous: string | null };
const finished = (entry: Entry) => evaluated(entry.status);
function State({ value }: { value: string }) {
  return (
    <span
      className={
        'job-tag ' + (evaluated(value) ? 'positive' : value === 'failed' ? 'negative' : '')
      }
    >
      {value.replaceAll('_', ' ')}
    </span>
  );
}
export function History({ view, all }: HistoryProps) {
  const { phase, chooser } = usePhase(view, 'history');
  const id = view.challenge.id;
  return (
    <div className="stack">
      <div className="between wrap">
        <div>
          <h2>{all ? 'All submissions' : 'My submissions'}</h2>
          <p>
            {all ? 'Host view' : view.team?.team_name} · {phase?.name}
          </p>
        </div>
        {phase && (
          <div className="row filters wrap">
            {chooser}
            {!all && (
              <Link
                to={challengePath(id, 'submission') + phaseQuery(phase.id)}
                className="btn small primary"
              >
                <Plus size={16} />
                New submission
              </Link>
            )}
          </div>
        )}
      </div>
      {phase ? (
        <HistoryTable view={view} all={all} phase={phase} key={[id, phase.id, all].join('-')} />
      ) : (
        <Empty title="No phases available" />
      )}
    </div>
  );
}

const statuses = [
  'in_progress',
  'other',
  'submitted',
  'submitting',
  'queued',
  'running',
  'finished',
  'partially_evaluated',
  'failed',
  'resuming',
  'cancelled',
  'archived',
];
function HistoryTable({ view, phase, all }: HistoryProps & { phase: Phase }) {
  const id = view.challenge.id;
  const [query, setQuery] = useSearchParams();
  const team = all ? (query.get('filterTeam') ?? '') : '';
  const method = query.get('method') ?? '';
  const entry = query.get('entry') ?? '';
  const status = query.get('status') ?? '';
  const [page, turn] = useState(1),
    [selection, select] = useState<number>(),
    [exporting, showExport] = useState(false);
  function apply(name?: string, value?: string) {
    const next = new URLSearchParams(query);
    if (!name) {
      for (const field of ['method', 'filterTeam', 'entry', 'status']) next.delete(field);
    } else if (value) next.set(name, value);
    else next.delete(name);
    turn(1);
    select(undefined);
    setQuery(next, { replace: true, preventScrollReset: true });
  }
  const filters = new URLSearchParams({ scope: all ? 'all' : 'mine' });
  for (const [k, v] of Object.entries({ method, team, entry, status }))
    if (v.trim()) filters.set(k, v.trim());
  const filtered = filters.size > 1;
  const base = challengeApiPath(id) + 'phases/' + phase.id + '/history/?' + filters;
  const resource = base + '&page=' + page;
  const list = useQuery({
    queryKey: ['history', resource],
    queryFn: ({ signal }) => request<Page>(resource, 'GET', undefined, signal),
    refetchInterval: (query) => refreshPeriod(query.state.data?.results),
    refetchIntervalInBackground: false,
  });
  const current = useResource<Registration>(challengeApiPath(id) + 'participation/', !all);
  const rows = list.data?.results ?? [],
    picked = rows.find((r) => r.id === selection);
  const available = list.data?.count ?? 0;
  const previous =
    !all && picked && phase.is_restricted_to_select_one_submission
      ? current.data?.public[phase.id]
      : undefined;
  const showMethod = displayed(phase, 'method_name');
  return (
    <>
      <div className="between wrap">
        <div className="history-filters">
          {all && (
            <input
              placeholder="Filter by team"
              aria-label="Filter by team"
              type="search"
              maxLength={200}
              value={team}
              onChange={(e) => apply('filterTeam', e.target.value)}
            />
          )}
          {showMethod && (
            <input
              placeholder="Filter by method"
              aria-label="Filter by method"
              type="search"
              maxLength={200}
              value={method}
              onChange={(e) => apply('method', e.target.value)}
            />
          )}
          <input
            placeholder="Submission ID"
            aria-label="Submission ID"
            type="search"
            inputMode="numeric"
            maxLength={10}
            value={entry}
            onChange={(e) => apply('entry', e.target.value.replace(/\D/g, ''))}
          />
          <select
            value={status}
            aria-label="Filter by status"
            onChange={(e) => apply('status', e.target.value)}
          >
            <option value="">All statuses</option>
            {statuses.map((s) => (
              <option key={s} value={s}>
                {s[0].toUpperCase() + s.slice(1).replaceAll('_', ' ')}
              </option>
            ))}
          </select>
        </div>
        <div className="row">
          {filtered && (
            <button className="link" onClick={() => apply()}>
              Clear filters
            </button>
          )}
          <button
            className="icon frame"
            aria-label="Refresh submissions"
            disabled={list.isFetching}
            onClick={() => list.refetch()}
          >
            <RefreshCw size={16} />
          </button>
          <button className="btn small" disabled={!available} onClick={() => showExport(true)}>
            <Download size={16} />
            Export
          </button>
        </div>
      </div>
      {list.error ? (
        <Failure error={list.error} retry={list.refetch} />
      ) : list.isPending ? (
        <Loading />
      ) : !rows.length ? (
        <Empty title={filtered ? 'No matching submissions' : 'No submissions yet'}>
          {!all && !filtered && (
            <Link to={challengePath(id, 'submission') + phaseQuery(phase.id)} className="btn">
              Submit results
            </Link>
          )}
        </Empty>
      ) : (
        <>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>ID</th>
                  {all && <th>Team</th>}
                  {showMethod && <th>Method</th>}
                  <th>Status</th>
                  <th>Runtime</th>
                  <th>Submitted</th>
                  <th>Visibility</th>
                  <th aria-label="Details" />
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.id}>
                    <td>
                      <button className="link" onClick={() => select(r.id)}>
                        #{r.id}
                      </button>
                    </td>
                    {all && <td>{teamName(r)}</td>}
                    {showMethod && (
                      <td className="entry-title">
                        {r.method_name || '—'}{' '}
                        {r.is_verified_by_host && <CheckCircle2 size={14} aria-label="Verified" />}
                        {r.is_baseline && ' · Baseline'}
                      </td>
                    )}
                    <td>
                      <State value={r.status} />
                      {r.is_flagged && ' · Flagged'}
                    </td>
                    <td>
                      {typeof r.execution_time !== 'number'
                        ? '—'
                        : Number(r.execution_time.toFixed(2)) + ' s'}
                    </td>
                    <td>{instant(r.rerun_resumed_at || r.submitted_at)}</td>
                    <td>
                      <span className="tag">{r.is_public ? 'Public' : 'Private'}</span>
                    </td>
                    <td>
                      <button
                        className="icon"
                        aria-label={'Inspect #' + r.id}
                        onClick={() => select(r.id)}
                      >
                        <Ellipsis size={18} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="between wrap small-text">
            <span>
              {available} {available === 1 ? 'submission' : 'submissions'} · Page {page}
            </span>
            <div className="row">
              <button
                className="icon frame"
                disabled={!list.data.previous}
                aria-label="Previous page"
                onClick={() => turn(page - 1)}
              >
                <ChevronLeft size={17} />
              </button>
              <button
                className="icon frame"
                disabled={!list.data.next}
                aria-label="Next page"
                onClick={() => turn(page + 1)}
              >
                <ChevronRight size={17} />
              </button>
            </div>
          </div>
          {!all && (
            <div className="two entry-links">
              <article className="panel">
                <h3>Submission details</h3>
                <p>Review scores, files, logs and the method used for a run.</p>
                <button className="link row" onClick={() => select(rows[0].id)}>
                  Open latest submission <ArrowRight size={15} />
                </button>
              </article>
              <article className="panel">
                <h3>Leaderboard visibility</h3>
                <p>
                  {phase.leaderboard_public
                    ? 'Change visibility from a finished submission’s details.'
                    : 'The organizer controls this phase’s visibility.'}
                </p>
                <Link to={challengePath(id, 'leaderboard')}>
                  View rankings <ArrowRight size={15} />
                </Link>
              </article>
            </div>
          )}
        </>
      )}
      {picked && (
        <EntryDetails
          key={picked.id}
          view={view}
          phase={phase}
          all={all}
          entry={picked}
          previous={previous}
          onClose={() => select(undefined)}
        />
      )}
      {exporting && (
        <ExportHistory
          view={view}
          all={all}
          phase={phase}
          path={base}
          close={() => showExport(false)}
        />
      )}
    </>
  );
}

const fileKeys = Object.keys(fileTypes) as FileKind[];
const actions = {
  cancel: 'Cancel submission',
  rerun: 'Rerun submission',
  resume: 'Resume submission',
  public: 'Make public',
  private: 'Make private',
  baseline: 'Mark as baseline',
  remove: 'Remove baseline',
  flag: 'Flag submission',
  unflag: 'Remove flag',
  verify: 'Verify submission',
  unverify: 'Remove verification',
} as const;
type Action = keyof typeof actions;
function EntryDetails({ entry: r, view, phase, all, previous, onClose }: DetailProps) {
  const [mode, show] = useState<'read' | 'edit' | Action>('read');
  const c = view.challenge,
    path = challengeApiPath(c.id) + 'entries/' + r.id + '/';
  const files = useMutation({ mutationFn: (kind: FileKind) => getFile(c.id, r.id, kind) });
  const save = useMutation({
    mutationFn: (form?: FormData) => {
      switch (mode) {
        case 'edit':
          return request(path, 'PATCH', methodFields(form!, phase));
        case 'public':
        case 'private':
          return request(path, 'PATCH', { is_public: mode === 'public', replace: previous });
        case 'baseline':
        case 'remove':
          return request(path, 'PATCH', { is_baseline: mode === 'baseline' });
        case 'flag':
        case 'unflag':
          return request(path, 'PATCH', { is_flagged: mode === 'flag' });
        case 'verify':
        case 'unverify':
          return request(path, 'PATCH', { is_verified_by_host: mode === 'verify' });
        case 'cancel':
          return request(path, 'PATCH', { status: 'cancelled' });
        case 'rerun':
        case 'resume':
          return request(path + mode + '/', 'POST');
        default:
          throw new Error('Choose a submission action.');
      }
    },
    onSuccess: async () => {
      await refresh();
      onClose();
    },
  });
  const previousSelected = previous && previous !== r.id;
  const confirm = mode !== 'read' && mode !== 'edit';
  const visibleFiles = fileKeys.filter(
    (key) =>
      r[key] &&
      (view.role.host ||
        (!['environment_log_file', 'submission_metadata_file'].includes(key) &&
          (!phase.disable_logs || !['stdout_file', 'stderr_file'].includes(key)))),
  );
  const allowed: Action[] = [];
  if (c.is_active) {
    if (!all && finished(r) && phase.leaderboard_public)
      allowed.push(r.is_public ? 'private' : 'public');
    if (all && view.role.host && finished(r)) allowed.push(r.is_flagged ? 'unflag' : 'flag');
    if (finished(r) && view.role.host)
      allowed.push(
        all
          ? r.is_verified_by_host
            ? 'unverify'
            : 'verify'
          : r.is_baseline
            ? 'remove'
            : 'baseline',
      );
    if (
      inProgress(r.status) &&
      (!all || c.allow_host_cancel_submissions) &&
      (r.status === 'submitted' || c.allow_cancel_running_submissions)
    )
      allowed.push('cancel');
    if (
      (view.role.host || c.allow_participants_resubmissions) &&
      !inProgress(r.status) &&
      r.status !== 'archived'
    ) {
      allowed.push('rerun');
      if (r.status === 'failed' && c.remote_evaluation && c.allow_resuming_submissions)
        allowed.push('resume');
    }
  }
  const back = () => {
    save.reset();
    show('read');
  };
  return (
    <Dialog
      title={
        mode === 'edit'
          ? 'Edit submission details'
          : confirm
            ? actions[mode]
            : 'Submission #' + r.id
      }
      onClose={() => {
        if (!save.isPending) onClose();
      }}
      wide
    >
      {mode === 'read' ? (
        <>
          <div className="between wrap">
            <strong>{teamName(r)}</strong>
            <State value={r.status} />
          </div>
          <dl className="facts">
            <div>
              <dt>Submitted</dt>
              <dd>{instant(r.submitted_at)}</dd>
            </div>
            <div>
              <dt>Visibility</dt>
              <dd>{r.is_public ? 'Public' : 'Private'}</dd>
            </div>
            {r.rerun_resumed_at && (
              <div>
                <dt>Restarted</dt>
                <dd>{instant(r.rerun_resumed_at)}</dd>
              </div>
            )}
            {displayed(phase, 'method_name') && (
              <div>
                <dt>Method</dt>
                <dd>{r.method_name || '—'}</dd>
              </div>
            )}
            {displayed(phase, 'method_description') && r.method_description && (
              <div>
                <dt>Description</dt>
                <dd>{r.method_description}</dd>
              </div>
            )}
            {displayed(phase, 'project_url') && r.project_url && (
              <div>
                <dt>Project</dt>
                <dd>
                  <Away href={r.project_url}>Project link</Away>
                </dd>
              </div>
            )}
            {displayed(phase, 'publication_url') && r.publication_url && (
              <div>
                <dt>Paper</dt>
                <dd>
                  <Away href={r.publication_url}>Publication</Away>
                </dd>
              </div>
            )}
            {Array.isArray(r.submission_metadata) &&
              r.submission_metadata.map((v, i) => (
                <div key={i}>
                  <dt>{v.name}</dt>
                  <dd>{v.values?.join(', ') || String(v.value ?? '—')}</dd>
                </div>
              ))}
          </dl>
          {r.scores.length > 0 && (
            <section className="stack submission-scores">
              <h3>Scores</h3>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>Data split</th>
                      <th>Metric</th>
                      <th>Value</th>
                    </tr>
                  </thead>
                  <tbody>
                    {r.scores.map((s) => (
                      <tr key={s.split_id + '-' + s.metric}>
                        <td>{s.split}</td>
                        <td>{s.metric}</td>
                        <td>{scoreText(s.value, s.error, s.precision)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}
          {visibleFiles.length > 0 && (
            <div className="actions">
              {visibleFiles.map((kind) => (
                <button
                  className="btn small"
                  key={kind}
                  disabled={files.isPending}
                  onClick={() => files.mutate(kind)}
                >
                  <Download size={14} />
                  {fileTypes[kind]}
                </button>
              ))}
            </div>
          )}
          {files.error && <Failure error={files.error} />}
          <div className="actions">
            {c.is_active && !all && (
              <button className="btn primary small" onClick={() => show('edit')}>
                Edit details
              </button>
            )}
            {allowed.map((key) => (
              <button
                key={key}
                className={'btn small ' + (key === 'cancel' ? 'danger' : '')}
                onClick={() => show(key)}
              >
                {actions[key]}
              </button>
            ))}
          </div>
        </>
      ) : (
        <form
          className="stack"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate(new FormData(e.currentTarget));
          }}
        >
          {mode === 'edit' ? (
            <MethodFields phase={phase} entry={r} />
          ) : (
            <p>
              {actions[mode]} for #{r.id} in {phase.name}?
              {mode === 'public' && previousSelected
                ? ' This will replace #' + previous + ' as your team’s public entry.'
                : ''}
              {mode === 'public' &&
              !previousSelected &&
              phase.is_restricted_to_select_one_submission
                ? ' Only one entry can be public.'
                : ''}
              {mode === 'rerun'
                ? ' The previous run will be cancelled and a new evaluation will be queued.'
                : ''}
              {mode === 'flag' &&
                ' This excludes the result from rankings until the flag is removed.'}
              {mode === 'unflag' && ' The result can appear in rankings again if it is eligible.'}
              {mode === 'cancel' ? ' Stopping this job is permanent.' : ''}
            </p>
          )}
          {save.error && <Failure error={save.error} />}
          <div className="actions">
            <button type="button" className="btn" disabled={save.isPending} onClick={back}>
              {mode === 'cancel' ? 'Keep running' : 'Cancel'}
            </button>
            <button
              className={'btn primary ' + (mode === 'cancel' ? 'danger' : '')}
              disabled={save.isPending}
            >
              {confirm ? actions[mode] : 'Save changes'}
            </button>
          </div>
        </form>
      )}
    </Dialog>
  );
}

const columns = {
  id: 'ID',
  participant_team: 'Team',
  participant_team_members: 'Members',
  participant_team_members_email_ids: 'Member emails',
  participant_team_members_affiliations: 'Affiliations',
  challenge_phase: 'Phase',
  status: 'Status',
  created_by: 'Created by',
  execution_time: 'Execution time',
  submission_number: 'Submission number',
  submitted_at: 'Submitted at',
  method_name: 'Method',
  method_description: 'Description',
  publication_url: 'Paper',
  project_url: 'Project',
  submission_metadata: 'Metadata',
  is_public: 'Public',
  is_verified_by_host: 'Verified',
  scores: 'Scores',
  is_flagged: 'Flagged',
  ...fileTypes,
};
type Column = keyof typeof columns;
function ExportHistory({
  view,
  all,
  phase,
  path,
  close,
}: HistoryProps & { phase: Phase; path: string; close: () => void }) {
  const keys = (Object.keys(columns) as Column[]).filter(
    (k) =>
      all ||
      (!k.startsWith('participant_team_members') &&
        !['submission_number', 'environment_log_file', 'submission_metadata_file'].includes(k)),
  );
  const [selection, setSelection] = useState<Column[]>(
    keys.filter((k) => !k.startsWith('participant_team_members')),
  );
  const [format, setFormat] = useState('csv');
  const csv = useMutation({
    mutationFn: async () => {
      const rows = await allPages<Entry>(path),
        c = view.challenge;
      const value = (r: Entry, k: Column) => {
        if (k === 'participant_team') return teamName(r);
        if (k === 'challenge_phase') return phase.name;
        const v = r[k as keyof Entry];
        if (k in fileTypes && v)
          return (
            window.location.origin +
            '/web/submission-files?challenge=' +
            c.id +
            '&submission=' +
            r.id +
            '&file=' +
            k
          );
        return format === 'csv' && v && typeof v === 'object' ? JSON.stringify(v) : (v ?? null);
      };
      download(
        'submissions-' + c.id + '-' + phase.id + '.' + format,
        format === 'json'
          ? new Blob(
              [
                JSON.stringify(
                  rows.map((r) => Object.fromEntries(selection.map((k) => [k, value(r, k)]))),
                  null,
                  2,
                ),
              ],
              { type: 'application/json' },
            )
          : spreadsheet([
              selection.map((k) => columns[k]),
              ...rows.map((r) => selection.map((k) => value(r, k))),
            ]),
      );
    },
    onSuccess: close,
  });
  return (
    <Dialog wide title="Export submissions" onClose={close}>
      <p>Export all matching {phase.name} entries. File links require sign-in.</p>
      <label>
        Format
        <select
          aria-label="Format"
          value={format}
          onChange={(e) => setFormat(e.target.value)}
          disabled={csv.isPending}
        >
          <option value="csv">CSV</option>
          <option value="json">JSON</option>
        </select>
      </label>
      <div className="two">
        {keys.map((k) => (
          <label key={k}>
            <input
              type="checkbox"
              checked={selection.includes(k)}
              onChange={(e) =>
                setSelection(
                  e.target.checked ? [...selection, k] : selection.filter((key) => key !== k),
                )
              }
            />
            {columns[k]}
          </label>
        ))}
      </div>
      {csv.error && <Failure error={csv.error} />}
      <div className="actions">
        <button
          className="btn"
          onClick={() => setSelection(selection.length === keys.length ? [] : keys)}
        >
          {selection.length === keys.length ? 'Clear all' : 'Select all'}
        </button>
        <button
          className="btn primary"
          disabled={!selection.length || csv.isPending}
          onClick={() => csv.mutate()}
        >
          Download {format.toUpperCase()}
        </button>
      </div>
    </Dialog>
  );
}
