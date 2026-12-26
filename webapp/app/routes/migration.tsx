import { useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { ArrowUpRight, ChevronDown, Download, Search, X } from 'lucide-react';
import { useResource } from '../lib/api';
import type { Split } from '../lib/challenge';
import { Header } from '../ui/shell';
import { Heading } from '../ui/heading';
import { download } from '../lib/files';
import { inventory, type ReviewItem } from '../review/evidence';
import './migration.css';

const { routes, dialogs, features, models, staff, templates, messages } = inventory;
const catalog: ReviewItem[] = [...features, ...routes, ...dialogs];
const parts = [
  ['all', 'All features', catalog],
  ['routes', 'Screens', routes],
  ['dialogs', 'Dialogs', dialogs],
  ['features', 'Additions', features],
  ['staff', 'Staff models', staff],
  ['models', 'Model fields', models],
  ['templates', 'Web templates', templates],
  ['messages', 'Server templates', messages],
] as const;

function Feature({ item: r }: { item: ReviewItem }) {
  return (
    <article className="audit-row">
      <details>
        <summary>
          <code>{r.id}</code>
          <span>
            <strong>{r.title}</strong>
            <small>
              {r.role}
              {r.boundary ? ' · Check limits' : ''}
            </small>
          </span>
          <ChevronDown aria-hidden size={17} />
        </summary>
        <div className="audit-description">
          <p>{r.summary}</p>
          {r.boundary && <p className="review-limit">{r.boundary}</p>}
          {'path' in r && (
            <p>
              <b>Legacy state</b> <code>{r.state}</code>
              {r.path && <code>{r.path}</code>}
            </p>
          )}
          {'related' in r && (
            <p>
              <b>Original screens</b> {r.related}
            </p>
          )}
          {'source' in r && (
            <p>
              <b>Source</b>
              <code>
                {r.source} · line {r.line}
              </code>
              {'template' in r && <code>{r.template}</code>}
            </p>
          )}
          <p>
            <b>Related tests</b>
            {r.tests.map((t) => (
              <code key={t}>{t}</code>
            ))}
          </p>
        </div>
      </details>
      {r.to ? (
        <Link className="btn small" aria-label={'Open ' + r.title} to={r.to}>
          Open <ArrowUpRight size={14} />
        </Link>
      ) : (
        <small>See details</small>
      )}
    </article>
  );
}

function Table({ headings, rows }: { headings: string[]; rows: string[][] }) {
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {headings.map((h) => (
              <th key={h}>{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {r.map((value, j) => (
                <td key={headings[j]} data-label={headings[j]}>
                  {value || '—'}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export default function Migration() {
  const [params, setParams] = useSearchParams();
  const schedule = useResource<{ splits: Split[] }>('next/challenges/4/schedule/');
  const example = schedule.data?.splits.find(
    (s) =>
      s.challenge_phase_name === 'Development' &&
      s.dataset_split_name === 'Residential' &&
      s.leaderboard_schema?.labels?.includes('error rate') &&
      s.visibility === 3,
  );
  function resolveExample<T extends ReviewItem>(record: T): T {
    if (!record.to?.includes(':phaseSplitId')) return record;
    return {
      ...record,
      to: example ? record.to.replace(':phaseSplitId', String(example.id)) : null,
    };
  }
  const [term, setTerm] = useState('');
  const [limits, choose] = useState(false);
  const section = parts.find(([id]) => id === params.get('section')) ?? parts[0];
  const query = term.trim().toLowerCase().split(/\s+/);
  function matches(row: unknown) {
    const text = JSON.stringify(row).toLowerCase();
    return query.every((q) => text.includes(q));
  }
  const count = section[2].filter(matches).length;
  const select = (name: string) => {
    setTerm('');
    choose(false);
    setParams(name === 'all' ? {} : { section: name }, { preventScrollReset: true });
  };
  const save = () =>
    download(
      'EvalAI-feature-inventory.json',
      new Blob([JSON.stringify({ ...inventory, routes: routes.map(resolveExample) }, null, 2)], {
        type: 'application/json',
      }),
    );
  const technical = ['staff', 'models', 'templates', 'messages'].includes(section[0]);
  const shown = technical
    ? []
    : (section[2] as readonly ReviewItem[]).filter((r) => matches(r) && (!limits || r.boundary));
  const total = technical ? count : shown.length;
  return (
    <>
      <Header />
      <main className="audit" id="page">
        <div className="audit-top">
          <div>
            <p className="eyebrow">Migration review</p>
            <Heading>Feature coverage</Heading>
            <p>
              Compare the local app with EvalAI. Expand a row to see its behavior, original source
              and related checks.
            </p>
          </div>
          <button className="btn primary" onClick={save}>
            <Download size={17} />
            Download inventory
          </button>
        </div>
        <div className="audit-stats">
          {[
            [routes.length, 'Router states'],
            [dialogs.length, 'Dialogs'],
            [features.length, 'New features'],
            [staff.length, 'Staff models'],
          ].map(([n, text]) => (
            <div key={text}>
              <strong>{n}</strong>
              <span>{text}</span>
            </div>
          ))}
        </div>
        <details className="review-scope">
          <summary>
            What works locally and what needs staging <ChevronDown size={16} />
          </summary>
          <p>
            The React and TypeScript app uses the EvalAI Django backend, PostgreSQL and local job
            queues. Mail stays in a local outbox. The local evaluators support eight binary
            predictions and EvalAI’s matching lines example with phase-specific annotations.
            External mail delivery, private cloud files, GitHub workflows, remote containers and
            scaling require separate staging checks.
          </p>
          <p>
            Source counts describe the original code at{' '}
            <code>{inventory.baseline.slice(0, 8)}</code> with the local badge changes. Each test
            covers specific scenarios. Counts alone cannot establish full parity or certify
            security.
          </p>
          <p>
            Open links use Urban Scene Parsing when possible. Sign in with the appropriate role for
            private views. Dialog links open their parent panels. For a new upload, use{' '}
            <Link to="/web/challenges/challenge-page/3/submission">an open challenge</Link>.
          </p>
        </details>
        <nav className="audit-tabs" aria-label="Inventory sections">
          {parts.map(([id, title, items]) => (
            <button key={id} aria-pressed={id === section[0]} onClick={() => select(id)}>
              {title}
              <small>{items.length}</small>
            </button>
          ))}
        </nav>
        <div className="audit-tools">
          <label>
            <Search size={18} />
            <input
              type="search"
              aria-label="Search features"
              placeholder="Search by feature, ID or source file"
              maxLength={120}
              value={term}
              onChange={(e) => setTerm(e.target.value)}
            />
            {term && (
              <button className="icon" aria-label="Reset search" onClick={() => setTerm('')}>
                <X size={15} />
              </button>
            )}
          </label>
          {!technical && (
            <button className="btn small" aria-pressed={limits} onClick={() => choose(!limits)}>
              Show limits
            </button>
          )}
          <span role="status">
            {total} {total === 1 ? 'result' : 'results'}
          </span>
        </div>
        {section[0] === 'staff' && (
          <p>
            The original Django staff interface remains separate. Registration, list views,
            available add forms and access checks are covered in <code>test_admin.py</code>.
            Infrastructure actions require staging.
          </p>
        )}
        {section[0] === 'models' && (
          <p>
            The categories below describe the original design inventory. They do not imply that a
            field is editable. Permissions and serializers control changes.
          </p>
        )}
        {section[0] === 'templates' && (
          <p>
            Inspect {templates.reduce((n, t) => n + t.rules.length, 0)} original conditions, form
            actions and navigation directives. This index excludes commented code.
          </p>
        )}
        {section[0] === 'messages' && (
          <p>
            Server-rendered account, email and error templates are listed for review. Authentication
            messages are tested using the local outbox.
          </p>
        )}
        {total === 0 ? (
          <div className="empty">
            <h2>No matching items</h2>
            <button className="btn" onClick={() => select(section[0])}>
              Clear filters
            </button>
          </div>
        ) : (
          <div className="audit-list">
            {shown.map((r) => (
              <Feature key={r.id} item={resolveExample(r)} />
            ))}
            {section[0] === 'staff' &&
              staff.filter(matches).map((r) => (
                <details className="audit-tech" key={r.model}>
                  <summary>
                    <strong>{r.model}</strong>
                    <small>{r.app}</small>
                    <ChevronDown size={16} />
                  </summary>
                  <code>
                    {r.source} · line {r.line}
                  </code>
                  {Object.entries({
                    Columns: r.display,
                    Search: r.search,
                    Filters: r.filters,
                    'Read only': r.readonly,
                    Actions: r.actions,
                  }).map(
                    ([k, v]) =>
                      v.length > 0 && (
                        <p key={k}>
                          <b>{k}</b> {v.join(', ')}
                        </p>
                      ),
                  )}
                </details>
              ))}
            {section[0] === 'models' && (
              <Table
                headings={['Model', 'Field', 'Type', 'Category', 'Source']}
                rows={models
                  .filter(matches)
                  .map((m) => [m.model, m.field, m.type, m.category, m.source + ' · ' + m.line])}
              />
            )}
            {section[0] === 'templates' &&
              templates.filter(matches).map((t) => (
                <details className="audit-tech" key={t.name}>
                  <summary>
                    <strong>{t.name}</strong>
                    <small>{t.rules.length} rules</small>
                    <ChevronDown size={16} />
                  </summary>
                  <code>{t.source}</code>
                  <p>{t.states.join(' · ') || 'Shared template'}</p>
                  {t.rules.length > 0 && (
                    <Table
                      headings={['Line', 'Directive', 'Expression']}
                      rows={t.rules.map((rule) => [
                        String(rule.line),
                        rule.directive,
                        rule.condition,
                      ])}
                    />
                  )}
                </details>
              ))}
            {section[0] === 'messages' &&
              messages.filter(matches).map((m) => (
                <code className="audit-tech" key={m}>
                  {m}
                </code>
              ))}
          </div>
        )}
      </main>
    </>
  );
}
