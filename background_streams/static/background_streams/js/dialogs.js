/** Bind the existing native confirmation dialogs to application actions. */
const byId = id => document.getElementById(id);
const preparedCopy = {
    activate: {
        title: "Activate background stream?",
        description: "The prepared tracks will replace the current background stream. Playback may be briefly interrupted while the new stream starts.",
        button: "Activate background stream",
    },
    discardPrepared: {
        title: "Discard prepared replacement?",
        description: "The prepared replacement audio and configuration will be permanently deleted. Your current background stream will remain unaffected.",
        button: "Discard replacement",
    },
};

export function bindDialogs(buttons, canRun, run) {
    function bind(action, dialogId, cancelId, confirmId) {
        const dialog = byId(dialogId);
        const cancel = byId(cancelId);
        const confirm = byId(confirmId);
        if (!buttons[action] || !dialog || !cancel || !confirm) return;
        buttons[action].addEventListener("click", () => {
            if (canRun(action) && !dialog.open) dialog.showModal();
        });
        cancel.addEventListener("click", () => dialog.close());
        confirm.addEventListener("click", () => {
            dialog.close();
            if (canRun(action)) void run(action);
        });
    }

    bind("process", "process-archive-dialog", "cancel-process-button", "confirm-process-button");
    bind("discardArchive", "discard-archive-dialog", "cancel-discard-button", "confirm-discard-button");

    const dialog = byId("prepared-operation-dialog");
    const title = byId("prepared-dialog-title");
    const description = byId("prepared-dialog-description");
    const cancel = byId("cancel-prepared-button");
    const confirm = byId("confirm-prepared-button");
    if (!dialog || !title || !description || !cancel || !confirm) return;
    let pending = null;

    for (const [action, copy] of Object.entries(preparedCopy)) {
        buttons[action]?.addEventListener("click", () => {
            if (!canRun(action) || dialog.open) return;
            pending = action;
            title.textContent = copy.title;
            description.textContent = copy.description;
            confirm.textContent = copy.button;
            confirm.classList.toggle("danger-action", action === "discardPrepared");
            dialog.showModal();
        });
    }
    cancel.addEventListener("click", () => { pending = null; dialog.close(); });
    dialog.addEventListener("cancel", () => { pending = null; });
    confirm.addEventListener("click", () => {
        const action = pending;
        pending = null;
        dialog.close();
        if (action && canRun(action)) void run(action);
    });
}
