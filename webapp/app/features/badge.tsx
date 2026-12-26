import { useState } from 'react';
import { useMutation } from '@tanstack/react-query';
// This website serves the image. The address works once the website is on eval.ai.
const image = 'https://eval.ai/powered-by-evalai.svg';
const project = 'https://github.com/Cloud-CV/EvalAI';
const code = {
  Markdown: '[![Powered by EvalAI](' + image + ')](' + project + ')',
  HTML: '<a href="' + project + '"><img src="' + image + '" alt="Powered by EvalAI"></a>',
};
// Only challenge hosts see this.
export function Badge() {
  const [open, toggle] = useState(false);
  const copy = useMutation({
    mutationFn: async (type: keyof typeof code) => {
      await navigator.clipboard.writeText(code[type]);
      return type;
    },
  });
  return (
    <div className="badge-share">
      <div className="row wrap">
        <a
          href={project}
          target="_blank"
          rel="noopener noreferrer"
          aria-label="Powered by EvalAI (opens GitHub in a new tab)"
        >
          <img src="/powered-by-evalai.svg" alt="Powered by EvalAI" width="136" height="24" />
        </a>
        <button
          className="link"
          aria-expanded={open}
          onClick={() => {
            copy.reset();
            toggle(!open);
          }}
        >
          {open ? 'Hide badge code' : 'Get badge'}
        </button>
      </div>
      {open && (
        <>
          <p>Add the badge to your challenge README or website.</p>
          <div className="row wrap">
            {(['Markdown', 'HTML'] as const).map((k) => (
              <button key={k} className="btn small" onClick={() => copy.mutate(k)}>
                Copy {k}
              </button>
            ))}
          </div>
          {copy.isSuccess && <p role="status">{copy.data} copied.</p>}
          {copy.error && copy.variables && (
            <>
              <p role="status">Select the code below and copy it manually.</p>
              <textarea
                rows={4}
                aria-label="Badge code"
                readOnly
                value={code[copy.variables]}
                onFocus={(e) => e.target.select()}
                onClick={(e) => e.currentTarget.select()}
              />
            </>
          )}
        </>
      )}
    </div>
  );
}
