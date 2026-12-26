import { Heading } from '../ui/heading';
import { useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import { ArrowLeft, ArrowRight, Flag, Mail, Plus, Upload } from 'lucide-react';
import { useList, useSession, challengePath, request, docs } from '../lib/api';
import { refresh, canManageTeam, type Team } from '../lib/challenge';
import { domains } from '../lib/model';
import { AuthRequired, Workspace } from '../ui/shell';
import { Loading, Failure, Empty, Dialog, Away } from '../ui/common';
import { inputTime, zone } from '../features/manage/config';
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
  const [open, show] = useState<'draft' | 'zip'>();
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
            Start a private draft with your host team or use the official GitHub workflow.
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
        <>
          <section className="starter between wrap">
            <div>
              <h2>Set up a challenge</h2>
              <p>
                Begin with development and final phases or import a configuration archive. Test your
                evaluation before requesting review.
              </p>
            </div>
            <div className="row wrap">
              <button className="btn" onClick={() => show('zip')}>
                <Upload size={16} />
                Import ZIP
              </button>
              <button className="btn primary" onClick={() => show('draft')}>
                <Plus size={17} />
                Create a draft
              </button>
            </div>
          </section>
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
                    Push your changes to the <code>challenge</code> branch. If the build fails,
                    check the workflow log and configuration issue before retrying. GitHub Actions
                    needs a reachable EvalAI server. Local drafts stay here until you configure that
                    connection.
                  </p>
                </li>
                <li>
                  <h3>Request a review</h3>
                  <p>
                    Run a test submission in every phase. Open Manage to request EvalAI approval,
                    confirm publication, and set registration. Use Get badge on Overview to share
                    the challenge’s EvalAI badge.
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
          {open && <NewChallenge team={team} zip={open === 'zip'} close={() => show(undefined)} />}
        </>
      )}
    </>
  );
}

function NewChallenge({ team, zip, close }: { team: Team; zip: boolean; close: () => void }) {
  const nav = useNavigate();
  const path = 'next/teams/' + team.id + '/create/';
  const start = new Date(Date.now() - 60_000),
    end = new Date(start.getTime() + 90 * 86400_000);
  const validate = useMutation({
    mutationFn: (data: FormData) =>
      request<{ title: string; phases: number; splits: number }>(path, 'POST', data),
  });
  const create = useMutation({
    mutationFn: (data: FormData) => {
      if (zip) {
        data.set('mode', 'create');
        return request<{ id: number }>(path, 'POST', data);
      }
      const body = Object.fromEntries(data);
      for (const k of ['start_date', 'end_date']) body[k] = new Date(String(body[k])).toISOString();
      return request<{ id: number }>(path, 'POST', body);
    },
    onSuccess: async (result) => {
      await refresh();
      nav(challengePath(result.id, 'manage'));
    },
  });
  const busy = create.isPending || validate.isPending;
  return (
    <Dialog
      title={zip ? 'Import configuration' : 'Create a draft'}
      onClose={() => {
        if (!busy) close();
      }}
      wide
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          const data = new FormData(e.currentTarget);
          if (zip && !validate.data) {
            data.set('mode', 'validate');
            validate.mutate(data);
          } else create.mutate(data);
        }}
      >
        <p>{team.team_name} · Private until approved and published</p>
        {zip ? (
          <>
            <label>
              Challenge ZIP
              <input
                required
                type="file"
                name="zip_configuration"
                accept=".zip"
                onChange={() => {
                  validate.reset();
                  create.reset();
                }}
                disabled={busy}
              />
              <small>
                Include challenge_config.yaml, HTML files, annotations and the evaluation archive.
              </small>
            </label>
            {validate.data && (
              <div className="panel">
                <h3>{validate.data.title}</h3>
                <p>
                  {validate.data.phases} phases · {validate.data.splits} split mappings
                </p>
              </div>
            )}
          </>
        ) : (
          <>
            <label>
              Challenge title
              <input required name="title" maxLength={100} pattern=".*\S.*" />
            </label>
            <label>
              Domain
              <select required name="domain">
                {Object.entries(domains).map(([v, label]) => (
                  <option value={v} key={v}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Local evaluator
              <select name="local_evaluator" defaultValue="binary">
                <option value="binary">Binary accuracy · 8 predictions</option>
                <option value="lines">Matching lines · EvalAI example 1</option>
              </select>
              <small>
                Matching lines starts with the numbers 1 to 10. Replace annotations separately for
                each phase. The evaluator stays fixed after creation.
              </small>
            </label>
            <label>
              Short description
              <textarea name="short_description" maxLength={500} rows={3} />
            </label>
            <div className="two">
              <label>
                Starts
                <input
                  name="start_date"
                  type="datetime-local"
                  required
                  defaultValue={inputTime(start.toISOString())}
                />
              </label>
              <label>
                Ends
                <input
                  name="end_date"
                  type="datetime-local"
                  required
                  defaultValue={inputTime(end.toISOString())}
                />
              </label>
            </div>
            <p>Times are in {zone()}. Set phase limits, metrics and visibility in Manage.</p>
          </>
        )}
        {(validate.error || create.error) && <Failure error={validate.error || create.error} />}
        <div className="row wrap">
          <button className="btn" type="button" disabled={busy} onClick={close}>
            Cancel
          </button>
          <button className="btn primary" disabled={busy}>
            {busy
              ? 'Working…'
              : zip && !validate.data
                ? 'Validate configuration'
                : 'Create private draft'}
          </button>
        </div>
      </form>
    </Dialog>
  );
}
