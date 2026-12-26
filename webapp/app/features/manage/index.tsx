import { useState } from 'react';
import { useQuery, useMutation } from '@tanstack/react-query';
import { useNavigate, useSearchParams, Link } from 'react-router';
import {
  Play,
  Megaphone,
  SlidersHorizontal,
  UsersRound,
  CalendarRange,
  CloudUpload,
  ListOrdered,
  FlaskConical,
  FileText,
  Activity as Pulse,
  History,
  Search,
  Eye,
  Download,
  ArrowRight,
} from 'lucide-react';
import { type ChallengeView, refresh } from '../../lib/challenge';
import { download } from '../../lib/files';
import { challengeApiPath } from '../../lib/entries';
import { cache, request } from '../../lib/api';
import { Dialog, Failure, Loading } from '../../ui/common';
import { Content } from '../../ui/content';
import { Runs } from './runs';
import { Announcements } from './announcements';
import { General, Activity, Workers } from './sections';
import { SettingsForm } from './form';
import { EditDialog } from './dialog';
import { type Configuration, type DialogName, type Action, splitList } from './config';
import './manage.css';

const sections = [
  [
    'general',
    'General',
    SlidersHorizontal,
    'title visibility registration dates schedule tags domain publishing rename delete approval pause',
  ],
  [
    'access',
    'Registration',
    UsersRound,
    'manual_participant_approval invitations max_team_members allowed_email_domains blocked_email_domains banned_email_ids require_complete_profile',
  ],
  [
    'phases',
    'Phases & limits',
    CalendarRange,
    'start_date end_date concurrent max_submissions limits annotations test file dataset public email environment_image',
  ],
  [
    'submission',
    'Submissions',
    CloudUpload,
    'files retention logs partial method metadata fields visibility is_submission_public default private one submission',
  ],
  [
    'leaderboard',
    'Leaderboard',
    ListOrdered,
    'metric rank latest execution scores precision decimal sorting audience anonymity visibility',
  ],
  [
    'evaluation',
    'Evaluation',
    FlaskConical,
    'Docker code upload static script re-run resume time CLI allow cancel jobs email remote',
  ],
  [
    'content',
    'Page content',
    FileText,
    'image overview description terms and conditions guidelines evaluation details sponsor prize forum discussion',
  ],
  [
    'runs',
    'Evaluation runs',
    Play,
    'phase reruns final evaluation benchmark scoring launch rehearsal retry failed',
  ],
  [
    'announcements',
    'Announcements',
    Megaphone,
    'participants email recipients mail audience delivery teams',
  ],
  ['workers', 'Workers & logs', Pulse, 'capacity cpu memory GitHub worker queue activity runtime'],
  ['activity', 'Activity', History, 'audit history changes'],
] as const;
// These use the local evaluator and the local mail folder. A server refuses them.
const localOnly: readonly string[] = ['runs', 'announcements'];

export function Manage({ view }: { view: ChallengeView }) {
  const c = view.challenge,
    nav = useNavigate();
  const [params, set] = useSearchParams();
  const [text, search] = useState(''),
    [modal, show] = useState<DialogName>(),
    [notice, notify] = useState('');
  const path = challengeApiPath(c.id) + 'settings/';
  const settings = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => request<Configuration>(path, 'GET', undefined, signal),
    refetchOnWindowFocus: false,
  });
  const save = useMutation({
    mutationFn: async (a: Action) => {
      if ('patch' in a)
        return request<Configuration>(path, 'PATCH', {
          ...a.patch,
          revision: settings.data?.revision,
        });
      if ('remove' in a) {
        await request(path, 'DELETE', { confirmation: a.remove });
        return;
      }
      if ('approve' in a) await request(challengeApiPath(c.id) + 'request-approval/', 'POST');
      if ('file' in a) await request(challengeApiPath(c.id) + 'files/', 'POST', a.file);
      if ('invite' in a) {
        const response = await request<{ invalid_emails?: string[] }>(
          'challenges/' + c.id + '/send-invitation/',
          'POST',
          { emails: splitList(a.invite) },
        );
        return response.invalid_emails?.length
          ? 'Check these email addresses: ' + response.invalid_emails.join(', ')
          : 'Invitations created.';
      }
    },
    onSuccess: async (data, a) => {
      if ('remove' in a) {
        await nav('/web/hosted-challenges', { replace: true });
        cache.removeQueries({ queryKey: [path] });
        cache.removeQueries({ queryKey: ['challenge', c.id] });
        await cache.invalidateQueries({ queryKey: ['list'] });
        return;
      }
      if (data && typeof data !== 'string') cache.setQueryData([path], data);
      show(undefined);
      notify(typeof data === 'string' ? data : 'Changes saved.');
      await refresh();
    },
  });
  if (settings.isPending) return <Loading />;
  if (settings.error) return <Failure error={settings.error} retry={settings.refetch} />;
  const config = settings.data;
  const available = sections.filter(([id]) => settings.data?.local || !localOnly.includes(id)),
    selected = available.find((s) => s[0] === params.get('panel')) ?? sections[0],
    section = selected[0];
  const phase = config.phases.find((p) => String(p.id) === params.get('phase')) ?? config.phases[0];
  const splits = config.splits.filter((s) => s.phase === phase?.id),
    split = splits.find((s) => String(s.id) === params.get('split')) ?? splits[0];
  const inPhase = ['phases', 'submission', 'leaderboard'].includes(section);
  function open(kind: DialogName) {
    save.reset();
    notify('');
    show(kind);
  }
  const actions = { busy: save.isPending, save: save.mutate, error: save.error };
  function to(panel: string, p = phase?.id, s = split?.id) {
    save.reset();
    notify('');
    search('');
    set(
      { panel, ...(p ? { phase: String(p) } : {}), ...(s ? { split: String(s) } : {}) },
      { preventScrollReset: true },
    );
  }
  function exportConfig() {
    const { challenge, phases, splits, prizes, sponsors } = config;
    download(
      'challenge-' + c.id + '-settings.json',
      new Blob([JSON.stringify({ challenge, phases, splits, prizes, sponsors }, null, 2)], {
        type: 'application/json',
      }),
    );
  }
  const matches = available.filter(([id, label, , hint]) =>
    (id + ' ' + label + ' ' + hint).toLowerCase().includes(text.trim().toLowerCase()),
  );
  return (
    <>
      <div className="between wrap">
        <div className="row wrap">
          <h2>Manage challenge</h2>
          <span className={'tag ' + (c.approved_by_admin ? 'positive' : '')}>
            {c.approved_by_admin ? 'Approved' : c.is_approval_requested ? 'In review' : 'Draft'}
          </span>
        </div>
        <div className="row wrap">
          <button className="link row small-text" onClick={() => open('preview')}>
            <Eye size={16} />
            View as participant
          </button>
          <button className="btn small" onClick={exportConfig}>
            <Download size={16} />
            Export settings
          </button>
        </div>
      </div>
      {notice && (
        <p className="saved" role="status">
          {notice}
        </p>
      )}
      <div className="management">
        <nav aria-label="Challenge settings">
          <label className="setting-filter">
            <Search size={16} />
            <input
              type="search"
              placeholder="Find a setting"
              aria-label="Find a setting"
              value={text}
              onChange={(e) => search(e.target.value)}
            />
          </label>
          {matches.map(([id, label, Icon]) => (
            <button
              key={id}
              aria-current={id === section ? 'page' : undefined}
              onClick={() => to(id)}
            >
              <Icon size={17} />
              {label}
            </button>
          ))}
          {!matches.length && <p>No matching settings</p>}
        </nav>
        <div className="stack">
          <div className="between wrap">
            <h2>{selected[1]}</h2>
            <Link to={'/web/host-analytics?challenge=' + c.id}>
              Analytics <ArrowRight size={15} />
            </Link>
          </div>
          {inPhase && phase && (
            <div className="row wrap filters">
              <label>
                Phase
                <select value={phase.id} onChange={(e) => to(section, Number(e.target.value), 0)}>
                  {config.phases.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </label>
              {section === 'leaderboard' && split && (
                <label>
                  Data split
                  <select
                    value={split.id}
                    onChange={(e) => to(section, phase.id, Number(e.target.value))}
                  >
                    {splits.map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name}
                      </option>
                    ))}
                  </select>
                </label>
              )}
            </div>
          )}
          {section === 'runs' ? (
            <Runs config={config} id={c.id} />
          ) : section === 'announcements' ? (
            <Announcements challenge={c} />
          ) : section === 'general' ? (
            <General config={config} challenge={c} open={open} />
          ) : section === 'activity' ? (
            <Activity config={config} />
          ) : section === 'workers' ? (
            <Workers id={c.id} config={config} />
          ) : inPhase && !phase ? (
            <p>No phases are configured.</p>
          ) : (
            <SettingsForm
              key={[section, config.revision, phase?.id, split?.id].join('-')}
              {...actions}
              error={modal ? null : save.error}
              phase={phase}
              split={split}
              open={open}
              config={config}
              section={section}
            />
          )}
        </div>
      </div>
      {modal === 'preview' ? (
        <Dialog title="Participant view" onClose={() => show(undefined)} wide>
          <h3>{c.title}</h3>
          <p>{c.is_registration_open ? 'Open registration' : 'Registration is closed'}</p>
          <Content html={c.description} />
          <h3>Public phases</h3>
          {config.phases
            .filter((p) => p.is_public)
            .map((p) => (
              <p key={p.id}>{p.name}</p>
            ))}
          <Content html={c.submission_guidelines} />
        </Dialog>
      ) : (
        modal && (
          <EditDialog
            {...actions}
            kind={modal}
            phase={phase}
            config={config}
            close={() => {
              save.reset();
              show(undefined);
            }}
          />
        )
      )}
    </>
  );
}
