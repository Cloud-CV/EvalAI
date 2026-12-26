import { useState, type FormEvent } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import { LockKeyhole, ArrowRight } from 'lucide-react';
import { ApiError, catalogPath, challengePath, request, useList, httpLink } from '../lib/api';
import { type Team, refresh, type ChallengeView } from '../lib/challenge';
import { day } from '../lib/model';
import { period } from '../lib/discovery';
import { Dialog, Failure, Loading } from '../ui/common';
import { Content } from '../ui/content';

export function closed(view: ChallengeView) {
  const state = period(view.challenge, view.now);
  return state === 'past' || (state === 'present' && !view.challenge.is_registration_open);
}
export function Participate({ view }: { view: ChallengeView }) {
  const { challenge: c, role, splits, phases, now } = view;
  const time = period(c, now);
  const schedule = challengePath(c.id, 'phases', role.featured);
  if (closed(view)) {
    const readable = splits.some(
      (s) => role.host || (s.visibility === 3 && phases.some((p) => p.id === s.challenge_phase)),
    );
    return (
      <section className="closure">
        <div className="lock">
          <LockKeyhole size={26} />
        </div>
        <h2>Registration is closed</h2>
        <p>
          {time === 'past'
            ? 'This challenge ended on ' + day(c.end_date) + '.'
            : 'This challenge is still running for registered teams.'}{' '}
          New teams can no longer join.
        </p>
        <div className="actions">
          <Link
            className="btn primary"
            to={readable ? challengePath(c.id, 'leaderboard', role.featured) : catalogPath}
          >
            {readable ? 'View leaderboard' : 'Browse challenges'} <ArrowRight size={16} />
          </Link>
          <Link className="btn" to={schedule}>
            View phases
          </Link>
        </div>
      </section>
    );
  }
  if (time === 'future')
    return (
      <section className="empty">
        <h2>Registration opens {day(c.start_date)}</h2>
        <Link className="btn" to={schedule}>
          View schedule
        </Link>
      </section>
    );
  if (role.guest) {
    const next = '?next=' + encodeURIComponent(challengePath(c.id, 'participate'));
    return (
      <div className="panel">
        <h2>Participate</h2>
        <p>Sign in to join this challenge with a participant team.</p>
        <div className="actions">
          <Link className="btn primary" to={'/auth/login' + next}>
            Sign in to participate
          </Link>
          <Link className="btn" to={'/auth/signup' + next}>
            Create account
          </Link>
        </div>
      </div>
    );
  }
  return <Join view={view} />;
}

export function TeamForm({
  initial,
  onSave,
  host = false,
}: {
  initial?: Team;
  onSave: (team: Team) => void;
  host?: boolean;
}) {
  const [name, setName] = useState(initial?.team_name || '');
  const [url, setURL] = useState(initial?.team_url || '');
  const canSave = Boolean(
    name.trim() &&
    (!url.trim() || httpLink(url.trim())) &&
    (!initial || initial.team_name !== name.trim() || (initial.team_url ?? '') !== url.trim()),
  );
  const submit = useMutation({
    mutationFn: (body: Record<string, FormDataEntryValue>) =>
      request<Team>(
        (host
          ? initial
            ? 'hosts/challenge_host_team/'
            : 'hosts/create_challenge_host_team'
          : 'participants/participant_team') +
          (initial ? (host ? String(initial.id) : '/' + initial.id) : ''),
        initial ? 'PATCH' : 'POST',
        body,
      ),
    onSuccess: async (t) => {
      await refresh();
      onSave(t);
    },
  });
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (canSave && !submit.isPending)
      submit.mutate({ team_name: name.trim(), team_url: url.trim() });
  }
  return (
    <form className="stack" onSubmit={save}>
      <label>
        Team name
        <input
          name="team_name"
          required
          maxLength={100}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label>
        Team URL (optional)
        <input
          type="url"
          pattern="https?://.+"
          name="team_url"
          maxLength={1000}
          value={url}
          onChange={(e) => setURL(e.target.value)}
          placeholder="https://"
        />
      </label>
      {submit.error && <Failure error={submit.error} />}
      <button className="btn primary" disabled={!canSave || submit.isPending}>
        {initial ? 'Save changes' : 'Create team'}
      </button>
    </form>
  );
}
function Join({ view }: { view: ChallengeView }) {
  const c = view.challenge;
  const navigate = useNavigate();
  const teams = useList<Team>('participants/participant_team');
  const [params] = useSearchParams();
  const [agreed, agree] = useState(false);
  const [choice, setChoice] = useState(params.get('team') || ''),
    [modal, show] = useState<'terms' | 'team' | null>(null);
  const selected = teams.data?.find((t) => String(t.id) === choice) ?? teams.data?.[0];
  const apply = useMutation({
    mutationFn: async () => {
      const fresh = await request<typeof c>('challenges/challenge/' + c.id + '/');
      if (!fresh.is_registration_open || period(fresh) !== 'present') {
        show(null);
        await refresh();
        throw new ApiError(406, 'Registration is closed.');
      }
      if (!selected) throw new ApiError(400, 'Choose a team.');
      await request(
        'challenges/challenge/' + c.id + '/participant_team/' + selected.id,
        'POST',
        {},
      );
    },
    onSuccess: async () => {
      show(null);
      await refresh();
      navigate(challengePath(c.id, 'submission'), { replace: true });
    },
  });
  if (teams.isPending) return <Loading />;
  if (teams.error) return <Failure error={teams.error} retry={teams.refetch} />;
  return (
    <div className="two">
      <section className="stack">
        <h2>Participate</h2>
        <p>Choose a participant team or create one to get started.</p>
        {teams.data.length > 0 && (
          <label>
            Participant team
            <select value={selected?.id} onChange={(e) => setChoice(e.target.value)}>
              {teams.data.map((t) => (
                <option key={t.id} value={t.id}>
                  {t.team_name}
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="row wrap">
          {selected && (
            <button
              className="btn primary"
              onClick={() => {
                apply.reset();
                agree(false);
                show('terms');
              }}
            >
              Join challenge
            </button>
          )}
          <button className="btn" onClick={() => show('team')}>
            Create a team
          </button>
        </div>
        {modal === 'team' && (
          <Dialog title="Create a participant team" onClose={() => show(null)}>
            <TeamForm
              onSave={(team) => {
                setChoice(String(team.id));
                show(null);
              }}
            />
          </Dialog>
        )}
        {modal === 'terms' && selected && (
          <Dialog title={'Join with ' + selected.team_name} onClose={() => show(null)}>
            <Content html={c.terms_and_conditions} />
            <form
              className="stack"
              onSubmit={(e) => {
                e.preventDefault();
                if (agreed && !apply.isPending) apply.mutate();
              }}
            >
              <label>
                <input
                  type="checkbox"
                  required
                  checked={agreed}
                  onChange={(e) => agree(e.target.checked)}
                />
                I agree to the challenge terms
              </label>
              {apply.error && <Failure error={apply.error} />}
              <div className="actions">
                <button type="button" className="btn" onClick={() => show(null)}>
                  Cancel
                </button>
                <button className="btn primary" disabled={apply.isPending || !agreed}>
                  Confirm participation
                </button>
              </div>
            </form>
          </Dialog>
        )}
      </section>
      <aside className="panel stack">
        <h3>Before you join</h3>
        <p>
          {c.require_complete_profile
            ? 'Every team member needs a complete profile.'
            : 'Review your team details before joining.'}{' '}
          {c.max_team_members ? 'Limit of ' + c.max_team_members + ' members per team.' : ''}
        </p>
        <p>
          {c.manual_participant_approval
            ? 'New teams need host approval before submitting.'
            : 'Eligible teams can submit without manual approval.'}
        </p>
        <div className="row">
          <Link className="underline" to="/web/profile">
            Review profile
          </Link>
          <Link className="underline" to="/web/teams">
            My teams
          </Link>
        </div>
      </aside>
    </div>
  );
}
