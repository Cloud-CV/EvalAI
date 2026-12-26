import { useState, type ReactNode } from 'react';
import { Link, NavLink, Navigate, useLocation } from 'react-router';
import {
  Menu,
  House,
  Trophy,
  PanelsTopLeft,
  UsersRound,
  BriefcaseBusiness,
  ContactRound,
  ChartNoAxesCombined,
  UserRound,
  BookOpen,
  CircleHelp,
  Plus,
} from 'lucide-react';
import { docs, catalogPath, useSession, useResource } from '../lib/api';
import { Brand, Away, Loading, Failure, Dialog } from './common';
import { SearchBox } from './search';
const groups = [
  {
    name: '',
    items: [
      ['Home', '/', House],
      ['Challenges', catalogPath, Trophy],
      ['Dashboard', '/web/dashboard', PanelsTopLeft],
      ['Participant teams', '/web/teams', UsersRound],
    ],
  },
  {
    name: 'Hosting',
    items: [
      ['Hosted challenges', '/web/hosted-challenges', BriefcaseBusiness],
      ['Host teams', '/web/challenge-host-teams', ContactRound],
      ['Analytics', '/web/host-analytics', ChartNoAxesCombined],
    ],
  },
  {
    name: 'Resources',
    items: [
      ['Profile', '/web/profile', UserRound],
      ['Documentation', docs, BookOpen],
      ['Help & contact', '/contact', CircleHelp],
    ],
  },
] as const;
function Navigation() {
  const location = useLocation();
  const { data: user } = useSession();
  return (
    <>
      <nav aria-label="Workspace" className="navlinks">
        {groups.map((g) => (
          <div key={g.name}>
            {g.name && <h2>{g.name}</h2>}
            {g.items.map(([label, url, Icon]) =>
              url === docs ? (
                <Away key={label} href={url}>
                  <Icon />
                  {label}
                </Away>
              ) : (
                <NavLink
                  key={label}
                  to={url}
                  className={({ isActive }) =>
                    isActive ||
                    (url === catalogPath && location.pathname.startsWith('/web/challenges/'))
                      ? 'current'
                      : ''
                  }
                >
                  <Icon />
                  {label}
                </NavLink>
              ),
            )}
          </div>
        ))}
      </nav>
      <div className="hosting-note">
        EvalAI is moving to paid hosting. <a href="mailto:team@eval.ai">Contact the team</a> before
        starting a challenge.
      </div>
      <footer>
        <Link to="/about">About</Link>
        <Link to="/team">Team</Link>
        <Link to="/privacy-policy">Privacy</Link>
        <Link to="/get-involved">Get involved</Link>
        {user ? <Link to="/auth/logout">Sign out</Link> : <Link to="/auth/login">Sign in</Link>}
      </footer>
    </>
  );
}
export function Header() {
  const [open, setOpen] = useState(false);
  const { data: user } = useSession();
  return (
    <header className="mast">
      <Brand />
      <nav>
        <Link to={catalogPath}>Challenges</Link>
        <Link to="/#how-it-works">How it works</Link>
        <Away href={docs}>Documentation</Away>
      </nav>
      <div className="entry">
        <Link to="/#host">For hosts</Link>
        {user ? (
          <Link className="btn primary" to="/web/dashboard">
            Dashboard
          </Link>
        ) : (
          <>
            <Link to="/auth/login">Sign in</Link>
            <Link to="/auth/signup" className="btn primary">
              Register
            </Link>
          </>
        )}
      </div>
      <button
        type="button"
        aria-label="Menu"
        className="icon compact"
        onClick={() => setOpen(true)}
      >
        <Menu />
      </button>
      {open && (
        <Dialog title="Explore EvalAI" onClose={() => setOpen(false)}>
          <Navigation />
        </Dialog>
      )}
    </header>
  );
}
function AccountNotice() {
  const { data: user } = useSession();
  const status = useResource<{ verified: boolean }>('next/verified/', !!user);
  const { pathname, search } = useLocation();
  if (!user || pathname === '/web/permission-denied' || pathname.startsWith('/web/profile'))
    return null;
  const path = '/web/profile/update-profile?verify=1&next=' + encodeURIComponent(pathname + search);
  if (user.email_bounced)
    return (
      <p className="notice" role="alert">
        We couldn’t reach your email address. <Link to={path}>Update and verify your email</Link>{' '}
        within 24 hours to avoid account deactivation.
      </p>
    );
  if (status.data?.verified === false)
    return (
      <p className="notice">
        You have limited privileges. <Link to={path}>Verify your email</Link> to unlock
        participation and hosting.
      </p>
    );
  return null;
}
export function Workspace({ children }: { children: ReactNode }) {
  const { data: user } = useSession();
  const [open, setOpen] = useState(false);
  return (
    <div className="shell">
      <aside className="rail">
        <Brand />
        <Navigation />
      </aside>
      <div className="workspace">
        <header className="bar">
          <button
            type="button"
            aria-label="Open menu"
            className="icon compact"
            onClick={() => setOpen(true)}
          >
            <Menu />
          </button>
          <div className="compact">
            <Brand />
          </div>
          <SearchBox />
          <div className="bar-end">
            <Link className="btn primary host-button" to="/web/challenge-host-teams">
              <Plus size={18} />
              Host a challenge
            </Link>
            {user ? (
              <Link to="/web/profile" aria-label="Profile" className="avatar">
                {(user.first_name[0] || user.username[0]).toUpperCase()}
                {user.last_name[0]?.toUpperCase()}
              </Link>
            ) : (
              <Link className="btn small" to="/auth/login">
                Sign in
              </Link>
            )}
          </div>
        </header>
        <main id="page">
          <AccountNotice />
          {children}
        </main>
      </div>
      {open && (
        <Dialog title="Menu" onClose={() => setOpen(false)}>
          <Navigation />
        </Dialog>
      )}
    </div>
  );
}
export function AuthRequired({ children }: { children: ReactNode }) {
  const session = useSession(),
    loc = useLocation();
  if (session.isPending) return <Loading />;
  if (session.isError) return <Failure error={session.error} retry={session.refetch} />;
  if (!session.data)
    return (
      <Navigate replace to={'/auth/login?next=' + encodeURIComponent(loc.pathname + loc.search)} />
    );
  return children;
}
