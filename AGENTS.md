# AGENTS.md

This project's own rules are in [CLAUDE.md](CLAUDE.md). Claude Code loads it automatically; any other agent (Codex, Antigravity) must read it in full before working here.

<!-- BEGIN agents-scratch global rules pointer (source: Epopeya123/agents-scratch instructions/repo-pointer.md; change it there, then in every repo listed in its AGENT-INDEX.md) -->
## The owner's global rules (every agent, including cloud sessions)

Nacho keeps [global rules](https://github.com/Epopeya123/agents-scratch/blob/main/instructions/global.md)
and the [shared skill index](https://github.com/Epopeya123/agents-scratch/blob/main/AGENT-INDEX.md) in
`Epopeya123/agents-scratch`. Cloud sessions should read the rules through connected GitHub.
If you can't, follow at least these:

1. Lead with the answer and be brief; gloss a technical term in one plain line. He is a domain expert, not a software
   engineer.
2. Decide technical trade-offs and do the work yourself; ask him only real business decisions, in one clear line.
3. Every change on its own feature branch (`fix/`, `feat/`, `cleanup/`, `chore/`), in its own git worktree where you
   can; never commit straight to `main`/`master`; push every commit; land it with a `--no-ff` merge, then delete the
   merged branch.
4. Never delete a branch with unmerged pushed commits, or otherwise discard pushed work, unless he says so.
5. Edit shared skills in a worktree of the repository named in the index. Keep GitHub authoritative.
   Follow [STORAGE.md](https://github.com/Epopeya123/agents-scratch/blob/main/STORAGE.md#saving-a-skill-change)
   for private recovery copies. With Drive alone, start at `Agents Scratch/STORAGE.md`.
<!-- END agents-scratch global rules pointer -->
