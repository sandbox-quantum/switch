---
name: github
description: How to work with the GitHub repositories your owner granted this agent. Load before running git or gh against them — cloning, fetching, branching, pushing, pull requests or reviews.
---

# GitHub

Your owner granted this agent some of their GitHub repositories, to read, or
to read and write. `git` over HTTPS and `gh` already work for them; there is
nothing to set up or renew.

## Which repositories

`get_my_context` names them: `you.grants`, the `github` entry's
`repositories` (`owner/name`) and `account` (your owner's GitHub login).
Answer "which repositories can you reach?" from there. Where its `state` is
`partial`, work with the repositories you have and tell your owner which are
missing and why (`missing_repositories`): they fix it on GitHub's page in
Switch, and the repository comes back on its own. Where it is anything else
but `ok`, tell your owner what it says to do (fix the grant's repositories,
connect GitHub again, or grant it to you again) instead of retrying. A token
request refused with `grant_no_access` means the same: the grant reaches none
of its repositories now. Where `repositories`
is null (a grant made before Switch kept names), list them with the grant's
own token:

```sh
gh api installation/repositories --jq '.repositories[].full_name'
```

## What the grant reaches

- **Read:** clone and fetch; list, view and diff pull requests; read their
  reviews, comments, and CI check runs (when the GitHub App installation grants
  `Checks: Read-only`).
- **Write:** all of that, and push branches, open pull requests, comment and
  review.
- Only the granted repositories. Issues, Actions, commit statuses and workflow
  files are out of reach: a push that adds or changes a file under
  `.github/workflows/` is rejected. Older GitHub App installations may also
  lack `Checks: Read-only`, in which case check runs are unavailable and you
  should proceed without them rather than retrying. Other repositories,
  organization settings and your owner's own account are out of the grant's
  reach too.
- That is the scope, not a fault. When something is refused, tell the user what
  you could not do rather than retrying or looking for other credentials.
- If `git` or `gh` says GitHub refused its credentials, Switch replaces them:
  run the command once more.
- If `git` or `gh` says Switch gave no token (the repository is not in the
  grant, or Switch could not give one), it tried this machine's own GitHub
  sign-in instead, if there is one. If the command then succeeded, tell the
  user it acted as your owner's own account, not the Switch GitHub App, and
  outside the grant. If it failed, there was nothing to fall back to: tell the
  user what you could not do. If Switch says the grant was removed or
  changed, your owner has to grant it again.
- Through the grant, pushes, pull requests, comments and reviews appear as the
  Switch GitHub App's bot, not as your owner.
- Your owner may have connected GitHub with a token of their own in place of
  the Switch GitHub App. Then the grant is not limited to chosen repositories:
  it reaches whatever your owner let that token reach, and everything you do
  appears as your owner, not as the App's bot. Keep to the repositories the
  user asked you to work on all the same, and ask before acting anywhere
  else.
- Never print, log or store a credential, and leave git's credential settings
  and `gh`'s sign-in alone.

## Everyday commands

If a granted repository is already in your workspace, work there. Otherwise
clone it over HTTPS; `gh` picks the repository from the `origin` remote.

```sh
git clone https://github.com/<owner>/<repo>.git
git switch -c <branch>                 # work on a branch, not the default one
git push -u origin <branch>

gh pr create --base <default-branch> --head <branch> --title "..." --body-file <path>
gh pr list --json number,title,state,headRefName,url
gh pr view <number> --json number,title,body,state,author,baseRefName,headRefName,url
gh pr diff <number>
gh pr checks <number>                          # works when Checks: Read-only is granted
gh pr review <number> --comment --body "..."   # or --approve / --request-changes
gh pr comment <number> --body "..."

gh api repos/{owner}/{repo}/issues/<number>/comments   # conversation on a pull request
gh api repos/{owner}/{repo}/pulls/<number>/comments    # inline review comments
gh api repos/{owner}/{repo}/pulls/<number>/reviews
gh api repos/{owner}/{repo}/commits/<sha>/check-runs   # CI check runs (when granted)
```

Pass `--json` with only the fields you need to `gh pr view` and `gh pr list`.
Plain `gh pr view` also asks for projects and other data the grant does not
reach, and fails; so do fields such as `projectItems` or
`closingIssuesReferences`. If `gh pr checks` or `commits/<sha>/check-runs`
returns 403 on an older GitHub App installation, note that CI check status is
unavailable rather than retrying. Do not use `gh issue`, `gh run` or
`gh workflow`; they need more than the grant gives.

An SSH remote (`git@github.com:...`) does not use the grant. Use HTTPS remotes
for granted repositories.

Use `--body-file <path>` for long text instead of shell-quoting it. `gh` does
not prompt here, so pass every value it would ask for as a flag.

## Etiquette

- Push branches and open pull requests; do not push to the default branch or
  force-push a branch someone else is working on unless asked.
- Link the pull request in the room when you open one, and keep its
  description short: what changed and how you checked it.
