import { ApiError } from './api';

const maxSize = 400 * 1024 * 1024;
const tooBig = () => new ApiError(413, 'Files above 400 MB require the CLI.');
export function validateFile(file: FormDataEntryValue | null, accepted: string) {
  if (!(file instanceof File) || !file.size)
    throw new ApiError(400, 'Choose a nonempty prediction file.');
  if (file.size > maxSize) throw tooBig();
  const allowed = accepted
    .split(',')
    .map((t) => t.trim().toLowerCase())
    .filter(Boolean);
  if (allowed.length && !allowed.some((ext) => file.name.toLowerCase().endsWith(ext)))
    throw new ApiError(400, 'Use one of these formats: ' + allowed.join(', ') + '.');
  return file;
}
