# EvalAI migration verification

[Open the local application](http://127.0.0.1:5173/) · [Search the feature list](http://127.0.0.1:5173/migration) · [Inspect added features](http://127.0.0.1:5173/migration?section=features) · [Compare desktop and mobile](.local/screens/index.html)

## Installed build

The [local comparison record](.local/checked-build.json) includes SHA-256 identifiers for all seven services and the CLI. The running containers matched the clean QA installation. All six `nextweb` migrations were applied. I also checked that the staff port served the admin sign-in path and health check while declining browser API and internal CLI requests.

[Homepage](.local/home.png) · [Host analytics](.local/analytics.png) · [Submission](.local/submission.png) · [Closed registration on mobile](.local/closed.png) · [Feature coverage](.local/coverage.png)

The screenshots above come from the installed database. The gallery comes from the test installation. Its generated teams, dates and totals can differ. The local comparison record and installed screenshots are artifacts of this review. The QA script regenerates the gallery and test record.

## What was compared

The migration and independent reviews began at EvalAI commit `bab82cb867029224d5c74149202eb10884373b62`. The clean test installation used a fixed copy of the on-disk checkout at `dad99592790cbcfad599e78770f68c5fb0669b53`, including pending worker, serializer, test and badge edits. The worker and serializer changes were committed in the parent checkout while the tests ran. Comparing the files against that checkout at `8cb1452a5c1e1b45c35c2b319b3d285434ae37c0` found identical contents for all 831 reference inputs and 300 migration inputs. [The snapshot script](local/snapshot.mjs) records SHA-256 digests of the reference inputs and migration code before building. The full run fails if the inputs change before the last test. The [local run record](.local/verification.json) is generated only after a successful run. It excludes Markdown, dependencies and generated output.

- [The original router](../frontend/src/js/route-config/route-config.js), [controllers](../frontend/src/js/controllers) and [templates](../frontend/src/views/web) determine the addresses, roles, dialogs and states. [The inventory tests](tests/inventory.test.ts) compare route names, source locations, original templates and expected evidence files.
- [Django’s original apps](../apps) determine the persisted data, permissions, phases, quotas, submission rules, ranking and staff behavior. [The runtime](runtime/prepare.py) adapts a disposable image copy to the supported framework. [Browser endpoints](backend/nextweb/urls.py) add request checks and the new workflows. [The migration review](REVIEW.md) records 19 findings and the corresponding changes.
- The approved design supplies the layout, local Geist fonts, original logo, moving rows, a featured selection, search and closed-registration presentation. Its HTML and sample state are independent of this application. The headline figures and [public team roster](https://eval.ai/team) are snapshots. The visible challenge cards, membership state, submissions and scores come from the local database.

## How to read coverage

The [interactive list](http://127.0.0.1:5173/migration) has **56 original route states, 27 dialogs and 6 additions**. Expand a row to see the behavior, role, source and test links or file names. Review the limits marked on individual rows. The downloadable JSON also inventories 27 registered staff models, 332 model fields, 83 browser templates with 809 directive references and 32 server templates. A field or template entry records its location. It cannot establish the behavior of every combination of data, permissions and timing.

[Chrome visits](tests/browser/routes.spec.ts) all 55 addressable states. [Recovery tests](tests/browser/recovery.spec.ts) exercise the remaining service error state. The selection of test users covers visitors, an explorer, registered participants, a team awaiting approval, a host and the separate staff interface. [The tour](README.md#take-a-tour) lists local credentials and entry points.

| Addition                                        | Browser evidence                                                                                        | Backend evidence                                                                                 |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| Search, joined and starred filters across dates | [Search](tests/browser/discovery.spec.ts) and [keyboard and saved results](tests/browser/saved.spec.ts) | [Visibility and pagination](backend/nextweb/tests/test_summary.py)                               |
| Challenge discussions                           | [Create, reply and moderate](tests/browser/discussions.spec.ts)                                         | [Membership and moderation](backend/nextweb/tests/test_discussions.py)                           |
| Phase reruns                                    | [Preview and review a run](tests/browser/runs.spec.ts)                                                  | [Release, failure and discard](backend/nextweb/tests/test_runs.py)                               |
| Announcements                                   | [Audience and test delivery](tests/browser/announcements.spec.ts)                                       | [Suppression and local delivery](backend/nextweb/tests/test_announcements.py)                    |
| Final evaluation                                | [Carry results to another phase](tests/browser/publishing.spec.ts)                                      | [Target annotations and preserved source scores](backend/nextweb/tests/test_reference_scorer.py) |
| Launch rehearsal                                | [Check a sample before publishing](tests/browser/runs.spec.ts)                                          | [Tolerance, reporting and unchanged results](backend/nextweb/tests/test_runs.py)                 |

## Update on December 25, 2026

The application moved from `bab82cb8` to EvalAI’s production commit `3ac510a9`. [The runtime](runtime/prepare.py) now adapts that code, and the same files also build on the next commit, `3e21ea2d`.

| Check                                    | Result                                                                                                              |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `npm run verify`                         | Types, ESLint, Oxlint, Prettier, 36 unit tests and the production build passed.                                     |
| Migration backend                        | 125 Django tests passed on both commits. System checks found no issues and the models need no additional migration. |
| Original backend on the upgraded runtime | 3,313 tests passed and 1 was skipped on `3ac510a9`. On `3e21ea2d`, 3,316 passed and the same one was skipped.       |
| Chrome                                   | All 71 journeys passed, split across three new installations.                                                       |
| Responsive layouts                       | The six account groups, 71 views and 142 screenshots passed.                                                        |
| Transport                                | The HTTPS checks passed for both hosts.                                                                             |
| Not repeated                             | Firefox, WebKit and the original AngularJS tests. That frontend was not changed.                                    |

**What changed.** Submissions are queued only after they are saved. An unknown username or email gets the same answer as a wrong password. A host’s approval request works outside the local installation and can be retried after a failure. Choosing the public submission uses EvalAI’s own locking, so an older upload cannot undo a later choice. Links in today’s CSV exports open here, a removed file says so, any HTTP or HTTPS link can be submitted, and hosts who run their own evaluation see the queue name. [Error reports and visit counts](README.md#error-reports-and-visit-counts) are available and off by default.

**The skipped tests** start Django with EvalAI’s own `settings.staging` and `settings.prod`, which name packages and storage options that the new framework replaced. The [server image](deploy/README.md) installs adapted settings instead, for staging only. Production still needs its own.

**Password reset links** that the current site emailed before a switch will not work afterwards, because Django changed their format. People can request a new one.

## Local results on December 16, 2026

| Check                                    | Verified result                                                                                                                                                                                                                               |
| ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `npm run verify`                         | TypeScript, ESLint 10, Oxlint, Prettier, 23 unit tests and the production build passed.                                                                                                                                                       |
| Migration backend                        | 115 Django tests passed. System checks found no issues. The models needed no additional migration.                                                                                                                                            |
| Original backend on the upgraded runtime | 2,646 tests and 223 subtests passed with the compatibility changes and access-control exception below. There were 73 deprecation warnings, 70 from the original Sentry configuration and 3 from an upstream cleanup Lambda’s use of `utcnow`. |
| Original AngularJS frontend              | 626 tests passed in headless Chrome with 88.63% line coverage.                                                                                                                                                                                |
| Chrome                                   | [64 journeys](.local/JOURNEYS.md) passed on a new installation, including the full submission and publication cycle.                                                                                                                          |
| Other browser engines                    | All 64 journeys passed separately in Firefox 162 and Playwright WebKit 27.2 using the reusable QA stack. These are engine tests. Testing on physical mobile devices and a release build of Safari remains a separate check.                   |
| Responsive layouts                       | Six account groups, 71 views, 284 width checks, 142 automated accessibility scans and [142 screenshots](.local/screens/index.html). Gallery search, links and keyboard controls passed.                                                       |
| Python checks                            | `ruff check --no-fix`, `ruff format --check` on 93 files and `ruff check --no-fix --select S --exclude tests` passed for the migration backend, runtime and local helpers.                                                                    |
| Dependency checks                        | `npm audit --audit-level=low` and `pip-audit` reported no known advisories for the checked versions. The Python lists pin 71 runtime dependencies, 22 test dependencies, 16 CLI dependencies and the EvalAI CLI wheel.                        |
| Transport                                | Both test hosts passed isolated HTTPS checks for sign-in, session handling, logout, secure cookies, transport and script policies, and staff separation. Django’s HTTPS deployment check reported no warnings.                                |

The [accessibility lint configuration](.oxlintrc.json) enables 34 JSX rules. Three local annotations document false positives on the native checkbox switch and the two name autocomplete attributes. The [management test](tests/browser/management.spec.ts) checks keyboard use and restoration on discard. The [invitation test](tests/browser/invitation.spec.ts) checks each autocomplete value. See the [W3C switch pattern](https://www.w3.org/WAI/ARIA/apg/patterns/switch/) and [HTML name autocomplete examples](https://developer.mozilla.org/en-US/docs/Web/HTML/Reference/Attributes/autocomplete). Unused annotations fail lint.

## Repeat the checks

From this directory, run `npm run qa:stop` if a reusable test stack is running, then `npm run qa:fresh`. [The runner](local/qa.sh) starts a new Docker project on 5182 with an empty PostgreSQL volume, runs the build and both backend suites, drives Chrome, creates the gallery and checks the internal TLS configuration. It removes the random project and its temporary volumes on exit. The separate regression database can be stopped with `npm run qa:stop`. None of these steps runs `flush` against the interactive database.

The original [test script](../scripts/run-all-tests.sh) includes a database flush. To preserve existing data, verification used the equivalent isolated services, with `pytest` running in five parallel parts, each with its own database and queue, in the [contracts profile](local/contracts.yaml). For the AngularJS comparison, the parent frontend source, package manifest and Karma config were mounted read-only in an isolated `evalai-nodejs` image. Xvfb provided the display for `npm test -- --single-run`. Use the parent application's normal development setup to build that legacy image.

The comparison profile uses the original URL table, independent of the browser gateway. [The adapter](runtime/adapt_tests.py) updates the Moto and authentication module names, adds request headers and message storage to old fixtures, and matches Django's new SQL rendering. Older worker fixtures receive a scoped Python mock compatibility adjustment only where needed. The revised worker tests in this checkout use the new evaluator interface directly.

The current [worker tests](../tests/unit/worker/test_submission_worker.py) check the new startup log in both concurrency modes. A prior run caught a mismatch between a path-free worker message and older assertions. The checkout’s updated tests now check that message directly. The migration does not alter these assertions.

The test-only container has a pinned installer for an offline dependency build fixture. The packaged application and local CLI runtime have neither `pip` nor `ensurepip`.

**Access-control exception.** The parent checkout contains six demonstration cases in `tests/unit/jobs/test_poc_access_control.py` that expect unsafe operations. An early run of the old seven-domain baseline reported 1,746 passes and one failure there. [The comparison profile](local/contracts.yaml) lists this one excluded file explicitly. [The migrated access tests](backend/nextweb/tests/test_access_boundaries.py) instead require denial of unauthorized cross-challenge actions, changes to protected method and verification fields, job timestamp edits, unauthorized resubmission and unrelated file access. A passing migration suite does not certify the legacy API.

## Data and scoring evidence

- The installed database was upgraded from a previous local migration instance. At cutover, 1,554 rows matched across 21 selected tables, including 405 submissions and 650 leaderboard records. The comparison excluded the password field. There were 2,027 matching copied files. These were synthetic local records. No production data was imported. A new installation starts with ten sample challenges and 400 submissions.
- The [browser](tests/browser/scoring.spec.ts) and [official CLI path](tests/browser/cli.spec.ts) each submit the eight-value sample privately. Chrome checks the stored visibility, waits for the queue worker, downloads the result and checks a score of 87.5.
- The second trusted evaluator follows the [original matching-lines example](../examples/example1/test_zip_file/evaluation_script.zip). [Publishing tests](tests/browser/publishing.spec.ts) create a draft, submit the text sample and change the development annotations. The original score of 3 becomes 1 in development. A separate private final entry scores 3 under its own labels. [Backend tests](backend/nextweb/tests/test_reference_scorer.py) guard stale previews and staged results. An uploaded evaluator archive is never used as executable code.
- The [summary query tests](backend/nextweb/tests/test_summary.py) compare public IDs, featured visibility and ordering. The sample catalog response dropped from 21,208 to 4,222 bytes for the same ten challenges. The larger test checks pagination and a three-query bound on the first page. These are local measurements.
- [Host analytics](http://127.0.0.1:5173/web/host-analytics?challenge=4) uses [the original job states](../apps/jobs/models.py). [The phase chart](app/features/activity.tsx) groups submissions by status and links to matching [history](backend/nextweb/history.py). Original totals can include ignored submissions. The chart and its linked lists only count the entries a host can inspect. [The browser test](tests/browser/analytics.spec.ts) checks that each group opens correctly, including an empty list. [The original analytics view](../apps/analytics/views.py) returns a sentence in the timestamp field if a phase is empty. [The publishing test](tests/browser/publishing.spec.ts) checks fresh drafts and one populated phase alongside an empty phase.
- [Submission switching](tests/browser/phase.spec.ts) exercises File, File URL and Command line across two phases. The submission type stays selected. A different phase has a different command and starts with blank inputs. This prevents accidental reuse of an earlier selection.
- The [diagnostics tests](backend/nextweb/tests/test_diagnostics.py) check guest and team access to worker logs, enforce host-only environment files and confirm that filtering leaves stored originals intact. The [ranking tests](backend/nextweb/tests/test_rankings.py) check that publishing a score excludes links to those files. The updated [original challenge tests](../tests/unit/challenges/test_views.py) also check the request-free scoring metadata.
- The header mark, footer wordmark and badge match the [original images](../frontend/src/images) byte for byte. The [screen suite](tests/screens/review.spec.ts) measures overflow at 320, 390, 820 and 1,440 pixels. It also checks for page and API errors and runs automated WCAG 2.0 and 2.1 A and AA rules on phone and desktop. It cannot substitute for assistive-technology testing or human review.

## Release decision

Use this build for a local review with synthetic data. The [scope](SCOPE.md) lists the acceptance criteria. The [security notes](SECURITY.md#before-a-staging-or-production-rollout) list the remaining rollout checks.

The local results cover two trusted evaluators, a private file submission through the EvalAI CLI, local file storage and an outbox. Production parity still requires a representative data migration and a staging run with the intended evaluation workers, Docker image service, GitHub integration, object storage, identity and mail providers. Test permission changes during running jobs, delivery failures, retries, high concurrency, restoration and rollback there. The local tests and dependency audits cannot establish the absence of security issues in that environment.
