import { Trash2, Plus } from 'lucide-react';
import type { MetadataField } from '../../lib/challenge';
import { textFields } from '../../lib/entries';
import { splitList, type ManagedPhase, type ManagedSplit, type Schema } from './config';
import { Block } from './sections';

export function Toggle({
  label,
  value,
  change,
  note,
  disabled,
}: {
  label: string;
  value: boolean;
  change: (v: boolean) => void;
  note?: string;
  disabled?: boolean;
}) {
  return (
    <label className="setting-line">
      <span>
        <b>{label}</b>
        {note && <small>{note}</small>}
      </span>
      <input
        type="checkbox"
        // oxlint-disable-next-line jsx-a11y/role-has-required-aria-props -- A native checkbox switch uses checked (WAI-ARIA Switch Pattern).
        role="switch"
        aria-label={label}
        checked={value}
        disabled={disabled}
        onChange={(e) => change(e.target.checked)}
      />
    </label>
  );
}
export function Count({
  label,
  value,
  change,
  optional = false,
  min = 1,
  max = 2147483647,
}: {
  label: string;
  value: number | null;
  change: (v: number) => void;
  optional?: boolean;
  min?: number;
  max?: number;
}) {
  return (
    <label>
      {label}
      <input
        type="number"
        min={min}
        max={max}
        defaultValue={value ?? ''}
        required={!optional}
        onChange={(e) => change(e.target.valueAsNumber)}
      />
    </label>
  );
}
export function List({
  label,
  value,
  change,
  note,
}: {
  label: string;
  value: string[] | null;
  change: (v: string[]) => void;
  note?: string;
}) {
  return (
    <label>
      {label}
      <textarea
        rows={2}
        defaultValue={value?.join(', ') ?? ''}
        onChange={(e) => change(splitList(e.target.value))}
      />
      <small>{note || 'Separate values with a comma or a new line.'}</small>
    </label>
  );
}
export function SchemaFields({
  p,
  set,
}: {
  p: ManagedPhase;
  set: (patch: Partial<ManagedPhase>) => void;
}) {
  const defaults = p.default_submission_meta_attributes,
    fields = p.submission_meta_attributes ?? [];
  const update = (values: MetadataField[]) => set({ submission_meta_attributes: values });
  function edit(index: number, patch: Partial<MetadataField>) {
    update(fields.map((f, i) => (i === index ? { ...f, ...patch } : f)));
  }
  const visible = (k: string) => defaults?.find((f) => f.name === k)?.is_visible ?? true;
  return (
    <>
      <Block title="Method details">
        {Object.entries(textFields).map(([key, label]) => (
          <Toggle
            key={key}
            label={label}
            value={visible(key)}
            change={(v) =>
              set({
                default_submission_meta_attributes: Object.keys(textFields).map((name) => ({
                  name,
                  is_visible: key === name ? v : visible(name),
                })),
              })
            }
          />
        ))}
      </Block>
      <Block
        title="Custom submission fields"
        info="These appear when participants submit or edit their method."
      >
        {fields.map((field, i) => (
          <div key={i} className="schema-item stack">
            <div className="between">
              <b>Field {i + 1}</b>
              <button
                type="button"
                aria-label={'Remove field ' + (i + 1)}
                className="icon"
                onClick={() => update(fields.filter((_, j) => j !== i))}
              >
                <Trash2 size={16} />
              </button>
            </div>
            <div className="two">
              <label>
                Field name
                <input
                  required
                  value={field.name}
                  onChange={(e) => edit(i, { name: e.target.value })}
                />
              </label>
              <label>
                Type
                <select value={field.type} onChange={(e) => edit(i, { type: e.target.value })}>
                  <option value="text">Text</option>
                  <option value="radio">Single choice</option>
                  <option value="checkbox">Multiple choice</option>
                  <option value="boolean">Yes or no</option>
                </select>
              </label>
            </div>
            <label>
              Description
              <input
                value={field.description ?? ''}
                onChange={(e) => edit(i, { description: e.target.value })}
              />
            </label>
            {['radio', 'checkbox'].includes(field.type) && (
              <List
                label="Options"
                value={field.options ?? []}
                change={(options) => edit(i, { options })}
              />
            )}
            <Toggle
              label="Required"
              value={!!field.required}
              change={(required) => edit(i, { required })}
            />
          </div>
        ))}
        <button
          type="button"
          className="btn small"
          onClick={() => update([...fields, { name: '', type: 'text', required: false }])}
        >
          <Plus size={16} />
          Add field
        </button>
      </Block>
    </>
  );
}
export function Metrics({
  split: s,
  lines,
  local,
  set,
}: {
  split: ManagedSplit;
  lines: boolean;
  local: boolean;
  set: (patch: Partial<ManagedSplit>) => void;
}) {
  const schema = s.schema;
  const update = (patch: Partial<Schema>) => set({ schema: { ...schema, ...patch } });
  const names = schema.labels,
    meta = schema.metadata ?? {};
  const metric = (name: string) =>
    meta[name] ?? {
      sort_ascending: !s.is_leaderboard_order_descending,
      description: '',
    };
  function rename(i: number, value: string | null) {
    const labels = names.flatMap((t, j) => (i === j ? (value == null ? [] : [value]) : [t]));
    const metadata = Object.fromEntries(
      names.flatMap((t, j) =>
        j === i ? (value == null ? [] : [[value, metric(t)]]) : [[t, metric(t)]],
      ),
    );
    update({
      labels,
      metadata,
      default_order_by:
        schema.default_order_by === names[i] ? (value ?? labels[0]) : schema.default_order_by,
    });
  }
  return (
    <>
      <Block title="Split visibility">
        <label>
          Leaderboard audience
          <select
            value={s.visibility}
            onChange={(e) => set({ visibility: Number(e.target.value) })}
          >
            <option value="3">Public</option>
            <option value="2">Submission owner and hosts</option>
            <option value="1">Hosts only</option>
          </select>
        </label>
        <Toggle
          label="Show scores"
          note="Turn off for rank-only results and exports."
          value={s.show_scores_on_leaderboard}
          change={(v) => set({ show_scores_on_leaderboard: v })}
        />
        <Toggle
          label="Show execution time"
          value={s.show_execution_time}
          change={(v) => set({ show_execution_time: v })}
        />
      </Block>
      <Block title="Ranking">
        <div className="two">
          <label>
            Default ranking metric
            <select
              value={schema.default_order_by}
              onChange={(e) => update({ default_order_by: e.target.value })}
            >
              {names.map((name, i) => (
                <option key={i}>{name}</option>
              ))}
            </select>
          </label>
          <Count
            label="Decimal places"
            min={0}
            max={12}
            value={s.leaderboard_decimal_precision}
            change={(v) => set({ leaderboard_decimal_precision: v })}
          />
        </div>
        <Toggle
          label="Rank by latest submission"
          value={s.show_leaderboard_by_latest_submission}
          change={(v) => set({ show_leaderboard_by_latest_submission: v })}
        />
        <Toggle
          label="Higher values rank first"
          note="Each metric can specify its own direction."
          value={s.is_leaderboard_order_descending}
          change={(v) => set({ is_leaderboard_order_descending: v })}
        />
        <Toggle
          label="Let viewers rank by another metric"
          value={s.is_multi_metric_leaderboard}
          change={(v) => set({ is_multi_metric_leaderboard: v })}
        />
      </Block>
      <Block
        title="Metric definitions"
        info={
          s.metrics_locked
            ? 'This split already has scores. Metric names are locked to preserve them.'
            : local
              ? lines
                ? 'Matching lines needs a single metric named score.'
                : 'The local evaluator accepts score, optionally followed by error rate.'
              : 'Names must match the evaluator output.'
        }
      >
        {names.map((name, i) => (
          <div key={i} className="schema-item stack">
            <div className="between">
              <b>Metric {i + 1}</b>
              <button
                type="button"
                aria-label={'Remove metric ' + (i + 1)}
                disabled={s.metrics_locked || names.length === 1}
                className="icon"
                onClick={() => rename(i, null)}
              >
                <Trash2 size={16} />
              </button>
            </div>
            <div className="two">
              <label>
                Metric name
                <input
                  required
                  disabled={s.metrics_locked}
                  value={name}
                  maxLength={80}
                  onChange={(e) => rename(i, e.target.value)}
                />
              </label>
              <label>
                Better result
                <select
                  value={String(metric(name).sort_ascending)}
                  onChange={(e) =>
                    update({
                      metadata: {
                        ...meta,
                        [name]: {
                          ...metric(name),
                          sort_ascending: e.target.value === 'true',
                        },
                      },
                    })
                  }
                >
                  <option value="false">Higher value</option>
                  <option value="true">Lower value</option>
                </select>
              </label>
            </div>
            <label>
              Description
              <input
                value={metric(name).description ?? ''}
                onChange={(e) =>
                  update({
                    metadata: {
                      ...meta,
                      [name]: { ...metric(name), description: e.target.value },
                    },
                  })
                }
              />
            </label>
          </div>
        ))}
        <button
          type="button"
          className="btn small"
          disabled={s.metrics_locked}
          onClick={() => update({ labels: [...names, ''] })}
        >
          <Plus size={16} />
          Add metric
        </button>
      </Block>
    </>
  );
}
