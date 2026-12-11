/** JSON API client for the existing Django admin endpoints. */
export function createApi(form, panel, preparedPanel) {
    const urls = {
        status: panel.dataset.statusUrl,
        process: panel.dataset.processUrl,
        discardArchive: panel.dataset.discardUrl,
        activate: preparedPanel?.dataset.activateUrl,
        discardPrepared: preparedPanel?.dataset.discardUrl,
    };

    async function request(action, { method = "GET", signal } = {}) {
        const url = urls[action];
        if (!url) throw new Error("The requested endpoint is unavailable.");

        const headers = { Accept: "application/json" };
        if (method === "POST") {
            const token = form.querySelector('[name="csrfmiddlewaretoken"]')?.value;
            if (!token) throw new Error("Missing CSRF token. Refresh the page.");
            headers["X-CSRFToken"] = token;
        }

        // Bound read requests so an unresponsive status endpoint cannot stall polling.
        const timeout = method === "GET" ? AbortSignal.timeout(10000) : undefined;
        const requestSignal = signal && timeout ? AbortSignal.any([signal, timeout]) : signal || timeout;
        const response = await fetch(url, {
            method, headers, signal: requestSignal, credentials: "same-origin", cache: "no-store",
        });
        const data = await response.json().catch(() => null);
        if (!response.ok || !data || (method === "POST" && !data.success)) {
            throw new Error(data?.error || `Unable to ${action === "status" ? "retrieve stream status" : "complete the operation"} (HTTP ${response.status}).`);
        }
        return data;
    }

    return {
        has: action => Boolean(urls[action]),
        status: signal => request("status", { signal }),
        execute: action => request(action, { method: "POST" }),
    };
}
