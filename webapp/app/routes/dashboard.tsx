import { Heading } from '../ui/heading';
import { Link, useLocation } from 'react-router';
import { ArrowRight, ChevronRight, UsersRound, Flag, Trophy, ChartColumn } from 'lucide-react';
import { useList, catalogPath, challengePath } from '../lib/api';
import { period } from '../lib/discovery';
import type { Team } from '../lib/challenge';
import type { ChallengeSummary } from '../lib/model';
import { catalogEndpoint } from '../ui/search';
import { Cover, Deadline } from '../ui/cards';
import { Workspace, AuthRequired } from '../ui/shell';
import { Failure, Loading } from '../ui/common';
import './dashboard.css';
export default function Dashboard() {
  return (
    <AuthRequired>
      <Workspace>
        <Overview />
      </Workspace>
    </AuthRequired>
  );
}
function Overview() {
  const challenges = useList<ChallengeSummary>(catalogEndpoint),
    teams = useList<Team>('participants/participant_team'),
    hosts = useList<Team>('hosts/challenge_host_team/');
  const location = useLocation();
  const active = challenges.data?.filter((c) => period(c) === 'present') ?? [];
  const stats = [
    [
      'Ongoing challenges',
      active.length,
      'Explore challenges',
      catalogPath + '?period=present',
      Trophy,
    ],
    ['Participant teams', teams.data?.length ?? 0, 'View teams', '/web/teams', UsersRound],
    ['Host teams', hosts.data?.length ?? 0, 'Manage teams', '/web/challenge-host-teams', Flag],
  ] as const;
  const error = challenges.error || teams.error || hosts.error;
  return (
    <>
      <div className="between wrap">
        <div>
          <Heading>Dashboard</Heading>
          <p className="subtitle">Follow your challenges and manage the teams you work with.</p>
        </div>
        <Link className="btn" to="/web/host-analytics">
          <ChartColumn size={17} />
          Host analytics
        </Link>
      </div>
      {location.state?.alert && (
        <p role="alert" className="failure">
          {String(location.state.alert)}
        </p>
      )}
      {error ? (
        <Failure
          error={error}
          retry={() => {
            challenges.refetch();
            teams.refetch();
            hosts.refetch();
          }}
        />
      ) : challenges.isPending || teams.isPending || hosts.isPending ? (
        <Loading />
      ) : (
        <>
          <section className="summary">
            {stats.map(([title, total, label, href, Icon]) => (
              <Link key={title} to={href} className="panel">
                <span className="row muted">
                  <Icon size={20} />
                  {title}
                </span>
                <b>{total}</b>
                <span className="between">
                  {label}
                  <ArrowRight size={17} />
                </span>
              </Link>
            ))}
          </section>
          <div className="challenge-layout dashboard">
            <div>
              <div className="between">
                <h2>Recent challenges</h2>
                <Link to={catalogPath}>
                  View all <ArrowRight size={15} />
                </Link>
              </div>
              {active.slice(0, 3).map((c) => (
                <Link key={c.id} className="recent" to={challengePath(c.id)}>
                  <Cover data={c} />
                  <span>
                    {c.title}
                    <small>
                      <Deadline data={c} />
                    </small>
                  </span>
                  <ChevronRight size={16} />
                </Link>
              ))}
              {active.length === 0 && <p>No ongoing challenges.</p>}
            </div>
            <aside className="panel">
              <div className="symbol">
                <Flag size={22} />
              </div>
              <h2>Host a challenge</h2>
              <p>
                Choose your team, configure the evaluation and invite others to test their models.
              </p>
              <Link className="btn primary" to="/web/challenge-host-teams">
                Choose host team <ArrowRight size={16} />
              </Link>
            </aside>
          </div>
        </>
      )}
    </>
  );
}
