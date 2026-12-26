import { Heading, PageMeta } from '../ui/heading';
import { useState } from 'react';
import { Link, type LoaderFunctionArgs, useLocation } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import { ArrowRight, ArrowUpRight, BookOpen, CodeXml, MessageCircle, Mail } from 'lucide-react';
import { allPages, catalogPath, docs, request, useList, useSession, httpLink } from '../lib/api';
import { prefetch } from '../lib/visitor.server';
import { Header } from '../ui/shell';
import { Away, Loading, Failure, Empty, CookiePreferences, useCookieChoice } from '../ui/common';
import { Content } from '../ui/content';
import { Served } from '../ui/served';
import { Footer } from './home';
import help from '../features/help.json';
import './public-pages.css';

const project = 'https://github.com/Cloud-CV/EvalAI';
const summaries: Record<string, { title: string; description: string }> = {
  '/about': {
    title: 'About EvalAI',
    description:
      'EvalAI is an open source platform that evaluates AI models on the same data, metrics and rules, so that research teams can compare results fairly.',
  },
  '/team': {
    title: 'Our team',
    description:
      'Meet the core team and the contributors who build EvalAI, the open source AI evaluation platform.',
  },
  '/get-involved': {
    title: 'Get involved',
    description:
      'Contribute code to EvalAI, join the community, report an issue or partner with us on an AI challenge.',
  },
  '/contact': {
    title: 'Contact us',
    description:
      'Get help with an EvalAI challenge, a submission or your account, and find answers to common questions.',
  },
  '/privacy-policy': {
    title: 'Privacy policy',
    description:
      'How EvalAI collects, uses and protects your information, and how to change your cookie choice.',
  },
};
export const handle = { public: true };
export const loader = ({ context, request }: LoaderFunctionArgs) =>
  /^\/team\/?$/.test(new URL(request.url).pathname)
    ? prefetch(context, async (read, cache) => {
        cache.setQueryData(['list', teamPath], await allPages<Person>(teamPath, undefined, read));
      })
    : null;
export const clientLoader = () => null;
export default function PublicPage() {
  const path = useLocation().pathname.replace(/\/$/, '');
  return (
    <div className="public">
      {summaries[path] && <PageMeta {...summaries[path]} path={path} />}
      <Header />
      <main id="page" className="info-page">
        {path === '/team' ? (
          <Served>
            <Directory />
          </Served>
        ) : path === '/contact' ? (
          <Contact />
        ) : path === '/privacy-policy' ? (
          <Privacy />
        ) : path === '/get-involved' ? (
          <Involved />
        ) : (
          <About />
        )}
      </main>
      <Footer />
    </div>
  );
}
function About() {
  return (
    <>
      <div className="intro-grid">
        <div>
          <Heading>About EvalAI</Heading>
          <p className="subtitle">A shared way to evaluate AI models.</p>
          <p>
            Comparing two methods gets difficult when their authors use different data splits or
            implement a metric differently. EvalAI lets organizers specify the data, the evaluation
            script and the scoring rules once for every team.
          </p>
          <p>
            The open source team at <Away href="https://cloudcv.org">CloudCV</Away> built EvalAI to
            make AI research easier to reproduce. Participants can submit predictions or code and
            compare results on a shared leaderboard.
          </p>
          <div className="actions">
            <Link className="btn primary" to={catalogPath}>
              Browse challenges <ArrowRight size={16} />
            </Link>
            <Link className="btn" to="/team">
              Meet the team
            </Link>
          </div>
        </div>
        <div className="art-panel">
          <img src="/layers.png" alt="" />
        </div>
      </div>
      <div className="info-links">
        {[
          [BookOpen, 'Read the paper', 'https://arxiv.org/abs/1902.03570'],
          [CodeXml, 'Explore the repository', project],
          [MessageCircle, 'Get involved', '/get-involved'],
        ].map(([Icon, title, href]) => {
          const url = String(href);
          return (
            <div className="panel" key={url}>
              <Icon size={23} />
              {url.startsWith('/') ? (
                <Link to={url}>
                  {String(title)} <ArrowRight size={15} />
                </Link>
              ) : (
                <Away href={url}>{String(title)}</Away>
              )}
            </div>
          );
        })}
      </div>
    </>
  );
}
function Involved() {
  return (
    <>
      <Heading>Get involved</Heading>
      <p className="subtitle">
        Help improve the platform, contribute a fix or organize a challenge.
      </p>
      <div className="two involved">
        <section className="panel">
          <CodeXml />
          <h2>Contribute code</h2>
          <p>Read the contribution guide, choose an issue and include tests with your change.</p>
          <Away href={project + '#contributing'}>Contributor guide</Away>
        </section>
        <section className="panel">
          <MessageCircle />
          <h2>Join the community</h2>
          <p>Discuss new evaluation ideas or get help developing EvalAI.</p>
          <div className="row wrap">
            <Away href="https://groups.google.com/g/evalai">Google Group</Away>
            <Away href="https://gitter.im/Cloud-CV/EvalAI">Gitter</Away>
          </div>
        </section>
        <section className="panel">
          <BookOpen />
          <h2>Report an issue</h2>
          <p>
            Include the screen, steps to reproduce the problem and what you expected. Leave
            credentials and private data out of public issues.
          </p>
          <Away href={project + '/issues'}>GitHub issues</Away>
        </section>
        <section className="panel">
          <Mail />
          <h2>Press and partnerships</h2>
          <p>Contact the team about collaborative research, hosting or press enquiries.</p>
          <div className="row wrap">
            <Link to="/contact">
              Contact us <ArrowRight size={15} />
            </Link>
            <a href="mailto:team@eval.ai">
              team@eval.ai <ArrowUpRight size={15} />
            </a>
          </div>
        </section>
      </div>
    </>
  );
}
const teamPath = 'web/team/';
type Person = {
  name: string;
  description: string | null;
  github_url: string | null;
  linkedin_url: string | null;
  personal_website: string | null;
  headshot: string | null;
  team_type: string;
};
function Directory() {
  const team = useList<Person>(teamPath);
  return (
    <>
      <Heading>Our team</Heading>
      <p className="subtitle">Meet the people behind EvalAI.</p>
      {team.isPending ? (
        <Loading />
      ) : team.error ? (
        <Failure error={team.error} retry={team.refetch} />
      ) : !team.data.length ? (
        <Empty title="Directory not available yet">
          <Link className="btn" to="/get-involved">
            Get involved
          </Link>
        </Empty>
      ) : (
        ['Core Team', 'Contributor'].map((type) => {
          const people = team.data.filter((member) => member.team_type === type);
          return people.length ? (
            <section className="roster" key={type}>
              <h2>{type === 'Core Team' ? 'Core team' : 'Contributors'}</h2>
              <div className="people">
                {people.map((m, i) => (
                  <article className="panel stack" key={i}>
                    <div className="row">
                      <div className="avatar">
                        {httpLink(m.headshot) ? (
                          <img
                            loading="lazy"
                            alt=""
                            referrerPolicy="no-referrer"
                            src={httpLink(m.headshot)}
                          />
                        ) : (
                          m.name
                            .split(/\s+/)
                            .map((w) => w[0])
                            .slice(0, 2)
                            .join('')
                        )}
                      </div>
                      <h3>{m.name}</h3>
                    </div>
                    {m.description && <p>{m.description}</p>}
                    <div className="row wrap">
                      {(
                        [
                          ['GitHub', m.github_url],
                          ['LinkedIn', m.linkedin_url],
                          ['Website', m.personal_website],
                        ] as const
                      ).map(([title, url]) =>
                        url && httpLink(url) ? (
                          <Away key={title} href={url}>
                            {title}
                          </Away>
                        ) : null,
                      )}
                    </div>
                  </article>
                ))}
              </div>
            </section>
          ) : null;
        })
      )}
    </>
  );
}
function Contact() {
  const user = useSession();
  const action = useMutation({
    mutationFn: (data: FormData) =>
      request<{ message: string }>('next/contact/', 'POST', Object.fromEntries(data)),
  });
  return (
    <>
      <Heading>Contact us</Heading>
      <p className="subtitle">Get help with a challenge, a submission or your account.</p>
      <div className="contact-grid">
        <section>
          <h2>Frequently asked questions</h2>
          {help.faq.map((group) => (
            <section className="questions" key={group.audience}>
              <h3>{group.audience}</h3>
              {group.questions.map((q) => (
                <details key={q.question}>
                  <summary>{q.question}</summary>
                  <Content html={q.answer} />
                </details>
              ))}
            </section>
          ))}
        </section>
        <section className="panel">
          <h2>Send a message</h2>
          {user.isPending ? (
            <Loading />
          ) : user.error ? (
            <Failure error={user.error} retry={user.refetch} />
          ) : action.isSuccess ? (
            <div className="stack">
              <p role="status">{action.data.message}</p>
              <button className="btn" onClick={() => action.reset()}>
                Write another message
              </button>
            </div>
          ) : (
            <form
              className="stack"
              key={user.data?.pk ?? 0}
              onSubmit={(e) => {
                e.preventDefault();
                if (!action.isPending) action.mutate(new FormData(e.currentTarget));
              }}
            >
              <label>
                Name
                <input
                  type="text"
                  name="name"
                  required
                  maxLength={100}
                  autoComplete="name"
                  defaultValue={user.data?.username ?? ''}
                  readOnly={!!user.data}
                  aria-describedby={user.data ? 'contact-account' : undefined}
                />
              </label>
              <label>
                Email
                <input
                  type="email"
                  name="email"
                  required
                  maxLength={70}
                  autoComplete="email"
                  defaultValue={user.data?.email ?? ''}
                  readOnly={!!user.data}
                  aria-describedby={user.data ? 'contact-account' : undefined}
                />
              </label>
              {user.data && (
                <small id="contact-account">Your name and email come from your account.</small>
              )}
              <label>
                Message
                <textarea
                  name="message"
                  rows={6}
                  required
                  maxLength={500}
                  placeholder="Include the challenge URL, team and submission ID if relevant."
                />
              </label>
              <small>Keep passwords and API tokens out of your message.</small>
              {action.error && <Failure error={action.error} />}
              <button className="btn primary" disabled={action.isPending}>
                Send message <ArrowRight size={16} />
              </button>
            </form>
          )}
        </section>
      </div>
    </>
  );
}
function Privacy() {
  const [open, toggle] = useState(false),
    choice = useCookieChoice();
  return (
    <div className="policy">
      <Heading>Privacy policy</Heading>
      <section className="panel between wrap">
        <div>
          <h2>Cookie preferences</h2>
          <p>Current choice · {choice || 'No preference saved'}</p>
        </div>
        <button className="btn small" onClick={() => toggle(true)}>
          Change preferences
        </button>
      </section>
      {open && <CookiePreferences edit onDone={() => toggle(false)} />}
      <p className="subtitle">
        The following text comes from EvalAI’s existing privacy policy, last edited May 29, 2017.{' '}
        <Away href="https://eval.ai/privacy-policy">View the published policy</Away>
      </p>
      <Content html={help.policy} />
      <div className="actions">
        <Link to="/contact">Contact us</Link>
        <Away href={docs}>Documentation</Away>
      </div>
    </div>
  );
}
