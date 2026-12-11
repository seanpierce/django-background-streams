/** Operation metadata and completion checks, independent of DOM rendering. */
export const operations = {
    process: { permission: "can_process", message: "Starting background stream processing..." },
    discardArchive: { permission: "can_discard", message: "Discarding uploaded archive..." },
    activate: { permission: "can_activate", message: "Activating background stream...", prepared: true },
    discardPrepared: { permission: "can_discard_prepared", message: "Discarding prepared replacement...", prepared: true },
};

export const POLL_INTERVAL = 2000;
const ACTIVATION_TIMEOUT = 90000;
const ACTIVATION_INTERVAL = 1000;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

export function activationCompleted(data, previousActivatedAt) {
    return Boolean(!data.locked && data.status === "idle" && data.can_upload
        && data.has_active_stream && !data.has_prepared_stream && !data.has_archive
        && data.activated_at && data.activated_at !== previousActivatedAt);
}

/** A launch acknowledgement is not success; wait for a new committed activation. */
export async function waitForActivation(api, previousActivatedAt, onStatus) {
    const deadline = Date.now() + ACTIVATION_TIMEOUT;
    let unlockedSamples = 0;
    while (Date.now() < deadline) {
        await sleep(ACTIVATION_INTERVAL);
        const data = await api.status();
        onStatus(data);
        if (data.locked) {
            unlockedSamples = 0;
            continue;
        }
        if (++unlockedSamples < 2) continue;
        if (activationCompleted(data, previousActivatedAt)) return;
        throw new Error("Activation did not complete successfully. Check activation.log for details.");
    }
    throw new Error("Activation is taking longer than expected. Refresh the page to check its status.");
}
