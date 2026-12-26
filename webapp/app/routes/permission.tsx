import { Heading } from '../ui/heading';
import { Link, useSearchParams } from 'react-router';
import { localPath, useResource, useSession } from '../lib/api';
import { AuthRequired, Workspace } from '../ui/shell';
import { Failure, Loading } from '../ui/common';
import { Verify } from './profile';

function Permission() {
  const [params] = useSearchParams();
  const { data: user } = useSession();
  const status = useResource<{ verified: boolean }>('next/verified/');
  if (!user || status.isPending) return <Loading />;
  if (status.isError) return <Failure error={status.error} retry={status.refetch} />;
  return (
    <div className="account-body stack">
      <Heading>Access restricted</Heading>
      {status.data.verified && !user.email_bounced ? (
        <div className="panel stack">
          <h2>You don’t have permission to view this page</h2>
          <p>
            You’re signed in as {user.username}. Check your team membership or ask a challenge host
            for access.
          </p>
          <div className="row wrap">
            <Link to="/web/teams" className="btn primary">
              View my teams
            </Link>
            <Link to={localPath(params.get('next'))} className="btn">
              Try again
            </Link>
          </div>
        </div>
      ) : (
        <Verify user={user} />
      )}
    </div>
  );
}
export default function PermissionRoute() {
  return (
    <AuthRequired>
      <Workspace>
        <Permission />
      </Workspace>
    </AuthRequired>
  );
}
