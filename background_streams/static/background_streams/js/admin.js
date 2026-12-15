/** Entry point and state controller for the background stream admin page. */
import { createApi } from "./api.js";
import { createView, createUploadControl } from "./view.js";
import { bindDialogs } from "./dialogs.js";
import { operations, POLL_INTERVAL, waitForActivation } from "./operations.js";

const panel = document.getElementById("background-stream-panel");
const form = panel?.closest("form");
if (panel && form) {
    initialize(panel, form);
} else {
    // The singleton add page has no processing panel or status endpoint markup.
    const addForm = document.getElementById("id_archive")?.closest("form");
    if (addForm) {
        const upload = createUploadControl(addForm);
        upload.archiveInput.addEventListener("change", () => upload.lockForm(false));
        upload.lockForm(false);
    }
}

function initialize(panel, form) {
    const view = createView(panel, form);
    const api = createApi(form, panel, view.preparedPanel);
    let latestStatus = null;
    let operation = null;
    let available = false;
    let dirty = false;
    let wasLocked = false;
    let reloading = false;
    let failure = null;
    let statusRequest = null;

    function reload() {
        reloading = true;
        statusRequest?.abort();
        window.location.reload();
    }

    function render() {
        view.render(latestStatus || { status: "idle" }, {
            busy: Boolean(operation || latestStatus?.locked),
            dirty, available, failure, hasEndpoint: api.has,
        });
    }

    function canRun(action) {
        return !reloading && available && !operation && !dirty && !latestStatus?.locked
            && Boolean(latestStatus?.[operations[action].permission]) && api.has(action);
    }

    /** Ignore a superseded status response whenever a mutation starts. */
    async function refreshStatus() {
        if (operation || reloading || form.dataset.uploading) return;
        statusRequest?.abort();
        const request = new AbortController();
        statusRequest = request;
        try {
            const data = await api.status(request.signal);
            if (statusRequest !== request || operation || reloading || form.dataset.uploading) return;
            latestStatus = data;
            available = true;
            if (failure?.network) failure = null;
            if (wasLocked && !data.locked && !dirty && !failure) {
                reload();
                return;
            }
            wasLocked = Boolean(data.locked);
            render();
        } catch (error) {
            if (request.signal.aborted || statusRequest !== request || operation || reloading || form.dataset.uploading) return;
            available = false;
            failure ||= { message: error.message, network: true, prepared: Boolean(latestStatus?.has_prepared_stream) };
            render();
        } finally {
            if (statusRequest === request) statusRequest = null;
        }
    }

    /** All four operations share one request and error-handling lifecycle. */
    async function run(action) {
        if (!canRun(action)) return;
        const config = operations[action];
        const previousActivatedAt = latestStatus?.activated_at ?? null;
        operation = action;
        failure = null;
        statusRequest?.abort();
        statusRequest = null;
        view.begin(action, config.message);
        try {
            await api.execute(action);
            if (action === "process") {
                // Preparation continues asynchronously; normal polling handles completion.
                wasLocked = true;
            } else {
                if (action === "activate") {
                    await waitForActivation(api, previousActivatedAt, data => { latestStatus = data; });
                }
                // A full reload lets Django render its native success notification.
                reload();
                return;
            }
        } catch (error) {
            available = false;
            failure = { message: error.message, prepared: Boolean(config.prepared) };
        } finally {
            operation = null;
        }
        await refreshStatus();
    }

    form.addEventListener("change", () => {
        dirty = Boolean(view.archiveInput?.files?.length);
        render();
    });
    view.refresh?.addEventListener("click", () => {
        if (!dirty || window.confirm("Discard unsaved changes?")) reload();
    });
    bindDialogs(view.buttons, canRun, run);

    // Do not allow actions until the initial server status is known.
    view.lockForm(true);
    async function poll() {
        await refreshStatus();
        if (!reloading) window.setTimeout(poll, POLL_INTERVAL);
    }
    void poll();
}
