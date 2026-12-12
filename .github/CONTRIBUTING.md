## Contributing guidelines

Thank you for your interest in contributing to EvalAI! Here are a few pointers about how you can help.

### Setting things up

To set up the development environment, follow the instructions in README.

### Finding something to work on

The issue tracker of EvalAI a good place to start. If you find something that interests you, comment on the thread and we’ll help get you started.

Alternatively, if you come across a new bug on the site, please file a new issue and comment if you would like to be assigned. The existing issues are tagged with one or more labels, based on the part of the website it touches, its importance etc., that can help you in selecting one.

If neither of these seem appealing, please post on our channel and we will help find you something else to work on.

### Instructions to submit code

Before you submit code, please talk to us via the issue tracker so we know you are working on it.

Our central development branch is development. Coding is done on feature branches based off of development and merged into it once stable and reviewed. To submit code, follow these steps:

1. Create a new branch off of development. Select a descriptive branch name.

        git remote add upstream git@github.com:Cloud-CV/EvalAI.git
        git fetch upstream
        git checkout master
        git merge upstream/master
        git checkout -b your-branch-name

    We highly encourage using [ruff](https://docs.astral.sh/ruff/)
    to format and lint your code. It sticks to PEP8 for the most part and is
    in line with the rest of the repo, and it replaces black, isort, flake8,
    autoflake and autopep8. We have already set up [pre-commit
    hooks](https://git-scm.com/book/en/v2/Customizing-Git-Git-Hooks)
    to run ruff and pylint. To activate the hooks, you just need to run
    the following command once:

        pre-commit install

2. Commit and push code to your branch:

    - Commits should be self-contained and contain a descriptive commit message.
        ##### Rules for a great git commit message style
        - Separate subject from body with a blank line
        - Do not end the subject line with a period
        - Capitalize the subject line and each paragraph
        - Use the imperative mood in the subject line
        - Wrap lines at 72 characters
        - Use the body to explain what and why you have done something. In most cases, you can leave out details about how a change has been made.

        ##### Example for a commit message
            Subject of the commit message

            Body of the commit message...
            ....

    - Please make sure your code is well-formatted and adheres to PEP8 conventions (for Python) and the airbnb style guide (for JavaScript). For others (Lua, prototxt etc.) please ensure that the code is well-formatted and the style consistent.
    - Please ensure that your code is well tested.
    - We highly encourage to use `ruff` to follow the PEP8 styling. Run the following commands before creating the pull request:

            ruff check --fix .
            ruff format .
            git commit -a -m “{{commit_message}}”
            git push origin {{branch_name}}
    - Also, For Pretifying the Frontend Code Use ```HTML/JS/CSS Pretifier```.
    - For installing the Sublime Package Control Manager in Sublime-Text Editor use [this](https://packagecontrol.io/installation#st2) link. Also, If Sublime Package Control Manager is installed then install ```HTML/JS/CSS Pretifier```.

3. Once the code is pushed, create a pull request:

    - On your GitHub fork, select your branch and click “New pull request”. Select “master” as the base branch and your branch in the “compare” dropdown.
If the code is mergeable (you get a message saying “Able to merge”), go ahead and create the pull request.
    - Check back after a few minutes to see if the GitHub Actions workflow checks have completed. If they have not passed, click the “Details” link next to the failed check in your PR checks section to open the Actions run page, inspect logs, and fix the failing step before pushing another commit.
    - If your checks have passed, your PR will be assigned a reviewer who will review your code and provide comments. Please address each review comment by pushing new commits to the same branch (the PR will automatically update, so you don’t need to submit a new one). Once you are done, comment below each review comment marking it as “Done”. Feel free to use the thread to have a discussion about comments that you don’t understand completely or don’t agree with.

    - Once all comments are addressed, the maintainer will approve the PR.

4. Once you get reviewed by a mentor and done with all the required changes, squash all the commits:

            git checkout <branch_name>
            git rebase -i HEAD~N (N is the number of commits to be squashed)
    - Then a screen will appear with all N commits having "pick" written in front of every commit.Change pick to s for the last N-1 commits and let it be pick for the first one.
    - Press esc button and type ":wq" to save the change and close the screen. Now a new screen will appear asking you to change commit message. Change it accordingly and save it.
            git push origin <branch_name> --force

    - For further query regarding rebasing, visit https://github.com/todotxt/todo.txt-android/wiki/Squash-All-Commits-Related-to-a-Single-Issue-into-a-Single-Commit
    - Once rebasing is done, the reviewer will approve and merge the PR.

### GitHub Actions deployment configuration

The CI/CD workflow in `.github/workflows/ci-cd.yml` expects deployment configuration to be stored in GitHub Environments (`staging` and `production`) using descriptive secret names:

- Environment secrets: `AWS_ACCOUNT_ID`, `AWS_REGION`, `AWS_OIDC_DEPLOYMENT_ROLE_ARN`, `DEPLOYMENT_INSTANCE_ID`, `DEPLOYMENT_SSH_PRIVATE_KEY`, `DEPLOYMENT_SSH_KNOWN_HOSTS`
- Repository secrets (optional for authenticated Docker Hub access): `DOCKER_USERNAME`, `DOCKER_PASSWORD`
- Optional repository secret `CODECOV_TOKEN` for Codecov: the `upload_coverage` job in `.github/workflows/ci-cd.yml` runs after tests; uploads use the token when set, and for public repositories Codecov can accept GitHub Actions uploads without it. A failed upload fails the same `ci-cd` workflow run.

The deployment job uses AWS OIDC role assumption and does not require long-lived AWS access keys in GitHub secrets.

The deployment job reaches the server over SSH tunnelled through AWS Systems Manager Session Manager, so there is no jump host and the server needs no inbound SSH rule:

- `DEPLOYMENT_INSTANCE_ID` is the EC2 instance ID of the environment's server (`i-...`).
- The server runs the SSM agent and has an instance profile with the AWS-managed policy `AmazonSSMManagedInstanceCore`.
- The role in `AWS_OIDC_DEPLOYMENT_ROLE_ARN` is allowed `ssm:StartSession` on that instance and on the `AWS-StartSSHSession` document.
- The same role is allowed `ssmmessages:OpenDataChannel` (plus `ssm:TerminateSession` to close its sessions) on `arn:aws:ssm:*:*:session/*`, limited to sessions whose `ssm:resourceTag/aws:ssmmessages:session-id` equals its `${aws:userid}`.
- `DEPLOYMENT_SSH_KNOWN_HOSTS` holds the server's host key under the name `evalai-deploy-target`, the `HostKeyAlias` that `scripts/deployment/deploy.sh` uses.

Congratulations, you have successfully contributed to Project EvalAI!
