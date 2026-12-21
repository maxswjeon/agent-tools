# self-match-guard

This Claude Code `PreToolUse` hook checks Bash and PowerShell commands for
process lookups that match the shell running the command. It uses Python 3.8+
and the standard library.

For example, the shell's command line can contain the text `worker.py` from
`pkill -f worker.py` itself. That pattern can select the shell along with
the intended worker. The hook parses the command without executing it.

## Check a command

Run these offline checks from the repository root. The quoted command is
input to the analyzer.

```sh
python3 -I hooks/self-match-guard/self_match_guard.py --self-test
python3 -I hooks/self-match-guard/self_match_guard.py --check 'pkill -f worker.py'
```

The second command prints a denial. The hook also checks nested shells,
remote commands and pipelines such as `ps | grep ... | xargs kill`. It
accounts for filters that exclude the shell from the results.

* **Deny** when the selected processes include the shell and the command
  would kill it, or when a `while` or `until` loop would keep polling itself.
* **Warn** when a match could distort a count, exit status or captured result.
* **Allow** when the check finds no risk or cannot interpret the input.
  The parser is best effort. Review the selected processes before acting.

## Register in Claude Code

The example uses the [default clone location](../../README.md#install-skills)
on Linux or macOS. If your checkout is elsewhere, change the script path.
On Windows, use your Python launcher and the full path to the script.

In `~/.claude/settings.json` or `$CLAUDE_CONFIG_DIR/settings.json`, add the
matcher below to `hooks.PreToolUse`. Keep existing entries, including
[heavy-run](../heavy-run/) if installed. If you used an earlier version of
this hook, update the path in its existing entry.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|PowerShell",
        "hooks": [
          {
            "type": "command",
            "command": "python3 -I \"$HOME/.local/share/agent-tools/hooks/self-match-guard/self_match_guard.py\"",
            "timeout": 10
          }
        ]
      }
    ]
  }
}
```

Start a new Claude Code session and check the registration in `/hooks`.
To remove the hook, delete only its entry from `hooks.PreToolUse`.
