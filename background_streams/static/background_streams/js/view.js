/** Render server state using the existing Django admin markup and CSS. */
import { operations } from "./operations.js";
const byId = id => document.getElementById(id);
const hide = (element, hidden) => { if (element) element.hidden = hidden; };
const text = (element, value) => { if (element) element.textContent = value; };
const disable = (element, disabled) => { if (element) element.disabled = disabled; };

const labels = {
    idle: "Awaiting processing",
    pending: "Ready to process",
    processing: "Processing audio files...",
    finalizing: "Finalizing background stream...",
    completed: "Preparation complete",
    failed: "Preparation failed",
};
const progressStates = new Set(["processing", "finalizing", "completed", "failed"]);

/** Add the native submit control, including on the initial singleton add form. */
export function createUploadControl(form) {
    const archiveInput = form.querySelector("#id_archive");
    const archiveRow = form.querySelector(".field-archive");
    const clearInput = form.querySelector('[name="archive-clear"]');
    // The upload control retains Django's normal form submission behavior.
    let uploadButton, cancelButton;
    if (archiveInput && archiveRow) {
        uploadButton = document.createElement("input");
        Object.assign(uploadButton, {
            type: "submit", name: "_save", value: "Upload archive",
            className: "default archive-upload-button", disabled: true, hidden: true,
        });
        archiveInput.insertAdjacentElement("afterend", uploadButton);

        cancelButton = document.createElement("button");

        Object.assign(cancelButton, {
            type: "button",
            textContent: "Cancel",
            className: "button archive-cancel-button",
            hidden: true,
        });

        uploadButton.insertAdjacentElement("afterend", cancelButton);

        cancelButton.addEventListener("click", () => {
            archiveInput.value = "";
            archiveInput.dispatchEvent(new Event("change", { bubbles: true }));
        });
    }
    const saveButtons = [...form.querySelectorAll('[type="submit"]')];

    function lockForm(locked) {
        disable(archiveInput, locked);
        disable(clearInput, locked);
        const selected = Boolean(archiveInput?.files?.length);
        hide(uploadButton, !selected);
        hide(cancelButton, !selected || locked);
        for (const button of saveButtons) {
            disable(button, locked || (button.name === "_save" && !selected));
        }
    }

    if (uploadButton) {
        const uploadStatus = document.createElement("div");

        uploadStatus.className = "archive-upload-status";
        uploadStatus.hidden = true;
        uploadStatus.innerHTML = `
            <strong role="status">Uploading archive...</strong>
            <progress max="100" value="0"></progress>
            <small></small>
        `;

        uploadButton.parentElement.insertAdjacentElement("afterend", uploadStatus);

        const message = uploadStatus.querySelector("strong");
        const progress = uploadStatus.querySelector("progress");
        const details = uploadStatus.querySelector("small");

        form.addEventListener("submit", event => {
            event.preventDefault();

            if (form.dataset.uploading || !archiveInput.files.length) {
                return;
            }

            const data = new FormData(form);
            data.set("_save", "Upload archive");

            form.dataset.uploading = "true";
            uploadStatus.hidden = false;
            message.textContent = "Uploading archive...";
            progress.value = 0;
            details.textContent = "";

            lockForm(true);

            const xhr = new XMLHttpRequest();
            const started = performance.now();

            xhr.upload.addEventListener("progress", event => {
                if (!event.lengthComputable) return;

                const percentage = event.loaded / event.total * 100;
                const elapsed = (performance.now() - started) / 1000;
                const speed = event.loaded / Math.max(elapsed, 0.001);
                const remaining = Math.ceil(
                    (event.total - event.loaded) / speed
                );

                progress.value = percentage;

                details.textContent =
                    `${Math.floor(percentage)}% · ` +
                    `${(event.loaded / 1048576).toFixed(1)} of ` +
                    `${(event.total / 1048576).toFixed(1)} MiB · ` +
                    `${(speed / 1048576).toFixed(1)} MiB/s · ` +
                    `${Math.floor(remaining / 60)}m ` +
                    `${remaining % 60}s remaining`;
            });

            xhr.upload.addEventListener("load", () => {
                progress.value = 100;
                message.textContent = "Saving archive on server...";
                details.textContent = "Transfer complete. Please wait.";
            });

            xhr.onload = () => {
                const error = xhr.response?.querySelector(
                    ".errorlist, .messagelist .error, .messagelist .warning"
                );

                if (xhr.status >= 200 && xhr.status < 300 && !error) {
                    window.location.assign(xhr.responseURL);
                    return;
                }

                delete form.dataset.uploading;
                lockForm(false);
                message.textContent = "Upload could not be confirmed.";
                details.textContent = error?.textContent.trim() ||
                    `Server returned HTTP ${xhr.status}. Refresh before retrying.`;
            };

            xhr.onerror = () => {
                delete form.dataset.uploading;
                lockForm(false);
                message.textContent = "Upload connection interrupted.";
                details.textContent = "Refresh to check the archive before retrying.";
            };

            xhr.open("POST", form.action);
            xhr.responseType = "document";
            xhr.send(data);
        });
    }

    return { archiveInput, lockForm };
}

export function createView(panel, form) {
    const preparedPanel = byId("prepared-stream-panel");
    const archiveInput = byId("id_archive");
    const archiveRow = form.querySelector(".field-archive");
    const help = byId("id_archive_helptext");
    const refresh = byId("refresh-stream-button");
    const status = byId("processing-status");
    const progress = byId("processing-progress");
    const percentage = byId("processing-percentage");
    const count = byId("processing-count");
    const track = byId("processing-track");
    const notice = byId("processing-notice");
    const error = byId("processing-error");
    const preparedCount = byId("prepared-stream-count");
    const preparedDate = byId("prepared-stream-uploaded-at");
    const preparedTracks = byId("prepared-stream-track-list");
    const operationStatus = byId("prepared-operation-status");
    const operationError = byId("prepared-operation-error");
    const activeRows = ["uploaded_at", "activated_at", "track_names"]
        .map(name => form.querySelector(`.field-${name}`));
    const buttons = {
        process: byId("process-archive-button"),
        discardArchive: byId("discard-archive-button"),
        activate: byId("activate-stream-button"),
        discardPrepared: byId("discard-prepared-button"),
    };

    const { lockForm } = createUploadControl(form);

    function renderPrepared(data) {
        hide(preparedPanel, !data.has_prepared_stream);
        if (!data.has_prepared_stream) return;
        const tracks = data.pending_track_names || [];
        text(preparedCount, `${tracks.length} tracks successfully prepared.`);
        text(preparedTracks, tracks.join("\n"));
        text(byId("prepared-stream-notice"), data.has_active_stream
            ? "Your current broadcast will remain unaffected until activation. Activation may briefly interrupt playback."
            : "Activate your prepared collection to start your first background broadcast."
        );
        hide(preparedDate, !data.pending_uploaded_at);
        if (data.pending_uploaded_at) {
            text(preparedDate, `Archive uploaded at: ${new Date(data.pending_uploaded_at).toLocaleString()}`);
        }
    }

    function renderProgress(data, busy, dirty) {
        const displayStatus = data.status === "idle" && data.has_archive ? "pending" : data.status;
        const total = data.total_tracks || 0;
        const processed = data.processed_tracks || 0;
        const value = total ? Math.max(0, Math.min(100, processed / total * 100)) : 0;
        if (progress) progress.value = value;
        text(percentage, `${Math.round(value)}%`);
        text(count, total ? `${processed} of ${total} tracks processed` : "");
        text(track, data.current_track ? `Currently processing: ${data.current_track}` : "");
        panel.dataset.status = data.status;
        for (const element of [progress, percentage, count, track]) hide(element, !progressStates.has(displayStatus));
        text(status, busy && !["processing", "finalizing"].includes(data.status)
            ? "Background stream is busy..." : labels[displayStatus] || "Unknown status");
        text(notice, busy
            ? data.has_active_stream
                ? "Your current broadcast will continue playing during preparation."
                : "Your first background stream is being prepared."
            : dirty
                ? "Upload your selected ZIP archive before starting processing."
            : data.has_archive
                ? data.has_active_stream
                    ? 'Click "Process uploaded archive" to begin. Your current broadcast will remain unaffected.'
                    : 'Click "Process uploaded archive" to prepare your first background stream.'
            : data.status === "completed"
                ? "Your prepared background stream is ready for activation."
                : "Upload a ZIP archive to begin."
        );
    }

    function render(data, { busy, dirty, available, failure, hasEndpoint }) {
        renderPrepared(data);
        hide(archiveRow, Boolean(data.has_archive || data.has_prepared_stream || busy));
        const replacing = Boolean(
            dirty || data.has_archive || data.has_prepared_stream || busy
        );

        hide(form.querySelector(".background-workflow"), !replacing);

        if (failure && data.has_prepared_stream) {
            form.querySelector(".background-workflow").dataset.step = "3";
        }

        activeRows.forEach(row => hide(
            row, !data.has_active_stream || replacing
        ));
        form.querySelectorAll(".submit-row").forEach(row => hide(row, Boolean(data.has_prepared_stream)));

        const needsRefresh = !busy && data.can_upload && buttons.process && !archiveInput;
        const preparedError = failure?.prepared && data.has_prepared_stream;
        const errorMessage = preparedError ? data.error : failure?.message || data.error;
        hide(panel, !(data.has_archive || (busy && !data.has_prepared_stream) || data.status === "failed" || needsRefresh || errorMessage || !available));
        hide(refresh, !(needsRefresh || (!available && !busy) || (failure && !busy)));
        hide(help, !panel.hidden);
        renderProgress(data, busy, dirty);
        text(error, errorMessage || "");
        hide(error, !errorMessage);
        text(operationError, preparedError ? failure.message : "");
        hide(operationError, !preparedError);
        hide(operationStatus, true);

        lockForm(busy || !available || !data.can_upload || Boolean(data.has_archive));
        for (const [action, button] of Object.entries(buttons)) {
            disable(button, busy || dirty || !available || !data[operations[action].permission] || !hasEndpoint(action));
        }
        hide(buttons.discardArchive, !data.can_discard);
    }

    /** Disable every mutation before an HTTP request is issued. */
    function begin(action, message) {
        if (action === "activate") {
            form.querySelector(".background-workflow").dataset.step = "4";
        }
        Object.values(buttons).forEach(button => disable(button, true));
        lockForm(true);
        text(error, "");
        hide(error, true);
        hide(operationError, true);
        if (["activate", "discardPrepared"].includes(action)) {
            text(operationStatus, message);
            hide(operationStatus, false);
        } else {
            text(status, message);
            text(notice, "ZIP archive uploads are temporarily disabled.");
            hide(panel, false);
        }
    }

    return { preparedPanel, buttons, refresh, archiveInput, lockForm, render, begin };
}
