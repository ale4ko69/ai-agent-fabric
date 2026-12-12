# AI Agent Fabric repository instructions

Read `docs/architecture.md` and `docs/project-profile.md` before changing the
runtime. Keep this repository free of client, employer, machine, credential, path,
or infrastructure-specific details.

The core must be portable. Use Bash for ordinary system, file, process, and Git work;
use Python for memory, structured data, installation, validation, and integrations.
Bash must be detected before use. Do not add PowerShell workflow dependencies. Detect
both the execution environment and repository-local agent client before selecting a
command or adapter. Target-project facts
belong only in that target's `.agent-fabric/profile.json` and its selected
client-specific project context.

The Fabric itself is installed globally only through its versioned installer and only
after an explicit preview. Do not manually replace user-owned client instruction files:
use the Fabric-managed block lifecycle so uninstall removes only Fabric's own block.
Projects remain local bindings with local memory, tasks, and profiles. Run the test
suite only during an explicitly requested validation phase.

For each task, define and record a concrete goal and completion criteria before
execution. When the client provides a goal facility, create the active goal in the
chat responsible for the task, and track it until the completion criteria are met.
Continue working toward that goal until it is completed; do not stop at a partial
result merely because a milestone was reached. Preserve the established workflow,
approval and validation boundaries, and report any genuine blocker or required
owner action with the current progress and next step.

The owner authorizes creating a separate, visible project chat for a Fabric task
without asking again. Use a supported client tool and its actual chat identity;
never invent an identity or substitute a native subagent for the Socrates chat.
Preserve task-specific approval gates and report unavailable client capabilities.
Do not ask the owner again for actions already authorized in the current session;
authorization to create a chat does not itself approve a reviewed task plan.
Root must require Socrates to report significant progress, questions, blockers,
required owner decisions and completion, including the reason and next action.
Socrates should return those updates to Root through an authorized, supported
channel when available; otherwise it must post them visibly in its own chat.
Root follows the actual chat state and relays necessary decisions to the owner;
neither a silent stop nor an unverified handoff counts as completion.

Start each task branch from local `main` after synchronizing it with GitHub
using a fast-forward-only update. Create a separate issue for each task. Work on
one task and one working branch at a time; do not create parallel task branches.
Finish its pull request, merge, local `main` synchronization and branch cleanup
before starting the next task branch. Publish each working branch
under the same name on GitHub with upstream tracking. Deliver reviewed changes
through a pull request to `main`. After merging, synchronize local `main`,
verify the worktree is clean, and remove merged local task branches. Ask the
owner before using additional publication branches for a staged migration.

Name GitHub releases `AI Agent Fabric <version>`; keep the version tag separate.
