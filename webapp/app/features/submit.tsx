import { useState, type ReactNode } from 'react';
import { useMutation } from '@tanstack/react-query';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { Clock, UploadCloud, Copy, History } from 'lucide-react';
import { challengePath, request, useResource } from '../lib/api';
import { refresh, phaseQuery, phaseOpen, type ChallengeView, type Phase } from '../lib/challenge';
import { challengeApiPath, methodFields, type Registration } from '../lib/entries';
import { validateFile, importFile, readsInBrowser } from '../lib/import';
import { instant } from '../lib/model';
import { Content } from '../ui/content';
import { Dialog, Failure, Loading, Empty, Away } from '../ui/common';
import { MethodFields, usePhase } from './entry-fields';
import { localExample, type LocalEvaluator } from '../lib/evaluator';
import { submissionCommands } from '../lib/commands';

type Limits = {
  remaining_submissions_today_count: number;
  remaining_submissions_this_month_count: number;
  remaining_submissions_count: number;
  message?: string;
  remaining_time?: number;
};
type Quota = { phases: { id: number; limits: Limits }[] };
type UploadProps = { view: ChallengeView; phase: Phase; chooser: ReactNode };
export function Submit({ view }: { view: ChallengeView }) {
  const { phase, chooser } = usePhase(view, 'submission');
  if (!phase) return <Empty title="No phase available" />;
  return (
    <SubmissionForm
      view={view}
      phase={phase}
      chooser={chooser}
      key={[view.challenge.id, phase.id].join('-')}
    />
  );
}
function SubmissionForm({ view, phase, chooser }: UploadProps) {
  const c = view.challenge,
    id = c.id,
    nav = useNavigate();
  const [params, setParams] = useSearchParams();
  const method = params.get('method');
  const mode = c.is_docker_based || method === 'cli' ? 'cli' : method === 'url' ? 'url' : 'file';
  function choose(next: string) {
    const updated = new URLSearchParams(params);
    if (next === 'file') updated.delete('method');
    else updated.set('method', next);
    setParams(updated, { replace: true, preventScrollReset: true });
  }
  const [filename, setName] = useState(''),
    [confirm, ask] = useState<FormData>();
  const [visibility, setVisibility] = useState(String(phase.is_submission_public));
  const [link, setLink] = useState('');
  // EvalAI downloads links that this page is not allowed to read.
  const remote = mode === 'url' && /^https?:\/\/[^/]/i.test(link) && !readsInBrowser(link);
  const history = challengePath(id, 'my-submission') + phaseQuery(phase.id);
  const quota = useResource<Quota>('jobs/' + id + '/remaining_submissions/');
  const registration = useResource<Registration>(challengeApiPath(id) + 'participation/');
  const remaining = quota.data?.phases.find((p) => p.id === phase.id)?.limits;
  const evaluator = localExample(registration.data?.local_evaluator);
  const previous =
    phase.is_restricted_to_select_one_submission && registration.data?.public[phase.id];
  const download = useMutation({
    mutationFn: (data: FormData) => {
      // This route takes no answers to a phase's extra questions.
      const body = {
        ...methodFields(data, phase),
        submission_metadata: undefined,
        file_url: link,
      };
      return request<{ visibility_message?: string }>(
        challengeApiPath(id) + 'phases/' + phase.id + '/submit-link/',
        'POST',
        body,
      );
    },
    onSuccess: refresh,
  });
  const upload = useMutation({
    mutationFn: async (data: FormData) => {
      const link = data.get('url');
      const input = link ? await importFile(String(link)) : data.get('file');
      const file = validateFile(input, phase.allowed_submission_file_types);
      const { submission_metadata, ...fields } = methodFields(data, phase);
      const payload = new FormData();
      payload.append('input_file', file);
      payload.append('status', 'submitting');
      for (const [name, value] of Object.entries(fields)) payload.append(name, String(value));
      if (submission_metadata)
        payload.append('submission_metadata', JSON.stringify(submission_metadata));
      if (phase.leaderboard_public) payload.append('is_public', visibility);
      const replacing = previous && visibility === 'true' ? '?replace=' + previous : '';
      return request<{ id: number }>(
        challengeApiPath(id) + 'phases/' + phase.id + '/submit/' + replacing,
        'POST',
        payload,
      );
    },
    onSuccess: async (data) => {
      await refresh();
      nav(history, { state: { submitted: data.id } });
    },
    onError: () => {
      ask(undefined);
      quota.refetch();
      registration.refetch();
    },
  });
  if (quota.error || registration.error)
    return (
      <Failure
        error={quota.error || registration.error}
        retry={() => {
          quota.refetch();
          registration.refetch();
        }}
      />
    );
  if (!quota.data || !registration.data) return <Loading />;
  const restricted = !view.role.host && phase.eligible === false;
  const reason =
    c.manual_participant_approval && !view.approved
      ? 'Your team is waiting for host approval.'
      : restricted
        ? 'Your account is not eligible for this phase.'
        : !phaseOpen(phase, view.now) || !c.is_active
          ? 'This phase is outside the submission window.'
          : c.is_submission_paused || phase.is_submission_paused
            ? 'Submissions are paused.'
            : !remaining
              ? 'Limits are unavailable for this phase.'
              : remaining.message ||
                (!remaining.remaining_submissions_today_count
                  ? 'Your submission limit has been reached.'
                  : '');
  const rows = [
    ['Today', remaining?.remaining_submissions_today_count, phase.max_submissions_per_day],
    [
      'This month',
      remaining?.remaining_submissions_this_month_count,
      phase.max_submissions_per_month,
    ],
    ['Overall', remaining?.remaining_submissions_count, phase.max_submissions],
  ] as const;
  return (
    <div className="stack">
      <div className="between wrap">
        <div>
          <h2>Submit results</h2>
          <p>{view.team?.team_name} · Choose a phase and check your remaining attempts.</p>
        </div>
        <Link className="btn small" to={history}>
          <History size={15} />
          My submissions
        </Link>
      </div>
      <div className="challenge-layout">
        <div className="stack">
          <div className="two">
            {chooser}
            <label>
              Submission type
              <select
                value={mode}
                onChange={(e) => choose(e.target.value)}
                disabled={upload.isPending}
              >
                {!c.is_docker_based && (
                  <>
                    <option value="file">File</option>
                    <option value="url">File URL</option>
                  </>
                )}
                <option value="cli">{c.is_docker_based ? 'Docker · CLI' : 'Command line'}</option>
              </select>
            </label>
          </div>
          {reason ? (
            <section className="panel">
              <h3>{reason}</h3>
              <p>
                {instant(phase.start_date)} – {instant(phase.end_date)}
              </p>
              {remaining?.remaining_time != null && (
                <p>
                  Next attempt around{' '}
                  {instant(
                    new Date(Date.now() + Number(remaining.remaining_time) * 1000).toISOString(),
                  )}
                  .
                </p>
              )}
              <button className="btn small" onClick={() => refresh()}>
                Check again
              </button>
            </section>
          ) : mode === 'cli' ? (
            <Commands
              view={view}
              phase={phase}
              scorer={
                registration.data.local_cli_available
                  ? (registration.data.local_evaluator ?? null)
                  : null
              }
              unsupported={Boolean(
                registration.data.local_sample && registration.data.local_cli_available === false,
              )}
            />
          ) : (
            <form
              aria-label={phase.name + ' submission'}
              className="stack"
              onSubmit={(e) => {
                e.preventDefault();
                const data = new FormData(e.currentTarget);
                if (remote) download.mutate(data);
                else if (previous && visibility === 'true') ask(data);
                else upload.mutate(data);
              }}
            >
              {mode === 'url' ? (
                <label>
                  Submission file URL
                  <input
                    type="url"
                    required
                    name="url"
                    placeholder="https://"
                    value={link}
                    onChange={(e) => {
                      setLink(e.target.value);
                      download.reset();
                    }}
                  />
                  <small>Use a direct link to a file that anyone can download.</small>
                </label>
              ) : (
                <label className="drop-area">
                  <UploadCloud size={29} />
                  <b>{filename || 'Choose a prediction file'}</b>
                  <small>{phase.allowed_submission_file_types} · up to 400 MB</small>
                  <input
                    type="file"
                    required
                    name="file"
                    accept={phase.allowed_submission_file_types}
                    onChange={(e) => setName(e.target.files?.[0]?.name ?? '')}
                  />
                </label>
              )}
              {registration.data.local_sample && (
                <p className="small-text">
                  {evaluator.instructions}{' '}
                  <a className="underline" href={evaluator.sample} download>
                    Download the sample file
                  </a>
                </p>
              )}
              {remote && (
                <p className="small-text">
                  EvalAI downloads this file after you submit.{' '}
                  {phase.is_submission_public && !phase.is_restricted_to_select_one_submission
                    ? 'The entry starts public.'
                    : 'The entry starts private.'}{' '}
                  {phase.submission_meta_attributes?.length
                    ? 'It won’t include answers to this phase’s extra questions. Upload the file to include them.'
                    : ''}
                </p>
              )}
              {phase.leaderboard_public && !remote && (
                <label>
                  Submission visibility
                  <select value={visibility} onChange={(e) => setVisibility(e.target.value)}>
                    <option value="false">Private</option>
                    <option value="true">Public</option>
                  </select>
                  <small>Public results can appear on the leaderboard after scoring.</small>
                </label>
              )}
              <MethodFields phase={phase} />
              {(remote ? download.error : upload.error) && (
                <Failure error={remote ? download.error : upload.error} />
              )}
              {remote && download.data && (
                <p className="panel" role="status">
                  Your link was accepted. The entry appears in{' '}
                  <Link to={history}>My submissions</Link> once EvalAI has downloaded the file.{' '}
                  {download.data.visibility_message}
                </p>
              )}
              <div className="row">
                <button
                  className="btn primary"
                  disabled={upload.isPending || download.isPending || (remote && !!download.data)}
                >
                  {upload.isPending || download.isPending ? 'Submitting…' : 'Submit predictions'}
                </button>
                {upload.error && <Link to={history}>Check history before retrying</Link>}
              </div>
            </form>
          )}
          <details>
            <summary>Submission guidelines</summary>
            <Content html={c.submission_guidelines} />
          </details>
        </div>
        <aside className="panel">
          <div className="between">
            <h3>Submission limits</h3>
            <Clock size={19} />
          </div>
          <dl className="facts">
            {rows.map(([k, v, max]) => (
              <div key={k}>
                <dt>{k}</dt>
                <dd>
                  {v != null ? v.toLocaleString('en-US') + ' of ' : ''}
                  {max.toLocaleString('en-US')}
                </dd>
              </div>
            ))}
            <div>
              <dt>Concurrent limit</dt>
              <dd>{phase.max_concurrent_submissions_allowed}</dd>
            </div>
          </dl>
          <h3>Phase rules</h3>
          <p>
            {phase.is_restricted_to_select_one_submission
              ? 'One result per team can be public. '
              : ''}
            Files · {phase.submission_artifact_retention_policy?.replaceAll('_', ' ')}.
          </p>
          <p>Closes {instant(phase.end_date)}</p>
          <Link to={challengePath(id, 'phases')}>View phases</Link>
          <Deregister view={view} registration={registration.data} />
        </aside>
      </div>
      {confirm && (
        <Dialog title="Replace public submission?" onClose={() => ask(undefined)}>
          <p>
            Your new entry will replace #{previous} as your team’s public submission in {phase.name}
            .
          </p>
          <div className="actions">
            <button className="btn" disabled={upload.isPending} onClick={() => ask(undefined)}>
              Cancel
            </button>
            <button
              className="btn primary"
              disabled={upload.isPending}
              onClick={() => upload.mutate(confirm)}
            >
              Replace and submit
            </button>
          </div>
        </Dialog>
      )}
    </div>
  );
}
function Deregister({ view, registration }: { view: ChallengeView; registration: Registration }) {
  const [open, set] = useState(false),
    nav = useNavigate();
  const mutation = useMutation({
    mutationFn: () => request(challengeApiPath(view.challenge.id) + 'participation/', 'DELETE'),
    onSuccess: async () => {
      await refresh();
      nav(challengePath(view.challenge.id, 'participate'), { replace: true });
    },
  });
  return (
    <div className="leave-team">
      <button className="link danger" disabled={registration.count > 0} onClick={() => set(true)}>
        Deregister team
      </button>
      {registration.count > 0 && <p>Teams with submissions in any phase can’t deregister.</p>}
      {open && (
        <Dialog title="Deregister team?" onClose={() => set(false)}>
          <p>
            Remove {view.team?.team_name} from {view.challenge.title}? This is only available before
            the team’s first submission across all phases. Rejoining depends on registration and
            approval.
          </p>
          {mutation.error && <Failure error={mutation.error} />}
          <div className="actions">
            <button className="btn" onClick={() => set(false)}>
              Cancel
            </button>
            <button
              className="btn primary danger"
              disabled={mutation.isPending}
              onClick={() => mutation.mutate()}
            >
              Deregister team
            </button>
          </div>
        </Dialog>
      )}
    </div>
  );
}
function Command({ value }: { value: string }) {
  const copy = useMutation({ mutationFn: () => navigator.clipboard.writeText(value) });
  return (
    <div className="command-example">
      <pre className="code">
        {value.split(/(?<=\/)/).map((part, i) => (
          <span key={i}>
            {i > 0 && <wbr />}
            {part}
          </span>
        ))}
      </pre>
      <button type="button" className="btn small" onClick={() => copy.mutate()}>
        <Copy size={15} />
        {copy.isSuccess ? 'Copied' : 'Copy command'}
      </button>
      {copy.error && <p>Select the command and copy it manually.</p>}
    </div>
  );
}
function Commands({
  view,
  phase,
  scorer,
  unsupported,
}: {
  view: ChallengeView;
  phase: Phase;
  scorer: LocalEvaluator | null;
  unsupported: boolean;
}) {
  const c = view.challenge;
  const { local, remote, requirement } = submissionCommands(c, phase, scorer);
  return (
    <div className="stack">
      {unsupported && (
        <p className="panel">
          The CLI bundled with this installation does not match the organizer’s version requirement.
          Use the file upload option where available.
        </p>
      )}
      {local && (
        <section className="stack panel" aria-labelledby="submit-local">
          <h3 id="submit-local">Submit from this computer</h3>
          <p>
            In the <code>webapp</code> directory, run this command and sign in with your local
            account. It submits the sample as a private entry and counts as one attempt.
          </p>
          <Command value={local} />
          <p>
            Replace the sample path with your own file up to 64 KiB. Check the score in My
            submissions before making it public.
          </p>
        </section>
      )}
      <section className="stack panel">
        <h3>
          {c.is_static_dataset_code_upload
            ? 'Submit code for a static dataset'
            : c.is_docker_based
              ? 'Submit a Docker image'
              : 'Submit to a configured EvalAI server'}
        </h3>
        <p>
          Use the <Away href="https://github.com/Cloud-CV/evalai-cli">EvalAI CLI</Away>
          {requirement && requirement !== 'evalai' ? (
            <>
              {' '}
              with <code>{requirement}</code>
            </>
          ) : null}
          . Check the target server before running <code>evalai login</code>. Use only credentials
          issued by that server.
        </p>
        {!requirement && <p>Ask the organizer to confirm the required CLI version.</p>}
        {remote ? (
          <Command value={remote} />
        ) : (
          <p>Ask the organizer to confirm the phase identifier.</p>
        )}
        <p>
          {c.is_docker_based
            ? 'Replace my-image:latest with your image tag. Container jobs need a configured registry and worker.'
            : 'Add --large only for a large upload to a server with object storage.'}{' '}
          Use <code>--public</code> instead of <code>--private</code> to publish an entry where
          allowed.
        </p>
        <p>
          Already using an <Link to="/web/profile/auth-token">API token</Link>? Run{' '}
          <code>evalai set_token</code> in a private terminal.
        </p>
      </section>
    </div>
  );
}
