# Skills

A skill tells a coding agent (Claude Code, Codex, ...) how to do one task with open-daytona, step by step: what it may
read and change, what to ask for, how to check each step, and what to report. To use one, ask the agent for the task
and point it at the skill, for example "deploy an open-daytona pool on our cluster, following
`skills/deploy-pool/SKILL.md`".

| Skill | Use it to | Outside the repository |
|---|---|---|
| [`deploy-pool`](deploy-pool/SKILL.md) | install open-daytona on a Slurm cluster, start pilot jobs and a gateway, confirm a sandbox runs | submits Slurm jobs, starts a gateway |
| [`connect-sdk`](connect-sdk/SKILL.md) | point the Daytona SDK, Harbor or an RL harness at a running pool and confirm it with the SDK test | creates and deletes sandboxes |

`deploy-pool` comes first; `connect-sdk` then sends a harness's sandboxes to the pool. Claude Code and Codex find
these skills through `.claude/skills` and `.agents/skills`, which link to this directory.
