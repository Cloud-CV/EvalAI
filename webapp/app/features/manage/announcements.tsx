import { useRef, useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { Mail, Send } from 'lucide-react';
import { cache, request } from '../../lib/api';
import { challengeApiPath } from '../../lib/entries';
import { instant, type Challenge } from '../../lib/model';
import { Dialog, Failure, Loading } from '../../ui/common';
import { Block } from './sections';
import { zone } from './config';

type Draft = { subject: string; message: string; audience: string; previous_end: string | null };
type Preview = {
  teams: number;
  recipients: number;
  body: string;
  skipped_teams: string[];
  revision: string;
  id?: number;
};
type Receipt = {
  id: number;
  subject: string;
  audience: string;
  confirmed: string;
  teams: number;
  skipped_teams: string[];
  queued: number;
  accepted: number;
  failed: number;
  skipped: number;
};
const count = (n: number, label: string) => n + ' ' + label + (n === 1 ? '' : 's');
function DeliveryHistory({ path }: { path: string }) {
  const history = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => request<Receipt[]>(path, 'GET', undefined, signal),
    refetchInterval: (res) => (res.state.data?.some((r) => r.queued) ? 2000 : false),
  });
  if (history.isPending) return <Loading />;
  if (history.error) return <Failure error={history.error} retry={history.refetch} />;
  return (
    <Block
      title="Delivery history"
      info="The local outbox records one copy per eligible address. Saved messages stay on this computer."
    >
      {history.data.length ? (
        history.data.map((r) => (
          <article className="setting-line" key={r.id}>
            <div>
              <b>{r.subject}</b>
              <p>
                {r.audience} · {count(r.teams, 'team')} · {instant(r.confirmed)}
              </p>
              <p>
                {r.accepted} saved · {r.queued} queued · {r.failed} failed · {r.skipped} recipients
                skipped
              </p>
              {r.skipped_teams.length > 0 && (
                <p>Teams without eligible recipients · {r.skipped_teams.join(', ')}</p>
              )}
            </div>
          </article>
        ))
      ) : (
        <p>No announcements yet.</p>
      )}
    </Block>
  );
}
export function Announcements({ challenge }: { challenge: Challenge }) {
  const path = challengeApiPath(challenge.id) + 'announcements/';
  const [draft, setDraft] = useState<Draft>();
  const [confirm, ask] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  const preview = useMutation({
    mutationFn: ({ value, revision }: { value: Draft; revision?: string }) =>
      request<Preview>(path, 'POST', { ...value, mode: revision ? 'test' : 'preview', revision }),
  });
  const send = useMutation({
    mutationFn: () =>
      request<Receipt>(path, 'POST', { ...draft, mode: 'send', id: preview.data?.id }),
    onSuccess: async () => {
      ask(false);
      preview.reset();
      setDraft(undefined);
      form.current?.reset();
      await cache.invalidateQueries({ queryKey: [path] });
      await cache.invalidateQueries({ queryKey: [challengeApiPath(challenge.id) + 'settings/'] });
    },
  });
  function reset() {
    preview.reset();
    send.reset();
    setDraft(undefined);
  }
  const info = preview.data,
    counts = info ? count(info.recipients, 'recipient') + ' · ' + count(info.teams, 'team') : '';
  return (
    <>
      <Block
        title="Message participant teams"
        info="Only opted-in members with verified, working email addresses are included. Active teams have made a submission."
      >
        <form
          ref={form}
          className="stack"
          onChange={reset}
          onSubmit={(e) => {
            e.preventDefault();
            const data = new FormData(e.currentTarget);
            const previous = String(data.get('previous_end'));
            const value = {
              subject: String(data.get('subject')).trim(),
              message: String(data.get('message')).trim(),
              audience: String(data.get('audience')),
              previous_end: previous ? new Date(previous).toISOString() : null,
            };
            setDraft(value);
            send.reset();
            preview.mutate({ value });
          }}
        >
          <label>
            Audience
            <select name="audience">
              <option value="approved">Approved teams</option>
              <option value="pending">Pending teams</option>
              <option value="active">Active teams</option>
            </select>
          </label>
          <label>
            Subject
            <input required maxLength={150} name="subject" />
          </label>
          <label>
            Message
            <textarea name="message" required rows={4} maxLength={4000} />
          </label>
          <details>
            <summary>Include a deadline change</summary>
            <p>Current deadline · {instant(challenge.end_date)}</p>
            <label>
              Previous deadline · {zone()}
              <input type="datetime-local" name="previous_end" />
            </label>
          </details>
          <div className="row">
            <button className="btn small" disabled={preview.isPending || send.isPending}>
              <Mail size={16} />
              Preview announcement
            </button>
          </div>
        </form>
        {preview.error && <Failure error={preview.error} />}
        {send.isSuccess && (
          <p role="status" className="saved">
            Announcement queued in the local outbox.
          </p>
        )}
      </Block>
      {draft && info && (
        <Block title="Preview" info={counts}>
          <div className="stack">
            <b>{draft.subject}</b>
            <p style={{ whiteSpace: 'pre-wrap' }}>{info.body}</p>
            {info.skipped_teams.length > 0 && (
              <p>Teams without eligible recipients · {info.skipped_teams.join(', ')}</p>
            )}
            {info.id && (
              <p role="status" className="saved">
                Test saved to your local outbox. Review the message before confirming.
              </p>
            )}
            <div className="row wrap">
              <button
                className="btn small"
                disabled={!info.recipients || !!info.id || preview.isPending}
                onClick={() => preview.mutate({ value: draft, revision: info.revision })}
              >
                Send test to me
              </button>
              <button className="btn primary small" disabled={!info.id} onClick={() => ask(true)}>
                <Send size={16} />
                Review delivery
              </button>
            </div>
          </div>
        </Block>
      )}
      {confirm && info && (
        <Dialog title="Confirm announcement" onClose={() => ask(false)}>
          <h3>{draft?.subject}</h3>
          <p>
            {counts} · {draft?.audience}
          </p>
          <p>Messages will be saved to the local outbox. No external mail will be sent.</p>
          {send.error && <Failure error={send.error} />}
          <div className="actions">
            <button className="btn" onClick={() => ask(false)}>
              Cancel
            </button>
            <button className="btn primary" onClick={() => send.mutate()} disabled={send.isPending}>
              Confirm local delivery
            </button>
          </div>
        </Dialog>
      )}
      <DeliveryHistory path={path} />
    </>
  );
}
