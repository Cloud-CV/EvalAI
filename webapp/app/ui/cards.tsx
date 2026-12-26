import { useState } from 'react';
import { SaveStar, useIndex } from '../features/saved';
import { Link } from 'react-router';
import { ArrowRight, CalendarDays, Trophy, Layers } from 'lucide-react';
import { Dialog } from './common';
import { type ChallengeSummary, day, domainLabel, instant } from '../lib/model';
import { period, periods } from '../lib/discovery';
import { challengePath, useSession } from '../lib/api';
const crop: Record<string, number[]> = {
  2: [544, 645, 448, 190],
  3: [63, 645, 447, 190],
  4: [65, 331, 443, 199],
  5: [1025, 645, 447, 190],
  6: [1026, 331, 444, 199],
};
export function Cover({ data: c }: { data: ChallengeSummary }) {
  const sample = c.image?.match(/\/logos\/evalai-example-(\d+)\.png$/)?.[1];
  const [broken, setBroken] = useState<string | null>(null);
  const url =
    !sample && c.image && c.image !== broken ? '/api/next/challenges/' + c.id + '/cover/' : null;
  const rect = sample ? crop[sample] : undefined;
  const [x, y, w, h] = rect ?? [0, 0, 1, 1];
  return (
    <div className={'cover cover-' + (sample || 'generic')} aria-hidden="true">
      {rect ? (
        <div
          style={{
            width: `max(100%, calc(100cqh * ${w / h}))`,
            aspectRatio: `${w}/${h}`,
            backgroundPosition: `${(x * 100) / (1536 - w)}% ${(y * 100) / (1024 - h)}%`,
            backgroundSize: `${153600 / w}% ${102400 / h}%`,
          }}
        />
      ) : url || sample === '1' ? (
        <img
          key={c.image}
          onError={() => setBroken(c.image)}
          referrerPolicy="no-referrer"
          loading="lazy"
          alt=""
          src={url || '/detection.jpg'}
        />
      ) : (
        <svg viewBox="0 0 300 120" preserveAspectRatio="xMidYMid slice">
          {Array.from({ length: 20 }, (_, i) => (
            <path
              key={i}
              d={`M-5 ${2 + i * 6} Q95 ${170 - 6 * i} 144 ${66 - i} T305 ${8 + i * 6}`}
              fill="none"
              stroke="currentColor"
            />
          ))}
        </svg>
      )}
    </div>
  );
}
export function Status({ data }: { data: ChallengeSummary }) {
  const p = period(data);
  return <span className={'pill ' + p}>{periods[p]}</span>;
}
export function Deadline({ data: c }: { data: ChallengeSummary }) {
  const p = period(c);
  return (
    <>
      {p === 'future' ? 'Starts' : p === 'past' ? 'Ended' : 'Ends'}{' '}
      {day(p === 'future' ? c.start_date : c.end_date)}
    </>
  );
}
export function ChallengeCard({
  data: c,
  featured = false,
  team,
  hosted = false,
}: {
  data: ChallengeSummary;
  featured?: boolean;
  team?: string | null;
  hosted?: boolean;
}) {
  const { data: user } = useSession();
  const [open, details] = useState(false);
  const live = useIndex().data?.[c.id];
  // The server sends the first page of cards with their counts.
  const stats = live ?? (c.team_count === undefined ? undefined : c);
  const href = challengePath(c.id) + (user && team && /^\d+$/.test(team) ? '?team=' + team : '');
  return (
    <article className={featured ? 'card feature' : 'card'}>
      <Cover data={c} />
      {!featured && user && !hosted && <SaveStar challenge={c} />}
      <div className="card-copy">
        {featured ? (
          <div className="host-line">
            <img src="/mark.png" alt="" />
            {c.creator.team_name}
            <span className={'tag ' + c.domain}>{domainLabel(c)}</span>
          </div>
        ) : (
          <div className="between">
            <Status data={c} />
            <small>{domainLabel(c)}</small>
          </div>
        )}
        <h3>
          <Link to={href}>{c.title}</Link>
        </h3>
        <p>{featured ? c.short_description : c.creator.team_name}</p>
        {hosted && (
          <div className="row wrap card-flags">
            <span className={'tag ' + (c.approved_by_admin ? 'approved' : '')}>
              {c.approved_by_admin
                ? 'Admin approved'
                : c.is_approval_requested
                  ? 'Under review'
                  : 'Needs approval'}
            </span>
            <span className="tag">{c.published ? 'Public' : 'Private'}</span>
          </div>
        )}
        {stats && (
          <small className="stats-line">
            {stats.team_count} teams · {stats.submission_count} submissions
          </small>
        )}
        <div className="card-end">
          {featured ? (
            <>
              <b>
                {c.has_prize ? (
                  <>
                    <Trophy size={15} /> Prizes available
                  </>
                ) : (
                  <>
                    <Layers size={15} /> {c.phase_count ? c.phase_count + ' phases' : 'View phases'}
                  </>
                )}
              </b>
              <Deadline data={c} />
            </>
          ) : (
            <>
              <button className="card-dates" aria-haspopup="dialog" onClick={() => details(true)}>
                <CalendarDays size={15} />
                <Deadline data={c} />
                <span className="visually-hidden">Dates and tags for {c.title}</span>
              </button>
              <ArrowRight size={17} />
            </>
          )}
        </div>
      </div>
      {open && (
        <Dialog title={c.title} onClose={() => details(false)}>
          <div className="stack">
            <p>
              {c.creator.team_name} · {domainLabel(c)}
            </p>
            <div>
              <h3>Schedule</h3>
              <p>
                Starts {instant(c.start_date)}
                <br />
                Ends {instant(c.end_date)}
              </p>
            </div>
            <div>
              <h3>Tags</h3>
              {c.list_tags?.length ? (
                <div className="row wrap card-flags">
                  {c.list_tags.map((t) => (
                    <span className="tag" key={t}>
                      {t}
                    </span>
                  ))}
                </div>
              ) : (
                <p>No tags.</p>
              )}
            </div>
            <Link className="btn primary" to={href}>
              Open challenge <ArrowRight size={16} />
            </Link>
          </div>
        </Dialog>
      )}
    </article>
  );
}
