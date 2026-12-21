# Memory limits for Codex and Claude Code

This optional hook asks Codex and Claude Code to retry a shell command in
the appropriate systemd scope. Each limit includes the job's children.

| Command | Concurrent jobs per user | Memory per job | Typical use |
| --- | ---: | ---: | --- |
| Direct | No extra limit | Existing agent scope | Small probes and focused tests |
| `micro-run` | 8 | 256 MiB | Short, in-memory standard library transformations |
| `small-run` | 4 | 1 GiB | Inline loops, local JSON transformations and single-file edits |
| `medium-run` | 4 | 4 GiB | Directory scans, multiple reads, SQLite and known bounded scripts |
| `large-run` | 3 | 8 GiB | Reviewed jobs with a known working set below 8 GiB |
| `xlarge-run` | 2 | 16 GiB | Reviewed jobs that need more than 8 GiB and fit in 16 GiB |
| `2xlarge-run` | 2 | 24 GiB | Unknown inputs, models, full builds and large test suites |

The table and the GiB figures outside [Sizing](#sizing) describe the
reference host: 68.6 GiB of RAM and one 32 GiB zram device. Run
`small-run --profiles` for the values on this host.

The table shows concurrency with the shared pool enabled. Each job keeps its
own limit and zero swap. The pool measures all jobs and their children through
`memory.current`. It starts reclaiming memory at **34 GiB** and enforces
**38 GiB** across sessions. Both a second 24 GiB job and four 4 GiB jobs
are possible when their actual memory use leaves enough space.

The launcher checks the full request against the estimated working set
under the 38 GiB pool cap and host `MemAvailable` less a 4 GiB reserve.
It checks the 34 GiB threshold and each ancestor's remaining capacity at
the start charge. Once admitted, a job counts at its full limit for two seconds,
less any memory already charged to the pool. A lock without a visible
scope remains reserved in full.

The highest memory PSI `some avg10` across the host, pool and limited
ancestors determines the start charge and cache allowance.

| Memory PSI | Eligible 24 GiB start | Clean inactive file cache |
|---|---:|---:|
| Below 1% | 16 GiB | Leave the smaller of 25% and 2 GiB in cache |
| At least 1% and below 3% | 20 GiB | Count 75% |
| At least 3% and below 5% | 24 GiB | Count 50% |
| At least 5% | Pause all starts | None |

* A pending start or external reservation keeps the full 24 GiB charge.
  Other profiles keep their full charge in every band. The kernel always
  enforces the original per-job limit.
* The host already counts reclaimable pages in [MemAvailable](https://docs.kernel.org/filesystems/proc.html#meminfo).
  Never add cache to that number. For each [cgroup](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory)
  bound `inactive_file` by `file - shmem` and current usage, then subtract
  dirty and writeback bytes. Leave at least the larger of `memory.min` and
  `memory.low` out of this estimate. Slab, missing or malformed data and
  groups at or above their high limit receive no credit.
* The same cache estimate applies to idle and busy groups. Below 1% PSI,
  a group with 40 GiB of clean inactive cache can count up to 38 GiB.
  A group with 4 GiB can count up to 3 GiB. This keeps the estimate
  from growing when pressure rises across a threshold.
* The pool subtracts only its own credit from
  `memory.current` for both thresholds. Pending starts, unseen locks and
  external reservations disable this subtraction. Each ancestor uses
  its own credit against high. For max, add credit only below 1% PSI
  with at least 4 GiB of raw hard margin. Take the smallest adjusted
  margin across all boundaries.
  A parent's cache includes its children's cache. Never sum those credits.
* A reduced start requires every ancestor's hard margin plus its own
  eligible cache to cover the full 24 GiB peak. At 1% PSI or above the
  start must also fit the raw hard margin. This estimate never forces
  reclaim. Reclaim may stall and the full peak may still cause OOM.
* Retry unavailable measurements on a verified pool within the normal
  wait budget.

If several jobs grow together, the kernel may terminate a job in the pool,
including one that started earlier. Check for partial writes before retrying.

Old scopes remain in place. Their full limits count against 38 GiB until
they exit. If a running scope's limit is lowered, the launcher credits the
difference only after systemd and the kernel agree on the active scope's
hard limit, swap is disabled and current usage fits. It checks again on
each admission. The next job with the same name uses its own profile.
In `--status`, `outside` shows reserved bytes in MiB for jobs outside the
pool and pending locks, while `nominal` shows the original profile total.
During migration a child slice named `-drain.slice` can share
the remainder using a verified runtime MemoryMax. The allocator never
lowers the child limit while populated. When no external jobs remain, new
scopes go straight into the pool. If the child cannot be verified, only
jobs fitting by nominal limits are eligible. If a caller would leave a
constrained slice, or no shared pool is configured, the inherited slice
uses the prior reservation policy with two medium slots and one 2xlarge
slot. A failed user manager inventory stops the launch. A verification
error on a configured pool keeps the request pending within the wait budget.

`light-run` remains an alias for `small-run`, and `heavy-run` for
`2xlarge-run`. These pairs share the original `light-job` and `heavy-job`
scope names, locks and statistics. Each profile's first scope is unnumbered,
followed by `-2.scope`, `-3.scope` and so on up to its slot count.

## Sizing

On the first install, `install.py` reads `MemTotal` from `/proc/meminfo` and
the swap devices from `/proc/swaps`, saves them in MiB to
`~/.local/libexec/heavy-run/host-memory.json` and derives every limit from
that file. Without the file the helpers keep the reference host's values.

* Usable RAM is `MemTotal` less 2/9 of the zram swap size. zram keeps
  swapped pages compressed in RAM, and 2/9 assumes 4.5:1 compression.
  That is an average. The reference host measured 4.52x over 90 days, but
  on Dec 17 the ratio fell to 1.38x and zram held 23.68 GiB of RAM.
* Disk swap is read and saved but changes nothing, because the pool and
  every job run with `MemorySwapMax=0`.
* The pool max is 5/8 of usable RAM, rounded down to whole GiB. A host
  below a 4 GiB pool is refused. High is max less max/8, clamped to 1 to
  4 GiB. The `MemAvailable` reserve is RAM/16, clamped to 1 to 4 GiB.
* `2xlarge-run` gets 2/3 of max rounded down to whole GiB, at most 24 GiB.
  Its reduced starts are 2/3 and 5/6 of that size.
* A smaller tier exists only below the `2xlarge-run` size. A dropped tier
  keeps its wrapper as an alias of `2xlarge-run`.
* Each tier gets `sqrt(2 × max / size)` slots rounded half up, at most 4,
  or 8 for `micro-run`.

The 5/8 share, the 2/9 zram charge and the square-root slot rule are fitted
so the reference host keeps the limits it already ran with. No other host
was measured. For example, 16 GiB of RAM (`MemTotal` 16,084 MiB) without
swap gets a 9 GiB pool with an 8064 MiB high. `micro-run`, `small-run` and
`medium-run` get 8, 4 and 2 slots, and `2xlarge-run` gets two 6 GiB slots.
`large-run` and `xlarge-run` become aliases.

From `hooks/heavy-run/`, preview a plan without writing anything. `--ram`,
`--zram` and `--disk-swap` take GiB and replace the detected values. `--ram`
is `MemTotal`, which is lower than the installed size: about 15.7 for the
16 GiB host above.

```sh
/usr/bin/python3 -I install.py --plan
/usr/bin/python3 -I install.py --plan --ram 15.7 --zram 0
```

The installer never resizes by itself. It keeps a saved `host-memory.json`
and refuses a pool unit with different limits. Upgrading an install made
before `host-memory.json` existed saves the reference host's values, which
that install already runs with. `--check` prints a note to stderr when this
host would now get a different pool. To resize, first confirm that `--plan`
accepts this host. Then wait until no jobs run in the pool, stop it with
`systemctl --user stop "$(cat ~/.local/libexec/heavy-run/pool-name)"`, remove
`host-memory.json` and the pool unit under `~/.config/systemd/user/`, then
reinstall. The installer refuses while a job still runs in the pool.

## Install on a Linux host

Use a host with cgroup v2 memory controls, a working systemd user manager,
`systemd-run` with `--slice-inherit` and `--expand-environment=no`, `/usr/bin/flock`, and Python
3.10 or later at `/usr/bin/python3`. Review the scripts first. Run the following
commands from `hooks/heavy-run/` in the checkout.

```sh
/usr/bin/python3 -I install.py --pool-parent app.slice
/usr/bin/python3 -I install.py --check
```

For a host with T3's shared agents slice, select `--pool-parent app-t3code-agents.slice`
on the first install instead. This installs one user unit named
`app-t3code-agents-heavy_run.slice` under the same aggregate agent limits.
The installer remembers this choice, reloads the user manager, starts the
unit and verifies the kernel settings. The wrapper starts it on demand after
a reboot. An initial installation without the option retains reservation
mode. Reinstall with the option to enable the pool. Keep the same parent
across all clients. Drain jobs before changing the parent or downgrading.

The installer copies the same wrapper to six names, two aliases and `auto-run`
in `~/.local/bin/`. The filename selects the scope or automatic routing. The allocator, guard and
accounting helper live in `~/.local/libexec/heavy-run/`. Reinstall after reviewing updates.
It adds one Bash matcher to the user's Codex `hooks.json` and Claude
`settings.json`, respecting `CODEX_HOME` and `CLAUDE_CONFIG_DIR`. Add
`--claude-dir PATH` for each extra Claude profile and use the same options to
check or uninstall. The installer backs up replaced files privately under
`~/.local/state/heavy-run/`.

Start new sessions. In [Codex](https://developers.openai.com/codex/hooks/),
open `/hooks` and review and trust the new user PreToolUse command. In
[Claude Code](https://code.claude.com/docs/en/hooks), verify the command under
`/hooks`. The installer's check covers files and registration only.

## Behavior

Put the wrapper around the outer command once. The hook never executes input.
By default it denies a missing or undersized wrapper and gives a retry
instruction. Measured builds and tests can opt into automatic routing below.
Other requests get no decision.

```sh
"$HOME/.local/bin/micro-run" python -c 'import json; print(json.dumps([1,2]))'
"$HOME/.local/bin/small-run" python -m json.tool config.json
"$HOME/.local/bin/medium-run" python scan.py
"$HOME/.local/bin/large-run" python prepare.py
"$HOME/.local/bin/xlarge-run" python aggregate.py
"$HOME/.local/bin/2xlarge-run" uv run python batch.py
"$HOME/.local/bin/2xlarge-run" bash -o pipefail -c 'python make_data.py | python process.py'
```

The wrapper checks outstanding slot locks and running systemd scopes under
a short admission lock. It releases the admission lock before the job runs.
If admission is blocked, it releases the locks and rechecks for up to ten
seconds. Smaller requests may start during that time. Set
`HEAVY_RUN_WAIT_SECONDS` to an integer from 0 to 60 to adjust the wait.

When two 24 GiB jobs overlap, the second admission must be at least five
seconds after the first. This applies to `2xlarge-run`, `heavy-run` and
`auto-run` when it selects that profile. A finished job leaves no cooldown.
The delay uses the existing wait budget. Capacity and pressure checks still
take priority at each retry. `--status` shows the effective interval.
To tune it, put an integer from 2 to 5 in the owner-only regular file
`~/.config/heavy-run/2xlarge-start-seconds` (mode 0600). Missing or invalid
settings use five seconds. Changes apply to new requests only.

On timeout the wrapper prints the reason and exits with status 75.
Keep local validation pending until it can run locally. Never skip a
check or move the work to another host to get around admission.
A child program can also return 75, so
check the diagnostic before retrying. If the sandbox denies user bus access, request
approval for the wrapped command. Check for partial writes after OOM before
retrying. Reduce parallelism or batch size where possible. A failed job is
never replayed automatically. Keep the wrapper around the entire pipeline,
using the larger scope when any stage needs it. Avoid nesting wrappers.

The hook recognizes common Python scripts, unbounded inline code, model runners,
builds and full test runs. Version and small metadata probes and focused tests
usually pass. Unknown Python scripts are treated as jobs. Detection uses shell
syntax and command names. It cannot estimate real memory use, expand aliases,
inspect arbitrary scripts or cover every shell construct. Commands outside the
agents' Bash tool are outside its scope.

## Registered Python services

For a reviewed service with a stable working set, add a `commands` array
beside `projects` in the private `~/.config/heavy-run/jobs.json`. A service
uses a fixed profile and does not train the build and test history.

```json
{
  "cwd": "/home/user/project/review",
  "executable": "/home/user/project/.venv/bin/python",
  "argv": ["-Bu", "server.py"],
  "runner": "small-run",
  "replace_wrapper": "medium-run",
  "sha256": {"server.py": "<sha256 of the reviewed file>"},
  "requires": []
}
```

Use the canonical directory and interpreter path, including the virtual
environment name. Each set of interpreter flags needs its own rule.
The script must be the last argument and its hash must match. A different
script, path or argument list returns to the usual `auto-run` policy.
Use an explicit path to Python. Both hooks can rewrite a simple foreground
launch. For background jobs write `nohup auto-run ../.venv/bin/python -Bu server.py >server.log 2>&1 &`.
The optional `replace_wrapper` field migrates an existing `medium-run` launch
only on an exact match. Other explicit wrappers retain their normal limits.

## Automatic profiles for measured builds and tests

Use `auto-run` from a checkout root. It looks up the actual directory and
argument list at launch. It reserves the same slots and memory budget as
an explicit wrapper. Unmatched jobs use `2xlarge-run`. Preview the decision
without reserving a slot or running the command with `--resolve`.

```sh
auto-run --resolve pnpm --filter @example/ui test --maxWorkers=2
auto-run --explain pnpm --filter @example/ui test --maxWorkers=2
auto-run pnpm --filter @example/ui test --maxWorkers=2
```

Store measurements privately in `~/.config/heavy-run/jobs.json`. The file
must be owned by the user and have no group or other write bits. The
installer leaves it alone. Replace the example digest with the output of
`sha256sum` for the measured manifest. Include lockfiles, workspace configuration
and relevant package manifests in `sha256`. Use `requires` for additional
nonempty files that must exist, such as generated sources.

```json
{
  "version": 1,
  "projects": [{
    "root": "/home/user/projects/example",
    "learn": {
      "pnpm": ["package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "packages/*/package.json"]
    },
    "jobs": [{
      "argv": ["pnpm", "--filter", "@example/ui", "test", "--maxWorkers=2"],
      "runner": "medium-run",
      "sha256": {"packages/ui/package.json": "<sha256>"},
      "requires": []
    }]
  }]
}
```

Use canonical absolute Git roots. Linked worktrees qualify when their Git
metadata points back to the same root and the manifests match. Each job
must pin at least one file. The policy is limited to 256 KiB, each job to
16 local regular files of up to 2 MiB each. A changed digest invalidates
the baseline. Missing prerequisites prevent a match. Choose `medium-run`,
`large-run` or `xlarge-run` with
room for child processes and cache. Recheck peaks as code and tools change.
Only configured files are checked. Source changes, the environment and
the installed dependencies can still affect memory use.

For a single matching pnpm, Cargo or Python job the hook adds `auto-run`
before the command. A literal `cd /absolute/path &&` may precede it. Quote
marks around literal arguments are fine. A measured `python -m pytest`
also accepts the checkout's executable `.venv/bin/python`. Worker counts
and other arguments are preserved. Extra flags have separate histories.
Redirection, pipelines and other compound commands receive ordinary checks. Explicit wrappers
at or above the measured size stay in place.

[Codex](https://developers.openai.com/codex/hooks/) requires an `allow`
decision with the changed input for a PreToolUse rewrite. The hook leaves
sandbox settings and approval requests alone.
[Claude Code](https://code.claude.com/docs/en/hooks#pretooluse-decision-control)
receives the changed input without an approval decision. Command-based
permission rules can see the wrapper as the executable. In Claude auto
mode or when client metadata is ambiguous, the hook requires a wrapped
retry. Use `auto-run` on the first call to avoid a retry.

### Learn from local runs

The optional `learn` object enables recording per checkout family. Use
`pnpm` for build and test scripts, `cargo` for Cargo build and test, and
`pytest` for pytest, including `python -m pytest`, `uv run pytest`,
`uv run -m pytest` and the checkout's executable `.venv/bin/pytest` or
`.venv/bin/python -m pytest`. Both relative and absolute venv paths work.
Enable `unittest` separately for Python's `-m unittest discover`. Single
test names stay direct. Quote a discovery pattern like `-p 'test_*.py'`
or `-p 'test*.py'` so the shell passes the literal pattern. For example,
a standard-library suite can use `"learn": {"unittest": ["suite/test_main.py"]}`.
Use an empty `jobs` array to start without any manually measured baselines.
Each family lists its manifests and lockfiles relative to the root. For
Cargo include `Cargo.toml`, `Cargo.lock` and any member manifests. For
pytest include `pyproject.toml` and the dependency lockfile. The single
directory wildcard in `packages/*/package.json` scans one level. Inputs
are bounded to 32 patterns, 128 entries per directory, 128 files, 2 MiB
per file and 8 MiB total. Keep these on local storage.

The history key hashes the verified repository root, exact arguments,
manifest contents and selected environment settings affecting workers or
runtime memory. Linked worktrees can share matching measurements. Changing
the command or fingerprint starts a new sample series. A matching manual
profile remains the starting size and minimum. Ordinary source changes,
cache state and untracked inputs may still change actual memory use.

* New jobs in a registered learning family start at 8 GiB. Use 4 GiB for a
  single named pnpm package build, its tests with one worker or `--runInBand`,
  a single Cargo package with `-j 1` or `-j 2`, and plain pytest with optional
  verbosity or fail-fast flags and no worker or addopts environment overrides.
  Extra options generally start at 8 GiB. An exact command with changed
  manifests keeps any larger configured starting size. Available slots never
  lower the selected limit. Unregistered jobs still default to 24 GiB.
* Three successful measurements allow a smaller profile. Use the highest
  successful peak from the last 30 days, reserving 25 percent headroom
  where possible. Peaks up to 3, 6 and 12 GiB select 4, 8 and 16 GiB
  respectively. Larger peaks select 24 GiB. Growth takes effect immediately.
* An ordinary test or build failure is recorded without changing the
  recommendation. It contributes no peak and preserves previous successes.
  Cancelled or otherwise incomplete observations with a final record are
  also neutral. A cgroup limit hit or OOM raises the next recommendation
  one tier above the affected limit, capped at 24 GiB. Three subsequent
  successes clear that increase. The launcher never retries a command.
* `auto-run`, `2xlarge-run` and explicit wrappers from 4 GiB upward record
  eligible jobs.
  Manually selected profiles keep their limits. The observer runs inside
  the scope, starts the command once and reads `memory.peak` and
  `memory.events` after it exits. A surviving subprocess makes the sample
  incomplete. If the observer disappears without a final record, a whole-scope
  OOM is possible. Apply the same one-tier increase and report `observer_lost`
  when it determines the limit. Live peers are ignored.
* `--explain` reports the recommendation, its reason, the initial profile,
  sample counts, highest successful peak in bytes and last outcome. The
  `successes_since_pressure` count tracks progress toward downsizing even
  when an ordinary failure interrupts `consecutive_successes`. When learning is
  off, `reason` distinguishes an unsupported command, unregistered checkout,
  disabled family, fixed service, missing executable, invalid inputs and
  policy or history errors. No job runs.
* `auto-run --history` reports the last 30 days of recorded outcomes across
  jobs. A missing database is normal before the first eligible launch.
  Unfinished rows include active observers. An unavailable database reports
  an error instead of zero samples. Write failures emit a warning without
  changing the child exit status. `--stats` remains a separate systemd
  journal summary covering all profiles.
* In each session audit window, `admissions.learning_admitted` and
  `admissions.learning_denied` group launcher decisions by eligibility.
  Earlier events are marked `unknown`. Compare admitted `eligible` jobs with
  `learning.runs` by start time. Admission precedes systemd startup and the
  observer's first write, so these counts can differ across a time boundary.

The private SQLite file `~/.local/state/heavy-run/usage.sqlite3` stores
only a digest, profile, timestamps, peak, exit status and outcome. Pending
rows include the observer's process and scope identity. When a sandbox
hides host PIDs, the same shared scope can still identify a running peer.
Reusing a slot name does not count as the same scope. No command text, paths,
environment values or output are stored in this database. New runs prune
records older than 30 days and keep at most 10,000 rows. Remove `learn`
from a project to disable its recording and use its manual profiles only.

## Small inline Python tasks

Prefer Codex `apply_patch` or Claude `Edit` for routine edits. For `python -c`
and Python here-docs, the hook parses a limited subset of Python without
running it. A quoted here-doc delimiter keeps dollar signs and backticks in
replacement strings literal.

- Common path, file metadata and version checks can run directly.
  A direct import of `find_spec` from `importlib.util` qualifies when followed
  only by print calls showing the lookup for literal top-level module names.
  A dotted name can import its parent and does not qualify for this exception.
- A single `read(n)` or `readline(n)` can sample up to 4,096 characters in
  text mode or 4,096 bytes in binary mode. The count must be a known integer.
  A slice after an unrestricted read requires a verified small file.
- Simple JSON key lookups, length checks, text previews, literal replacements
  and bounded slice edits can read a local regular file once. Edits must write
  it back to the same path once. The file must be at most 256 KiB.
  Each replacement's worst-case result must fit in 4,194,304 characters,
  assuming the largest permitted input. The parser accepts at most 8,192
  source characters and 48 top-level statements for these exceptions.

The edit requires an absolute working directory from the hook event and a
fixed path. The hook checks mount types and file metadata without reading
the file. It skips the exception for symlinks, parent traversal, unknown
mounts, special files and ambiguous directory changes. A leading
`cd /absolute/path &&` can establish the directory for the next command.
Later commands in the request still get checked. A file may change between
the check and execution. Only jobs inside the scope get the memory limit.

Other short in-memory operations up to 4,096 source characters can use
`micro-run`. Ordinary loops, single-file operations and longer inline Python
up to 32,768 characters normally use `small-run`. Standard library directory
scans, repeated file reads, archive work and SQLite queries typically use
`medium-run`. Use `2xlarge-run` for large or unknown inputs, unbounded standard
input, dynamic execution, data libraries and model loading. Python script
files default to `2xlarge-run`. For a reviewed Python file with a known
working set, explicitly invoke `medium-run`, `large-run` or `xlarge-run`
followed by `python script.py`. The hook cannot inspect its contents.
Review new scripts before choosing the profile. Check input sizes after
decompression, record counts, simultaneous copies, allocation bounds
and child processes. Choose the profile yourself without asking for a
memory exception when that review establishes the bound. A previous
one-off exception is unnecessary for work covered by this rule. Do not
lower a limit merely because a larger job would have to wait.
Keep headroom for child processes and file cache. Use the largest profile
when uncertain. Use `auto-run` for standalone builds and suites. It defaults
to `2xlarge-run` outside the registered projects and job families.
The hook checks smaller wrappers for recognizable larger tasks.
For inline arithmetic up to 4,096 characters, the hook recognizes
`2**20` and `2**30` as MiB and GiB conversion factors when used only
as divisors. The calculation still requires its normal memory profile.
Using the same power for an allocation keeps the 24 GiB requirement.
A single Python `print` of literal integer products and ratios can use
`micro-run` within 1,024 source characters. Each operand must be an integer
literal from 0 through 999,999. Only multiplication and true division qualify.
Sequence repetition, variables, additional calls and loops keep their usual checks.
Short scalar loops using only Python's `math` module can use `small-run`
for squares of supported math results, `2**0.5` and base-ten powers with
a true division as the exponent. This check accepts at most 1,024 source
characters and a product of at most 64 literal sequence lengths. Dynamic
inputs, general integer powers and sequence repetition keep the larger tier.
The model chooses the wrapper up front. The hook can request a corrected
command if it misses one.

## Inspect resource usage

```sh
"$HOME/.local/bin/small-run" --profiles
"$HOME/.local/bin/small-run" --status
"$HOME/.local/bin/small-run" --stats
"$HOME/.local/bin/2xlarge-run" --stats --since "30 days ago"
```

Every wrapper lists the same profiles with `--profiles`. Use `--status` to
check the shared slice, current and pending memory, external reservations
and usage, host and ancestor headroom, PSI and busy units. The output
identifies fallback mode when necessary and shows pool high and OOM kill
counters when available. The private user runtime directory holds
`heavy-run/admissions.jsonl` with the time, profile, admission result,
total admission time (`wait_ms`), retry count, time spent sleeping between
checks (`sleep_ms`), first blocking reason and slice or refusal reason.
For 24 GiB jobs, `spacing_sleep_ms` is the part of `sleep_ms` spent waiting
solely for start spacing. The audit's `by_profile.2xlarge.spacing.seconds`
counts requests by configured interval. It excludes older entries without
these fields. `admitted_after_wait` and `denied_after_wait` count outcomes
after a spacing delay. Only `reasons.spacing` counts final spacing refusals.
For sampled requests, `memory` records the final pool snapshot in bytes,
PSI, raw ancestor margins, host room after the reserve and effective cache
credit. `start_bytes` gives the charge. For admissions, `prior_block`
rechecks that same snapshot at full charge without credit. The audit's
`memory.n` counts measured requests, `reduced_starts` counts 24 GiB grants
charged at 16 or 20 GiB, and `admitted_over_prior_gate` counts grants
by the blocking reason at full charge without cache credit.
`memory.moderate_psi` includes `psi-tiers-v1`, `cache-aware-v2` and `cache-tiers-v3` samples with PSI at
least 1% and below 3%. It counts requests, denials, 20 GiB starts and
grants that would have been blocked at that moment at full charge without credit.
These are subsets of the totals. A later retry could also have succeeded
under the old policy. Older entries may lack these measurements.
For `cache-aware-v2` and `cache-tiers-v3`, `--status` separates the raw ancestor margins,
`high_credit`, `max_credit` and `pool_credit` in MiB. The audit's
`memory.cache_aware` counts grants where the full request exceeded a
raw ancestor max margin and grants requiring the pool cache discount.
These categories can overlap. The effective headroom is an estimate.
Checking status neither submits nor queues a job.
The log resets at 4 MiB and
omits command arguments. An admission precedes command execution and
does not imply a successful launch. The `--stats` report
keeps the original unit keys and identifies the canonical command in each
`profile` field. It summarizes all slots by tier from the current user's systemd
journal. The default window is seven days. The helper requests only unit
names, invocation identifiers, results and peak memory, emits aggregate
counts and bytes, and writes no log files. Some invocations have no peak
record, especially short ones. A null peak means no samples. The OOM count
includes only explicit `oom-kill` results in available records. Missing
records and window boundaries can affect both counts.

## Local session audit

From the repository root, use timezone-aware ISO 8601 boundaries.

```sh
"$HOME/.local/bin/medium-run" /usr/bin/python3 -I hooks/heavy-run/audit_sessions.py \
  --since 2026-12-18T15:00:00Z --split 2026-12-18T18:00:00Z --until 2026-12-18T21:00:00Z
```

The read-only report groups completed shell outcomes by end time in
half-open intervals. It reads the T3 projection, Claude and Codex JSONL
sessions, and available copies under `/mnt/audit/claude`. Native tool IDs
deduplicate mirrors, with T3 taking precedence. Records without matching
IDs can appear separately. Provider hook blocks and launcher decisions
measure different stages. Keep them separate from command failures.
For denials with session and tool metadata, the hook also writes a private
1 MiB runtime log, `guard-blocks.jsonl`. Its fields are the time, policy
version, required tier, literal leading wrapper tier and whether the
registered job lookup matched. No command text, paths or identifiers are
recorded. Versions 1 through 7 use the six tiers in ascending order from 1 to 6.
Version 2 recognizes the binary unit divisors described above.
Version 3 also treats `-IB` and `-BI` like `-I -B` when a medium, large or
xlarge wrapper directly launches a reviewed Python script.
Version 4 recognizes the bounded scalar math loops described above.
Version 5 recognizes the single print of literal products and ratios described above.
For a single medium, large or xlarge wrapper asked to retry at 24 GiB, it also
records whether the wrapper directly invoked a shell. This boolean distinguishes
shell pipelines from direct invocations without storing arguments.
Version 6 also recognizes the direct import of `find_spec` described above.
Version 7 accepts a top-level assignment of a fixed `re.compile` pattern
after a plain `import re` and simple SQLite setup at the 4 GiB tier.
The pattern must be a string literal of at most 512 characters without
an opening brace. The only optional flag is `re.I` or `re.IGNORECASE`.
Other calls and imports still receive their usual checks.
The audit counts Python assertions quoting a retry message as ordinary failures.
Zero means no recognized leading wrapper. Mixed commands use -1.
The audit groups these as `guard_diagnostics`. They may overlap with
both shell and provider records. A missing log or a period with no
diagnostic rows has unknown coverage. A registry match alone says
nothing about measured peak usage or the outcome of a subsequent retry.
The one-second threshold includes inspection time. Use `exact_n` for the
coverage of retry and sleep metrics. Check the runtime log's first
timestamp, source coverage and error counters before comparing windows.
The current pool snapshot is sampled at report time. Session contents
remain local. The report prints aggregates and never executes logged commands.

## Test or remove

Run the test suite from the repository root.

```sh
/usr/bin/python3 -m unittest discover -s hooks/heavy-run -v
```

To remove the hook, run this separate command from the repository root.
Include the same extra `--claude-dir` options you used during installation.

```sh
/usr/bin/python3 -I hooks/heavy-run/install.py --uninstall
```

Uninstall removes only the hook registrations. The wrappers, helpers and
private backups remain available.
