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

### GitHub Actions validation

On this branch, `ci-cd` validates pushes to `staging` and pull requests against
any base branch, including promotions to `master` and `production`. GitHub uses
the workflow available for each PR. Check the target branch before promotion.
The three jobs run code quality checks, backend tests and frontend tests.
Pull requests also run the migration check.

No deployment environment, AWS credentials, SSH keys or Docker Hub secrets
are required for these jobs. After a successful run, the separate
[`upload-coverage` workflow](workflows/upload-coverage.yml) on the default
branch reads the reports and PR metadata, uses the repository's `CODECOV_TOKEN`
and posts the `upload-coverage / Codecov` status on the triggering commit.

On a protected `staging` push, a fourth job can start the staging pipeline
after all three jobs succeed. Pull requests skip this job. It exchanges
GitHub OIDC for temporary AWS credentials on a fresh runner and requests
the tested commit without checking out code or downloading artifacts.
See the
[staging release requirements](../docs/source/04-development/deployment/production-deployment.md#staging-release-requirements)
before rolling out a change. Review the workflow on each release branch
separately. Do not copy legacy deployment credentials into test jobs.

Congratulations, you have successfully contributed to Project EvalAI!
