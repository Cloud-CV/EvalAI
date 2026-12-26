import { Heading } from '../ui/heading';
import { useState } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router';
import { useQuery, useMutation } from '@tanstack/react-query';
import {
  ArrowRight,
  Download,
  RefreshCw,
  Clock,
  CircleAlert,
  CircleCheck,
  Files,
  UsersRound,
  UserRound,
} from 'lucide-react';
import { useList, request, allPages, challengePath } from '../lib/api';
import type { ChallengeSummary } from '../lib/model';
import { challengeApiPath } from '../lib/entries';
import { instant } from '../lib/model';
import { type Phase } from '../lib/challenge';
import { download, spreadsheet } from '../lib/files';
import { findChallenges, periods, period as challengePeriod } from '../lib/discovery';
import { Workspace, AuthRequired } from '../ui/shell';
import { Empty, Failure, Loading } from '../ui/common';
import { ChallengeCard, Cover } from '../ui/cards';
import { Activity, phaseEntries } from '../features/activity';
import { activityTotals } from '../lib/activity';
import './dashboard.css';
export default function Hosting() {
  return (
    <AuthRequired>
      <Workspace>
        <Hosted />
      </Workspace>
    </AuthRequired>
  );
}
function Hosted() {
  const { pathname } = useLocation(),
    analytics = pathname.endsWith('analytics');
  const listing = useList<ChallengeSummary>('next/hosted/');
  const [params, set] = useSearchParams();
  const [period, setPeriod] = useState('all');
  if (listing.isPending) return <Loading />;
  if (listing.error) return <Failure error={listing.error} retry={listing.refetch} />;
  const c =
    listing.data.find((x) => String(x.id) === params.get('challenge')) ||
    listing.data.find((x) => challengePeriod(x) === 'present') ||
    listing.data[0];
  const drafts = listing.data.filter((item) => !item.published || !item.approved_by_admin);
  const cards = findChallenges(
    period === 'drafts' ? drafts : listing.data,
    new URLSearchParams({ q: params.get('q') || '', period: period === 'drafts' ? 'all' : period }),
  );
  return (
    <>
      <div className="between wrap">
        <Heading>{analytics ? 'Host analytics' : 'Hosted challenges'}</Heading>
        <Link
          className="btn"
          to={analytics ? '/web/hosted-challenges' : '/web/challenge-host-teams'}
        >
          {analytics ? 'View hosted challenges' : 'Create a challenge'}
          <ArrowRight size={16} />
        </Link>
      </div>
      <p className="subtitle">
        {analytics
          ? 'Explore team and submission activity across phases.'
          : 'Manage your events, update rules and track participation.'}
      </p>
      {!c ? (
        <Empty title="No hosted challenges yet">
          <Link className="btn primary" to="/web/challenge-host-teams">
            Choose a host team
          </Link>
        </Empty>
      ) : analytics ? (
        <>
          <div className="sub-tools wrap filters analytics-choice">
            <Cover data={c} />
            <label>
              Challenge
              <select value={c.id} onChange={(e) => set({ challenge: e.target.value })}>
                {listing.data.map((v) => (
                  <option value={v.id} key={v.id}>
                    {v.title}
                  </option>
                ))}
              </select>
            </label>
            <div className="analytics-byline">
              <b>{c.creator.team_name}</b>
              <small>
                {instant(c.start_date)} – {instant(c.end_date)}
              </small>
            </div>
            <Link to={challengePath(c.id, 'manage')}>
              Manage challenge <ArrowRight size={15} />
            </Link>
          </div>
          <Analytics challenge={c.id} key={c.id} />
        </>
      ) : (
        <>
          <div className="between sub-tools wrap host-filter">
            <div className="switch">
              {Object.entries({ ...periods, drafts: 'Drafts (' + drafts.length + ')' }).map(
                ([id, label]) => (
                  <button key={id} aria-pressed={period === id} onClick={() => setPeriod(id)}>
                    {label}
                  </button>
                ),
              )}
            </div>
            <input
              type="search"
              aria-label="Search hosted challenges"
              value={params.get('q') || ''}
              placeholder="Search by title or tag"
              onChange={(e) => set({ q: e.target.value }, { replace: true })}
            />
          </div>
          <div className="card-grid">
            {cards.map((item) => (
              <ChallengeCard hosted key={item.id} data={item} />
            ))}
          </div>
          {!cards.length && <Empty title="No matching challenges" />}
        </>
      )}
    </>
  );
}
type Counts = {
  total_submissions: number;
  public_submissions_count: number;
  flagged_submissions_count: number;
  participant_team_count: number;
};
type Roster = {
  participant_teams: {
    team_name: string;
    team_members: string[];
    team_members_email_ids: string[];
  }[];
};
function Analytics({ challenge: id }: { challenge: number }) {
  const path = 'analytics/challenge/' + id + '/';
  const stats = useQuery({
    queryKey: ['analytics', id],
    queryFn: async ({ signal }) => {
      const [phases, teams, members, byStatus] = await Promise.all([
        allPages<Phase>('challenges/challenge/' + id + '/challenge_phase', signal),
        request<{ participant_team_count: number }>(path + 'team/count', 'GET', undefined, signal),
        request<{ participant_count: number }>(
          path + 'participant/count',
          'GET',
          undefined,
          signal,
        ),
        request<Record<number, Record<string, number>>>(
          challengeApiPath(id) + 'entries/counts/',
          'GET',
          undefined,
          signal,
        ),
      ]);
      const data = await Promise.all(
        phases.map(async (p) => {
          const prefix = path + 'challenge_phase/' + p.id + '/';
          const [counts, last] = await Promise.all([
            request<Counts>(prefix + 'analytics', 'GET', undefined, signal),
            request<{ last_submission_timestamp_in_challenge_phase: string | null }>(
              prefix + 'last_submission_datetime_analysis/',
              'GET',
              undefined,
              signal,
            ),
          ]);
          return {
            ...counts,
            activity: activityTotals(byStatus[p.id] ?? {}),
            last: last.last_submission_timestamp_in_challenge_phase,
            phase: p,
          };
        }),
      );
      return {
        phases: data,
        finished: data.reduce((n, p) => n + p.activity.finished, 0),
        active: data.reduce((n, p) => n + p.activity.in_progress, 0),
        failed: data.reduce((n, p) => n + p.activity.failed, 0),
        teams: teams.participant_team_count,
        members: members.participant_count,
        total: data.reduce((n, p) => n + p.total_submissions, 0),
      };
    },
  });
  const exportTeams = useMutation({
    mutationFn: async () => {
      const d = await request<Roster>(
        'analytics/challenges/' + id + '/download_all_participants/?output=json',
      );
      download(
        'participants-' + id + '.csv',
        spreadsheet([
          ['Team Name', 'Team Members', 'Email Id'],
          ...d.participant_teams.map((t) => [
            t.team_name,
            String(t.team_members),
            String(t.team_members_email_ids),
          ]),
        ]),
      );
    },
  });
  if (stats.isPending) return <Loading />;
  if (stats.error) return <Failure error={stats.error} retry={stats.refetch} />;
  return (
    <>
      <section className="analytics-totals" aria-label="Challenge totals">
        {(
          [
            ['Teams', stats.data.teams, UsersRound],
            ['Participants', stats.data.members, UserRound],
            ['Submissions', stats.data.total, Files],
            ['Finished', stats.data.finished, CircleCheck],
            ['In progress', stats.data.active, Clock],
            ['Failed', stats.data.failed, CircleAlert],
          ] as const
        ).map(([k, n, Icon]) => (
          <div key={k}>
            <span>
              <Icon size={16} aria-hidden="true" />
              {k}
            </span>
            <b>{n.toLocaleString('en-US')}</b>
          </div>
        ))}
      </section>
      <div className="between wrap">
        <h2>Activity by phase</h2>
        <div className="row wrap">
          <button
            type="button"
            className="btn small"
            disabled={stats.isFetching}
            onClick={() => stats.refetch()}
          >
            <RefreshCw size={15} />
            {stats.isFetching ? 'Refreshing…' : 'Refresh'}
          </button>
          <button
            className="btn small"
            disabled={exportTeams.isPending}
            onClick={() => exportTeams.mutate()}
          >
            <Download size={15} />
            Download participants
          </button>
        </div>
      </div>
      <Activity id={id} rows={stats.data.phases} />
      {exportTeams.error && <Failure error={exportTeams.error} />}
      <div className="sub-tools">
        <div className="table-wrap stacked-table">
          <table>
            <thead>
              <tr>
                {[
                  'Phase',
                  'Submissions',
                  'In progress',
                  'Public',
                  'Flagged',
                  'Failed',
                  'Teams',
                  'Last submission',
                ].map((k) => (
                  <th key={k}>{k}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {stats.data.phases.map((row) => (
                <tr key={row.phase.id}>
                  <td data-label="Phase">
                    <Link to={phaseEntries(id, row.phase.id)}>{row.phase.name}</Link>
                    <small className="phase-dates">
                      Starts {instant(row.phase.start_date)}
                      <br />
                      Ends {instant(row.phase.end_date)}
                    </small>
                  </td>
                  <td data-label="Submissions">
                    {row.activity.total === row.total_submissions ? (
                      <Link to={phaseEntries(id, row.phase.id)}>{row.total_submissions}</Link>
                    ) : (
                      row.total_submissions
                    )}
                  </td>
                  <td data-label="In progress">
                    <Link to={phaseEntries(id, row.phase.id, 'in_progress')}>
                      {row.activity.in_progress}
                    </Link>
                  </td>
                  <td data-label="Public">{row.public_submissions_count}</td>
                  <td data-label="Flagged">{row.flagged_submissions_count}</td>
                  <td data-label="Failed">
                    <Link
                      aria-label={row.activity.failed + ' failed submissions in ' + row.phase.name}
                      to={phaseEntries(id, row.phase.id, 'failed')}
                    >
                      {row.activity.failed}
                    </Link>
                  </td>
                  <td data-label="Teams">{row.participant_team_count}</td>
                  <td data-label="Last submission">
                    {row.total_submissions === 0 ? 'No submissions' : instant(row.last)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
