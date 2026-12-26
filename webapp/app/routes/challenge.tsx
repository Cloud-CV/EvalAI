import { Heading, PageMeta } from '../ui/heading';
import { useState, type ReactNode } from 'react';
import {
  data,
  Link,
  type LoaderFunctionArgs,
  NavLink,
  Navigate,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from 'react-router';
import { ArrowLeft, ArrowRight, Settings2, ShieldCheck } from 'lucide-react';
import { allPages, ApiError, challengePath, catalogPath, useList, useSession } from '../lib/api';
import { period } from '../lib/discovery';
import {
  type ChallengeView,
  challengeKey,
  loadChallenge,
  phaseQuery,
  useChallenge,
} from '../lib/challenge';
import { chooseRanking, rankingPath } from '../lib/ranking';
import { summary } from '../lib/seo';
import { prefetch } from '../lib/visitor.server';
import { domainLabel, instant } from '../lib/model';
import { type Tab, challengeTabs, labels, hostTabs, publicChallengeTabs } from '../lib/access';
import { Away, Dialog, Empty, Failure, Loading } from '../ui/common';
import { Content } from '../ui/content';
import { Header, Workspace } from '../ui/shell';
import { Cover, Status } from '../ui/cards';
import { Participate, closed } from '../features/participate';
import { Leaderboard, type Results } from '../features/leaderboard';
import { Approvals } from '../features/approvals';
import { History } from '../features/history';
import { Submit } from '../features/submit';
import { Discussions } from '../features/discussions';
import { Manage } from '../features/manage';
import { Badge } from '../features/badge';
import { SaveStar } from '../features/saved';
import { Served } from '../ui/served';
import Missing from './missing';
import './challenge.css';

function Overview({ view }: { view: ChallengeView }) {
  const { challenge: c, phases, splits, role } = view;
  const details = [
    ['Organizer', c.creator.team_name],
    ['Start', instant(c.start_date)],
    ['End', instant(c.end_date)],
    ['Phases', phases.map((p) => p.name).join(', ') || 'Private'],
    ['Metric', splits[0]?.leaderboard_schema.default_order_by || '—'],
    ['Data splits', [...new Set(splits.map((s) => s.dataset_split_name))].join(', ') || 'Private'],
  ];
  const page = useTabPath(view);
  return (
    <div className="challenge-layout">
      <article>
        <h2>Challenge overview</h2>
        <Content html={c.description} />
        <div className="actions">
          <Link className="btn small" to={page('evaluation')}>
            Evaluation criteria <ArrowRight size={15} />
          </Link>
          <Link to={page('leaderboard')}>
            View leaderboard <ArrowRight size={15} />
          </Link>
        </div>
      </article>
      <aside className="panel">
        <h3>Challenge details</h3>
        {role.host && <Badge />}
        <dl className="facts">
          {details.map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{v}</dd>
            </div>
          ))}
        </dl>
        <div className="row wrap">
          {c.list_tags?.map((t) => (
            <Link to={catalogPath + '?tag=' + encodeURIComponent(t)} className="tag" key={t}>
              {t}
            </Link>
          ))}
        </div>
        <div className="actions">
          {role.joined ? (
            <Link className="btn" to={page('my-submission')}>
              My submissions
            </Link>
          ) : (
            <Link className="btn" to={page('participate')}>
              {closed(view) ? 'Registration closed' : 'Participate'}
            </Link>
          )}
        </div>
      </aside>
    </div>
  );
}
function Phases({ view }: { view: ChallengeView }) {
  const { phases, challenge: c, splits, role } = view;
  return (
    <div className="stack">
      <h2>Phases</h2>
      {!phases.length && <Empty title="No public phases yet" />}
      {phases.map((p) => {
        const visible = splits.filter(
          (s) => s.challenge_phase === p.id && (s.visibility === 3 || role.host),
        );
        return (
          <article className="panel" key={p.id}>
            <div className="between wrap">
              <h3>{p.name}</h3>
              <span className="tag">
                {p.is_submission_paused || c.is_submission_paused
                  ? 'Paused'
                  : p.is_active
                    ? 'Active'
                    : Date.parse(p.start_date) > view.now
                      ? 'Upcoming'
                      : 'Ended'}
              </span>
            </div>
            <p>
              {instant(p.start_date)} – {instant(p.end_date)}
            </p>
            <Content html={p.description} />
            <dl className="limits">
              {[
                ['Per day', p.max_submissions_per_day],
                ['Per month', p.max_submissions_per_month],
                ['Total', p.max_submissions],
                ['Concurrent', p.max_concurrent_submissions_allowed],
              ].map(([k, v]) => (
                <div key={k}>
                  <dt>{k}</dt>
                  <dd>{v ?? '—'}</dd>
                </div>
              ))}
            </dl>
            <div className="actions">
              {role.joined && (
                <Link
                  className="btn small"
                  to={challengePath(c.id, 'submission') + phaseQuery(p.id)}
                >
                  Submit
                </Link>
              )}
              {visible.map((s) => (
                <Link key={s.id} to={challengePath(c.id, 'leaderboard/' + s.id, role.featured)}>
                  {s.dataset_split_name} leaderboard <ArrowRight size={15} />
                </Link>
              ))}
            </div>
          </article>
        );
      })}
    </div>
  );
}
const extrasPath = (id: number, tab: Tab) => 'challenges/challenge/' + id + '/' + tab + '/';
function Extras({ tab, id }: { tab: 'prizes' | 'sponsors'; id: number }) {
  const entries = useList<{
    name: string;
    website: string;
    rank: number;
    amount: string;
    description: string;
  }>(extrasPath(id, tab));
  if (entries.isPending) return <Loading />;
  if (entries.error) return <Failure error={entries.error} retry={entries.refetch} />;
  return (
    <div className="stack">
      <h2>{labels[tab]}</h2>
      {entries.data.length ? (
        entries.data.map((row, i) => (
          <article className="panel" key={i}>
            {tab === 'prizes' ? (
              <>
                <h3>
                  Rank {row.rank} · {row.amount}
                </h3>
                <p>{row.description}</p>
              </>
            ) : (
              <Away href={row.website}>{row.name}</Away>
            )}
          </article>
        ))
      ) : (
        <p>No details published yet.</p>
      )}
    </div>
  );
}
function Panel({ view, tab }: { view: ChallengeView; tab: Tab }) {
  const c = view.challenge;
  switch (tab) {
    case 'approval_team':
      return <Approvals id={c.id} />;
    case 'my-submission':
    case 'my-challenge-all-submission':
      return <History view={view} all={tab !== 'my-submission'} />;
    case 'submission':
      return <Submit view={view} />;
    case 'discussions':
      return <Discussions view={view} />;
    case 'manage':
      return <Manage view={view} />;
    case 'overview':
      return <Overview view={view} />;
    case 'phases':
      return <Phases view={view} />;
    case 'evaluation':
      return (
        <div className="stack">
          <section>
            <h2>Evaluation</h2>
            <Content html={c.evaluation_details} />
          </section>
          <section>
            <h2>Submission guidelines</h2>
            <Content html={c.submission_guidelines} />
          </section>
          <section>
            <h2>Terms and conditions</h2>
            <Content html={c.terms_and_conditions} />
          </section>
        </div>
      );
    case 'prizes':
    case 'sponsors':
      return <Extras id={c.id} tab={tab} />;
    case 'participate':
      return <Participate view={view} />;
    case 'leaderboard':
      return <Leaderboard view={view} />;
    default:
      return <Missing />;
  }
}
function useTabPath({ challenge, role }: ChallengeView) {
  const [query] = useSearchParams();
  const team = query.get('team');
  const search = !role.guest && !role.joined && team && /^\d+$/.test(team) ? '?team=' + team : '';
  return (tab: string) => challengePath(challenge.id, tab, role.featured) + search;
}
/** A shared link shows this challenge: its own image, or a card with its title. */
function Preview(props: { challenge: ChallengeView['challenge']; title?: string; tab?: string }) {
  const { challenge: c, title = c.title, tab = 'overview' } = props;
  return (
    <PageMeta
      title={title}
      description={summary(c.short_description) || summary(c.description) || c.title + ' on EvalAI'}
      path={challengePath(c.id, tab)}
      image={'/covers/' + c.id}
    />
  );
}
function Detail({ view, tab }: { view: ChallengeView; tab: Tab }) {
  const { role, challenge: c } = view;
  const { phaseSplitId } = useParams();
  const [terms, setTerms] = useState(false);
  const nav = useNavigate(),
    page = useTabPath(view);
  const keys = challengeTabs(role, c);
  if (tab === 'participate' && role.joined) return <Navigate replace to={page('submission')} />;
  if (!keys.includes(tab) || tab === 'forum')
    return (
      <Empty title="This tab is unavailable">
        <p>Check your team access and challenge settings.</p>
        <Link className="btn" to={page('overview')}>
          Back to overview
        </Link>
      </Empty>
    );
  const marked = (t: Tab) => t === 'participate' && closed(view);
  function item(t: Tab) {
    if (t === 'forum')
      return (
        <Away key={t} href={c.forum_url!}>
          External forum
        </Away>
      );
    return (
      <NavLink to={page(t)} key={t}>
        {labels[t]}
        {marked(t) && <small className="closed">Closed</small>}
      </NavLink>
    );
  }
  const primary = role.host ? 'manage' : role.joined ? 'submission' : 'participate';
  const title = c.title + (tab === 'overview' ? '' : ' – ' + labels[tab]);
  return (
    <>
      {publicChallengeTabs.includes(tab) && (
        <Preview challenge={c} title={title} tab={preferredTab(view, tab, phaseSplitId)} />
      )}
      <Link to={catalogPath} className="muted">
        <ArrowLeft size={16} />
        All challenges
      </Link>
      <div className="headline">
        <Cover data={c} />
        <div>
          <div className="row wrap">
            <Heading title={title}>{c.title}</Heading>
            {c.published ? <Status data={c} /> : <span className="tag">Private</span>}
          </div>
          <p>
            {c.creator.team_name} · {domainLabel(c)} · {instant(c.end_date)}
          </p>
        </div>
        <div className="row">
          {!role.guest && <SaveStar challenge={c} />}
          {tab === 'manage' ? (
            <Link className="btn" to="/web/hosted-challenges">
              Hosted challenges <ArrowRight size={16} />
            </Link>
          ) : tab === 'submission' ? (
            <Link className="btn" to={page('phases')}>
              View phases
            </Link>
          ) : tab === 'participate' ? (
            <button className="btn" onClick={() => setTerms(true)}>
              View terms <ArrowRight size={16} />
            </button>
          ) : !role.host && (period(c) !== 'present' || (!role.joined && closed(view))) ? (
            <Link className="btn" to={page('phases')}>
              View dates
            </Link>
          ) : (
            <Link className="btn primary" to={page(primary)}>
              {role.host ? (
                <>
                  <Settings2 size={16} />
                  Manage challenge
                </>
              ) : role.joined ? (
                'Submit results'
              ) : (
                'Participate'
              )}
            </Link>
          )}
        </div>
      </div>
      <nav className="tabs detail-tabs" aria-label="Challenge">
        {keys.filter((t) => !hostTabs.includes(t)).map(item)}
      </nav>
      {role.host && (
        <nav className="tabs host-tabs" aria-label="Host tools">
          <span className="row">
            <ShieldCheck size={17} />
            Host tools
          </span>
          {keys.filter((t) => hostTabs.includes(t)).map(item)}
          <Link to={'/web/host-analytics?challenge=' + c.id}>Analytics</Link>
          {c.github_repository &&
            /^[A-Za-z0-9_-]+\/[\w.-]+$/.test(c.github_repository) &&
            !/\/\.{1,2}$/.test(c.github_repository) && (
              <Away href={'https://github.com/' + c.github_repository}>Repository</Away>
            )}
        </nav>
      )}
      <div className="phone-tabs">
        {!role.guest && <SaveStar challenge={c} />}
        <select
          aria-label="Challenge tab"
          value={tab}
          onChange={(e) => nav(page(e.target.value as Tab))}
        >
          {keys
            .filter((t) => t !== 'forum')
            .map((t) => (
              <option key={t} value={t}>
                {labels[t]}
                {marked(t) ? ' · Closed' : ''}
              </option>
            ))}
        </select>
        {keys.includes('forum') && item('forum')}
      </div>
      <div className="detail-body">
        <Panel view={view} tab={tab} />
      </div>
      {terms && (
        <Dialog title="Challenge terms" onClose={() => setTerms(false)}>
          <Content html={c.terms_and_conditions} />
        </Dialog>
      )}
    </>
  );
}
/** The default leaderboard has two addresses, and every metric adds another. Prefer one. */
function preferredTab(view: ChallengeView, tab: Tab, split: string | undefined) {
  return tab === 'leaderboard' && split && split !== String(view.splits[0]?.id)
    ? tab + '/' + split
    : tab;
}
const isFeatured = (path: string) => path.startsWith('/featured-challenges/');
type Params = Readonly<Record<string, string | undefined>>;
/** Read a challenge address, or return null if the original router would not have matched it. */
function parseAddress(
  { challengeId, tab = 'overview', phaseSplitId, metric }: Params,
  featured: boolean,
) {
  const id = Number(challengeId);
  if (
    !Number.isSafeInteger(id) ||
    id <= 0 ||
    !Object.hasOwn(labels, tab) ||
    (tab !== 'leaderboard' && phaseSplitId) ||
    (metric && featured)
  )
    return null;
  return { id, tab: tab as Tab, phaseSplitId, metric };
}
export const handle = { public: true };
export function loader({ context, params, request }: LoaderFunctionArgs) {
  const { pathname, searchParams } = new URL(request.url);
  const featured = isFeatured(pathname);
  const address = parseAddress(params, featured);
  if (!address) return data(null, { status: 404 });
  const { id, tab, phaseSplitId, metric } = address;
  return prefetch(context, async (read, cache) => {
    const view = await loadChallenge(id, { anonymous: true, featured }, read);
    cache.setQueryData(challengeKey(id, true, featured), view);
    // The other tabs need an account. A shared link to one still previews the challenge.
    if (!publicChallengeTabs.includes(tab)) return;
    if (!challengeTabs(view.role, view.challenge).includes(tab))
      throw new ApiError(404, 'Unavailable');
    if (tab === 'prizes' || tab === 'sponsors') {
      const path = extrasPath(id, tab);
      cache.setQueryData(['list', path], await allPages(path, undefined, read));
    }
    if (tab === 'leaderboard' && (view.splits.length || phaseSplitId)) {
      const { split, order } = chooseRanking(
        view.splits,
        phaseSplitId,
        metric || searchParams.get('metric'),
      );
      if (!split || !order) throw new ApiError(404, 'Unavailable');
      const path = rankingPath(id, split.id, order);
      const results = await read<Results>(path);
      // Send the top of a long board. The browser replaces it with the rest at once.
      const long = results.rows.length > 100;
      cache.setQueryData(
        [path],
        long ? { ...results, rows: results.rows.slice(0, 100) } : results,
        long ? { updatedAt: 0 } : undefined,
      );
    }
  });
}
export const clientLoader = () => null;
export default function ChallengePage() {
  return (
    <Served>
      <ChallengeScreen />
    </Served>
  );
}
function ChallengeScreen() {
  const params = useParams();
  const session = useSession(),
    loc = useLocation();
  const guestPath = isFeatured(loc.pathname);
  const address = parseAddress(params, guestPath);
  const tab = address?.tab ?? 'overview';
  const isPublic = publicChallengeTabs.includes(tab);
  const view = useChallenge(address?.id ?? 0, {
    anonymous: !session.data,
    featured: guestPath,
    enabled: !!address && session.isSuccess && (session.data ? !guestPath : isPublic),
  });
  if (!address) return <Missing />;
  // The server's page shows the public view until the session is known.
  if (session.isPending && !(isPublic && view.data))
    return (
      <>
        {view.data && <Preview challenge={view.data.challenge} />}
        <Loading />
      </>
    );
  if (session.isError) return <Failure error={session.error} retry={session.refetch} />;
  if (!isPublic && !session.data)
    return (
      <Navigate replace to={'/auth/login?next=' + encodeURIComponent(loc.pathname + loc.search)} />
    );
  if (guestPath && session.data)
    return (
      <Navigate
        replace
        to={
          loc.pathname.replace('/featured-challenges/', '/web/challenges/challenge-page/') +
          loc.search
        }
      />
    );
  let screen: ReactNode;
  if (view.isPending) screen = <Loading />;
  else if (
    view.error instanceof ApiError &&
    view.error.status === 406 &&
    session.data &&
    !guestPath
  )
    return <Navigate replace to="/web/dashboard" state={{ alert: view.error.message }} />;
  else if (view.error instanceof ApiError && [404, 406].includes(view.error.status))
    return <Missing />;
  else if (view.error) screen = <Failure error={view.error} retry={view.refetch} />;
  else screen = <Detail view={view.data} tab={tab} />;
  return guestPath ? (
    <div className="public">
      <Header />
      <main id="page" className="guest">
        {screen}
      </main>
    </div>
  ) : (
    <Workspace>{screen}</Workspace>
  );
}
