import { Heading } from '../ui/heading';
import { Link, useSearchParams } from 'react-router';
import { ArrowLeft, ArrowRight, Flag, Mail } from 'lucide-react';
import { useList, useSession, docs } from '../lib/api';
import { canManageTeam, type Team } from '../lib/challenge';
import { AuthRequired, Workspace } from '../ui/shell';
import { Loading, Failure, Empty, Away } from '../ui/common';
import './create.css';

const teamsPath = '/web/challenge-host-teams';
export default function Create() {
  return (
    <AuthRequired>
      <Workspace>
        <Setup />
      </Workspace>
    </AuthRequired>
  );
}
function Setup() {
  const { data: user } = useSession();
  const [q, set] = useSearchParams(),
    teams = useList<Team>('hosts/challenge_host_team/');
  if (teams.isPending) return <Loading />;
  if (teams.error) return <Failure error={teams.error} retry={teams.refetch} />;
  const available = teams.data.filter((t) => canManageTeam(t.members, user?.username));
  const team =
    available.find((t) => String(t.id) === q.get('team')) ??
    (q.has('team') ? undefined : available[0]);
  return (
    <>
      <div className="between wrap">
        <div>
          <Heading>Create a challenge</Heading>
          <p className="subtitle">
            Set up your challenge in a GitHub repository. EvalAI updates it each time you push.
          </p>
        </div>
        <Link className="btn small" to={teamsPath}>
          <ArrowLeft size={15} />
          Host teams
        </Link>
      </div>
      {!team ? (
        <Empty
          title={
            teams.data.length ? 'Choose a host team with write access' : 'Create a host team first'
          }
        >
          <Link className="btn primary" to={teamsPath}>
            Go to host teams
          </Link>
        </Empty>
      ) : (
        <div className="challenge-layout setup">
          <section>
            <h2>Connect a repository</h2>
            <ol>
              <li>
                <h3>Start from the EvalAI template</h3>
                <p>
                  Create a repository from the template. Follow its instructions for storing the
                  GitHub token as an Actions secret named <code>AUTH_TOKEN</code>.
                </p>
                <Away href="https://github.com/Cloud-CV/EvalAI-Starters">
                  Open starter repository
                </Away>
              </li>
              <li>
                <h3>Choose the host team and server</h3>
                <p>
                  Set <code>host_team_pk</code> to {team.id} for this server. Configure{' '}
                  <code>evalai_host_url</code> for the intended environment. Store the{' '}
                  <Link to="/web/profile/auth-token">EvalAI token</Link> in a protected secret for{' '}
                  <code>evalai_user_auth_token</code>. Keep credentials out of source control.
                </p>
              </li>
              <li>
                <h3>Define the benchmark</h3>
                <p>
                  Set the task, dates, phases, data splits, submission limits, scoring rules and
                  evaluation script in your configuration.
                </p>
                <Away href={docs + '02-for-challenge-hosts/configuration/challenge-config.html'}>
                  Configuration guide
                </Away>
              </li>
              <li>
                <h3>Sync the challenge</h3>
                <p>
                  Push your changes to the <code>challenge</code> branch. If the build fails, check
                  the workflow log and configuration issue before retrying. New challenges stay
                  private until EvalAI approves them and you publish them.
                </p>
              </li>
              <li>
                <h3>Request a review</h3>
                <p>
                  Run a test submission in every phase. Open Manage to request EvalAI approval,
                  confirm publication, and set registration. Use Get badge on Overview to share the
                  challenge’s EvalAI badge.
                </p>
                <Link to="/web/hosted-challenges">
                  Hosted challenges <ArrowRight size={15} />
                </Link>
              </li>
            </ol>
          </section>
          <aside className="stack">
            <section className="panel stack">
              <h3 className="row">
                <Flag size={19} />
                Selected host team
              </h3>
              <label>
                Host team
                <select value={team.id} onChange={(e) => set({ team: e.target.value })}>
                  {available.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.team_name}
                    </option>
                  ))}
                </select>
              </label>
              <p>Host team ID · {team.id}</p>
              <Link to={teamsPath} className="underline">
                Manage teams
              </Link>
            </section>
            <p className="support-note">
              <Mail size={17} />
              Contact team@eval.ai about hosting plans before launching a new challenge.
            </p>
            <Link to="/contact">
              Get help with setup <ArrowRight size={15} />
            </Link>
          </aside>
        </div>
      )}
    </>
  );
}
