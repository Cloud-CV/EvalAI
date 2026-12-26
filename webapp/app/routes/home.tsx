import { Heading, PageMeta } from '../ui/heading';
import { useRef, useEffect, type ReactNode, useState, useSyncExternalStore } from 'react';
import { Link, type LoaderFunctionArgs } from 'react-router';
import {
  ArrowRight,
  ScanEye,
  AudioLines,
  Table2,
  Layers,
  Pause,
  Play,
  Settings2,
  Flag,
  UsersRound,
  Trophy,
  CloudUpload,
} from 'lucide-react';
import { allPages, catalogPath, docs, useList } from '../lib/api';
import { prefetch } from '../lib/visitor.server';
import type { ChallengeSummary } from '../lib/model';
import { Header } from '../ui/shell';
import { Brand, Away, Dialog, Failure } from '../ui/common';
import { ChallengeCard } from '../ui/cards';
import { SearchBox } from '../ui/search';
import { Served } from '../ui/served';
import stories from '../features/community.json';
import organizations from '../features/organizations.json';
const topics = [
  ['CV', 'Vision', ScanEye],
  ['AUD', 'Audio', AudioLines],
  ['TAB', 'Tabular', Table2],
  ['MM', 'Multimodal', Layers],
] as const;
const numbers = [
  ['500', 'Hosted challenges'],
  ['51,000', 'Users'],
  ['500,000', 'Submissions'],
  ['190', 'Organizations'],
];
const rows = [0, 1, 2].map((row) => organizations.filter((_, i) => i % 3 === row));
const paper =
  '@article{yadav2019evalai,\n  title={EvalAI: Towards Better Evaluation Systems for AI Agents},\n  author={Yadav, Deshraj and Jain, Rishabh and Agrawal, Harsh and Chattopadhyay, Prithvijit and Singh, Taranjeet and Jain, Akash and Singh, Shiv Baran and Lee, Stefan and Batra, Dhruv},\n  journal={arXiv preprint arXiv:1902.03570},\n  year={2019}\n}';
const reducedMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)');
function watchMotion(change: () => void) {
  const media = reducedMotion();
  media.addEventListener('change', change);
  return () => media.removeEventListener('change', change);
}
function Carousel({ community = false }: { community?: boolean }) {
  const still = useSyncExternalStore(
    watchMotion,
    () => reducedMotion().matches,
    () => false,
  );
  const [choice, stop] = useState<boolean | null>(null);
  const paused = choice ?? still;
  // Browsers miss lazy images that a moving row brings into view, so load the
  // whole section once the visitor is near it.
  const section = useRef<HTMLDivElement>(null);
  const [near, arrive] = useState(false);
  useEffect(() => {
    const watch = new IntersectionObserver(
      ([entry]) => {
        if (!entry?.isIntersecting) return;
        arrive(true);
        watch.disconnect();
      },
      { rootMargin: '800px' },
    );
    watch.observe(section.current!);
    return () => watch.disconnect();
  }, []);
  const loading = near ? 'eager' : 'lazy';
  const title = community ? 'community stories' : 'organization logos';
  // Without motion, visitors scroll sideways instead.
  const scroll = still && paused;
  const strip = (key: number, set: ReactNode) => (
    <div
      className={'window' + (scroll ? ' scroll' : '')}
      key={key}
      {...(scroll && { tabIndex: 0, role: 'group', 'aria-label': 'Scroll through the ' + title })}
    >
      <div className={'ticker' + (paused ? ' stopped' : '')}>
        {[false, true].map((clone) => (
          <div className="ticker-set" key={String(clone)} aria-hidden={clone} inert={clone}>
            {set}
          </div>
        ))}
      </div>
    </div>
  );
  return (
    <div className={community ? 'stories' : 'partners'} ref={section}>
      <div className="between">
        {community ? (
          <h2>From the EvalAI community</h2>
        ) : (
          <h3>Organizations behind the challenges</h3>
        )}
        <button
          className="icon"
          type="button"
          aria-label={(paused ? 'Resume ' : 'Pause ') + title}
          onClick={() => stop(!paused)}
        >
          {paused ? <Play size={15} /> : <Pause size={15} />}
        </button>
      </div>
      {community
        ? strip(
            0,
            stories.map((item) => (
              <article key={item.event}>
                <img src={'/' + item.image} alt={item.company} loading={loading} />
                <blockquote>“{item.quote}”</blockquote>
                <div className="row wrap">
                  {item.metrics.map((v) => (
                    <span key={v} className="tag">
                      {v}
                    </span>
                  ))}
                </div>
                <b>{item.by}</b>
                <Away href={item.source}>{item.event}</Away>
              </article>
            )),
          )
        : rows.map((row, i) =>
            strip(
              i,
              row.map(({ name, logo, width, height }) => (
                <img
                  key={logo}
                  src={'/organizations/' + logo + '.webp'}
                  alt={name}
                  width={width}
                  height={height}
                  loading={loading}
                />
              )),
            ),
          )}
    </div>
  );
}
function Guide() {
  const [host, set] = useState(false),
    [cite, open] = useState(false),
    [copy, done] = useState('');
  const steps = host
    ? ([
        [
          UsersRound,
          'Choose a host team',
          'Invite collaborators who will manage the benchmark with you.',
          'Host teams',
          '/web/challenge-host-teams',
        ],
        [
          Settings2,
          'Define the evaluation',
          'Set the rules, scoring metric, data splits and submission limits.',
          'Set up a challenge',
          '/web/challenge-create',
        ],
        [
          Flag,
          'Publish and review',
          'Request approval, open registration and track incoming results.',
          'Host analytics',
          '/web/host-analytics',
        ],
      ] as const)
    : ([
        [
          Trophy,
          'Choose a challenge',
          'Check the task, evaluation rules and submission deadlines.',
          'Find a challenge',
          catalogPath,
        ],
        [
          UsersRound,
          'Join with a team',
          'Create a team or invite collaborators, then accept the challenge terms.',
          'Explore teams',
          '/web/teams',
        ],
        [
          CloudUpload,
          'Submit and compare',
          'Upload predictions for a phase and compare scores on the same data split.',
          'My challenges',
          '/web/dashboard',
        ],
      ] as const);
  return (
    <section id="how-it-works" className="home-section">
      <div className="between wrap">
        <h2>How it works</h2>
        <div className="switch">
          <button aria-pressed={!host} onClick={() => set(false)}>
            Participate
          </button>
          <button aria-pressed={host} onClick={() => set(true)}>
            Host
          </button>
        </div>
      </div>
      <div className="steps">
        {steps.map(([Icon, t, description, label, url], i) => (
          <article key={t}>
            <div className="between">
              <Icon />
              <small>Step 0{i + 1}</small>
            </div>
            <h3>{t}</h3>
            <p>{description}</p>
            <Link to={url}>
              {label} <ArrowRight size={15} />
            </Link>
          </article>
        ))}
      </div>
      {host && (
        <p>
          <small>Step 04</small>{' '}
          <button className="link underline" onClick={() => open(true)}>
            Cite EvalAI
          </button>{' '}
          in your paper or challenge report.
        </p>
      )}
      {cite && (
        <Dialog title="Cite EvalAI" onClose={() => open(false)}>
          <pre>{paper}</pre>
          <div className="actions">
            <button
              className="btn primary"
              onClick={async () => {
                try {
                  await navigator.clipboard.writeText(paper);
                  done('Copied');
                } catch {
                  done('Select and copy the text above');
                }
              }}
            >
              Copy BibTeX
            </button>
            <Away href="https://arxiv.org/abs/1902.03570">Read paper</Away>
          </div>
          <p role="status">{copy}</p>
        </Dialog>
      )}
    </section>
  );
}
export function Footer() {
  const groups = [
    [
      'Platform',
      ['Challenges', catalogPath],
      ['Dashboard', '/web/dashboard'],
      ['Participant teams', '/web/teams'],
      ['Leaderboard guide', docs + '03-for-participants/participation-guide/index.html'],
    ],
    [
      'Organizers',
      ['Host a challenge', '/web/challenge-host-teams'],
      ['Host teams', '/web/challenge-host-teams'],
      ['Hosted challenges', '/web/hosted-challenges'],
      ['Analytics', '/web/host-analytics'],
    ],
    [
      'Developers',
      ['Documentation', docs],
      ['GitHub', 'https://github.com/Cloud-CV/EvalAI'],
      ['CLI', 'https://github.com/Cloud-CV/evalai-cli'],
      ['Research paper', 'https://arxiv.org/abs/1902.03570'],
    ],
    [
      'Community',
      ['About us', '/about'],
      ['Team', '/team'],
      ['Get involved', '/get-involved'],
      ['Contact us', '/contact'],
    ],
  ] as const;
  return (
    <footer className="footer">
      <div>
        <Brand word />
        <p>An open source platform for evaluating AI models and running challenges.</p>
      </div>
      {groups.map(([label, ...items]) => (
        <nav key={label} aria-label={label}>
          <h3>{label}</h3>
          {items.map(([title, url]) =>
            url.startsWith('https') ? (
              <Away key={url} href={url}>
                {title}
              </Away>
            ) : (
              <Link key={url} to={url}>
                {title}
              </Link>
            ),
          )}
        </nav>
      ))}
      <div className="between">
        <small>© {new Date().getFullYear()} EvalAI · CloudCV</small>
        <Link to="/privacy-policy">Privacy & cookies</Link>
      </div>
    </footer>
  );
}
const featuredPath = 'next/catalog/featured/';
const title = 'AI challenges, benchmarks and leaderboards';
export const handle = { public: true };
export const loader = ({ context }: LoaderFunctionArgs) =>
  prefetch(context, async (read, cache) => {
    cache.setQueryData(
      ['list', featuredPath],
      await allPages<ChallengeSummary>(featuredPath, undefined, read),
    );
  });
export const clientLoader = () => null;
export default function Home() {
  return (
    <Served>
      <Landing />
    </Served>
  );
}
function Landing() {
  const featured = useList<ChallengeSummary>(featuredPath);
  return (
    <div className="public">
      <PageMeta
        title={title}
        description="Find an AI challenge, submit your model and compare results on a public leaderboard, or host your own benchmark. EvalAI is an open source platform."
        path="/"
      />
      <Header />
      <main id="page">
        <section className="hero">
          <div>
            <Heading title={title}>
              Benchmark AI
              <br /> in the open<span>.</span>
            </Heading>
            <p>
              Find a challenge, test your model and compare results with research teams around the
              world.
            </p>
            <SearchBox hero />
            <div className="topics">
              {topics.map(([domain, name, Icon]) => (
                <Link key={domain} to={catalogPath + '?domain=' + domain}>
                  <Icon size={16} />
                  {name}
                </Link>
              ))}
            </div>
          </div>
          <div className="mountain" aria-hidden="true" />
        </section>
        <section className="impact">
          <h2>EvalAI in numbers</h2>
          <dl>
            {numbers.map(([n, t]) => (
              <div key={t}>
                <dt>{t}</dt>
                <dd>
                  {n}
                  <span>+</span>
                </dd>
              </div>
            ))}
          </dl>
          <Carousel />
        </section>
        {/* Nothing here until there is a challenge to show. */}
        {(featured.error || !!featured.data?.length) && (
          <section className="home-section" aria-labelledby="featured">
            <div className="between wrap">
              <div>
                <h2 id="featured">Featured challenges</h2>
                <p>Test your models on images, audio, and tabular data.</p>
              </div>
              <Link to={catalogPath} className="btn">
                View all challenges <ArrowRight size={17} />
              </Link>
            </div>
            {featured.data ? (
              <div className="features">
                {featured.data.slice(0, 4).map((c) => (
                  <ChallengeCard featured data={c} key={c.id} />
                ))}
              </div>
            ) : (
              <Failure error={featured.error} retry={featured.refetch} />
            )}
          </section>
        )}
        <Guide />
        <section className="home-section">
          <Carousel community />
        </section>
        <section className="host-promo" id="host">
          <div>
            <h2>Start benchmarking with EvalAI</h2>
            <p>
              Bring your dataset and scoring code. Invite teams to submit predictions and see how
              their models compare.
            </p>
            <div className="actions">
              <Link to="/web/challenge-host-teams" className="btn primary">
                Host a challenge <ArrowRight size={17} />
              </Link>
              <Link to="/contact" className="btn">
                Talk to us
              </Link>
            </div>
          </div>
          <div aria-hidden="true" />
        </section>
      </main>
      <Footer />
    </div>
  );
}
