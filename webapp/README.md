# EvalAI web migration

[Open EvalAI](http://127.0.0.1:5173/) · [Screen gallery](.local/screens/index.html) · [Verification](VERIFICATION.md) · [Security](SECURITY.md)

This is a local React and TypeScript application backed by EvalAI’s Django models, a separate PostgreSQL database and an ElasticMQ queue. It lives alongside the AngularJS application. The approved walkthrough supplied the design. Signing in, joining a team, submitting a file, storing a score and publishing a challenge all use backend requests.

## Start the app

Keep this directory inside the original EvalAI checkout. Start Docker Desktop and double-click [Start EvalAI.command](Start%20EvalAI.command) on macOS. The first start downloads images, builds the app, runs migrations and creates sample data. The launcher opens [the homepage](http://127.0.0.1:5173/) when the services are healthy.

The equivalent terminal commands run from this directory. Docker with Compose and curl are sufficient for the installed app. It does not need a local Node or Python installation.

```sh
sh local/site.sh up
sh local/site.sh status
```

Run `sh local/site.sh stop` to stop the installed app. Start it again with `sh local/site.sh up`. The database, uploads and local mail persist. A restart of the web process ends browser sessions. Use `127.0.0.1` in the address. The app checks its configured origin.

## Take a tour

These are disposable accounts on the local database. Each account in this table uses the password `password`. Use synthetic inputs and keep the services on this machine. A normal sign-in opens Challenges. Opening a private link first returns you there after sign-in.

| Account          | Try it                                                                                            | Expected result                                                                                                                                 |
| ---------------- | ------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Signed out       | [Featured challenges](http://127.0.0.1:5173/)                                                     | Search ongoing, upcoming and past challenges together. Check both How it works tabs.                                                            |
| `explorer`       | [Participate](http://127.0.0.1:5173/web/challenges/challenge-page/4/participate)                  | See that registration is closed. [Challenge 1](http://127.0.0.1:5173/web/challenges/challenge-page/1/participate) accepts new teams.            |
| `review_pending` | [Submit](http://127.0.0.1:5173/web/challenges/challenge-page/4/submission)                        | See the state for a team awaiting organizer approval.                                                                                           |
| `participant_1`  | [Discussions](http://127.0.0.1:5173/web/challenges/challenge-page/4/discussions)                  | Read a pinned answer, ask a question and check the phase or leaderboard. Registration closure preserves an approved team’s access.              |
| `participant_4`  | [Submit a prediction](http://127.0.0.1:5173/web/challenges/challenge-page/3/submission)           | Download the sample, upload it, enter a method name and submit. In My submissions, refresh until finished. Inspect Results for a score of 87.5. |
| `host`           | [Hosted challenges](http://127.0.0.1:5173/web/hosted-challenges)                                  | Inspect approval, submissions, filters, participant exports, registration and publication.                                                      |
| `host`           | [Host analytics](http://127.0.0.1:5173/web/host-analytics?challenge=4)                            | Select a phase bar to open its submissions by status. Check the phase totals or download the participant list.                                  |
| `host`           | [Tools for hosts](http://127.0.0.1:5173/web/challenges/challenge-page/4/manage?panel=runs)        | Preview a rerun or final evaluation. Review staged results before release. A rehearsal leaves the leaderboard unchanged.                        |
| `host`           | [Announcements](http://127.0.0.1:5173/web/challenges/challenge-page/4/manage?panel=announcements) | Choose the pending audience, preview recipients and suppressed addresses, send a local test and review the delivery receipt.                    |

Use the account menu to sign out before switching roles. You can also use separate browser profiles. The screenshot gallery shows both phone and desktop views without signing in. A fresh checkout generates it after a successful screen test.

## Try the command line

Sign in as `participant_4` and open [Submit from this computer](http://127.0.0.1:5173/web/challenges/challenge-page/3/submission?method=cli). Choose Development. Copy the local command, open a terminal in `webapp` and run it. The command uses the challenge and phase IDs from that installation. Local IDs can differ. Keep the browser open so you can check My submissions afterward.

Sign in to the terminal with the same **local** account. Answer yes to include a method name. The command submits a real private prediction, consumes one attempt and removes its temporary token file. The sample should score **87.5**. For your own local input, replace the example path with a regular file in a format the phase accepts. The local command accepts JSON, CSV or text up to 64 KiB.

[The wrapper](local/submit.sh) uses the [official EvalAI client](https://github.com/Cloud-CV/evalai-cli) in its own restricted Docker container. No system-wide CLI installation is needed. It runs only the login and private file submission commands. The separate instructions for an external server require credentials for that server. Never use a production token here.

## Publish a local challenge

Hosts create challenges from a GitHub repository, which a local copy cannot reach. The tests make a private draft with [a small script](local/draft.py) instead. To use one yourself, run this from `webapp` and open the challenge number that it prints. Choose `binary` or `lines`.

```sh
COMPOSE_PROJECT_NAME=evalai-next docker compose -f local/compose.yaml exec django python webapp/local/draft.py "My draft" lines
```

1. `lines` implements the matching rule from [EvalAI example 1](../examples/example1/test_zip_file/evaluation_script.zip) with separate annotations per phase. The supplied [text file](public/examples/matching-lines.txt) scores 3 against the default labels. A duplicate line counts once. A final newline matters. Changing a phase’s annotations affects new scores. Rerun and review older entries before applying the change.
2. Sign in as `host` and upload a sample in each phase. Wait for both to finish. Open Manage, request approval, then review the request in the separate [staff interface](http://127.0.0.1:8011/api/admin/). Select the requested challenge and use the local approval action. Publication and opening registration are separate host choices.
3. For a final evaluation, choose successful public entries. The worker checks eligibility, per-team limits and the destination phase. Scores remain staged until a host explicitly releases them. The original development entry remains intact.

The local scoring methods accept inputs up to 64 KiB. File submissions through the browser have a 400 MiB transfer limit. An uploaded evaluation ZIP is validated and stored. This installation never executes an uploaded script. Tasks requiring an external evaluator or private cloud storage need the corresponding environment.

## Local mail and staff access

Register with a unique address ending in `@example.test`. Use the command below in a private terminal to read the latest local link for that address. A second optional argument selects a URL prefix. All messages stay inside Docker.

```sh
docker compose -p evalai-next -f local/compose.yaml exec -T django python webapp/local/outbox.py reader@example.test
```

The username for the separate staff interface is `admin`. Its generated password lives in a private Docker volume. This command displays it in the terminal. Keep it out of chat, logs and screenshots.

```sh
docker compose -p evalai-next -f local/compose.yaml exec -T django cat /var/lib/nextweb/admin-password
```

## Framework and code map

| Area        | Implementation                                                                                                                                       | Original behavior to consult                                                                                                                                                      |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Web         | React 19, TypeScript, React Router 8 framework mode, Vite, TanStack Query, Geist and Geist Mono                                                      | [Original router](../frontend/src/js/route-config/route-config.js), [controllers](../frontend/src/js/controllers), [templates](../frontend/src/views/web)                         |
| Design      | [React views](app/routes), [shared components](app/ui), [challenge features](app/features), original EvalAI logo assets and local fonts              | [Original images](../frontend/src/images) and approved walkthrough                                                                                                                |
| Browser API | [Express gateway](server/gateway.mjs), [method and parameter rules](server/routes.mjs) and [query client](app/lib/api.ts)                            | [EvalAI URLs](../evalai/urls.py), [original apps](../apps)                                                                                                                        |
| Backend     | Python 3.12, Django 5.2, Django REST Framework, PostgreSQL 17, [web endpoints](backend/nextweb/urls.py) and [migrations](backend/nextweb/migrations) | [Django apps](../apps), [upstream tests](../tests)                                                                                                                                |
| Evaluation  | Original submission view, ElasticMQ, trusted local workers and staged runs                                                                           | [Job handlers](../apps/jobs/views.py), [ranking and limit utilities](../apps/jobs/utils.py), [examples](../examples)                                                              |
| Local CLI   | [Submission helper](local/submit.py), [restricted endpoints](backend/nextweb/cli.py) and [CLI package](runtime/Cli.Dockerfile)                       | [Original file submission page](../frontend/src/views/web/challenge/submission.html) and [participant guide](../docs/source/03-for-participants/submissions/prediction-upload.md) |
| Packaging   | [Runtime image](runtime/Dockerfile), [browser image](runtime/Web.Dockerfile), [Compose](local/compose.yaml) and [installed site](local/site.yaml)    | [Build-time compatibility changes](runtime/prepare.py) apply to the image copy only. Source drift fails the build for review.                                                     |

## Search engines and link previews

Public pages arrive with their content, a title, a description and one preferred address. Signed-in visitors load their data in the browser as before.

- `/robots.txt` and `/sitemap.xml` come from [the server](server/seo.mjs). The sitemap lists the overview of every public challenge.
- Sign-in, account and filtered catalog pages send `X-Robots-Tag: noindex`. Unknown addresses and private challenges return 404.
- A challenge has one preferred address under `/web/challenges/challenge-page/`. The `/featured-challenges/` address still works and points to it. Old `/challenge/` links redirect.
- A shared link shows [the site's picture](public/link-preview.jpg). A challenge link shows the challenge's own image, or [a card with its title](backend/nextweb/preview/__init__.py) if it has none.
- `WEB_ORIGIN` sets the host in the sitemap, canonical links and previews. In production, list former domains in `WEB_FORMER_HOSTS`, separated by commas, to redirect them. Their certificates and DNS belong to the load balancer.

## Error reports and visit counts

Both are off unless the web server is given these settings. No local command sets them, so a local site sends nothing. The page policy opens only the addresses that a configured service needs, and a wrong value stops the server at startup.

| Setting             | Purpose                                                                                                                                                                                       |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `WEB_SENTRY_DSN`    | Sends errors to this Sentry project, with a masked replay of the session around each one. Failed requests are left out, since Django reports its own errors.                                  |
| `WEB_SENTRY_TRACES` | The share of page loads to trace, from 0 to 1. EvalAI’s current site uses 0.1.                                                                                                                |
| `WEB_ENVIRONMENT`   | The environment name on each report. The default is `production`.                                                                                                                             |
| `WEB_RELEASE`       | An optional release name.                                                                                                                                                                     |
| `WEB_ANALYTICS_ID`  | A Google Analytics 4 measurement ID (`G-…`). The current site’s `UA-…` ID belongs to Universal Analytics, which Google has shut down. Nothing loads until a visitor accepts optional cookies. |

[Verification, reset and invitation links](app/lib/url-secrets.ts) hold secrets. They are filtered out of every report, and those pages are never counted or replayed.

## Develop and test

Use Node 24, npm, a current Docker Compose release, Chrome and OpenSSL. The HTTPS test uses Compose’s [override tags](https://docs.docker.com/reference/compose-file/merge/#replace-value), available from Compose 2.24.4. Keep ports 5182 and 8012 free for browser tests. The installed site can stay open.

```sh
npm ci --ignore-scripts
npm run verify
npm run qa:fresh
npm run qa:stop
```

- `verify` checks types, lint, formatting, unit tests and the production build. [ESLint 10](https://eslint.org/version-support/) checks the JavaScript and TypeScript. [Oxlint’s built-in JSX accessibility plugin](https://oxc.rs/docs/guide/usage/linter/plugins.html) checks the rendered controls in source. Both run during `npm run lint`.
- `qa:fresh` builds a new randomly named browser test stack, exercises a first boot, runs both Django suites, tests Chrome flows, creates the gallery and checks HTTPS. It removes only that temporary stack and its generated volumes. Use `qa:stop` before a fresh run if you already have the reusable QA stack running.
- `qa:test` runs the same checks on a reusable isolated copy. `sh local/qa.sh up` starts that copy. `sh local/qa.sh backend` and `sh local/qa.sh contracts` run the two backend suites individually. `npm run test:e2e` and `npm run test:screens` use only the QA origin.
- The packaged browser tests use Chrome on macOS by default. To check other engines, install the Playwright builds with `npx playwright install firefox webkit`, then start the separate QA app with `sh local/qa.sh up`. Run `EVALAI_BROWSER=firefox npm run test:e2e` and `EVALAI_BROWSER=webkit npm run test:e2e` one at a time. They share disposable test accounts and the isolated local outbox. Finish with `npm run qa:stop`.
- For hot reload, stop the installed site, then run `npm run local:up` and `npm run dev` in this directory. This development mode exposes the original API on loopback and uses Vite. Use only disposable data. To return to the installed configuration, stop Vite, run `npm run local:stop` and then `sh local/site.sh up`.

See the [review](REVIEW.md), [verification record](VERIFICATION.md) and [security boundaries](SECURITY.md) before considering a rollout.

## Run it on the staging server

See [deploy/README.md](deploy/README.md).
