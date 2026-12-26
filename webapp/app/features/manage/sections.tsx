import { useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router';
import { ChevronRight, RefreshCw } from 'lucide-react';
import { request, docs } from '../../lib/api';
import { challengeApiPath } from '../../lib/entries';
import { instant, domainLabel, type Challenge } from '../../lib/model';
import { Away, Loading, Failure, Empty } from '../../ui/common';
import { texts, type Open, type Configuration } from './config';

export function Block({
  title,
  info,
  children,
}: {
  title: string;
  info?: string;
  children: ReactNode;
}) {
  return (
    <section className="panel block">
      <h3>{title}</h3>
      {info && <p>{info}</p>}
      {children}
    </section>
  );
}
export function Row({
  name,
  note,
  children,
}: {
  name: string;
  note?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="setting-line">
      <div>
        <b>{name}</b>
        {note != null && <p>{note}</p>}
      </div>
      {children}
    </div>
  );
}
export function ActionButton({
  label,
  act,
  danger = false,
  disabled = false,
}: {
  label: string;
  act: () => void;
  danger?: boolean;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      className={'btn small ' + (danger ? 'danger' : '')}
      onClick={act}
      disabled={disabled}
    >
      {label}
      <ChevronRight size={14} />
    </button>
  );
}
export function General({
  config,
  challenge,
  open,
}: {
  config: Configuration;
  challenge: Challenge;
  open: Open;
}) {
  const { challenge: c, platform: p } = config;
  return (
    <>
      <Block title="Publishing">
        <Row
          name="Admin review"
          note={
            p.approved_by_admin
              ? 'Approved by EvalAI.'
              : p.is_approval_requested
                ? 'Awaiting review.'
                : 'Submit a finished run in each phase before requesting approval.'
          }
        >
          <button className="link" onClick={() => open('approval')}>
            {p.approved_by_admin || p.is_approval_requested
              ? 'Approval details'
              : 'Request approval'}
          </button>
        </Row>
        <Row
          name="Challenge visibility"
          note={
            c.published
              ? p.approved_by_admin
                ? 'Listed in the public challenge directory.'
                : 'Publication requires approval from EvalAI.'
              : 'Hidden from public discovery.'
          }
        >
          <ActionButton label={c.published ? 'Public' : 'Private'} act={() => open('published')} />
        </Row>
        <Row
          name="Registration"
          note={
            c.is_registration_open
              ? 'Eligible teams can join.'
              : 'Registration is closed. Existing teams retain access.'
          }
        >
          <ActionButton
            label={c.is_registration_open ? 'Close registration' : 'Open registration'}
            act={() => open('is_registration_open')}
          />
        </Row>
        <Row
          name="New submissions"
          note={
            c.is_submission_paused
              ? 'Paused for every phase.'
              : 'Individual phase rules still apply.'
          }
        >
          <ActionButton
            label={c.is_submission_paused ? 'Resume submissions' : 'Pause all'}
            act={() => open('is_submission_paused')}
          />
        </Row>
      </Block>
      <Block title="Challenge details">
        <Row name="Title" note={c.title}>
          <ActionButton label="Rename challenge" act={() => open('title')} />
        </Row>
        <Row name="Schedule" note={instant(c.start_date) + ' – ' + instant(c.end_date)}>
          <ActionButton
            label={p.is_frozen ? 'Frozen schedule' : 'Edit schedule'}
            act={() => open('schedule')}
          />
        </Row>
        <Row
          name="Domain and tags"
          note={[domainLabel(challenge), ...(c.list_tags ?? [])].join(' · ')}
        >
          <ActionButton label="Edit tags and domain" act={() => open('domain')} />
        </Row>
        <Row name="Host team" note={challenge.creator.team_name}>
          <Link to="/web/challenge-host-teams">Host teams</Link>
        </Row>
      </Block>
      <Block title="Danger zone">
        <Row name="Delete this challenge" note="Remove access to all phases and results.">
          <ActionButton label="Delete challenge" danger act={() => open('delete')} />
        </Row>
      </Block>
    </>
  );
}
export function ContentActions({ open, disabled }: { open: Open; disabled: boolean }) {
  return (
    <Block title="Challenge page">
      {(Object.keys(texts) as (keyof typeof texts)[]).map((key) => (
        <Row key={key} name={texts[key].charAt(0).toUpperCase() + texts[key].slice(1)}>
          <ActionButton disabled={disabled} label={'Edit ' + texts[key]} act={() => open(key)} />
        </Row>
      ))}
      <Row name="Cover artwork">
        <ActionButton disabled={disabled} label="Replace cover" act={() => open('image')} />
      </Row>
    </Block>
  );
}
export function Activity({ config }: { config: Configuration }) {
  return (
    <Block title="Change history" info="Recent changes made in this workspace.">
      {config.activity.length ? (
        config.activity.map((a, i) => (
          <Row key={i} name={a.event} note={a.actor}>
            <small>{instant(a.created)}</small>
          </Row>
        ))
      ) : (
        <Empty title="No changes yet" />
      )}
    </Block>
  );
}
type Event = { pk: number; modified_at: string; status: string; challenge_phase__name: string };
export function Workers({ config, id }: { config: Configuration; id: number }) {
  const { platform, challenge } = config;
  const [running, toggle] = useState(true);
  const remote = challenge.remote_evaluation;
  const feed = useQuery<{ recent: Event[] } | { logs: unknown[] }>({
    queryKey: ['workers', id, config.local],
    queryFn: ({ signal }) =>
      config.local
        ? request<{ recent: Event[] }>(challengeApiPath(id) + 'activity/', 'GET', undefined, signal)
        : request<{ logs: unknown[] }>(
            'challenges/' + id + '/get_worker_logs/',
            'GET',
            undefined,
            signal,
          ),
    refetchInterval: running ? 10000 : false,
    refetchIntervalInBackground: false,
    enabled: !remote,
  });
  const keys = [
    'github_repository',
    'github_branch',
    'worker_python_version',
    'worker_image_url',
    'job_cpu_cores',
    'job_memory',
    'cpu_only_jobs',
    'worker_cpu_cores',
    'worker_memory',
    'use_fifo_sqs',
    'sqs_retention_period',
    'max_concurrent_submission_evaluation',
    'workers',
    'evaluation_module_error',
  ];
  const shown = (v: boolean | string | number | null) =>
    v === true ? 'Yes' : v === false ? 'No' : String(v ?? '') || 'Platform default';
  return (
    <>
      {remote ? (
        <Block
          title="Remote evaluation"
          info="Your organization runs the evaluator. Inspect job logs in your own worker environment."
        >
          <Row name="Challenge ID" note={id} />
          <Row name="Queue name" note={<code>{config.queue}</code>} />
          <Row name="Submission time limit" note={challenge.submission_time_limit + ' seconds'} />
          <Away href={docs}>Remote evaluation documentation</Away>
        </Block>
      ) : (
        <Block
          title={config.local ? 'Local evaluation activity' : 'Managed workers'}
          info={
            config.local
              ? 'The local worker scores example predictions with the bundled evaluator. Cloud worker logs require a configured deployment.'
              : 'EvalAI scales managed workers automatically as submissions arrive.'
          }
        >
          <div className="between wrap">
            <h4>Worker logs</h4>
            <div className="row wrap">
              <button className="link" onClick={() => toggle(!running)}>
                {running ? 'Pause updates' : 'Resume updates'}
              </button>
              <button className="btn small" onClick={() => feed.refetch()}>
                <RefreshCw size={14} />
                Refresh
              </button>
            </div>
          </div>
          {feed.isPending ? (
            <Loading />
          ) : feed.error ? (
            <Failure error={feed.error} retry={feed.refetch} />
          ) : (
            <textarea
              readOnly
              rows={10}
              className="log-output"
              aria-label="Recent worker events"
              value={
                ('recent' in feed.data
                  ? feed.data.recent.map(
                      (row) =>
                        instant(row.modified_at) +
                        '    ' +
                        row.challenge_phase__name +
                        '    #' +
                        row.pk +
                        '    ' +
                        row.status,
                    )
                  : feed.data.logs.map((v) => (typeof v === 'string' ? v : JSON.stringify(v)))
                ).join('\n') || 'No activity yet.'
              }
            />
          )}
        </Block>
      )}
      <Block
        title="Source and runtime"
        info="The deployment configuration and administrator settings control these values."
      >
        <dl className="facts">
          {keys.map((k) => (
            <div key={k}>
              <dt>{k.replaceAll('_', ' ')}</dt>
              <dd>{shown(platform[k])}</dd>
            </div>
          ))}
        </dl>
        <div className="actions">
          <Link to="/contact">Contact support</Link>
          <Away href={docs}>Configuration guide</Away>
        </div>
      </Block>
    </>
  );
}
