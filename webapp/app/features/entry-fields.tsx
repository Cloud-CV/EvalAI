import { useSearchParams } from 'react-router';
import type { ChallengeView, Phase } from '../lib/challenge';
import { textFields, displayed, type Entry } from '../lib/entries';

export function MethodFields({ phase, entry }: { phase: Phase; entry?: Entry }) {
  const keys = (Object.keys(textFields) as (keyof typeof textFields)[]).filter((k) =>
    displayed(phase, k),
  );
  if (!keys.length && !phase.submission_meta_attributes?.length) return null;
  return (
    <div className="stack">
      <h3>Method details</h3>
      {keys.map((k) => (
        <label key={k}>
          {textFields[k]}
          {k === 'method_description' ? (
            <textarea rows={3} maxLength={10000} name={k} defaultValue={entry?.[k] ?? ''} />
          ) : (
            <input
              type={k.endsWith('_url') ? 'url' : 'text'}
              maxLength={k === 'method_name' ? 100 : 200}
              name={k}
              defaultValue={entry?.[k] ?? ''}
              placeholder={k === 'method_name' ? 'Model or method' : 'https://'}
            />
          )}
        </label>
      ))}
      {phase.submission_meta_attributes?.map((attr, i) => {
        const name = 'custom-' + i,
          prev = entry?.submission_metadata?.find((a) => a.name === attr.name);
        const choices = attr.type === 'boolean' ? ['true', 'false'] : (attr.options ?? []);
        return (
          <fieldset key={name} className="choices">
            <legend>
              {attr.name}
              {attr.required ? ' *' : ''}
            </legend>
            {attr.description && <p>{attr.description}</p>}
            {['checkbox', 'radio', 'boolean'].includes(attr.type) ? (
              <div className="row wrap">
                {choices.map((opt) => {
                  const check = attr.type === 'checkbox';
                  return (
                    <label key={opt}>
                      <input
                        type={check ? 'checkbox' : 'radio'}
                        defaultChecked={
                          check ? prev?.values?.includes(opt) : String(prev?.value) === opt
                        }
                        name={name}
                        value={opt}
                        required={!check && attr.required}
                      />
                      {attr.type === 'boolean' ? (opt === 'true' ? 'Yes' : 'No') : opt}
                    </label>
                  );
                })}
              </div>
            ) : (
              <input
                aria-label={attr.name}
                name={name}
                defaultValue={String(prev?.value ?? '')}
                required={attr.required}
                maxLength={4096}
              />
            )}
          </fieldset>
        );
      })}
    </div>
  );
}
export function usePhase(view: ChallengeView, screen: 'history' | 'submission') {
  const [q, setQ] = useSearchParams();
  const phase =
    view.phases.find((p) => String(p.id) === q.get('phase')) ??
    view.phases.find((p) => p.is_active) ??
    view.phases[0];
  const changePhase = (id: string) => {
    // History uses "method" as a search term. Only carry over a submission type.
    const next = new URLSearchParams({ phase: id });
    const method = q.get('method');
    if (screen === 'submission' && (method === 'url' || method === 'cli'))
      next.set('method', method);
    setQ(next, { preventScrollReset: true, flushSync: true });
  };
  const chooser = (
    <label>
      Phase
      <select value={phase?.id ?? ''} onChange={(e) => changePhase(e.target.value)}>
        {view.phases.map((p) => (
          <option key={p.id} value={p.id}>
            {p.name}
          </option>
        ))}
      </select>
    </label>
  );
  return { phase, chooser };
}
