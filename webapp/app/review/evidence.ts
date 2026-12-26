/** Each record points to a related test suite. Coverage is not a production sign-off. */
import originalRoutes from './routes.json';
import originalDialogs from './dialogs.json';
import models from './models.json';
import staff from './staff.json';
import templates from './templates.json';
import messages from './messages.json';

type RecordNote = [summary: string, tests: string, boundary?: string];
const inbox = 'Messages stay in the local outbox. External delivery needs staging.';
const scoring =
  'Local workers support binary accuracy and EvalAI’s matching lines example. Other evaluators require a trusted worker.';
const limits = 'Cloud capacity and external worker logs require a configured EvalAI environment.';
const notes: Record<string, RecordNote> = {
  R01: [
    'Explore featured challenges, switch periods, search, discover hosts and copy the citation.',
    'discovery public',
    'The landing page uses the approved headline figures and public community content. Challenges come from Django.',
  ],
  R02: ['Shared account navigation and sign-in forms.', 'routes verification'],
  R03: ['Sign in to Challenges or return to the requested screen.', 'verification account'],
  R04: ['Create an account with an email, username and matching passwords.', 'verification', inbox],
  R05: [
    'Open a confirmation link and handle expired or reused links.',
    'verification routes',
    inbox,
  ],
  R06: ['Request a private recovery link by email.', 'verification', inbox],
  R07: ['Validate a recovery link and set a new password.', 'verification routes', inbox],
  R08: [
    'End the browser session, clear cached user data and notify other open tabs.',
    'account',
    'Sign out from the account menu. This list never ends your session.',
  ],
  R09: [
    'Use the workspace navigation, search, account alerts and help links.',
    'responsive routes',
  ],
  R10: [
    'See active challenges, recent participation and team counts with links into each area.',
    'dashboard',
  ],
  R11: ['Create, edit, select, invite and leave a participant team.', 'teams membership', inbox],
  R12: [
    'Return to private drafts, browse by period and check publication and approval separately.',
    'dashboard create publishing #browser_scope',
  ],
  R13: [
    'Inspect phase totals and activity. Open finished, in-progress, failed or other submissions from the chart and download participants.',
    'dashboard analytics history publishing #history',
  ],
  R14: [
    'Select a host team or manage its name, members, website and invitations.',
    'teams create',
    inbox,
  ],
  R15: [
    'Create a private draft or import a ZIP configuration. Review setup, repository and approval instructions.',
    'create publishing #creation #reference_scorer',
    'No external GitHub synchronization or execution of uploaded scripts in this environment.',
  ],
  R16: ['Forward legacy challenge addresses to the searchable list.', 'saved'],
  R17: [
    'Browse all periods, filter, sort and inspect dates, tags and challenge organizers.',
    'discovery saved responsive recovery',
  ],
  R18: [
    'Open the default overview, star challenges, see available tabs and share the EvalAI badge. Hosts can open the repository.',
    'public-links create saved',
  ],
  R19: [
    'Read formatted challenge information and follow organizer links.',
    'public-links management',
  ],
  R20: ['Review the scoring rules, equations and terms.', 'public-links management'],
  R21: [
    'See phase dates, eligibility and limits. Hosts can edit dates and replace annotations.',
    'public-links management',
  ],
  R22: [
    'Select a team and accept terms. Review closed registration, eligibility and pending approval.',
    'membership challenge',
  ],
  R23: [
    'Upload predictions, complete method details, see quota and follow command-line guidance.',
    'scoring submissions cli phase #cli',
    'The isolated CLI submits private files up to 64 KiB. Browser uploads accept 400 MiB. Link imports support bundled examples, public raw GitHub files and Google Cloud Storage with CORS. Container execution requires staging.',
  ],
  R24: [
    'Filter team history, inspect scores and files, edit metadata and manage visibility. Export selected fields.',
    'history submissions scoring',
    'Remote resumption needs a configured evaluator.',
  ],
  R25: [
    'Host review includes all teams, search, status, verification, flagging, job actions and CSV or JSON exports. Visibility belongs to the submitting team.',
    'history submissions',
    'Remote jobs require staging.',
  ],
  R26: [
    'Review member affiliations and approve or revoke a team before its first submission.',
    'membership submissions',
  ],
  R27: [
    'Review rankings, score uncertainty, metadata, badges and timing with the original sorting logic.',
    'rankings',
  ],
  R28: ['Show prize amounts and descriptions in rank order when configured.', 'public-links'],
  R29: ['Show sponsor names and website links for configured challenges.', 'public-links'],
  R30: [
    'Review publication, participation, phases, metrics, resources, host activity and worker status.',
    'management create publishing #management #approval',
    limits,
  ],
  R31: ['Restore the selected data split from a bookmark.', 'rankings public-links'],
  R32: [
    'Restore encoded metric names, sorting direction and the selected split.',
    'rankings public-links',
  ],
  R33: ['Open the profile summary and find account actions.', 'account routes'],
  R34: [
    'Reveal a masked API token on request, copy, download or renew it.',
    'account verification',
  ],
  R35: [
    'Review completion and change profile details or a verified email.',
    'account verification',
    inbox,
  ],
  R36: ['Edit an eligible field and keep the previous value on cancellation.', 'account'],
  R37: ['Require the username before deactivating a local account.', 'account verification'],
  R38: ['The legacy Host address now opens host team selection.', 'routes teams'],
  R39: [
    'Explain missing access or offer email verification with a return destination.',
    'verification',
  ],
  R40: [
    'Validate the current and new passwords, then require a fresh sign-in.',
    'verification routes',
  ],
  R41: ['Handle an unknown URL or missing record and return to challenges.', 'recovery'],
  R42: [
    'Present a recoverable failure and let the user retry a safe read.',
    'recovery',
    'Verified with a simulated service outage in the browser.',
  ],
  R43: ['Review privacy information and change the remembered cookie choice.', 'public'],
  R44: ['Read about EvalAI, the research paper and the project.', 'routes'],
  R45: [
    'Browse the core team and contributors loaded from Django.',
    'public',
    'The local roster is a public snapshot.',
  ],
  R46: ['Find contribution guidance, community links and contact support.', 'routes'],
  R47: ['Read FAQs and submit a contact request as a guest or signed-in user.', 'public', inbox],
  R48: ['Follow public featured links to the challenge overview.', 'routes'],
  R49: ['Read formatted challenge details in the public view.', 'routes'],
  R50: ['Read evaluation criteria and terms without signing in.', 'routes'],
  R51: ['See the public schedule and limits for each phase.', 'routes'],
  R52: ['Check availability and continue to the full participation flow.', 'routes challenge'],
  R53: ['Browse the public leaderboard and choose a phase.', 'rankings routes'],
  R54: ['Return directly to the featured split.', 'rankings routes'],
  R55: ['Review and accept an invitation, or resolve an invalid link.', 'invitation', inbox],
  R56: [
    'Download authorized submissions by entry or by the original bucket and key.',
    'submissions',
    'Local stored files are tested. Cloud storage and expiring links need staging.',
  ],
  D01: ['Confirm leaving the named team or dismiss the dialog.', 'teams'],
  D02: [
    'Check the selected participant team and email before inviting a teammate.',
    'teams',
    inbox,
  ],
  D03: ['Update the team name and optional website.', 'teams'],
  D04: ['Confirm leaving the host team and respect membership restrictions.', 'teams'],
  D05: ['Invite another host by email.', 'teams', inbox],
  D06: ['Change the host team name and website while retaining its ID.', 'teams'],
  D07: ['Manage the token in the profile view shared with the old dialog.', 'account'],
  D08: ['Edit one unlocked field and validate the change.', 'account'],
  D09: ['Read and accept terms for the selected team.', 'membership'],
  D10: ['Leave a challenge before the team has any submissions.', 'membership submissions'],
  D11: ['Edit method details, project and paper URLs and custom answers.', 'submissions'],
  D12: [
    'Confirm a single public entry replacement. Failed updates preserve the prior entry.',
    'submissions #upload #entries',
  ],
  D13: [
    'Review a pending job and confirm cancellation only where allowed.',
    'submissions #entries',
  ],
  D14: ['Inspect permitted leaderboard metadata.', 'rankings'],
  D15: ['Confirm approval or revoke it before the first entry.', 'membership'],
  D16: ['Open or close registration independently of publication.', 'management'],
  D17: ['Confirm making a challenge public or private.', 'publishing #approval'],
  D18: ['Edit the current title and refresh the header after saving.', 'management'],
  D19: [
    'Change local start and end dates unless the challenge is frozen.',
    'management publishing #management',
  ],
  D20: ['Select the domain and edit tags.', 'publishing'],
  D21: ['Edit the overview using rich text and preview the result.', 'management publishing'],
  D22: ['Edit and preview formatted evaluation criteria.', 'publishing'],
  D23: [
    'Upload and validate an evaluation ZIP.',
    'management publishing #management',
    'Uploaded code is stored and never executed by the local worker.',
  ],
  D24: [
    'Update the participation terms and review them in the participant view.',
    'publishing management membership',
  ],
  D25: [
    'Edit phase details and limits, and confirm the phase name before replacing annotations.',
    'management publishing #management',
  ],
  D26: ['Update submission guidelines for participants.', 'publishing'],
  D27: ['Type the challenge name to confirm deletion.', 'create management'],
};
const challenge = '/web/challenges/challenge-page/4/';
const runs = challenge + 'manage?panel=runs&tool=';
function evidence([summary, files, boundary]: RecordNote) {
  return {
    summary,
    boundary,
    tests: files
      .split(' ')
      .map((f) =>
        f.startsWith('#')
          ? 'backend/nextweb/tests/test_' + f.slice(1) + '.py'
          : 'tests/browser/' + f + '.spec.ts',
      ),
  };
}
function addition(id: string, title: string, to: string, role: string, note: RecordNote) {
  return { id, title, to, role, ...evidence(note) };
}
const features = [
  addition('A01', 'Challenge discovery', '/web/challenges/list', 'Everyone', [
    'Search across dates. Combine joined and starred collections, filters and sorting. Use the arrow keys to select a suggestion.',
    'saved discovery #index',
  ]),
  addition('A02', 'Discussions', challenge + 'discussions', 'Member', [
    'Start threads, filter by phase, search replies, and moderate discussions as a host.',
    'discussions #discussions',
  ]),
  addition('A03', 'Phase rerun', runs + 'rerun', 'Host', [
    'Preview a retry or rescore, queue eligible entries and inspect staged scores before release or discard.',
    'runs #runs #reference_scorer',
    scoring,
  ]),
  addition('A04', 'Announcements', challenge + 'manage?panel=announcements', 'Host', [
    'Preview an audience, review suppressed recipients, send a test and queue individual messages with consent checks.',
    'announcements #announcements',
    inbox,
  ]),
  addition('A05', 'Final evaluation', runs + 'final', 'Host', [
    'Select eligible submissions for a later phase. Inspect new scores before confirming the transfer.',
    'runs #runs #reference_scorer',
    scoring,
  ]),
  addition('A06', 'Launch rehearsal', runs + 'rehearsal', 'Host', [
    'Compare a known prediction file with a reference score and tolerance without changing live results.',
    'runs #runs #reference_scorer',
    scoring,
  ]),
];
const roles: Record<string, string> = {
  R10: 'Member',
  R11: 'Member',
  R12: 'Host',
  R13: 'Host',
  R14: 'Host',
  R15: 'Host',
  R23: 'Participant',
  R24: 'Participant',
  R25: 'Host',
  R26: 'Host',
  R30: 'Host',
  R39: 'Member',
  R56: 'Member',
};
function role(id: string, raw: string) {
  if (id === 'R08' || (id.startsWith('R3') && Number(id.slice(1)) >= 33 && id !== 'R38'))
    return 'Member';
  return (
    roles[id] ?? (raw === 'Guest' ? 'Guest' : raw.startsWith('Sign-in') ? 'Member' : 'Everyone')
  );
}
const routes = originalRoutes.map((r) => ({
  ...r,
  role: role(r.id, r.role),
  ...evidence(notes[r.id]),
}));
const dialogs = originalDialogs.map((r) => ({ ...r, ...evidence(notes[r.id]) }));
export const inventory = {
  baseline: '3ac510a936669c5338f6beb6d2a91392b5585f65',
  routes,
  dialogs,
  features,
  models,
  staff,
  templates,
  messages,
};
export type ReviewItem =
  (typeof routes)[number] | (typeof dialogs)[number] | (typeof features)[number];
