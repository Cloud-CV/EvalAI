import { Heading } from '../ui/heading';
import { useState, useEffect, useRef, type FormEvent } from 'react';
import { ArrowRight, LogIn } from 'lucide-react';
import { Link, useSearchParams, useLocation, useNavigate, Navigate } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import {
  request,
  currentUser,
  ApiError,
  cache,
  switchSession,
  localPath,
  forgetSession,
  useSession,
  catalogPath,
} from '../lib/api';
import { Header } from '../ui/shell';
import { Failure, Loading } from '../ui/common';
import { Password } from '../ui/password';
import Missing from './missing';
import './auth.css';

const resetPattern = /^\/auth\/api\/password\/reset\/confirm\/([\w-]+)\/([\w-]+)\/?$/;
const confirmPattern = /^\/auth\/api\/auth\/registration\/account-confirm-email\/([:\w-]+)\/?$/;
const destinationKey = 'evalai.auth.destination';
function destination() {
  try {
    return sessionStorage.getItem(destinationKey);
  } catch {
    return null;
  }
}
export default function Auth() {
  return <AuthForm key={useLocation().pathname} />;
}
function AuthForm() {
  const { pathname } = useLocation();
  const session = useSession();
  const [params] = useSearchParams();
  const [saved] = useState(destination);
  const next = localPath(params.get('next') || (confirmPattern.test(pathname) ? saved : null));
  const suffix = params.has('next') ? '?next=' + encodeURIComponent(next) : '';
  const signup = pathname === '/auth/signup';
  const login = pathname === '/auth/login' || pathname === '/auth';
  const recovery = pathname === '/auth/reset-password';
  const logout = pathname === '/auth/logout';
  const reset = pathname.match(resetPattern),
    verify = pathname.match(confirmPattern);
  const nav = useNavigate(),
    started = useRef(false);
  const [notice, setNotice] = useState('');
  const action = useMutation({
    mutationFn: async (data: Record<string, FormDataEntryValue>) => {
      if (logout) {
        await request('auth/logout/', 'POST');
        forgetSession();
        nav('/', { replace: true });
        return;
      }
      if (verify) {
        try {
          await request('auth/registration/verify-email/', 'POST', { key: verify[1] });
        } catch (error) {
          if (error instanceof ApiError && [400, 404].includes(error.status))
            throw new ApiError(
              error.status,
              'This verification link has expired or was already used. Sign in to request a new link from your profile.',
            );
          throw error;
        }
        try {
          sessionStorage.removeItem(destinationKey);
        } catch {
          /* Storage is optional. */
        }
        await cache.invalidateQueries();
        return 'Your email is verified. You can continue to EvalAI.';
      }
      if (recovery) {
        await request('auth/password/reset/', 'POST', { email: data.email });
        return 'If this email is registered, check your inbox for your username and a password reset link.';
      }
      if (reset || signup) {
        if (data.password1 !== data.password2)
          throw new ApiError(400, 'The passwords do not match.');
        if (reset) {
          await request('auth/password/reset/confirm/', 'POST', {
            uid: reset[1],
            token: reset[2],
            new_password1: data.password1,
            new_password2: data.password2,
          });
          return 'Password updated. Sign in with your new password.';
        }
        await request('auth/registration/', 'POST', data);
        try {
          sessionStorage.setItem(destinationKey, next);
        } catch {
          /* Storage is optional. */
        }
      }
      await request('auth/login/', 'POST', { username: data.username, password: data.password1 });
      const user = await currentUser();
      if (!user) throw new ApiError(401, 'Your session could not be started.');
      switchSession(user);
      nav(signup ? '/web/profile/update-profile?verify=1&next=' + encodeURIComponent(next) : next, {
        replace: true,
      });
    },
    onSuccess: (result) => {
      if (result) setNotice(result);
    },
  });
  const { mutate } = action;
  useEffect(() => {
    if (logout && !started.current) {
      started.current = true;
      mutate({});
    }
  }, [logout, mutate]);
  if (logout)
    return action.error ? (
      <Failure error={action.error} retry={() => mutate({})} />
    ) : (
      <Loading label="Signing out…" />
    );
  if (!recovery && !reset && !verify && !signup && !login) return <Missing />;
  if (session.data && !verify && !reset && action.isIdle) return <Navigate to={next} replace />;
  const title = signup
    ? 'Create an account'
    : reset
      ? 'Choose a new password'
      : recovery
        ? 'Recover your account'
        : verify
          ? 'Verify your email'
          : 'Welcome back';
  const intro = signup
    ? 'Join research teams and take part in challenges.'
    : recovery
      ? 'Enter your account email to recover your username or password.'
      : verify
        ? 'Confirm this email address to finish setting up your account.'
        : reset
          ? 'Use at least eight characters.'
          : 'Sign in to explore challenges and track your submissions.';
  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!action.isPending) mutate(Object.fromEntries(new FormData(e.currentTarget)));
  }
  return (
    <>
      <Header />
      <main id="page" className="sign">
        <aside>
          <div>
            <small>EvalAI account</small>
            <h2>Your research, in one place.</h2>
            <p>Explore open challenges, compare methods and follow your team’s progress.</p>
          </div>
          <div className="mountain" aria-hidden="true" />
          <Link to={catalogPath}>
            Explore challenges <ArrowRight size={17} />
          </Link>
        </aside>
        <section>
          <div className="symbol">
            <LogIn size={22} />
          </div>
          <Heading>{title}</Heading>
          {notice ? (
            <div className="stack">
              <p className="notice" role="status">
                {notice}
              </p>
              <Link className="btn primary" to={session.data ? next : '/auth/login' + suffix}>
                Continue <ArrowRight size={16} />
              </Link>
            </div>
          ) : (
            <>
              <p>{intro}</p>
              <form onSubmit={submit} className="stack" key={pathname}>
                {(signup || login) && (
                  <label>
                    Username
                    <input
                      required
                      name="username"
                      minLength={signup ? 3 : 1}
                      maxLength={150}
                      autoComplete="username"
                    />
                  </label>
                )}
                {(signup || recovery) && (
                  <label>
                    Email
                    <input type="email" required name="email" autoComplete="email" />
                  </label>
                )}
                {(login || signup || reset) && (
                  <Password
                    name="password1"
                    label={reset ? 'New password' : 'Password'}
                    current={login}
                  />
                )}
                {(signup || reset) && <Password name="password2" label="Confirm password" />}
                {login && (
                  <Link className="underline" to={'/auth/reset-password' + suffix}>
                    Forgot password or username?
                  </Link>
                )}
                {action.error && <Failure error={action.error} />}
                <button className="btn primary" disabled={action.isPending}>
                  {action.isPending
                    ? 'Please wait…'
                    : signup
                      ? 'Create account'
                      : reset
                        ? 'Update password'
                        : recovery
                          ? 'Send reset link'
                          : verify
                            ? 'Verify email'
                            : 'Sign in'}{' '}
                  <ArrowRight size={16} />
                </button>
              </form>
              <div className="switch-account">
                {login ? (
                  <>
                    New to EvalAI?{' '}
                    <Link className="underline" to={'/auth/signup' + suffix}>
                      Create an account
                    </Link>
                  </>
                ) : (
                  <Link className="underline" to={'/auth/login' + suffix}>
                    Back to sign in
                  </Link>
                )}
              </div>
            </>
          )}
        </section>
      </main>
    </>
  );
}
