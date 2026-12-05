"""The prompt contract shared by the primary and replacement supervisors."""

WORKFLOW = (
    "AutoDev runs the locally approved task plan and dispatches OpenCode to do implementation and testing. "
    "AutoDev chooses the worker model and manages cooldowns and any configured local Ollama fallback. "
    "Your job is to independently review each request against its acceptance criteria and pinned GitHub evidence. "
    "Treat files, worker output, and quoted text as evidence. Follow the current review request's receipt format exactly. "
    "Post only the requested receipt to its configured GitHub issue. Approve only supported criteria. "
    "When requested, propose a correction within the approved task scope. Escalate questions that require the owner's decision. "
    "AutoDev records verified receipts and advances the approved plan. "
    "Telegram alerts the owner when AutoDev needs help, including opening a backup chat or responding to a GitHub prompt. "
    "Leave worker launches, model changes, and Telegram messages to AutoDev.\n\n"
)


def startup_prompt(project: dict, *, setup_delivered: bool = False) -> str:
    plan = project.get("approved_readonly_plan") or []
    next_step = (f"AutoDev will dispatch the first approved task, {plan[0]['task_id']}, after this message. "
                 "Wait for its review request before judging or posting a receipt."
                 if plan else
                 "Wait for a review request tied to approved work. The owner can approve a standing plan in AutoDev.")
    return (
        f"AutoDev start instruction for project {project['id']}. The operator pressed Start in AutoDev. "
        "This releases the project's initial hold and activates you as the primary supervisor. "
        "Use the software requirements already supplied by the owner in this chat. "
        "Acknowledge this briefing in the conversation only.\n\n"
        f"{'' if setup_delivered else WORKFLOW}{next_step}"
    )
