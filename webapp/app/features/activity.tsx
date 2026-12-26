import { Link } from 'react-router';
import { activityLabels, groups, type activityTotals, type ActivityGroup } from '../lib/activity';
import { challengePath } from '../lib/api';

type PhaseCounts = {
  phase: { id: number; name: string };
  activity: ReturnType<typeof activityTotals>;
  total_submissions: number;
};
export function phaseEntries(id: number, phaseId: number, filter?: ActivityGroup) {
  const path = challengePath(id, 'my-challenge-all-submission') + '?phase=' + phaseId;
  return filter ? path + '&status=' + filter : path;
}

export function Activity({ id, rows }: { id: number; rows: PhaseCounts[] }) {
  if (!rows.length) return <p>No phases configured.</p>;
  const different = rows.some((r) => r.activity.total !== r.total_submissions);
  return (
    <section className="activity panel" aria-label="Submission activity">
      {rows.map(({ phase, activity }) => (
        <article key={phase.id} aria-label={phase.name + ' activity'}>
          <div className="between wrap">
            <h3>{phase.name}</h3>
            <Link to={phaseEntries(id, phase.id)}>
              {activity.total.toLocaleString('en-US')}{' '}
              {activity.total === 1 ? 'submission' : 'submissions'}
            </Link>
          </div>
          <div className="activity-scale">
            {groups.map((key, index) => {
              const from = groups.slice(0, index).reduce((sum, k) => sum + activity[k], 0);
              const n = activity[key],
                label = activityLabels[key];
              const description = label + ' ' + n.toLocaleString('en-US') + ' for ' + phase.name;
              return (
                <Link
                  key={key}
                  to={phaseEntries(id, phase.id, key)}
                  className={'activity-part state-' + key}
                  aria-label={description}
                  title={description}
                >
                  {n > 0 && (
                    <span
                      className="activity-bar"
                      aria-hidden="true"
                      style={{
                        left: (100 * from) / activity.total + '%',
                        width: (100 * n) / activity.total + '%',
                      }}
                    />
                  )}
                  <span className="activity-dot" aria-hidden="true" />
                  {label} <b>{n.toLocaleString('en-US')}</b>
                </Link>
              );
            })}
          </div>
        </article>
      ))}
      {different && (
        <p className="activity-note">
          The chart shows entries available in All submissions. The original phase totals also count
          ignored entries. Refresh to include recent changes.
        </p>
      )}
    </section>
  );
}
