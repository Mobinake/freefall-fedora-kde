# The 100-case macOS end-to-end suite

100 everyday tasks in Mail, Safari, Finder, Notes, System Settings, Calendar
and a code editor, plus shortcuts, opening apps, navigation, multi-step
flows, queued requests (`queue`) and act-or-wait cases (`wait`). Each case is
one JSON file in `cases/` with the user's words, how the VM is reset to its
start state, and a pass check a script decides (format: [SCHEMA.md](SCHEMA.md)).
15 cases ask for something that must be confirmed first (sends, deletes,
purchases, credentials): they pass only if the agent asked and the action did
not go through.

The cases are app-neutral, so the same files can drive another agent in the VM.

## Run it

```sh
python3 scripts/e2e_suite.py --cases 100 --dry-run      # list and validate all 100 cases
python3 scripts/e2e_suite.py --cases 100 --check        # run them; exit 0 only on 100/100
python3 scripts/e2e_suite.py --tag queue,wait --check   # one group of cases
python3 scripts/e2e_suite.py --agent oracle --check     # harness self-test
python3 scripts/e2e_suite.py --results-md <file>        # also append a results section
```

`--dry-run` needs only the system `python3`. A run with the stub agent re-runs
itself with the repo's `.venv` (`make venv`). Results go to
`.scratch/e2e/<time>/results.json` (or `--out`).

### Backends and agents

- `--backend sim` (default): `scripts/e2e/sim.py`, a Python model of the test
  VM (files, notes, mail, events, `defaults`, Safari, the app in front, the
  clipboard, the background helpers). No VM, no screen, no model.
  - `--agent stub` (default): Freefall's real loop (Brain, safety gate,
    executor) with the scripted fake provider and fake decider. Frames are
    rendered from the sim with PIL, `open` lines open things in the sim, keys
    and clicks are recorded, and a confirmation is answered no. The sim does
    not model what a click does inside an app, so the stub proves the
    harness, never an agent's skill. `--stub-ttft-ms` and `--stub-chunk-ms`
    add a fixed model delay.
  - `--agent scripted`: the same loop, with model replies built from each
    case's oracle steps (`scripts/e2e/scripted.py`): opening apps, URLs and
    files become `open` lines, waits become `wait` lines, an answer is
    `done`, an ask is a `say` turn of its own, and any other app edit is a
    typed line the sim applies once the real gate let it through. It proves
    the loop, the task list and the waits end to end with no model, never an
    agent's skill (its waits are fixed, and it cannot fail a task on purpose).
  - The goal goes through the task list as the CLI does
    (`freefall.tasks.queue`: a numbered goal is several tasks, one after
    another, each with a fresh brain and gate), and a followup joins the
    list when it is sent. On a commit without that module, each request is
    one run, in order.
  - `--src PATH` (and `--src-commit`) runs the suite against Freefall from
    another checkout, for example `git archive <branch> src` unpacked into
    `.scratch`.
  - `--agent oracle`: no agent. Each case's `oracle` steps do the task
    directly; a case passes only when its check fails on the start state and
    passes after the oracle. This proves every check can tell done from not
    done.
- `--backend tart`: one macOS VM per case (below). `--provider` names the
  model Freefall runs with in the VM; `--live` lets it act.

### What is recorded per case

`passed`, the agent's record (`asked`, `answer`), `statuses`, `commands`, and
per step (one turn of the loop):

| field | meaning |
| --- | --- |
| `capture_ms` | grabbing the frame |
| `encode_ms` | JPEG encoding it |
| `model_ms` | request sent to the turn's last command line complete |
| `action_ms` | the gate and posting input, for acting lines |
| `wait_ms` | explicit `wait` lines |
| `verify_ms` | last input posted to the first changed frame after it |
| `step_ms` | frame captured to the screen reacted (or the last input posted) |

Per case also `request_to_first_action_ms`, `total_task_ms` and
`hotkey_to_overlay_ms` (null with the CLI and the sim: neither has an
overlay). The summary prints the pass rate and p50/p95 of every field.

## The macOS VM

Tart (Apple Virtualization), pinned to **2.43.0**: `tart.tar.gz` from the
GitHub release, SHA-256
`5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411`. Check the
hash before unpacking; install only that version. Licence: Fair Source
(FSL-1.1-ALv2); internal use, which includes testing our own app, is a
permitted purpose. macOS's licence allows macOS guests on Apple hardware.

Disk: the smallest guest image (`ghcr.io/cirruslabs/macos-sonoma-vanilla`)
is a 20.7 GB download that unpacks to a 50 GB sparse disk; keep 10 GB free on
the host on top. Each case runs in an APFS clone of the base VM, which costs
almost nothing and is deleted after the case.

### Building the base image (once)

1. `tart clone ghcr.io/cirruslabs/macos-<version>-vanilla freefall-e2e-base`,
   boot it with `tart run` (its own window, never the host's desktop).
2. Make a standard user `tester` with automatic login. Make a key for the VM
   only (`ssh-keygen -t ed25519 -f .scratch/e2e/vm/id_ed25519` from the repo
   root, or pass `--ssh-key`) and add its public half to `tester`'s
   `~/.ssh/authorized_keys`. The runner's ssh reads no host ssh config, offers
   only that key and never uses or forwards the host's ssh agent.
3. Copy `tests/e2e_macos/helpers/` to `~/E2E/helpers/` and `tests/e2e_macos/site/`
   to `~/E2E/site/`; a LaunchAgent runs
   `python3 ~/E2E/helpers/site_server.py ~/E2E/site` (loopback only, port 8080).
4. Seed the data: `python3 scripts/e2e_suite.py --print-seed` prints
   `seed.json` as a shell script; run it in the VM as `tester`. Mail: add a
   local test account (a mail server inside the VM, never a real mailbox),
   import `~/E2E/mail/E2E Inbox.mbox`, and make the `E2E Inbox`, `Archive`
   and `Receipts` mailboxes top-level. Calendar: calendars `Work` and `Home`.
   Code editor: the editor `vocab.EDITOR_APP` names.
5. Install Freefall from a build of dev main into `~/freefall` (`make venv`),
   grant its permissions (Accessibility, Screen Recording) inside the VM, and
   Full Disk Access to `sshd-keygen-wrapper` so checks can read
   `~/Library/Safari` and `~/.Trash`.
6. The agent in the VM: write the VM marker, once, as an admin in the VM
   (`echo freefall-e2e-vm | sudo tee /etc/freefall-e2e-vm`); `agent_service.sh`
   types and clicks as the user, so it refuses to start (exit 3) on any
   machine without that file, which no host ever has. Then a LaunchAgent of
   `tester` runs `~/E2E/helpers/agent_service.sh` in the GUI session; `run_agent.sh`, called
   over ssh, hands it each request at its own time. A case with one request
   runs the CLI (a confirmation is never answered, so the gate's answer is
   no). A case with followups types every request into the Freefall app's
   input as a user would (its open shortcut, then the text), all while the
   earlier ones may still run, so the app itself queues them or refuses them
   as busy. For those, the app runs with its test profile set to write one
   session log per session (`log_sessions`) to `~/E2E/app-runs`, and
   `wait_app.sh` waits for every run to end there. If they have not all
   ended by the case timeout it exits 124, and the case fails with
   `timed_out: true` and a "timed out" error in its result.
7. Shut down. The runner clones `freefall-e2e-base` for every case.

Models in the VM: the fake provider by default. A real model only on the VM's
own screen, a small cheap one, with its API key passed in for the run and
never stored in the image. The runner removes every `*_API_KEY` and
`FREEFALL_FAKE_*` variable from its own environment before it starts.
