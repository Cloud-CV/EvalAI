import { useState } from 'react';
import { useBlocker } from 'react-router';
import { Trash2, Plus } from 'lucide-react';
import { Dialog, Failure } from '../../ui/common';
import { Block, Row, ActionButton, ContentActions } from './sections';
import { Count, Toggle, List, SchemaFields, Metrics } from './fields';
import { Editor } from './editor';
import {
  inputTime,
  zone,
  delta,
  type Basics,
  type Configuration,
  type ManagedPhase,
  type ManagedSplit,
  type Open,
  type SaveProps,
  type Patch,
} from './config';

interface FormProps extends SaveProps {
  config: Configuration;
  section: string;
  phase: ManagedPhase;
  split: ManagedSplit;
  open: Open;
}
export function SettingsForm({
  config,
  section,
  phase,
  split,
  open,
  save,
  error,
  busy,
}: FormProps) {
  const [c, setC] = useState(config.challenge),
    [p, setP] = useState(phase),
    [s, setS] = useState(split);
  const [prizes, setPrizes] = useState(config.prizes),
    [sponsors, setSponsors] = useState(config.sponsors);
  const [epoch, bump] = useState(0);
  function edit(values: Partial<Basics>) {
    setC({ ...c, ...values });
  }
  function phaseEdit(values: Partial<ManagedPhase>) {
    setP({ ...p, ...values });
  }
  const changes: Patch = {};
  const diff = delta(config.challenge, c);
  if (Object.keys(diff).length) changes.challenge = diff;
  if (p && phase && Object.keys(delta(phase, p)).length)
    changes.phase = { id: p.id, ...delta(phase, p) };
  if (s && split && Object.keys(delta(split, s)).length)
    changes.split = { id: s.id, ...delta(split, s) };
  if (JSON.stringify(prizes) !== JSON.stringify(config.prizes)) changes.prizes = prizes;
  if (JSON.stringify(sponsors) !== JSON.stringify(config.sponsors)) changes.sponsors = sponsors;
  const dirty = Object.keys(changes).length > 0;
  const blocked = useBlocker(dirty && !busy);
  const locked = Boolean(config.platform.is_frozen);
  function reset() {
    setC(config.challenge);
    setP(phase);
    setS(split);
    setPrizes(config.prizes);
    setSponsors(config.sponsors);
    bump(epoch + 1);
  }
  const limits = {
    max_submissions_per_day: 'Per day',
    max_submissions_per_month: 'Per month',
    max_submissions: 'Total',
    max_concurrent_submissions_allowed: 'Concurrent',
  } as const;
  const modes = c.is_static_dataset_code_upload ? 'static' : c.is_docker_based ? 'docker' : 'file';
  return (
    <form
      key={epoch}
      className="stack settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        if (dirty && !busy) save({ patch: changes });
      }}
    >
      {dirty && ['access', 'content', 'phases', 'evaluation'].includes(section) && (
        <p role="status" className="muted">
          Save or discard your changes before opening another editor.
        </p>
      )}
      {section === 'access' && (
        <>
          <Block title="Who can join">
            <Row
              name="Registration"
              note={
                c.is_registration_open
                  ? 'Open to eligible teams.'
                  : 'Closed to new teams. Registered teams keep their access.'
              }
            >
              <ActionButton
                disabled={dirty || busy}
                label={c.is_registration_open ? 'Close registration' : 'Open registration'}
                act={() => open('is_registration_open')}
              />
            </Row>
            <Toggle
              label="Require team approval"
              note="Hosts review teams before they can submit."
              value={c.manual_participant_approval}
              change={(v) => edit({ manual_participant_approval: v })}
            />
            <Toggle
              label="Require a complete profile"
              value={c.require_complete_profile}
              change={(v) => edit({ require_complete_profile: v })}
            />
            <Count
              label="Maximum team size"
              optional
              value={c.max_team_members}
              change={(v) => edit({ max_team_members: Number.isNaN(v) ? null : v })}
            />
          </Block>
          <Block title="Email rules">
            <List
              label="Allowed domains"
              value={c.allowed_email_domains}
              change={(v) => edit({ allowed_email_domains: v })}
            />
            <List
              label="Blocked domains"
              value={c.blocked_email_domains}
              change={(v) => edit({ blocked_email_domains: v })}
            />
            <List
              label="Banned email addresses"
              value={c.banned_email_ids}
              change={(v) => edit({ banned_email_ids: v })}
            />
          </Block>
          <Block title="Invitations">
            <Row name="Challenge invitations" note="Invite participants to eligible challenges.">
              <ActionButton
                disabled={dirty || busy}
                label="Invite participants"
                act={() => open('invitations')}
              />
            </Row>
          </Block>
        </>
      )}
      {section === 'phases' && p && (
        <>
          <Block
            title="Schedule and access"
            info={locked ? 'This schedule is frozen.' : 'Times in ' + zone() + '.'}
          >
            <div className="two">
              <label>
                Phase name
                <input
                  required
                  maxLength={100}
                  value={p.name}
                  onChange={(e) => phaseEdit({ name: e.target.value })}
                />
              </label>
              <label>
                Code name
                <input
                  required
                  maxLength={100}
                  value={p.codename}
                  onChange={(e) => phaseEdit({ codename: e.target.value })}
                />
              </label>
            </div>
            <div className="two">
              {(['start_date', 'end_date'] as const).map((k) => (
                <label key={k}>
                  {k === 'start_date' ? 'Opens' : 'Closes'}
                  <input
                    type="datetime-local"
                    disabled={locked}
                    required
                    defaultValue={inputTime(p[k])}
                    onChange={(e) =>
                      phaseEdit({
                        [k]: e.target.value ? new Date(e.target.value).toISOString() : null,
                      })
                    }
                  />
                </label>
              ))}
            </div>
            <Toggle
              label="Public phase"
              note="Private phases are available to hosts."
              value={p.is_public}
              change={(v) => phaseEdit({ is_public: v })}
            />
            <Toggle
              label="Pause this phase"
              value={p.is_submission_paused}
              change={(v) => phaseEdit({ is_submission_paused: v })}
            />
            <List
              label="Invited participants only"
              value={p.allowed_email_ids}
              change={(v) => phaseEdit({ allowed_email_ids: v })}
              note="Leave blank for all eligible participants."
            />
          </Block>
          <Block title="Phase description">
            <Editor
              label="Phase description"
              value={p.description ?? ''}
              change={(v) => phaseEdit({ description: v })}
            />
          </Block>
          <Block title="Submission limits">
            <div className="two">
              {(Object.keys(limits) as (keyof typeof limits)[]).map((k) => (
                <Count
                  key={k}
                  label={limits[k]}
                  value={p[k]}
                  change={(v) => phaseEdit({ [k]: v })}
                />
              ))}
            </div>
          </Block>
          <Block title="Test data">
            <Row
              name="Test annotations"
              note={p.annotation ? 'A file is attached.' : 'No file attached.'}
            >
              <button
                type="button"
                disabled={dirty || busy}
                className="btn small"
                onClick={() => open('test_annotation')}
              >
                Replace annotations
              </button>
            </Row>
            <Toggle
              label="Upload annotations through the CLI"
              value={p.annotations_uploaded_using_cli}
              change={(v) => phaseEdit({ annotations_uploaded_using_cli: v })}
            />
            <label>
              Environment image
              <input
                value={p.environment_image ?? ''}
                onChange={(e) => phaseEdit({ environment_image: e.target.value })}
              />
            </label>
          </Block>
        </>
      )}
      {section === 'submission' && p && (
        <>
          <Block title="Submission files">
            <label>
              Allowed file extensions
              <input
                required
                value={p.allowed_submission_file_types}
                onChange={(e) => phaseEdit({ allowed_submission_file_types: e.target.value })}
              />
            </label>
            <label>
              Keep submission files for
              <select
                value={p.submission_artifact_retention_policy}
                onChange={(e) =>
                  phaseEdit({ submission_artifact_retention_policy: e.target.value })
                }
              >
                {Object.entries({
                  keep_forever: 'Keep forever',
                  days_14: '14 days',
                  days_30: '30 days',
                  months_3: '3 months',
                  months_6: '6 months',
                  months_12: '12 months',
                }).map(([v, label]) => (
                  <option key={v} value={v}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <Toggle
              label="Hide evaluation logs"
              value={p.disable_logs}
              change={(v) => phaseEdit({ disable_logs: v })}
            />
            <Toggle
              label="Allow partial results"
              value={p.is_partial_submission_evaluation_enabled}
              change={(v) => phaseEdit({ is_partial_submission_evaluation_enabled: v })}
            />
          </Block>
          <Block title="Public submissions">
            <Toggle
              label="Let teams change result visibility"
              value={p.leaderboard_public}
              change={(v) => phaseEdit({ leaderboard_public: v })}
            />
            <Toggle
              label="Make entries public by default"
              value={p.is_submission_public}
              change={(v) => phaseEdit({ is_submission_public: v })}
            />
            <Toggle
              label="One public submission per team"
              value={p.is_restricted_to_select_one_submission}
              change={(v) => phaseEdit({ is_restricted_to_select_one_submission: v })}
            />
          </Block>
          <SchemaFields p={p} set={phaseEdit} />
        </>
      )}
      {section === 'leaderboard' && (
        <>
          {s ? (
            <Metrics
              local={config.local}
              lines={config.local_evaluator === 'lines'}
              split={s}
              set={(v) => setS({ ...s, ...v })}
            />
          ) : (
            <p>No data splits for this phase.</p>
          )}
          <Block title="All leaderboards">
            <label>
              Leaderboard description
              <textarea
                rows={4}
                value={c.leaderboard_description ?? ''}
                onChange={(e) => edit({ leaderboard_description: e.target.value })}
              />
            </label>
            <Toggle
              label="Hide team identities"
              value={c.anonymous_leaderboard}
              change={(v) => edit({ anonymous_leaderboard: v })}
            />
          </Block>
        </>
      )}
      {section === 'evaluation' && (
        <>
          <Block title="Evaluation method">
            <label>
              Submission type
              <select
                value={modes}
                onChange={(e) =>
                  edit({
                    is_docker_based: e.target.value !== 'file',
                    is_static_dataset_code_upload: e.target.value === 'static',
                  })
                }
              >
                <option value="file">Prediction file</option>
                <option value="docker">Docker image</option>
                <option value="static">Code with a static dataset</option>
              </select>
            </label>
            <Toggle
              label="Remote evaluation"
              value={c.remote_evaluation}
              change={(v) =>
                edit({ remote_evaluation: v, ...(!v ? { allow_resuming_submissions: false } : {}) })
              }
            />
            <div className="two">
              <Count
                label="Time limit in seconds"
                value={c.submission_time_limit}
                change={(v) => edit({ submission_time_limit: v })}
              />
              <label>
                Minimum CLI version
                <input
                  value={c.cli_version ?? ''}
                  onChange={(e) => edit({ cli_version: e.target.value })}
                />
              </label>
            </div>
            {c.is_docker_based && (
              <Count
                label="Maximum image size in bytes"
                max={1099511627776}
                value={c.max_docker_image_size}
                change={(v) => edit({ max_docker_image_size: v })}
              />
            )}
          </Block>
          <Block title="Job controls">
            <Toggle
              label="Hosts can cancel queued submissions"
              value={c.allow_host_cancel_submissions}
              change={(v) => edit({ allow_host_cancel_submissions: v })}
            />
            <Toggle
              label="Allow cancellation after a run starts"
              value={c.allow_cancel_running_submissions}
              change={(v) => edit({ allow_cancel_running_submissions: v })}
            />
            <Toggle
              label="Allow participant reruns"
              value={c.allow_participants_resubmissions}
              change={(v) => edit({ allow_participants_resubmissions: v })}
            />
            <Toggle
              label="Allow resuming failed jobs"
              disabled={!c.remote_evaluation}
              note="Available for remote evaluation."
              value={c.remote_evaluation && c.allow_resuming_submissions}
              change={(v) => edit({ allow_resuming_submissions: v })}
            />
            <Toggle
              label="Email updates for challenge hosts"
              value={c.inform_hosts}
              change={(v) => edit({ inform_hosts: v })}
            />
          </Block>
          <Block title="Evaluation script">
            <Row
              name={config.evaluator ? 'Script uploaded' : 'No script uploaded'}
              note={
                config.local
                  ? config.local_evaluator === 'lines'
                    ? 'Matching lines uses the annotations in each phase. Uploaded code stays in storage.'
                    : 'Binary accuracy uses eight fixed labels. Uploaded code stays in storage.'
                  : 'Test the evaluator before launch.'
              }
            >
              <ActionButton
                disabled={dirty || busy}
                label="Replace script"
                act={() => open('evaluation_script')}
              />
            </Row>
          </Block>
        </>
      )}
      {section === 'content' && (
        <>
          <ContentActions open={open} disabled={dirty || busy} />
          <Block title="Discovery">
            <label>
              Short description
              <textarea
                value={c.short_description ?? ''}
                rows={3}
                onChange={(e) => edit({ short_description: e.target.value })}
              />
            </label>
          </Block>
          <Block title="Optional tabs">
            <Toggle
              label="Discussion forum"
              value={c.enable_forum}
              change={(v) => edit({ enable_forum: v })}
            />
            {c.enable_forum && (
              <label>
                External forum URL
                <input
                  type="url"
                  value={c.forum_url ?? ''}
                  onChange={(e) => edit({ forum_url: e.target.value })}
                />
              </label>
            )}
            <Toggle label="Prizes tab" value={c.has_prize} change={(v) => edit({ has_prize: v })} />
            {c.has_prize && (
              <>
                {prizes.map((prize, i) => (
                  <div key={i} className="stack schema-item">
                    <div className="between">
                      <b>Prize {i + 1}</b>
                      <button
                        type="button"
                        className="icon"
                        aria-label={'Remove prize ' + (i + 1)}
                        onClick={() => setPrizes(prizes.filter((_, j) => j !== i))}
                      >
                        <Trash2 size={16} />
                      </button>
                    </div>
                    <div className="two">
                      <label>
                        Rank
                        <input
                          type="number"
                          required
                          min={1}
                          value={prize.rank || ''}
                          onChange={(e) =>
                            setPrizes(
                              prizes.map((row, j) =>
                                j === i ? { ...row, rank: Number(e.target.value) } : row,
                              ),
                            )
                          }
                        />
                      </label>
                      <label>
                        Amount
                        <input
                          required
                          maxLength={10}
                          value={prize.amount}
                          onChange={(e) =>
                            setPrizes(
                              prizes.map((row, j) =>
                                j === i ? { ...row, amount: e.target.value } : row,
                              ),
                            )
                          }
                        />
                      </label>
                    </div>
                    <label>
                      Description
                      <input
                        maxLength={25}
                        value={prize.description ?? ''}
                        onChange={(e) =>
                          setPrizes(
                            prizes.map((row, j) =>
                              j === i ? { ...row, description: e.target.value } : row,
                            ),
                          )
                        }
                      />
                    </label>
                  </div>
                ))}
                <button
                  className="btn small"
                  type="button"
                  onClick={() =>
                    setPrizes([...prizes, { rank: prizes.length + 1, amount: '', description: '' }])
                  }
                >
                  <Plus size={16} />
                  Add prize
                </button>
              </>
            )}
            <Toggle
              label="Sponsors tab"
              value={c.has_sponsors}
              change={(v) => edit({ has_sponsors: v })}
            />
            {c.has_sponsors && (
              <>
                {sponsors.map((sponsor, i) => (
                  <div key={i} className="stack schema-item">
                    <div className="between">
                      <b>Sponsor {i + 1}</b>
                      <button
                        className="icon"
                        type="button"
                        aria-label={'Remove sponsor ' + (i + 1)}
                        onClick={() => setSponsors(sponsors.filter((_, j) => j !== i))}
                      >
                        <Trash2 size={16} />
                      </button>
                    </div>
                    <div className="two">
                      <label>
                        Sponsor name
                        <input
                          required
                          value={sponsor.name ?? ''}
                          onChange={(e) =>
                            setSponsors(
                              sponsors.map((row, j) =>
                                j === i ? { ...row, name: e.target.value } : row,
                              ),
                            )
                          }
                        />
                      </label>
                      <label>
                        Website
                        <input
                          type="url"
                          value={sponsor.website ?? ''}
                          onChange={(e) =>
                            setSponsors(
                              sponsors.map((row, j) =>
                                j === i ? { ...row, website: e.target.value } : row,
                              ),
                            )
                          }
                        />
                      </label>
                    </div>
                  </div>
                ))}
                <button
                  className="btn small"
                  type="button"
                  onClick={() => setSponsors([...sponsors, { name: '', website: '' }])}
                >
                  <Plus size={16} />
                  Add sponsor
                </button>
              </>
            )}
          </Block>
        </>
      )}
      {error != null && <Failure error={error} />}
      <div className="setting-save between wrap">
        <span>{dirty ? 'Unsaved changes' : 'Up to date'}</span>
        <div className="row">
          <button type="button" className="btn small" disabled={!dirty || busy} onClick={reset}>
            Discard
          </button>
          <button className="btn small primary" disabled={!dirty || busy}>
            {busy ? 'Saving…' : 'Save changes'}
          </button>
        </div>
      </div>
      {blocked.state === 'blocked' && (
        <Dialog title="Discard unsaved changes?" onClose={() => blocked.reset()}>
          <p>Leave this section without saving your edits?</p>
          <div className="actions">
            <button className="btn" onClick={() => blocked.reset()}>
              Keep editing
            </button>
            <button className="btn danger" onClick={() => blocked.proceed()}>
              Discard changes
            </button>
          </div>
        </Dialog>
      )}
    </form>
  );
}
