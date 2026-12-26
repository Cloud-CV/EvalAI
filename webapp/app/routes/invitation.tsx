import { Heading } from '../ui/heading';
import { Link, useParams } from 'react-router';
import { MailOpen } from 'lucide-react';
import { useMutation } from '@tanstack/react-query';
import { ApiError, catalogPath, challengePath, request, useResource, useSession } from '../lib/api';
import { Header } from '../ui/shell';
import { Failure, Loading } from '../ui/common';
import { Password } from '../ui/password';
import './auth.css';

type Invitation = {
  registration: boolean;
  email: string;
  challenge_title: string;
  challenge_id: number;
  challenge_host_team_name: string;
  user_details: { username: string };
};
function Invite({ token }: { token: string }) {
  const valid = /^[a-z0-9_-]{1,200}$/i.test(token);
  const path = 'challenges/' + token + '/accept-invitation/';
  const { data: user, isPending } = useSession();
  const invite = useResource<Invitation>(path, valid);
  const accept = useMutation({
    mutationFn: (form: FormData) => {
      const { first_name, last_name, password, confirmation } = Object.fromEntries(form);
      if (password !== confirmation) throw new ApiError(400, 'The passwords do not match.');
      return request(path, 'PATCH', password ? { first_name, last_name, password } : {});
    },
  });
  const data = invite.data;
  if (valid && (invite.isLoading || isPending)) return <Loading label="Loading invitation…" />;
  if (!data)
    return (
      <>
        <Heading>Invitation unavailable</Heading>
        <p>
          {invite.error instanceof ApiError && invite.error.status !== 404
            ? invite.error.message
            : 'Ask the host for a current invitation link.'}
        </p>
        <Link to={catalogPath} className="btn">
          Browse challenges
        </Link>
      </>
    );
  const next = challengePath(data.challenge_id, 'participate');
  if (accept.isSuccess)
    return (
      <div className="stack">
        <Heading>Invitation accepted</Heading>
        <p>
          Join {data.challenge_title} with a participant team.
          {data.registration
            ? ' Sign in with the username ' + data.user_details.username + '.'
            : ''}
        </p>
        <Link
          className="btn primary"
          to={user ? next : '/auth/login?next=' + encodeURIComponent(next)}
        >
          {user ? 'Continue to challenge' : 'Sign in'}
        </Link>
      </div>
    );
  const other =
    user && (data.registration || user.email.toLowerCase() !== data.email.toLowerCase());
  return (
    <>
      <div className="symbol">
        <MailOpen size={22} />
      </div>
      <Heading>Accept invitation</Heading>
      <p>
        {data.challenge_host_team_name} invited you to <strong>{data.challenge_title}</strong>.
      </p>
      <p>Invited address · {data.email}</p>
      {other ? (
        <p>
          Sign out, then reopen the invitation to continue with this address.{' '}
          <Link className="underline" to="/auth/logout">
            Sign out
          </Link>
        </p>
      ) : !data.registration && !user ? (
        <Link
          className="btn primary"
          to={'/auth/login?next=' + encodeURIComponent('/accept-invitation/' + token)}
        >
          Sign in to accept
        </Link>
      ) : (
        <form
          className="stack"
          onSubmit={(event) => {
            event.preventDefault();
            accept.mutate(new FormData(event.currentTarget));
          }}
        >
          {data.registration && (
            <>
              <label>
                First name
                <input
                  type="text"
                  name="first_name"
                  required
                  maxLength={30}
                  // oxlint-disable-next-line jsx-a11y/autocomplete-valid -- Standard HTML name token checked in invitation.spec.ts.
                  autoComplete="given-name"
                />
              </label>
              <label>
                Last name
                <input
                  type="text"
                  name="last_name"
                  required
                  maxLength={150}
                  // oxlint-disable-next-line jsx-a11y/autocomplete-valid -- Standard HTML name token checked in invitation.spec.ts.
                  autoComplete="family-name"
                />
              </label>
              <Password label="Password" name="password" />
              <Password label="Confirm password" name="confirmation" />
            </>
          )}
          {accept.error && <Failure error={accept.error} />}
          <button className="btn primary" disabled={accept.isPending}>
            Accept invitation
          </button>
        </form>
      )}
    </>
  );
}
export default function InvitationRoute() {
  const { invitationKey = '' } = useParams();
  return (
    <>
      <Header />
      <main id="page" className="sign">
        <aside>
          <div>
            <small>Challenge invitation</small>
            <h2>Join a research challenge.</h2>
            <p>After you accept, choose a participant team and review the rules to register.</p>
          </div>
          <div className="mountain" aria-hidden="true" />
        </aside>
        <section>
          <Invite token={invitationKey} key={invitationKey} />
        </section>
      </main>
    </>
  );
}
