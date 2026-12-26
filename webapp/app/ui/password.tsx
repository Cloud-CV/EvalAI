import { useState, useId } from 'react';
export function Password({
  name,
  label,
  current = false,
}: {
  name: string;
  label: string;
  current?: boolean;
}) {
  const [shown, set] = useState(false),
    id = useId();
  return (
    <div className="password">
      <label htmlFor={id}>{label}</label>
      <input
        required
        id={id}
        name={name}
        type={shown ? 'text' : 'password'}
        minLength={current ? 1 : 8}
        autoComplete={current ? 'current-password' : 'new-password'}
      />
      <button
        type="button"
        aria-label={(shown ? 'Hide ' : 'Show ') + label.toLowerCase()}
        onClick={() => set(!shown)}
      >
        {shown ? 'Hide' : 'Show'}
      </button>
    </div>
  );
}
