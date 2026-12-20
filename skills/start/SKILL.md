---
name: agent-fabric-start
description: Create a new AI Agent Fabric task package after task intake identifies a title and work class. Use after the work router selects new-task intake.
---

# Start a task

Use the canonical global Fabric launcher declared by the installed global bootstrap
to preview the exact package first:

```bash
<fabric-launcher> start <project-root> --request-client <actual-client> --title "<title>" --type <planned|small-bug> --json
```

Use the verified request client (Codex or Copilot); add `--client <bound-client>`
only for an explicit owner override. Do not infer the request client from the
project binding. Report the returned task id, local package path, work class and
selected client. Create it only after
the user explicitly confirms that preview:

```bash
<fabric-launcher> start <project-root> --request-client <actual-client> --title "<title>" --type <planned|small-bug> --apply --json
```

`--apply` creates the package and returns a `socrates_chat_request`; it does **not**
claim that Socrates is running. Root must use the same client selection as in the
reviewed preview and create a separate real chat in that client with the returned
`chat_title`, pass it the task id and the created chat thread id, and leave task
implementation to that chat. Root remains responsible for observing it.
Only that chat may run the returned `socrates_activation` command and become Socrates.

Use only a supported host capability or report the required operator action. The initial prompt
must identify the role as Socrates, task id, and the rule that it must not begin task
work before receiving its activation packet. After creation, use the returned thread id
in the `socrates_activation` packet and deliver that packet to the new chat. Do not
create role-labelled specialist chats from Root. Socrates creates specialists only from
inside its own task chat.

Do not introduce Root as Socrates. The separate Socrates chat owns all task planning,
delegation, implementation decisions, durable memory, Guard failures and Harness signals.
Root is the owner's point of contact and follows the bounded observation protocol in
the pinned release's `docs/workflow.md#root-observation-and-communication`.

If `start`, separate-chat creation, or activation-packet delivery fails, report the
failure and use the explicit Fabric recovery path when applicable. Root must not
implement the requested task and continues observing other delegated tasks.

Choose `planned` for a feature, an understood bug requiring investigation, or a
feature rework. It creates the spec, research, plan, Kepler verdict, and human
approval artifacts. Choose `small-bug` only for a bounded known correction; it uses
tasks and evidence without spec or plan.

Do not add external tracking, branch rules, commands, integrations, or secrets unless
the bound project's own profile declares and authorizes them.
