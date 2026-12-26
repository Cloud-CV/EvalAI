import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { ArrowLeft, Download } from 'lucide-react';
import { request } from '../../lib/api';
import { refresh } from '../../lib/challenge';
import { download } from '../../lib/files';
import { Dialog, Failure, Loading } from '../../ui/common';
import { Block } from './sections';

export const runLabels = {
  failed: 'Phase retry',
  finished: 'Score replacement',
  final: 'Final evaluation',
  rehearsal: 'Launch rehearsal',
};
export type Run = {
  id: number;
  kind: keyof typeof runLabels;
  phase: string;
  target: string;
  decision: string;
  evaluator: string;
  created: string;
  decided: string | null;
  total: number;
  pending: number;
  ready: number;
  failed: number;
  cancelled: number;
  comparison?: {
    expected: number;
    actual: number | null;
    tolerance: number;
    difference: number | null;
    passed: boolean;
  };
};
type Evidence = Run & {
  options: { predictions?: string };
  configuration: { public_submissions: boolean };
  results: {
    submission: number | null;
    state: string;
    result: number | null;
    detail: string;
    released_entry: number | null;
  }[];
};
export function runState(run: Run) {
  if (run.decision) return run.decision[0].toUpperCase() + run.decision.slice(1);
  return run.pending ? 'Scoring' : 'Ready for review';
}
export function Report({ path, id, close }: { path: string; id: number; close: () => void }) {
  const [decision, review] = useState<'discard' | 'release'>();
  const url = path + id + '/';
  const result = useQuery({
    queryKey: [path, id],
    queryFn: ({ signal }) => request<Evidence>(url, 'GET', undefined, signal),
    refetchInterval: (q) => (q.state.data?.pending ? 1500 : false),
  });
  const action = useMutation({
    mutationFn: () => request(url, 'POST', { action: decision }),
    onSuccess: async () => {
      review(undefined);
      await refresh();
    },
  });
  if (result.isPending) return <Loading label="Loading evaluation run…" />;
  if (result.error) return <Failure error={result.error} retry={result.refetch} />;
  const run = result.data,
    compare = run.comparison;
  const format = () =>
    download(
      'evalai-run-' + id + '.json',
      new Blob([JSON.stringify(run, null, 2)], { type: 'application/json' }),
    );
  return (
    <Block title={runLabels[run.kind] + ' · #' + run.id}>
      <div className="stack">
        <div className="between wrap">
          <button className="link" onClick={close}>
            <ArrowLeft size={16} />
            New run
          </button>
          <span className="tag">{runState(run)}</span>
        </div>
        <div>
          <h3>
            {run.phase}
            {run.phase === run.target ? '' : ' → ' + run.target}
          </h3>
          <small>Evaluator · {run.evaluator}</small>
        </div>
        <progress
          className="run-progress"
          aria-label="Scoring progress"
          max={run.total}
          value={run.ready + run.failed + run.cancelled}
        />
        <p role="status">
          {run.ready} ready · {run.failed} failed · {run.pending} pending
          {run.cancelled > 0 && ' · ' + run.cancelled + ' cancelled'}
        </p>
        {compare && run.decision === 'completed' && (
          <>
            <h3>{compare.passed ? 'Reference passed' : 'Reference check failed'}</h3>
            <div className="run-grid">
              <div>
                Expected · {compare.expected} ± {compare.tolerance}
              </div>
              <div>Actual · {compare.actual ?? 'No score'}</div>
            </div>
            <p>Absolute difference · {compare.difference ?? 'Unavailable'}</p>
            <details>
              <summary>Reference predictions</summary>
              <pre className="run-input">{run.options.predictions}</pre>
            </details>
          </>
        )}
        {run.kind !== 'rehearsal' && !run.decision && (
          <p>
            These scores are for host review. The current leaderboard is unchanged. Only successful
            results will be applied.
          </p>
        )}
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Submission</th>
                <th>Status</th>
                <th>Score</th>
                <th>Details</th>
              </tr>
            </thead>
            <tbody>
              {run.results.map((r, i) => (
                <tr key={i}>
                  <td>{r.submission ? '#' + r.submission : 'Reference'}</td>
                  <td>{r.state}</td>
                  <td>{r.result ?? '—'}</td>
                  <td className="run-detail">
                    {r.detail || (r.released_entry ? 'Saved to #' + r.released_entry : '—')}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="row wrap">
          <button className="btn small" disabled={!!run.pending} onClick={format}>
            <Download size={16} />
            Download report
          </button>
          {!run.decision && (
            <>
              <button
                className="btn small"
                onClick={() => {
                  action.reset();
                  review('discard');
                }}
              >
                Discard run
              </button>
              {run.kind !== 'rehearsal' && (
                <button
                  className="btn primary small"
                  disabled={!!run.pending || !run.ready}
                  onClick={() => {
                    action.reset();
                    review('release');
                  }}
                >
                  Release results
                </button>
              )}
            </>
          )}
        </div>
      </div>
      {decision && (
        <Dialog
          title={decision === 'discard' ? 'Discard run?' : 'Release results?'}
          onClose={() => review(undefined)}
        >
          <p>
            {decision === 'discard'
              ? 'Stop any remaining work and leave all submissions unchanged.'
              : run.kind === 'final'
                ? 'This will create ' +
                  run.ready +
                  ' ' +
                  (run.configuration.public_submissions ? 'public' : 'private') +
                  ' submissions in ' +
                  run.target +
                  ' and count them toward team limits.'
                : 'This will replace scores for ' +
                  run.ready +
                  ' entries. Their visibility will stay the same.'}
          </p>
          {decision === 'release' && run.failed > 0 && (
            <p>Failed items will keep their original results.</p>
          )}
          {action.error && <Failure error={action.error} />}
          <div className="actions">
            <button className="btn" onClick={() => review(undefined)}>
              Cancel
            </button>
            <button
              className="btn primary"
              onClick={() => action.mutate()}
              disabled={action.isPending}
            >
              {decision === 'discard' ? 'Discard results' : 'Confirm release'}
            </button>
          </div>
        </Dialog>
      )}
    </Block>
  );
}
