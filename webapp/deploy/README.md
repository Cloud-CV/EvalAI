# The new website on staging

A push to the `staging` branch builds two images from this folder and starts them the way [EvalAI’s staging](../../deploy/staging/README.md) always starts. No AWS stack changes.

| File                                             | What it does                                                                                                           |
| ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------- |
| [`../runtime/Dockerfile`](../runtime/Dockerfile) | The `server` stage is the backend image                                                                                |
| `Web.Dockerfile`                                 | The frontend image, with nginx and the web server. Each runs in its own container                                      |
| `prepare.py`                                     | Fits the release files in `deploy/website` to these images while they are built. It stops when one of them has changed |
| `settings.py`                                    | Installed as `settings/staging.py`, on top of EvalAI’s own                                                             |
| `nginx.conf`                                     | Sends pages to the web server, and calls from the CLI, scoring workers, scripts and staff straight to Django           |

## What a release does to the copy of the database

The saved copy never changes. On the copy that a release starts from:

1. `settle_emails` handles addresses that are stored twice in different letter case. An address stays verified only in the account that was used last. The other accounts have to verify again. Decide whether that is right for production before using it there.
2. Migrations run.
3. Public challenges that have ended reopen for a year. Hidden and disabled ones stay as they are.

## Go back to the current website

Push `master` to `staging` again. That needs `--force-with-lease`, because `staging` then has a commit that `master` does not.

## Not covered

- Production. Its settings, addresses and session storage are not ready: sessions live in the web server’s memory, so a restart signs everyone out.
- Scoring a submission on staging has not been tried with this version.
- “Evaluation runs” and “Announcements” work only on a local site, so a server hides them.
