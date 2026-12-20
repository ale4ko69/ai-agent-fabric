---
name: agent-fabric-restore
description: Restore one AI Agent Fabric task from durable local state without restarting completed work. Use after the work router selects an existing task.
---

# Restore a task

If the user does not know the task id, first run the picker:

```bash
<fabric-launcher> restore <project-root> --request-client <actual-client> --json
```

It returns every active task with a one-based number, title, id, and work class. Show
that list and let the user select a number, exact title, or task id. Then run:

```bash
<fabric-launcher> restore <project-root> <number|exact-title|task-id> --request-client <actual-client> --json
```

The command returns task metadata, local artifacts, memory snapshot, Guard failures/outcomes,
pending delegation requests, pending results, the durable checklist, and a
`socrates_chat_request`. It never lets Root resume or impersonate Socrates.

Verify the request client from the actual host. Add `--client <bound-client>` only
for an explicit owner override. The selected client is not derived from the saved
owner. If there is no owner, use the start skill's separate-chat procedure. If the
saved owner matches the selected client, reopen that exact chat using a supported
capability. Otherwise offer explicit operator-attested transfer (pinned `docs/cli.md`)
or report a capability blocker. Do not create a replacement and try to claim over
the saved owner. Only the real separate Socrates chat may run the activation.

Root must not implement task work after issuing the chat request. It remains the
owner's contact, observes all delegated chats and relays actionable decisions. Use
the pinned release's `observe` command and bounded client observation protocol in
`docs/workflow.md#root-observation-and-communication`; do not ask the owner to
monitor task chats or treat an unavailable observer as successful delivery.

If `restore`, separate-chat reopening or creation, or activation-packet delivery fails,
Root reports the failure and performs an available explicit Socrates recovery; it must
not implement the task itself and continues observing other tasks.
