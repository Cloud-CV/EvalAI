import { useRef, useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router';
import { ArrowLeft, MessageSquare, Pin, Plus, Search, Trash2 } from 'lucide-react';
import { cache, request } from '../lib/api';
import { type ChallengeView } from '../lib/challenge';
import { challengeApiPath } from '../lib/entries';
import { instant } from '../lib/model';
import { Dialog, Empty, Failure, Loading } from '../ui/common';
import './discussions.css';

type Post = {
  id: number;
  body: string;
  host: boolean;
  author: string;
  mine: boolean;
  created: string;
};
type Topic = Post & {
  title: string;
  phase: number | null;
  answered: boolean;
  updated: string;
  reply_count: number;
};
type Reply = Post & { pinned: boolean };
type Thread = Topic & { replies: Reply[] };
type Props = { view: ChallengeView };
type DiscussionProps = Props & { path: string; select: (id: number | null) => void };
function Byline({ post }: { post: Post }) {
  return (
    <div className="row wrap byline">
      <b>{post.author}</b>
      {post.host && <span className="tag">Host</span>}
      {post.mine && <small>You</small>}
      <small>{instant(post.created)}</small>
    </div>
  );
}
function Question({ view, path, select, close }: { close: () => void } & DiscussionProps) {
  const action = useMutation({
    mutationFn: (values: FormData) =>
      request<{ id: number }>(path, 'POST', {
        title: values.get('title'),
        body: values.get('body'),
        phase: Number(values.get('phase')) || null,
      }),
    onSuccess: ({ id }) => {
      void cache.invalidateQueries({ queryKey: [path] });
      close();
      select(id);
    },
  });
  return (
    <Dialog title="Ask a question" onClose={close}>
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          action.mutate(new FormData(e.currentTarget));
        }}
      >
        <label>
          Phase
          <select name="phase">
            <option value="">General</option>
            {view.phases.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
                {p.is_public ? '' : ' · Private'}
              </option>
            ))}
          </select>
        </label>
        <label>
          Question title
          <input required name="title" maxLength={160} />
        </label>
        <label>
          Details
          <textarea name="body" required maxLength={4000} rows={5} />
        </label>
        <p>Keep test labels, private links and personal information out of your post.</p>
        {action.error && <Failure error={action.error} />}
        <div className="actions">
          <button type="button" className="btn" onClick={close}>
            Cancel
          </button>
          <button className="btn primary" disabled={action.isPending}>
            Post question
          </button>
        </div>
      </form>
    </Dialog>
  );
}
function List({ view, path, select }: DiscussionProps) {
  const [params, set] = useSearchParams(),
    [asking, ask] = useState(false);
  const searchInput = useRef<HTMLInputElement>(null);
  const query = params.get('q') || '',
    phase = params.get('phase') || '',
    sort = params.get('sort') || 'recent',
    page = Number(params.get('page')) || 1;
  function next(key: string, value: string) {
    const copy = new URLSearchParams(params);
    const text = searchInput.current?.value.trim();
    if (text) copy.set('q', text);
    else copy.delete('q');
    if (key !== 'page') copy.delete('page');
    if (value) copy.set(key, value);
    else copy.delete(key);
    set(copy);
  }
  const listing = useQuery({
    queryKey: [path, params.toString()],
    queryFn: ({ signal }) =>
      request<{ count: number; results: Topic[] }>(path + '?' + params, 'GET', undefined, signal),
  });
  const total = listing.data?.count || 0;
  const link = (id: number) => {
    const q = new URLSearchParams(params);
    q.set('topic', String(id));
    return '?' + q;
  };
  return (
    <section className="stack">
      <div className="between wrap">
        <h2>Discussions</h2>
        <button className="btn primary small" onClick={() => ask(true)}>
          <Plus size={16} />
          Ask a question
        </button>
      </div>
      <div className="between wrap filters">
        <form
          className="row discuss-search"
          onSubmit={(event) => {
            event.preventDefault();
            next('q', String(new FormData(event.currentTarget).get('q')).trim());
          }}
        >
          <input
            name="q"
            ref={searchInput}
            key={query}
            type="search"
            defaultValue={query}
            placeholder="Search questions and replies"
            aria-label="Search discussions"
            maxLength={100}
          />
          <button className="icon" aria-label="Search">
            <Search size={19} />
          </button>
        </form>
        <div className="row wrap">
          <label>
            Filter by phase
            <select value={phase} onChange={(e) => next('phase', e.target.value)}>
              <option value="">All phases</option>
              {view.phases.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <label>
            Sort
            <select value={sort} onChange={(e) => next('sort', e.target.value)}>
              <option value="recent">Recently active</option>
              <option value="replies">Most replies</option>
              <option value="unanswered">Unanswered</option>
            </select>
          </label>
        </div>
      </div>
      {listing.error ? (
        <Failure error={listing.error} retry={listing.refetch} />
      ) : listing.isPending ? (
        <Loading />
      ) : listing.data.results.length ? (
        <div className="panel thread-list">
          {listing.data.results.map((topic) => (
            <article key={topic.id} className="between">
              <div>
                <div className="row wrap">
                  <span className="tag">
                    {view.phases.find((p) => p.id === topic.phase)?.name || 'General'}
                  </span>
                  {topic.answered && (
                    <span className="row answer-label">
                      <Pin size={14} />
                      Pinned answer
                    </span>
                  )}
                </div>
                <h3>
                  <Link to={link(topic.id)}>{topic.title}</Link>
                </h3>
                <Byline post={topic} />
              </div>
              <span className="row muted">
                <MessageSquare size={17} />
                {topic.reply_count}
                <span className="visually-hidden"> replies</span>
              </span>
            </article>
          ))}
        </div>
      ) : (
        <Empty
          title={
            query || phase || sort === 'unanswered'
              ? 'No matching discussions'
              : 'Start the discussion'
          }
        >
          <p>Ask about evaluation, data or the submission format.</p>
          {params.size > 0 && (
            <button className="btn small" onClick={() => set({})}>
              Clear filters
            </button>
          )}
        </Empty>
      )}
      {(total > 20 || page > 1) && (
        <div className="row">
          <button
            className="btn small"
            disabled={page <= 1}
            onClick={() => next('page', String(page - 1))}
          >
            Previous
          </button>
          <span>Page {page}</span>
          <button
            className="btn small"
            disabled={page * 20 >= total}
            onClick={() => next('page', String(page + 1))}
          >
            Next
          </button>
        </div>
      )}
      {asking && <Question view={view} path={path} select={select} close={() => ask(false)} />}
    </section>
  );
}

type Change = { pin: number | null } | { remove: 'thread' | number } | { body: string };
function Conversation({ path, id, select, view }: DiscussionProps & { id: number }) {
  const [confirm, ask] = useState<'thread' | number>(),
    [draft, edit] = useState('');
  const url = path + id + '/';
  const { role } = view;
  const thread = useQuery({
    queryKey: [path, id],
    queryFn: ({ signal }) => request<Thread>(url, 'GET', undefined, signal),
  });
  const action = useMutation({
    mutationFn: async (change: Change) => {
      if ('remove' in change)
        return request(
          change.remove === 'thread' ? url : url + 'replies/' + change.remove + '/',
          'DELETE',
        );
      return request(url, 'pin' in change ? 'PATCH' : 'POST', change);
    },
    onSuccess: async (_, change) => {
      ask(undefined);
      if ('body' in change) edit('');
      if ('remove' in change && change.remove === 'thread') {
        void cache.invalidateQueries({ queryKey: [path], refetchType: 'none' });
        select(null);
        return;
      }
      await cache.invalidateQueries({ queryKey: [path] });
    },
  });
  const t = thread.data;
  return (
    <section className="stack thread">
      <div className="between wrap">
        <button className="link" onClick={() => select(null)}>
          <ArrowLeft size={16} />
          All discussions
        </button>
        {t && (role.host || (t.mine && !t.replies.length)) && (
          <button className="btn small" onClick={() => ask('thread')}>
            <Trash2 size={15} />
            Remove discussion
          </button>
        )}
      </div>
      {thread.error ? (
        <Failure error={thread.error} retry={thread.refetch} />
      ) : !t ? (
        <Loading />
      ) : (
        <>
          <article className="panel stack">
            <div className="row">
              <span className="tag">
                {view.phases.find((p) => p.id === t.phase)?.name || 'General'}
              </span>
            </div>
            <h2>{t.title}</h2>
            <Byline post={t} />
            <p>{t.body}</p>
          </article>
          <h3>
            {t.replies.length} {t.replies.length === 1 ? 'reply' : 'replies'}
          </h3>
          {t.replies.map((r) => (
            <article key={r.id} className={'panel stack' + (r.pinned ? ' pinned' : '')}>
              <div className="between wrap">
                <Byline post={r} />
                {r.pinned && (
                  <span className="row answer-label">
                    <Pin size={14} />
                    Pinned answer
                  </span>
                )}
              </div>
              <p>{r.body}</p>
              <div className="row wrap">
                {role.host && r.host && (
                  <button
                    className="btn small"
                    disabled={action.isPending}
                    onClick={() => action.mutate({ pin: r.pinned ? null : r.id })}
                  >
                    {r.pinned ? 'Unpin' : 'Pin answer'}
                  </button>
                )}
                {(role.host || r.mine) && (
                  <button className="link" onClick={() => ask(r.id)}>
                    Remove reply
                  </button>
                )}
              </div>
            </article>
          ))}
          {action.error && !confirm && <Failure error={action.error} />}
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              action.mutate({ body: draft });
            }}
          >
            <label>
              Your reply
              <textarea
                required
                maxLength={4000}
                value={draft}
                rows={4}
                onChange={(e) => edit(e.target.value)}
              />
            </label>
            <div className="actions">
              <button className="btn primary" disabled={action.isPending || !draft.trim()}>
                Post reply
              </button>
            </div>
          </form>
        </>
      )}
      {confirm && (
        <Dialog
          title={confirm === 'thread' ? 'Remove discussion' : 'Remove reply'}
          onClose={() => ask(undefined)}
        >
          <p>
            {confirm === 'thread'
              ? 'This will remove the question and every reply.'
              : 'This will remove the reply.'}{' '}
            This can’t be undone.
          </p>
          {action.error && <Failure error={action.error} />}
          <div className="actions">
            <button className="btn" onClick={() => ask(undefined)}>
              Cancel
            </button>
            <button
              className="btn danger primary"
              disabled={action.isPending}
              onClick={() => action.mutate({ remove: confirm })}
            >
              Remove
            </button>
          </div>
        </Dialog>
      )}
    </section>
  );
}

export function Discussions({ view }: Props) {
  const [params, set] = useSearchParams();
  const id = Number(params.get('topic'));
  function select(topic: number | null) {
    const copy = new URLSearchParams(params);
    if (topic) copy.set('topic', String(topic));
    else copy.delete('topic');
    set(copy);
  }
  const path = challengeApiPath(view.challenge.id) + 'topics/';
  return id > 0 && Number.isSafeInteger(id) ? (
    <Conversation key={path + id} id={id} view={view} path={path} select={select} />
  ) : (
    <List view={view} path={path} select={select} />
  );
}
