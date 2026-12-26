import { useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { useSearchParams } from 'react-router';
import { Play, ChevronRight } from 'lucide-react';
import { ApiError, cache, request } from '../../lib/api';
import { challengeApiPath } from '../../lib/entries';
import { instant } from '../../lib/model';
import { Dialog, Failure, Loading } from '../../ui/common';
import { type Configuration } from './config';
import { Block } from './sections';
import { Report, runState, runLabels, type Run } from './run-report';
import './runs.css';
import { localExample } from '../../lib/evaluator';

type Tool = 'rerun' | 'final' | 'rehearsal';
const tools: Record<Tool, string> = {
  rerun: 'Phase rerun',
  final: 'Final evaluation',
  rehearsal: 'Launch rehearsal',
};
type Options = {
  phase: number;
  kind: Run['kind'];
  target?: number;
  limit?: number;
  expected?: number;
  tolerance?: number;
  predictions?: string;
};
type Preview = {
  phase: string;
  target: string;
  revision: string;
  counts: Record<string, number>;
  skipped: Record<string, number>;
  selected: number;
  teams: number;
  public: number;
  target_public: boolean;
  evaluator: string;
  entries: { team: string; method: string; id: number; status: string; public: boolean }[];
};
const unit = (n: number, noun: string, plural = noun + 's') => n + ' ' + (n === 1 ? noun : plural);
function PreviewDialog({
  info,
  options,
  start,
  close,
  error,
  busy,
}: {
  info: Preview;
  options: Options;
  start: () => void;
  close: () => void;
  error: unknown;
  busy: boolean;
}) {
  const rehearsal = options.kind === 'rehearsal',
    final = options.kind === 'final';
  return (
    <Dialog title={runLabels[options.kind] + ' preview'} onClose={close} wide>
      <div className="stack">
        {rehearsal ? (
          <>
            <h3>{info.phase} · Reference input</h3>
            <p>
              Expected score {options.expected} ± {options.tolerance}
            </p>
            <pre className="run-input">{options.predictions}</pre>
            <p>
              This check is visible only to your host team. It cannot publish your challenge or
              change scores.
            </p>
          </>
        ) : (
          <>
            <h3>
              {unit(info.selected, 'entry', 'entries')} · {unit(info.teams, 'team')}
            </h3>
            <p>
              {info.phase} ·{' '}
              {Object.entries(info.counts)
                .map(([label, n]) => n + ' ' + label)
                .join(' · ') || 'No submissions'}
            </p>
            <p>
              {final
                ? 'Successful results will stay private until release. Released entries will be ' +
                  (info.target_public ? 'public' : 'private') +
                  ' in ' +
                  info.target +
                  '.'
                : info.public +
                  ' public entries selected. Current scores and visibility stay unchanged until you review and release the results.'}
            </p>
            {Object.keys(info.skipped).length > 0 && (
              <div>
                {Object.entries(info.skipped).map(([reason, n]) => (
                  <p key={reason}>
                    {reason} · {n}
                  </p>
                ))}
              </div>
            )}
            {info.selected > 0 && (
              <details>
                <summary>
                  Selected submissions{info.selected > info.entries.length ? ' · first 100' : ''}
                </summary>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>ID</th>
                        <th>Team</th>
                        <th>Method</th>
                        <th>Visibility</th>
                      </tr>
                    </thead>
                    <tbody>
                      {info.entries.map((row) => (
                        <tr key={row.id}>
                          <td>#{row.id}</td>
                          <td>{row.team}</td>
                          <td>{row.method || '—'}</td>
                          <td>{row.public ? 'Public' : 'Private'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            )}
          </>
        )}
        <small>Evaluator · {info.evaluator}</small>
        {!!error && <Failure error={error} />}
        <div className="actions">
          <button className="btn" onClick={close}>
            Cancel
          </button>
          <button className="btn primary" onClick={start} disabled={!info.selected || busy}>
            {rehearsal ? 'Start rehearsal' : 'Start run'}
          </button>
        </div>
      </div>
    </Dialog>
  );
}
function RunForm({
  tool,
  config,
  path,
  inspect,
}: {
  tool: Tool;
  config: Configuration;
  path: string;
  inspect: (id: number) => void;
}) {
  const example = localExample(config.local_evaluator);
  const [phase, change] = useState(config.phases[0].id);
  const [preview, show] = useState<{ options: Options; info: Preview }>();
  const prepare = useMutation({
    mutationFn: async (data: FormData) => {
      const options: Options = {
        phase,
        kind: tool === 'rerun' ? (data.get('status') === 'finished' ? 'finished' : 'failed') : tool,
      };
      if (tool === 'final') {
        options.target = Number(data.get('target'));
        options.limit = Number(data.get('limit'));
      }
      if (tool === 'rehearsal') {
        const file = data.get('reference');
        if (file instanceof File && file.size > 65536)
          throw new ApiError(400, 'Choose a reference file up to 64 KB.');
        options.predictions =
          file instanceof File && file.name ? await file.text() : String(data.get('sample'));
        options.expected = Number(data.get('expected'));
        options.tolerance = Number(data.get('tolerance'));
      }
      const info = await request<Preview>(path, 'POST', { ...options, mode: 'preview' });
      return { options, info };
    },
    onSuccess: show,
  });
  const queue = useMutation({
    mutationFn: () =>
      request<Run>(path, 'POST', {
        ...preview?.options,
        revision: preview?.info.revision,
        mode: 'queue',
      }),
    onSuccess: async (run) => {
      show(undefined);
      await cache.invalidateQueries({ queryKey: [path] });
      inspect(run.id);
    },
  });
  const targets = config.phases.filter((p) => p.id !== phase);
  return (
    <>
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          queue.reset();
          prepare.mutate(new FormData(e.currentTarget));
        }}
      >
        <label>
          {tool === 'final' ? 'Feedback phase' : 'Phase'}
          <select value={phase} onChange={(e) => change(Number(e.target.value))}>
            {config.phases.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
        </label>
        {tool === 'rerun' && (
          <>
            <label>
              Submissions
              <select name="status">
                <option value="failed">Retry failed entries</option>
                <option value="finished">Re-evaluate completed entries</option>
              </select>
            </label>
            <p>
              Keep the existing leaderboard while the new scores are checked. Running jobs stay in
              their queue.
            </p>
          </>
        )}
        {tool === 'final' && (
          <>
            <label>
              Final phase
              <select name="target" required key={phase}>
                {targets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Latest eligible entries per team
              <input type="number" name="limit" defaultValue={1} min={1} max={100} required />
            </label>
            <p>
              {targets.length
                ? 'Only successful public submissions from eligible teams can move forward. The final phase limits still apply.'
                : 'Add a second phase to run a final evaluation.'}
            </p>
          </>
        )}
        {tool === 'rehearsal' && (
          <>
            <label>
              Reference predictions
              <textarea
                name="sample"
                defaultValue={example.predictions}
                rows={2}
                maxLength={65536}
              />
            </label>
            <label>
              Or upload a reference file
              <input type="file" name="reference" accept=".json,.txt,.csv" />
            </label>
            <div className="run-grid">
              <label>
                Expected score
                <input
                  name="expected"
                  type="number"
                  min={0}
                  max={example.max}
                  step="any"
                  defaultValue={example.expected}
                  required
                />
              </label>
              <label>
                Absolute tolerance
                <input
                  name="tolerance"
                  type="number"
                  min={0}
                  max={example.max}
                  step="any"
                  defaultValue="0.001"
                  required
                />
              </label>
            </div>
            <p>
              Compare the actual score against your reference. A passing rehearsal leaves
              publication up to you.
            </p>
          </>
        )}
        <div className="row">
          <button
            className="btn primary small"
            disabled={prepare.isPending || (tool === 'final' && !targets.length)}
          >
            <Play size={15} />
            Preview run
          </button>
        </div>
        {prepare.error && <Failure error={prepare.error} />}
      </form>
      {preview && (
        <PreviewDialog
          {...preview}
          close={() => show(undefined)}
          start={() => queue.mutate()}
          error={queue.error}
          busy={queue.isPending}
        />
      )}
    </>
  );
}
export function Runs({ id, config }: { id: number; config: Configuration }) {
  const [params, set] = useSearchParams();
  const raw = params.get('tool'),
    tool = raw && Object.hasOwn(tools, raw) ? (raw as Tool) : 'rerun';
  const path = challengeApiPath(id) + 'runs/';
  const history = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => request<Run[]>(path, 'GET', undefined, signal),
    refetchInterval: (query) => (query.state.data?.some((r) => r.pending) ? 2000 : false),
  });
  const focus = Number(params.get('run'));
  function select(tool: Tool, run?: number) {
    set(
      { panel: 'runs', tool, ...(run ? { run: String(run) } : {}) },
      { preventScrollReset: true },
    );
  }
  return (
    <>
      <div className="switch run-tools">
        {(Object.keys(tools) as Tool[]).map((key) => (
          <button key={key} aria-pressed={key === tool && !focus} onClick={() => select(key)}>
            {tools[key]}
          </button>
        ))}
      </div>
      {focus > 0 && Number.isSafeInteger(focus) ? (
        <Report path={path} id={focus} key={focus} close={() => select(tool)} />
      ) : (
        <Block title={tools[tool]}>
          {config.local && config.phases.length > 0 ? (
            <>
              <p className="run-note">
                {config.local_evaluator === 'lines'
                  ? 'The local evaluator counts distinct lines that match the selected target phase’s annotations. A final newline counts. The sample scores 3 with the original labels.'
                  : 'The local evaluator measures accuracy from 0 to 100 on eight binary labels.'}{' '}
                Uploaded scripts stay in storage.
              </p>
              <RunForm
                key={tool}
                tool={tool}
                config={config}
                path={path}
                inspect={(key) => select(tool, key)}
              />
            </>
          ) : (
            <p>These tools require a configured evaluator and at least one phase.</p>
          )}
        </Block>
      )}
      <Block title="Recent runs">
        {history.isPending ? (
          <Loading />
        ) : history.error ? (
          <Failure error={history.error} retry={history.refetch} />
        ) : history.data.length ? (
          history.data.map((run) => (
            <div className="setting-line" key={run.id}>
              <div>
                <b>
                  #{run.id} · {runLabels[run.kind]}
                </b>
                <p>
                  {run.phase} · {instant(run.created)} · {runState(run)}
                </p>
              </div>
              <button
                className="btn small"
                aria-label={'Review run ' + run.id}
                onClick={() =>
                  select(
                    run.kind === 'rehearsal' || run.kind === 'final' ? run.kind : 'rerun',
                    run.id,
                  )
                }
              >
                Review <ChevronRight size={14} />
              </button>
            </div>
          ))
        ) : (
          <p>Evaluation runs will appear here once started.</p>
        )}
      </Block>
    </>
  );
}
