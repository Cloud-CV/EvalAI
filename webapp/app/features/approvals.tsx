import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { request, useResource } from '../lib/api';
import { refresh, type Team } from '../lib/challenge';
import { challengeApiPath } from '../lib/entries';
import { Dialog, Failure, Loading } from '../ui/common';

export function Approvals({ id }: { id: number }) {
  const [text, setText] = useState(''),
    [filter, setFilter] = useState('All'),
    [selected, select] = useState<number>();
  const [notice, notify] = useState('');
  const teams = useResource<{ participant_teams: Team[] }>(
    'challenges/challenge/' + id + '/get_participant_teams/',
  );
  const totals = useResource<Record<number, number>>(challengeApiPath(id) + 'teams/counts/');
  const update = useMutation({
    mutationFn: (t: Team) =>
      request(challengeApiPath(id) + 'teams/' + t.id + '/approval/', 'PUT', {
        approved: !t.approved,
      }),
    onSuccess: async (_, t) => {
      await refresh();
      select(undefined);
      notify(t.team_name + (t.approved ? ' moved to pending.' : ' approved.'));
    },
  });
  if (teams.error || totals.error)
    return (
      <Failure
        error={teams.error || totals.error}
        retry={() => {
          teams.refetch();
          totals.refetch();
        }}
      />
    );
  if (!teams.data || !totals.data) return <Loading />;
  const rows = teams.data.participant_teams,
    team = rows.find((t) => t.id === selected),
    count = team ? (totals.data[team.id] ?? 0) : 0;
  const match = (s: string) => s.toLowerCase().includes(text.trim().toLowerCase());
  const visible = rows.filter(
    (t) =>
      (filter === 'All' || Boolean(t.approved) === (filter === 'Approved')) &&
      (match(t.team_name) || t.members.some((m) => match(m.member_name) || match(m.email || ''))),
  );
  const locked = Boolean(team?.approved && count);
  const close = () => {
    if (!update.isPending) select(undefined);
  };
  return (
    <div className="stack">
      <div className="between wrap">
        <div>
          <h2>Team approval</h2>
          <p>
            {rows.filter((t) => !t.approved).length} pending · {rows.length} registered
          </p>
        </div>
        <div className="row wrap">
          <input
            type="search"
            aria-label="Search teams or members"
            placeholder="Search teams or members"
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
          <select
            aria-label="Approval status"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          >
            {['All', 'Pending', 'Approved'].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </select>
        </div>
      </div>
      {notice && <p role="status">{notice}</p>}
      {visible.length ? (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {['Team', 'Members', 'Submissions', 'Approval', 'Review'].map((h) => (
                  <th key={h}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {visible.map((t) => (
                <tr key={t.id}>
                  <td>{t.team_name}</td>
                  <td>{t.members.length}</td>
                  <td>{totals.data[t.id] ?? 0}</td>
                  <td>
                    <span className={'tag ' + (t.approved ? 'positive' : '')}>
                      {t.approved ? 'Approved' : 'Pending'}
                    </span>
                  </td>
                  <td>
                    <button
                      aria-label={'Review ' + t.team_name}
                      className="btn small"
                      onClick={() => {
                        update.reset();
                        select(t.id);
                      }}
                    >
                      Review
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p>No teams match your filters.</p>
      )}
      {team && (
        <Dialog onClose={close} title={team.team_name}>
          <p>
            {team.approved ? 'Approved' : 'Pending approval'} · {count}{' '}
            {count === 1 ? 'submission' : 'submissions'}
          </p>
          <div className="stack">
            {team.members.map((m) => (
              <div key={m.member_name}>
                <strong>{m.member_name}</strong>
                <p>
                  {[m.first_name, m.last_name].filter(Boolean).join(' ')} {m.email}
                </p>
                <small>
                  {m.profile?.affiliation || m.profile?.university || 'No affiliation supplied'}
                </small>
              </div>
            ))}
          </div>
          <p>
            {locked
              ? 'You can’t revoke approval after a submission in any phase.'
              : team.approved
                ? 'Revoking approval will prevent this team from submitting.'
                : 'Approving this team allows submissions in eligible phases.'}
          </p>
          {update.error && <Failure error={update.error} />}
          <div className="actions">
            <button className="btn" onClick={close}>
              Cancel
            </button>
            <button
              className="btn primary"
              disabled={locked || update.isPending}
              onClick={() => update.mutate(team)}
            >
              {team.approved ? 'Revoke approval' : 'Approve team'}
            </button>
          </div>
        </Dialog>
      )}
    </div>
  );
}
