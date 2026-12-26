import { useRef } from 'react';
import { Bold, Italic, Heading2, List, Code2, Link2, Sigma } from 'lucide-react';
import { Content } from '../../ui/content';

const formats = [
  [Bold, 'Bold', '<strong>', '</strong>'],
  [Italic, 'Italic', '<em>', '</em>'],
  [Heading2, 'Heading', '<h3>', '</h3>'],
  [List, 'List', '<ul><li>', '</li></ul>'],
  [Code2, 'Code', '<code>', '</code>'],
  [Link2, 'Link', '<a href="https://">', '</a>'],
  [Sigma, 'Equation', '\\(', '\\)'],
] as const;
export function Editor({
  value,
  change,
  label,
}: {
  value: string;
  change: (v: string) => void;
  label: string;
}) {
  const area = useRef<HTMLTextAreaElement>(null);
  function wrap(before: string, after: string) {
    const text = area.current!;
    const s = text.selectionStart,
      e = text.selectionEnd;
    change(value.slice(0, s) + before + value.slice(s, e) + after + value.slice(e));
    requestAnimationFrame(() => {
      text.focus();
      text.setSelectionRange(s + before.length, e + before.length);
    });
  }
  return (
    <div className="rich-edit">
      <div className="row wrap">
        {formats.map(([Icon, name, start, end]) => (
          <button
            type="button"
            key={name}
            title={name}
            aria-label={name}
            className="icon"
            onClick={() => wrap(start, end)}
          >
            <Icon size={16} />
          </button>
        ))}
      </div>
      <textarea
        aria-label={label}
        ref={area}
        value={value}
        required
        maxLength={500000}
        rows={7}
        onChange={(e) => change(e.target.value)}
      />
      <section className="live-preview">
        <h3>Preview</h3>
        <Content html={value} />
      </section>
    </div>
  );
}
