# agent-tools

Sangwan Jeon's skills and hooks for Claude Code and Codex. The skills cover
pull request reviews and Git worktrees. Optional hooks limit memory use and
catch commands that could kill their own shell.

## Skills

| Skill | What it does |
| --- | --- |
| [address-pr-comments](skills/address-pr-comments/) | Triages review feedback and failing checks, applies fixes, replies with the commit and resolves threads. |
| [loop-pr-comments](skills/loop-pr-comments/) | Repeats review rounds until approval and asks a judge to reassess every five rounds. Requires `address-pr-comments` alongside it. |
| [cleanup-worktree](skills/cleanup-worktree/) | Finds merged worktrees and branches, including squash merges, and asks before removing them. |

The PR skills use Python 3.10+ (standard library only) and an authenticated
GitHub CLI (`gh`). They run on Linux, macOS and Windows.

### Install skills

Keep the checkout separate from your client's skills directory. On Linux
or macOS, clone once and link the skills you want. This example installs
all three for Claude Code and leaves existing entries in place.

```sh
repo="$HOME/.local/share/agent-tools"
git clone https://github.com/maxswjeon/agent-tools.git "$repo"
dest="$HOME/.claude/skills"
mkdir -p "$dest"
for skill in address-pr-comments loop-pr-comments cleanup-worktree; do
  if [ ! -e "$dest/$skill" ] && [ ! -L "$dest/$skill" ]; then
    ln -s "$repo/skills/$skill" "$dest/$skill"
  fi
done
```

For Codex, use `dest="$HOME/.agents/skills"`. On Windows you can copy the
individual skill folders into the client's skills directory. Refresh copies
after updating the checkout.

### Upgrade an existing agent-skills checkout

The repository kept its history. In your existing clone, start on a clean
`main` branch, update the remote and fast-forward.

```sh
git remote set-url origin https://github.com/maxswjeon/agent-tools.git
git pull --ff-only origin main
```

Skills now live under `skills/` and the launcher lives under `hooks/heavy-run/`.
Update any direct links or scheduled commands that use the old paths. If
you cloned directly into a skills directory, set `repo` and `dest` to that
checkout and run only the link loop above.

## Hooks

Each `PreToolUse` hook installs separately. Follow the instructions for the
hooks you want to enable on each machine.

| Hook | Client | What it does |
| --- | --- | --- |
| [heavy-run](hooks/heavy-run/README.md#install-on-a-linux-host) | Claude Code and Codex on Linux | Routes shell jobs to six memory limits from 256 MiB to 24 GiB. An optional systemd slice caps combined usage at 38 GiB. |
| [self-match-guard](hooks/self-match-guard/) | Claude Code · Bash and PowerShell | Blocks process lookups that would kill their own shell or keep a polling loop running. Warns when the shell affects a count or test. |

## Development

Run the hook tests from the repository root.

```sh
/usr/bin/python3 -m unittest discover -s hooks/heavy-run
python3 -I hooks/self-match-guard/self_match_guard.py --self-test
```

The PR skills include offline checks such as
`python3 skills/address-pr-comments/pr_state.py --self-test`.

The [Git ignore rules](.gitignore) list the directories shipped here. Add
`!/skills/<name>/` or `!/hooks/<name>/` for each new component. Keep private
settings, runtime logs and third-party skills outside the tracked files.
