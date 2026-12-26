import { Heading } from '../ui/heading';
import { useEffect, useState } from 'react';
import { useMutation } from '@tanstack/react-query';
import { Link, NavLink, useParams, useNavigate, useSearchParams } from 'react-router';
import {
  ArrowRight,
  Check,
  LockKeyhole,
  Mail,
  MailCheck,
  MailWarning,
  Pencil,
  ShieldCheck,
} from 'lucide-react';
import {
  type Profile,
  cache,
  request,
  useResource,
  endPrivateSession,
  useSession,
  ApiError,
  localPath,
} from '../lib/api';
import { download } from '../lib/files';
import { AuthRequired, Workspace } from '../ui/shell';
import { Dialog, Failure } from '../ui/common';
import { NewPassword, Password } from '../ui/password';
import Missing from './missing';
import './profile.css';

const fields = {
  first_name: 'First name',
  last_name: 'Last name',
  affiliation: 'Affiliation',
  university: 'University',
  address_street: 'Street address',
  address_city: 'City',
  address_state: 'State or region',
  address_country: 'Country',
  github_url: 'GitHub URL',
  google_scholar_url: 'Google Scholar URL',
  linkedin_url: 'LinkedIn URL',
};
type Field = keyof typeof fields;
const optional: Field[] = ['affiliation', 'github_url', 'google_scholar_url', 'linkedin_url'];
const base = '/web/profile/';
export function Verify({ user }: { user: Profile }) {
  const [params] = useSearchParams();
  const status = useResource<{ verified: boolean; pending_email: string | null }>('next/verified/');
  const pending = status.data?.pending_email;
  const [until, setUntil] = useState(0),
    [now, setNow] = useState(() => Date.now());
  const update = useMutation({
    mutationFn: async (email: string) => {
      await request(
        email ? 'accounts/user/update_email/' : 'accounts/user/resend_email_verification/',
        'POST',
        email ? { email } : {},
      );
      await cache.invalidateQueries({ queryKey: ['next/verified/'] });
      setNow(Date.now());
      setUntil(Date.now() + 60000);
    },
  });
  const waiting = now < until;
  useEffect(() => {
    if (waiting) {
      const id = setInterval(() => setNow(Date.now()), 1000);
      return () => clearInterval(id);
    }
  }, [waiting]);
  // A link sent to another address replaces the one that failed.
  const bounced = user.email_bounced && (!pending || pending === user.email);
  const verified = status.data?.verified && !pending && !bounced;
  // Nothing was sent that could arrive, so a new address comes first.
  const needed = bounced || (status.data && !verified && !pending);
  const Icon = bounced ? MailWarning : verified ? MailCheck : Mail;
  return (
    <section className="panel verify">
      <div className={'symbol ' + (bounced ? 'bad' : verified ? 'good' : '')}>
        <Icon size={22} aria-hidden />
      </div>
      <div className="stack">
        <div>
          <h2>
            {bounced ? 'Email delivery failed' : verified ? 'Email verified' : 'Verify your email'}
          </h2>
          <p>
            {bounced ? (
              <>
                We couldn’t reach <strong>{user.email}</strong>. Enter an address that works.
              </>
            ) : pending ? (
              <>
                We sent a link to <strong>{pending}</strong>. Open it to verify your address.
                {pending !== user.email && ' Your current address stays active until then.'}
              </>
            ) : verified ? (
              <>
                Your account uses <strong>{user.email}</strong>.
              </>
            ) : (
              needed && 'Enter your email address, and we’ll send you a link.'
            )}
          </p>
        </div>
        {status.error && <Failure error={status.error} retry={status.refetch} />}
        {update.error && <Failure error={update.error} />}
        {update.isSuccess && (
          <p role="status" className="sent">
            <Check size={16} aria-hidden /> Check your inbox for the verification link.
          </p>
        )}
        <div className="row wrap">
          {pending && (
            <button
              className="btn"
              disabled={update.isPending || waiting}
              onClick={() => update.mutate('')}
            >
              {waiting
                ? 'Resend in ' + Math.ceil((until - now) / 1000) + 's'
                : 'Resend verification'}
            </button>
          )}
          <Link className={'btn ' + (needed ? '' : 'primary')} to={localPath(params.get('next'))}>
            Continue <ArrowRight size={16} aria-hidden />
          </Link>
        </div>
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const form = e.currentTarget;
          update.mutate(String(new FormData(form).get('email')), {
            onSuccess: () => form.reset(),
          });
        }}
      >
        {!needed && <h3>{verified ? 'Change your address' : 'Wrong address?'}</h3>}
        <div className="new-address">
          <label>
            New email
            <input name="email" required type="email" autoComplete="email" />
          </label>
          <button className={'btn ' + (needed ? 'primary' : '')} disabled={update.isPending}>
            Update address
          </button>
        </div>
        <small>We’ll send a verification link to the new address.</small>
      </form>
    </section>
  );
}
function NotificationChoice() {
  const path = 'next/notifications/';
  type Choice = { challenge_updates: boolean };
  const preference = useResource<Choice>(path);
  const save = useMutation({
    mutationFn: (value: boolean) => request<Choice>(path, 'PATCH', { challenge_updates: value }),
    onSuccess: (data) => cache.setQueryData([path], data),
  });
  return (
    <section className="panel stack">
      <h2>Email preferences</h2>
      <label className="row">
        <input
          type="checkbox"
          checked={preference.data?.challenge_updates ?? false}
          disabled={!preference.data || save.isPending}
          onChange={(e) => save.mutate(e.target.checked)}
        />
        Challenge updates
      </label>
      <p>
        Receive messages from hosts of challenges you’ve joined. You can turn these off at any time.
      </p>
      {save.isSuccess && <p role="status">Email preference saved.</p>}
      {(save.error || preference.error) && <Failure error={save.error || preference.error} />}
    </section>
  );
}
function Details({ user, edit }: { user: Profile; edit: boolean }) {
  const nav = useNavigate();
  const [params] = useSearchParams();
  const values = Object.values(user);
  const completion =
    100 -
    Math.floor(
      (values.filter((value) => value == null || value === '').length / values.length) * 100,
    );
  const [field, setField] = useState<Field | null>(edit ? 'affiliation' : null);
  const close = () => {
    setField(null);
    if (edit) nav(base + 'update-profile', { replace: true });
  };
  const save = useMutation({
    mutationFn: (body: Record<string, string>) => request('auth/user/', 'PATCH', body),
    onSuccess: async () => {
      await cache.invalidateQueries({ queryKey: ['session'] });
      close();
    },
  });
  return (
    <div className="stack">
      {(params.has('verify') || user.email_bounced) && <Verify user={user} />}
      <section className="panel">
        <div className="between wrap">
          <h2>Profile information</h2>
          <span className="tag">{completion}% complete</span>
        </div>
        <p className="muted">
          {user.is_profile_complete
            ? 'All required information is on file.'
            : 'Complete your name, university and address for challenges that require verified profile details.'}
        </p>
        {user.is_profile_fields_locked && (
          <p>Identity fields are locked during a challenge that requires complete profiles.</p>
        )}
        <div className="profile-fields">
          {(Object.keys(fields) as Field[]).map((k) => {
            const disabled = user.is_profile_fields_locked && !optional.includes(k);
            return (
              <div className="between" key={k}>
                <div>
                  <small>{fields[k]}</small>
                  <div>{user[k] || '—'}</div>
                </div>
                {disabled ? (
                  <LockKeyhole size={17} aria-label="Locked" />
                ) : (
                  <button
                    className="icon"
                    aria-label={'Edit ' + fields[k].toLowerCase()}
                    onClick={() => {
                      save.reset();
                      setField(k);
                    }}
                  >
                    <Pencil size={16} />
                  </button>
                )}
              </div>
            );
          })}
        </div>
        <Link to={base + 'update-profile?verify=1'}>Email verification and recovery</Link>
      </section>
      <NotificationChoice />
      {field && (
        <Dialog title={'Edit ' + fields[field].toLowerCase()} onClose={close}>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              save.mutate({ [field]: String(new FormData(e.currentTarget).get(field)).trim() });
            }}
          >
            <label>
              {fields[field]}
              <input
                required={!optional.includes(field)}
                type={field.endsWith('_url') ? 'url' : 'text'}
                pattern={field.endsWith('_url') ? 'https?://.+' : undefined}
                maxLength={field.endsWith('_url') ? 200 : 512}
                name={field}
                defaultValue={user[field] || ''}
              />
            </label>
            {save.error && <Failure error={save.error} />}
            <div className="actions">
              <button className="btn" type="button" onClick={close}>
                Cancel
              </button>
              <button className="btn primary" disabled={save.isPending}>
                Save changes
              </button>
            </div>
          </form>
        </Dialog>
      )}
    </div>
  );
}
function Token() {
  const [revealed, reveal] = useState(false),
    [open, show] = useState(false),
    [confirm, ask] = useState(false),
    [status, say] = useState('');
  const token = useMutation({
    gcTime: 0,
    mutationFn: async (renew: boolean) => {
      if (renew) await request('accounts/user/refresh_auth_token', 'POST');
      return request<{ token: string; expires_at: string }>('accounts/user/get_auth_token');
    },
  });
  function close() {
    reveal(false);
    show(false);
    token.reset();
    say('');
    ask(false);
  }
  return (
    <section className="panel stack">
      <ShieldCheck />
      <h2>API access</h2>
      <p>
        Use an API token with the EvalAI CLI. Keep it private. Anyone with this token can act on
        your behalf.
      </p>
      <div>
        <button
          className="btn primary"
          onClick={() => {
            show(true);
            token.mutate(false);
          }}
        >
          View token
        </button>
      </div>
      {open && (
        <Dialog title="API token" onClose={close}>
          {token.error ? (
            <Failure error={token.error} />
          ) : token.data ? (
            <div className="stack">
              <p>
                Expires{' '}
                <time dateTime={token.data.expires_at}>
                  {new Date(token.data.expires_at).toLocaleString(undefined, {
                    year: 'numeric',
                    month: 'short',
                    day: 'numeric',
                    hour: 'numeric',
                    minute: '2-digit',
                    timeZoneName: 'short',
                  })}
                </time>
              </p>
              {revealed ? (
                <pre>
                  <code>{token.data.token}</code>
                </pre>
              ) : (
                <div className="masked" aria-label="Hidden API token">
                  •••• •••• •••• ••••
                </div>
              )}
              {confirm ? (
                <>
                  <p>
                    Refreshing revokes your current API token. Update any jobs that depend on it.
                  </p>
                  <div className="actions">
                    <button className="btn" onClick={() => ask(false)}>
                      Cancel
                    </button>
                    <button
                      className="btn primary"
                      onClick={() => {
                        ask(false);
                        say('');
                        reveal(false);
                        token.mutate(true);
                      }}
                    >
                      Confirm refresh
                    </button>
                  </div>
                </>
              ) : (
                <div className="row wrap">
                  <button type="button" className="btn small" onClick={() => reveal(!revealed)}>
                    {revealed ? 'Hide token' : 'Show token'}
                  </button>
                  <button
                    className="btn small"
                    onClick={async () => {
                      try {
                        await navigator.clipboard.writeText(token.data.token);
                        say('Token copied.');
                      } catch {
                        say('Select and copy the token above.');
                      }
                    }}
                  >
                    Copy
                  </button>
                  <button
                    className="btn small"
                    onClick={() =>
                      download(
                        'token.json',
                        new Blob(
                          [
                            JSON.stringify({
                              token: token.data.token,
                              expires_at: token.data.expires_at,
                            }),
                          ],
                          { type: 'application/json' },
                        ),
                      )
                    }
                  >
                    Download
                  </button>
                  <button className="btn small" onClick={() => ask(true)}>
                    Refresh token
                  </button>
                </div>
              )}
              <p role="status">{status}</p>
            </div>
          ) : (
            <p>Loading token…</p>
          )}
        </Dialog>
      )}
    </section>
  );
}
function Security({ username, disable }: { username: string; disable: boolean }) {
  const [name, setName] = useState('');
  const action = useMutation({
    mutationFn: async (data: FormData) => {
      if (disable) {
        if (name !== username) throw new ApiError(400, 'Type your username exactly.');
        await request('accounts/user/disable', 'POST', {});
      } else {
        if (data.get('new_password1') !== data.get('new_password2'))
          throw new ApiError(400, 'The passwords do not match.');
        await request('auth/password/change/', 'POST', Object.fromEntries(data));
      }
      await request('auth/logout/', 'POST');
      endPrivateSession('/auth/login');
    },
  });
  return (
    <form
      className="panel stack"
      onSubmit={(e) => {
        e.preventDefault();
        action.mutate(new FormData(e.currentTarget));
      }}
    >
      {disable ? (
        <>
          <h2>Deactivate account</h2>
          <p>
            Deactivating your account prevents future sign-in. Type <strong>{username}</strong> to
            confirm.
          </p>
          <label>
            Username
            <input
              autoComplete="off"
              value={name}
              required
              onChange={(e) => setName(e.target.value)}
            />
          </label>
        </>
      ) : (
        <>
          <h2>Change password</h2>
          <Password label="Current password" name="old_password" current />
          <NewPassword
            names={['new_password1', 'new_password2']}
            label="New password"
            confirm="Confirm new password"
          />
        </>
      )}
      {action.error && <Failure error={action.error} />}
      <div className="row wrap">
        <Link className="btn" to={base}>
          Cancel
        </Link>
        <button
          className={'btn primary' + (disable ? ' danger' : '')}
          disabled={action.isPending || (disable && name !== username)}
        >
          {disable ? 'Deactivate account' : 'Save password'}
        </button>
      </div>
    </form>
  );
}
const pages = {
  'update-profile': 'Overview',
  'auth-token': 'API access',
  'change-password': 'Change password',
  'deactivate-account': 'Deactivate account',
};
export default function ProfileRoute() {
  const { data: user } = useSession(),
    { section = 'update-profile' } = useParams();
  if (!Object.hasOwn(pages, section) && section !== 'edit-profile') return <Missing />;
  return (
    <AuthRequired>
      <Workspace>
        {user && (
          <>
            <Heading>Profile</Heading>
            <p>
              {user.username} · {user.email}
            </p>
            <nav className="tabs account-tabs">
              {Object.entries(pages).map(([id, label]) => (
                <NavLink key={id} to={base + id} className={section === id ? 'active' : ''}>
                  {label}
                </NavLink>
              ))}
            </nav>
            <div className="account-body">
              {section === 'auth-token' ? (
                <Token />
              ) : section === 'update-profile' || section === 'edit-profile' ? (
                <Details key={section} user={user} edit={section === 'edit-profile'} />
              ) : (
                <Security
                  key={section}
                  username={user.username}
                  disable={section === 'deactivate-account'}
                />
              )}
            </div>
          </>
        )}
      </Workspace>
    </AuthRequired>
  );
}
