# Repo backups

GitHub is the store of record for every project (see the Persistence section in
each repo's `CLAUDE.md`). GitHub is still one copy on someone else's servers.
`scripts/backup-repos.ps1` keeps a second copy on hardware you own.

## What it keeps

Under the backup root (default `%LOCALAPPDATA%\Hermes\repo-backups`):

| Path | What | Survives |
|---|---|---|
| `mirrors\<repo>.git` | Full mirror: every branch, tag and PR head (`refs/pull/*`) | Branch deleted on GitHub (no `--prune`) |
| `snapshots\<yyyy-MM-dd>\<repo>.bundle` | One verified single-file copy per repo per day | Force-push, repo deletion, account loss |
| `backup.log` | One line per repo per run, plus a `DONE` summary | n/a |

Snapshots older than 30 days (`-KeepDays`) are deleted. As of 2026-12, all seven
repos come to about 2.5 MB per day, so 30 days is under 100 MB.

What it does **not** keep: issue and PR comments, reviews, Actions logs, and repo
settings. Those exist only on GitHub. Code, history and every pushed branch are covered.

## Set up (G14)

The G14 is the always-on node, so it holds the copy. From a normal (non-admin)
PowerShell, in the repo checkout:

```powershell
# once: lets the script find every repo you own, including future ones
gh auth login

# first run (clones everything); check it ends with "DONE 7 ok, 0 failed"
.\scripts\backup-repos.ps1 -BackupRoot D:\repo-backups

# daily at 03:17 while you are signed in; a missed run happens at next sign-in
.\scripts\backup-repos.ps1 -BackupRoot D:\repo-backups -Register
```

Put `-BackupRoot` on a different physical drive from the OS if the G14 has one.
Without `gh`, list repo names (one per line) in `<BackupRoot>\repos.txt`, or pass
`-Repos a,b,c`.

Check it is working: open `backup.log`, or in Task Scheduler look at
**Hermes repo backup**. A run where any repo failed shows result `0x1`.

## Restore

```powershell
# a repo as of a given day
git clone D:\repo-backups\snapshots\2026-12-15\my-repo.bundle my-repo

# the latest state, including deleted branches
git clone D:\repo-backups\mirrors\my-repo.git my-repo

# put it back on GitHub (or any new host) after creating an empty repo there
git -C D:\repo-backups\mirrors\my-repo.git push --mirror https://github.com/FadedSatori/my-repo.git
```

## Off-site copy (recommended next step)

The G14 copy protects against losing GitHub. It does not protect against losing
the G14. For a third copy, use one of these:

- **Second git host.** Create an account on Codeberg or a self-hosted Gitea,
  then add a second line to the scheduled task that runs
  `git -C <mirror> push --mirror <second-host-url>` for each repo.
- **Synced folder.** Point `-BackupRoot` at a folder that already syncs off the
  machine (OneDrive, an external drive you rotate). Bundles are single files and
  sync cleanly.
