import { Heading } from '../ui/heading';
import { useEffect, useRef } from 'react';
import { Link, useSearchParams } from 'react-router';
import { useMutation } from '@tanstack/react-query';
import { Download } from 'lucide-react';
import { ApiError, catalogPath, request } from '../lib/api';
import { type FileKind, fileTypes, getFile } from '../lib/entries';
import { Failure, Loading } from '../ui/common';
import { AuthRequired, Workspace } from '../ui/shell';

type Locator = { challenge: number; submission: number; file: FileKind };
async function locate(search: string): Promise<Locator> {
  const params = new URLSearchParams(search);
  // CSV exports and EvalAI's own pages name a field. Older links name the stored object.
  for (const names of [
    ['submission', 'field'],
    ['bucket', 'key'],
  ]) {
    const query = names.map((name) => [name, params.get(name) ?? '']);
    if (query.every(([, value]) => value))
      return request('next/submission-files/?' + new URLSearchParams(query));
  }
  const challenge = Number(params.get('challenge')),
    submission = Number(params.get('submission')),
    file = params.get('file');
  if (
    !Number.isSafeInteger(challenge) ||
    challenge < 1 ||
    !Number.isSafeInteger(submission) ||
    submission < 1 ||
    !file ||
    !Object.hasOwn(fileTypes, file)
  ) {
    throw new ApiError(
      400,
      'The file link is incomplete. Open the submission to download it again.',
    );
  }
  return { challenge, submission, file: file as FileKind };
}
function FileContent({ search }: { search: string }) {
  const download = useMutation({
    mutationFn: async () => {
      const result = await locate(search);
      await getFile(result.challenge, result.submission, result.file);
      return result;
    },
  });
  const { mutate } = download;
  const started = useRef(false);
  useEffect(() => {
    if (!started.current) {
      started.current = true;
      mutate();
    }
  }, [mutate]);
  return (
    <div className="panel stack">
      <Heading>Submission file</Heading>
      {download.isPending && <Loading label="Checking file access…" />}
      {download.error && <Failure error={download.error} />}
      {download.data && (
        <p role="status">
          Download started for submission #{download.data.submission} ·{' '}
          {fileTypes[download.data.file]}
        </p>
      )}
      <div className="row wrap">
        <button className="btn primary" onClick={() => mutate()} disabled={download.isPending}>
          <Download size={16} />
          {download.data ? 'Download again' : 'Retry'}
        </button>
        <Link to={catalogPath} className="btn">
          Browse challenges
        </Link>
      </div>
    </div>
  );
}
export default function SubmissionFile() {
  const [params] = useSearchParams();
  return (
    <AuthRequired>
      <Workspace>
        <FileContent key={params.toString()} search={params.toString()} />
      </Workspace>
    </AuthRequired>
  );
}
