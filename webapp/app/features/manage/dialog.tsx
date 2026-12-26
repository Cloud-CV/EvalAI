import { useState, type ReactNode } from 'react';
import { Dialog, Failure } from '../../ui/common';
import { domains } from '../../lib/model';
import { Editor } from './editor';
import {
  texts,
  zone,
  inputTime,
  splitList,
  type SaveProps,
  type Configuration,
  type ManagedPhase,
  type Action,
  type DialogName,
} from './config';

export function EditDialog({
  kind,
  config,
  phase,
  save,
  error,
  busy,
  close,
}: {
  kind: Exclude<DialogName, 'preview'>;
  config: Configuration;
  phase?: ManagedPhase;
  close: () => void;
} & SaveProps) {
  const c = config.challenge;
  const [title, setTitle] = useState(c.title),
    [check, setCheck] = useState('');
  const [html, edit] = useState(kind in texts ? (c[kind as keyof typeof texts] ?? '') : '');
  let heading: string,
    label = 'Save changes',
    body: ReactNode,
    disabled = false,
    danger = false,
    reader = false;
  let build: (data: FormData) => Action;
  switch (kind) {
    case 'title':
      heading = 'Rename challenge';
      disabled = !title.trim() || title.trim() === c.title;
      body = (
        <label>
          Challenge title
          <input
            type="text"
            required
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            maxLength={200}
          />
        </label>
      );
      build = () => ({ patch: { challenge: { title: title.trim() } } });
      break;
    case 'published':
    case 'is_registration_open':
    case 'is_submission_paused': {
      const next = !c[kind];
      const [action, message] = {
        published: next
          ? ['Make public', 'The challenge can be listed when EvalAI approves it.']
          : ['Make private', 'This removes the challenge from public discovery.'],
        is_registration_open: next
          ? ['Open registration', 'Eligible teams can register.']
          : [
              'Close registration',
              'New teams will see Registration is closed. Registered teams keep their access.',
            ],
        is_submission_paused: next
          ? ['Pause all', 'All phases will stop accepting new submissions.']
          : ['Resume submissions', 'Open phases will accept submissions unless separately paused.'],
      }[kind];
      label = action;
      heading = label + '?';
      body = (
        <p>
          {c.title} · {message}
        </p>
      );
      build = () => ({ patch: { challenge: { [kind]: next } } });
      break;
    }
    case 'schedule':
      heading = 'Edit schedule';
      disabled = Boolean(config.platform.is_frozen);
      body = (
        <>
          <p>Times are in {zone()}.</p>
          <div className="two">
            <label>
              Start
              <input
                type="datetime-local"
                name="start"
                defaultValue={inputTime(c.start_date)}
                required
                disabled={disabled}
              />
            </label>
            <label>
              End
              <input
                type="datetime-local"
                name="end"
                required
                defaultValue={inputTime(c.end_date)}
                disabled={disabled}
              />
            </label>
          </div>
          {disabled && <p>EvalAI has frozen this schedule. Contact support for changes.</p>}
        </>
      );
      build = (data) => ({
        patch: {
          challenge: {
            start_date: new Date(String(data.get('start'))).toISOString(),
            end_date: new Date(String(data.get('end'))).toISOString(),
          },
        },
      });
      break;
    case 'domain':
      heading = 'Edit tags and domain';
      body = (
        <>
          <label>
            Domain
            <select defaultValue={c.domain ?? ''} name="domain" required>
              <option value="">Select a domain</option>
              {Object.entries(domains).map(([value, name]) => (
                <option key={value} value={value}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label>
            Tags
            <input type="text" name="tags" defaultValue={c.list_tags?.join(', ') || ''} />
            <small>Separate tags with commas.</small>
          </label>
        </>
      );
      build = (data) => ({
        patch: {
          challenge: {
            domain: String(data.get('domain')),
            list_tags: splitList(String(data.get('tags'))),
          },
        },
      });
      break;
    case 'image':
    case 'evaluation_script':
    case 'test_annotation': {
      const annotation = kind === 'test_annotation';
      heading =
        kind === 'image'
          ? 'Replace cover image'
          : annotation
            ? 'Replace test annotations'
            : 'Replace evaluation script';
      label = 'Upload file';
      disabled = annotation && check !== phase?.name;
      body = (
        <>
          {annotation && (
            <>
              <input type="hidden" name="phase" value={phase?.id} />
              <label>
                Type {phase?.name} to confirm
                <input
                  name="confirmation"
                  required
                  value={check}
                  onChange={(e) => setCheck(e.target.value)}
                />
              </label>
            </>
          )}
          <label>
            {kind === 'image'
              ? 'PNG, JPEG or WebP'
              : annotation
                ? 'Annotation file'
                : 'ZIP archive'}
            <input
              type="file"
              required
              name={kind}
              accept={
                annotation
                  ? undefined
                  : kind === 'image'
                    ? 'image/png,image/jpeg,image/webp'
                    : '.zip'
              }
            />
          </label>
          {kind !== 'image' && config.local && (
            <p>
              {annotation && config.local_evaluator === 'lines'
                ? 'Choose a UTF-8 file up to 64 KB. New submissions will use these annotations. Run the phase again to update existing scores. Pending reviews will need a new preview.'
                : annotation
                  ? 'The local binary evaluator keeps its built-in labels. These annotations stay in storage.'
                  : 'This workspace stores the archive. Only the selected built-in evaluator runs locally.'}
            </p>
          )}
        </>
      );
      build = (data) => ({ file: data });
      break;
    }
    case 'delete':
      heading = 'Delete challenge';
      danger = true;
      disabled = check !== c.title;
      label = 'Delete challenge';
      body = (
        <>
          <p>This removes the challenge from the platform. Team members will lose access.</p>
          <label>
            Type {c.title} to confirm
            <input autoComplete="off" value={check} onChange={(e) => setCheck(e.target.value)} />
          </label>
        </>
      );
      build = () => ({ remove: check });
      break;
    case 'approval':
      heading = 'Admin review';
      label = 'Request approval';
      reader = Boolean(config.platform.approved_by_admin || config.platform.is_approval_requested);
      body = (
        <p>
          {config.platform.approved_by_admin
            ? 'EvalAI approved this challenge. Use visibility to control public access.'
            : config.platform.is_approval_requested
              ? config.local
                ? 'Your request is waiting for local staff review. The notices stay in the local outbox.'
                : 'Your request is pending review.'
              : 'Each phase needs a finished submission. Request a review once your evaluation works.'}
        </p>
      );
      build = () => ({ approve: true });
      break;
    case 'invitations':
      heading = 'Invite participants';
      label = config.local ? 'Create local invitations' : 'Send invitations';
      body = (
        <>
          <label>
            Email addresses
            <textarea rows={4} name="emails" required placeholder="One address per line" />
          </label>
          {config.local && <p>Messages stay in the local mail folder.</p>}
        </>
      );
      build = (data) => ({ invite: String(data.get('emails')) });
      break;
    default:
      heading = 'Edit ' + texts[kind];
      disabled = !html.trim() || html === c[kind];
      body = <Editor label={heading} value={html} change={edit} />;
      build = () => ({ patch: { challenge: { [kind]: html } } });
  }
  return (
    <Dialog
      title={heading}
      wide={kind in texts || kind === 'schedule'}
      onClose={() => {
        if (!busy) close();
      }}
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          if (!busy && !disabled && !reader) save(build(new FormData(e.currentTarget)));
        }}
      >
        {body}
        {error != null && <Failure error={error} />}
        <div className="actions">
          <button type="button" className="btn" disabled={busy} onClick={close}>
            {reader ? 'Close' : 'Cancel'}
          </button>
          {!reader && (
            <button
              className={'btn primary ' + (danger ? 'danger' : '')}
              disabled={busy || disabled}
            >
              {busy ? 'Saving…' : label}
            </button>
          )}
        </div>
      </form>
    </Dialog>
  );
}
