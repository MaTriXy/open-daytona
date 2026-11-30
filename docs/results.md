# Results

Each run replayed the same 1,536 recorded terminal-agent RL episodes (64 tasks, 24 episodes each): no model and no
GPU, each episode creating a sandbox, running its recorded commands at their recorded times, grading the end state
and deleting the sandbox. Create time is measured at the client, from the create request to a sandbox ready for
commands. The
admission run and the Daytona run were driven from the same client machine, so Daytona's times include the network
path from that machine to its hosted service.

| | open-daytona, all at once | open-daytona, with CPU admission | Daytona (hosted) |
|---|---|---|---|
| admission | none: all 1,536 at once | at most 323 running, the rest queued in FIFO order | none |
| CPU | 294 cores in all, about 0.19 core per sandbox | 259 sandbox cores, 0.8 core per sandbox | as each task requests (1 core for most, 4 for 96 of 1,536) |
| sandbox ready after create, median | 4.0 s | (time in the queue dominates) | 32.1 s |
| command round trip, median | 0.14 s | 0.070 s (172,533 commands) | 0.156 s (171,731 commands) |

The first run, before admission control, gave each sandbox about 0.19 core: timing-sensitive tests failed and RL
rewards drifted from Daytona at that density, and matched Daytona at about 0.8 core per sandbox, now the admission
default. In both open-daytona runs no episode ended on an infrastructure error, that is, a failure outside the agent's own
actions, such as a create, command or file upload that did not complete.

Three more checks cover fidelity:

- `tests/daytona_sdk_test.py` drives the unmodified SDK through every call
  [docs/daytona-compat.md](daytona-compat.md) lists as tested: 21 of 21 checks pass with `daytona` 0.234.0 and
  20 of 20 with 2.3.0.
- On 104 terminal-agent tasks (Terminal-Bench 2.1's 89 and 15 RL training tasks), 99
  reference solutions passed in the pool's acceptance run, and the 5 that failed (build-cython-ext,
  mcmc-sampling-stan, protein-assembly, qemu-alpine-ssh, qemu-startup) also fail on Daytona. With the per-sandbox
  memory limit on, as it is by default, 97 passed; fork-heavy tasks take more memory under gVisor ([known gaps](known-gaps.md#memory-limit-is-polled)).
- Upstream gVisor raises no SIGINT for C-c once a typed line sits unread on a terminal,
  which strands an agent that types ahead and then interrupts a hung program. The fix is proposed upstream as
  [gvisor/gvisor#18062](https://github.com/gvisor/gvisor/pull/18062), and the runsc that `install_runsc.sh` installs
  on x86_64 carries it.
