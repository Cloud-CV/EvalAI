import { expect, it } from 'vitest';
import { validateFile } from '../app/lib/upload';

it('accepts the original EvalAI browser limit and directs larger predictions to the CLI', () => {
  const input = new File(['[]'], 'predictions.json');
  const limit = 400 * 1024 * 1024;
  Object.defineProperty(input, 'size', { value: limit, configurable: true });
  expect(validateFile(input, '.json')).toBe(input);
  Object.defineProperty(input, 'size', { value: limit + 1 });
  expect(() => validateFile(input, '.json')).toThrow('CLI');
});
