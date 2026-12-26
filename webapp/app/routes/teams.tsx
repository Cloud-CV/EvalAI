import { Heading } from '../ui/heading';
import { useState } from 'react';
import { Link, useLocation } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import { Plus, Mail, Pencil, UsersRound } from 'lucide-react';
import { useList, useSession, request, catalogPath } from '../lib/api';
import { canManageTeam, refresh, type Team } from '../lib/challenge';
import { Workspace, AuthRequired } from '../ui/shell';
import { Loading, Failure, Empty, Dialog, Away } from '../ui/common';
import { TeamForm } from '../features/participate';

type Edit = { kind: 'create' } | { kind: 'edit' | 'invite' | 'leave'; team: Team };
export default function Teams() {
  const host = useLocation().pathname === '/web/challenge-host-teams';
  return (
    <AuthRequired>
      <Workspace>
        <TeamList key={String(host)} host={host} />
      </Workspace>
    </AuthRequired>
  );
}
function TeamList({ host }: { host: boolean }) {
  const { data: user } = useSession();
  const manages = (t: Team) => !host || canManageTeam(t.members, user?.username);
  const teams = useList<Team>(
    host ? 'hosts/challenge_host_team/' : 'participants/participant_team',
  );
  const [page, setPage] = useState(1);
  const [query, setQuery] = useState(''),
    [edit, open] = useState<Edit | null>(null),
    [notice, say] = useState('');
  const action = useMutation({
    mutationFn: ({ team, email }: { team: Team; email?: string }) =>
      email
        ? request(
            (host ? 'hosts/challenge_host_teams/' : 'participants/participant_team/') +
              team.id +
              '/invite',
            'POST',
            { email },
          )
        : request(
            (host
              ? 'hosts/remove_self_from_challenge_host/'
              : 'participants/remove_self_from_participant_team/') + team.id,
            'DELETE',
          ),
    onSuccess: async (_, variables) => {
      await refresh();
      say(
        variables.email
          ? variables.email + ' was added to ' + variables.team.team_name + '.'
          : 'You left ' + variables.team.team_name + '.',
      );
      open(null);
    },
  });
  const listed = (teams.data || [])
    .filter((t) =>
      [t.team_name, t.created_by, ...t.members.map((m) => m.member_name || m.user)]
        .join(' ')
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
    )
    .sort((a, b) => b.id - a.id);
  const pageSize = 8,
    total = Math.ceil(listed.length / pageSize),
    current = Math.max(1, Math.min(page, total));
  const shown = listed.slice(pageSize * (current - 1), pageSize * current);
  function start(edit: Edit) {
    action.reset();
    say('');
    open(edit);
  }
  const create = (
    <button className="btn primary" onClick={() => start({ kind: 'create' })}>
      <Plus size={17} />
      Create team
    </button>
  );
  return (
    <div className="stack">
      <div className="between wrap">
        <div>
          <Heading>{host ? 'Host teams' : 'Participant teams'}</Heading>
          <p className="subtitle">
            {host
              ? 'Invite collaborators and run challenges together.'
              : 'Choose who you compete with and manage team details.'}
          </p>
        </div>
        {create}
      </div>
      {notice && (
        <div className="notice" role="status">
          {notice}
        </div>
      )}
      {teams.isPending ? (
        <Loading />
      ) : teams.error ? (
        <Failure error={teams.error} retry={teams.refetch} />
      ) : !teams.data.length ? (
        <Empty title={host ? 'Create your first host team' : 'Create your first participant team'}>
          <p>Start a team and invite existing EvalAI users by email.</p>
        </Empty>
      ) : (
        <>
          <div className="between wrap">
            <b>
              {listed.length} of {teams.data.length} teams
            </b>
            <input
              type="search"
              aria-label="Search teams"
              placeholder="Search teams or members"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                setPage(1);
              }}
            />
          </div>
          {shown.map((t) => (
            <article className="panel stack" key={t.id}>
              <div className="between wrap">
                <div className="row">
                  <UsersRound size={22} />
                  <h2>{t.team_name}</h2>
                </div>
                <div className="row">
                  {manages(t) && (
                    <button
                      className="btn small"
                      onClick={() => start({ kind: 'invite', team: t })}
                    >
                      <Mail size={15} />
                      Invite
                    </button>
                  )}
                  {(host ? manages(t) : user?.username === t.created_by) && (
                    <button className="btn small" onClick={() => start({ kind: 'edit', team: t })}>
                      <Pencil size={15} />
                      Edit
                    </button>
                  )}
                </div>
              </div>
              <div className="row wrap">
                <p>Created by {t.created_by}</p>
                <span className="tag">Team ID {t.id}</span>
                {t.team_url && <Away href={t.team_url}>Team website</Away>}
              </div>
              <div className="table-wrap stacked-table">
                <table>
                  <thead>
                    <tr>
                      <th>Member</th>
                      <th>{host ? 'Permissions' : 'Email'}</th>
                      <th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {t.members.map((m) => (
                      <tr key={m.member_name || m.user}>
                        <td data-label="Member">{m.member_name || m.user}</td>
                        <td data-label={host ? 'Permissions' : 'Email'}>
                          {host ? m.permissions : m.email}
                        </td>
                        <td data-label="Status">{m.status}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="between wrap">
                {manages(t) && (
                  <Link
                    to={host ? '/web/challenge-create?team=' + t.id : catalogPath + '?team=' + t.id}
                  >
                    {host ? 'Create challenge' : 'Find a challenge'}
                  </Link>
                )}
                <button className="link" onClick={() => start({ kind: 'leave', team: t })}>
                  Leave team
                </button>
              </div>
            </article>
          ))}
          {total > 1 && (
            <nav className="actions" aria-label="Team pages">
              <button
                disabled={current === 1}
                className="btn small"
                onClick={() => setPage(current - 1)}
              >
                Previous
              </button>
              Page {current} of {total}
              <button
                className="btn small"
                disabled={current === total}
                onClick={() => setPage(current + 1)}
              >
                Next
              </button>
            </nav>
          )}
          {!listed.length && <Empty title="No teams match your search" />}
        </>
      )}
      {edit && (
        <Dialog
          title={
            edit.kind === 'leave'
              ? 'Leave ' + edit.team.team_name + '?'
              : edit.kind === 'invite'
                ? 'Invite to ' + edit.team.team_name
                : (edit.kind === 'create' ? 'Create ' : 'Edit ') +
                  (host ? 'host' : 'participant') +
                  ' team'
          }
          onClose={() => open(null)}
        >
          {edit.kind === 'invite' ? (
            <form
              className="stack"
              onSubmit={(e) => {
                e.preventDefault();
                action.mutate({
                  team: edit.team,
                  email: String(new FormData(e.currentTarget).get('email')),
                });
              }}
            >
              <p>
                Enter the email of an existing EvalAI user. They will get{' '}
                {host
                  ? 'write access to this team’s challenges'
                  : 'access to this team’s shared submissions'}{' '}
                immediately.
              </p>
              <label>
                Email
                <input type="email" required name="email" />
              </label>
              <button className="btn primary" disabled={action.isPending}>
                Add member
              </button>
            </form>
          ) : edit.kind === 'leave' ? (
            <>
              <p>You’ll lose access to this team and its shared work.</p>
              <div className="actions">
                <button className="btn" onClick={() => open(null)}>
                  Cancel
                </button>
                <button
                  className="btn danger"
                  disabled={action.isPending}
                  onClick={() => action.mutate({ team: edit.team })}
                >
                  Leave team
                </button>
              </div>
            </>
          ) : (
            <TeamForm
              initial={edit.kind === 'edit' ? edit.team : undefined}
              host={host}
              onSave={() => {
                setQuery('');
                if (edit.kind === 'create') setPage(1);
                say('Team saved.');
                open(null);
              }}
            />
          )}
          {action.error && <Failure error={action.error} />}
        </Dialog>
      )}
    </div>
  );
}
