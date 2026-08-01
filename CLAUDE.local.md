# CLAUDE.local.md

Local, machine-specific instructions. **Gitignored — never commit this file.**

## Commit identity

    bilawalaziz
    23324237+bilawalaziz@users.noreply.github.com

Set **per-repo, never `--global`**: a global identity would rewrite unrelated
work repos on this machine.

    git config user.name  bilawalaziz
    git config user.email 23324237+bilawalaziz@users.noreply.github.com

Or per-commit, which is what has actually been used here:

    git -c user.name=bilawalaziz \
        -c user.email=23324237+bilawalaziz@users.noreply.github.com commit ...

The address is GitHub's `users.noreply` form. It is designed to be the public
committer address and it is what already appears on all 69 commits in this
repository — the real address appears nowhere in the history.

**Never write a `Co-Authored-By: Claude` trailer.** `.githooks/commit-msg`
rejects it; see `CLAUDE.md` for what happened the last time.
