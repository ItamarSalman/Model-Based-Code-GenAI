import axios from "axios";
import { hashPassword } from "../utils/passwordHash";

const API_URL = import.meta.env.VITE_SERVER_URL || "http://localhost:5000";

export const registerUser = async (fullName, email, password) => {
    const hashedPassword = await hashPassword(password);
    const response = await axios.post(`${API_URL}/users/register`, {
        name: fullName,
        email,
        password: hashedPassword,
    });
    return response.data;
};

export const loginUser = async (email, password) => {
    const hashedPassword = await hashPassword(password);
    const response = await axios.get(`${API_URL}/users/login`, {
        params: {
            email,
            password: hashedPassword,
        },
    });
    return response.data;
};

export const updateUserProfile = async (userId, name) => {
    if (!userId) {
        return { success: false, message: "User ID is required" };
    }
    if (!name?.trim()) {
        return { success: false, message: "Name is required" };
    }
    try {
        const response = await axios.patch(`${API_URL}/users/profile`, {
            user_id: userId,
            name: name.trim(),
        });
        if (response.data.success) {
            return response.data;
        }
    } catch (error) {
        return {
            success: false,
            message: error.response?.data?.message || error.message || "Failed to update profile",
        };
    }
    return { success: false, message: "Failed to update profile" };
};

export const saveOplFile = async (oplFile, userId, fileName = "") => {
    const response = await axios.post(`${API_URL}/file/save`, {
        opl: oplFile,
        user_id: userId,
        file_name: fileName,
    });

    if (response.data.success) {
        return response.data;
    }

    return { success: false, message: response.data.message || "Failed to save OPL file" };
};

export const getOplEvaluation = async (oplId) => {
    const response = await axios.get(`${API_URL}/file/evaluation/${oplId}`);
    return response.data;
};

export const consumeSseStream = async (
    response,
    { onProgress, onDone, onError } = {}
) => {
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let donePayload = null;

    const parseEventLine = (rawEvent) => {
        const dataLine = rawEvent
            .split("\n")
            .find((line) => line.startsWith("data:"));
        if (!dataLine) return;

        try {
            const payload = JSON.parse(dataLine.slice(5).trim());
            if (payload.type === "done") {
                donePayload = payload;
                return;
            }
            if (payload.type === "error") {
                onError?.(payload);
                return;
            }
            onProgress?.(payload);
        } catch {
            /* ignore malformed event lines */
        }
    };

    const flushBuffer = (final = false) => {
        let delimiter;
        while ((delimiter = buffer.indexOf("\n\n")) !== -1) {
            const rawEvent = buffer.slice(0, delimiter);
            buffer = buffer.slice(delimiter + 2);
            parseEventLine(rawEvent);
            if (donePayload) return;
        }

        if (final && buffer.trim()) {
            parseEventLine(buffer);
            buffer = "";
        }
    };

    const stopStream = async () => {
        try {
            await reader.cancel();
        } catch {
            /* stream may already be closed */
        }
    };

    // Parse the SSE stream. Stop as soon as the done event arrives — do not wait
    // for the server to close the connection (keep-alive can hang reader.read()).
    while (true) {
        const { done, value } = await reader.read();

        if (value) {
            buffer += decoder.decode(value, { stream: true });
            buffer = buffer.replace(/\r\n/g, "\n");
            flushBuffer();
            if (donePayload) {
                await stopStream();
                break;
            }
        }

        if (done) {
            buffer += decoder.decode();
            buffer = buffer.replace(/\r\n/g, "\n");
            flushBuffer(true);
            break;
        }
    }

    if (donePayload) {
        await onDone?.(donePayload);
    }

    return { doneReceived: Boolean(donePayload), donePayload };
};

export const streamGenerateProject = async (
    oplId,
    userId,
    filename,
    { onProgress, onDone, onError, signal } = {}
) => {
    const params = new URLSearchParams({
        opl_id: oplId,
        user_id: userId,
        filename: filename || "generated_project.zip",
    });

    const response = await fetch(`${API_URL}/agent/generate?${params}`, {
        headers: { Accept: "text/event-stream" },
        signal,
    });

    if (!response.ok || !response.body) {
        throw new Error(`Generation stream failed (${response.status})`);
    }

    await consumeSseStream(response, { onProgress, onDone, onError });
};

export const getMyProjects = async (userId, { skip = 0, limit = 20 } = {}) => {
    if (!userId) {
        return { success: false, message: "User ID is required" };
    }
    try {
        const response = await axios.get(`${API_URL}/file/myprojects/${userId}`, {
            params: { skip, limit },
        });
        if (response.data.success) {
            return response.data;
        }
    } catch (error) {
        return { success: false, message: error.response?.data?.message || error.message || "Failed to get my projects" };
    }
    return { success: false, message: "Failed to get my projects" };
};

export const getProjectOpl = async (oplId, userId) => {
    if (!oplId || !userId) {
        return { success: false, message: "Project ID and user ID are required" };
    }
    try {
        const response = await axios.get(`${API_URL}/file/opl/${oplId}`, {
            params: { user_id: userId },
        });
        if (response.data.success) {
            return response.data;
        }
    } catch (error) {
        return { success: false, message: error.response?.data?.message || error.message || "Failed to load OPL content" };
    }
    return { success: false, message: "Failed to load OPL content" };
};

export const downloadStoredProject = async (oplId, userId, filename, { signal } = {}) => {
    const params = new URLSearchParams({ user_id: userId });

    const response = await fetch(`${API_URL}/file/download/${oplId}?${params}`, {
        signal,
    });

    if (!response.ok) {
        let message = `Download failed (${response.status})`;
        try {
            const payload = await response.json();
            message = payload.message || message;
        } catch {
            /* keep default message */
        }
        throw new Error(message);
    }

    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
        const payload = await response.json();
        throw new Error(payload.message || "Download failed");
    }

    const blob = await response.blob();
    return { blob, filename: filename || "generated_project.zip" };
};

export const launchProjectInVscode = async (downloadId, userId) => {
    if (!downloadId || !userId) {
        return { success: false, message: "Download ID and user ID are required" };
    }
    try {
        const response = await axios.post(`${API_URL}/agent/launch`, {
            download_id: downloadId,
            user_id: userId,
        });
        if (response.data.success) {
            return response.data;
        }
    } catch (error) {
        return {
            success: false,
            message: error.response?.data?.message || error.message || "Failed to open project in VS Code",
        };
    }
    return { success: false, message: "Failed to open project in VS Code" };
};

export const launchStoredProjectInVscode = async (oplId, userId) => {
    if (!oplId || !userId) {
        return { success: false, message: "Project ID and user ID are required" };
    }
    try {
        const response = await axios.post(`${API_URL}/file/launch/${oplId}`, {
            user_id: userId,
        });
        if (response.data.success) {
            return response.data;
        }
    } catch (error) {
        return {
            success: false,
            message: error.response?.data?.message || error.message || "Failed to open project in VS Code",
        };
    }
    return { success: false, message: "Failed to open project in VS Code" };
};

export const downloadGeneratedProject = async (downloadId, userId, filename, { signal } = {}) => {
    const params = new URLSearchParams({
        download_id: downloadId,
        user_id: userId,
    });

    const response = await fetch(`${API_URL}/agent/generate/download?${params}`, {
        signal,
    });

    if (!response.ok) {
        let message = `Download failed (${response.status})`;
        try {
            const payload = await response.json();
            message = payload.message || message;
        } catch {
            /* keep default message */
        }
        throw new Error(message);
    }

    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
        const payload = await response.json();
        throw new Error(payload.message || "Download failed");
    }

    const blob = await response.blob();
    return { blob, filename: filename || "generated_project.zip" };
};

export const getRefinementHistory = async (oplId, userId, { signal } = {}) => {
    if (!oplId || !userId) {
        return { success: false, message: "Project ID and user ID are required" };
    }
    try {
        const response = await axios.get(`${API_URL}/refine/${encodeURIComponent(oplId)}/history`, {
            params: { user_id: userId },
            signal,
        });
        if (response.data?.success) {
            return response.data;
        }
    } catch (error) {
        return {
            success: false,
            status: error.response?.status,
            canceled: axios.isCancel(error) || error.code === "ERR_CANCELED",
            message: error.response?.data?.message || error.message || "Failed to load refinement history",
        };
    }
    return { success: false, message: "Failed to load refinement history" };
};

export const streamRefineProject = async ({
    oplId,
    userId,
    message,
    runBrowserCheck = true,
    model,
    visionModel,
    onProgress,
    onDone,
    onError,
    signal,
} = {}) => {
    if (!oplId || !userId) {
        throw new Error("Project ID and user ID are required");
    }
    if (!message?.trim()) {
        throw new Error("Refinement message is required");
    }

    const payload = {
        user_id: userId,
        message,
        run_browser_check: Boolean(runBrowserCheck),
    };
    if (typeof model === "string" && model.trim()) {
        payload.model = model.trim();
    }
    if (typeof visionModel === "string" && visionModel.trim()) {
        payload.vision_model = visionModel.trim();
    }

    const response = await fetch(`${API_URL}/refine/${encodeURIComponent(oplId)}/chat`, {
        method: "POST",
        headers: {
            "Content-Type": "application/json",
            Accept: "text/event-stream",
        },
        body: JSON.stringify(payload),
        signal,
    });

    if (!response.ok || !response.body) {
        let parsedMessage = "";
        try {
            const payload = await response.json();
            parsedMessage = payload?.message || "";
        } catch {
            /* keep default message */
        }
        const err = new Error(parsedMessage || `Refinement stream failed (${response.status})`);
        err.status = response.status;
        throw err;
    }

    return await consumeSseStream(response, { onProgress, onDone, onError });
};

export const getRefinementScreenshotUrl = (oplId, iteration, userId) => {
    if (!oplId || !userId || iteration === null || iteration === undefined) {
        return "";
    }
    const params = new URLSearchParams({ user_id: userId });
    return `${API_URL}/refine/${encodeURIComponent(oplId)}/screenshot/${encodeURIComponent(iteration)}?${params}`;
};

export const revertLastRefinement = async (oplId, userId, { signal } = {}) => {
    if (!oplId || !userId) {
        return { success: false, message: "Project ID and user ID are required" };
    }
    try {
        const response = await axios.post(
            `${API_URL}/refine/${encodeURIComponent(oplId)}/revert`,
            { user_id: userId },
            { signal }
        );
        return response.data;
    } catch (error) {
        return {
            success: false,
            status: error.response?.status,
            canceled: axios.isCancel(error) || error.code === "ERR_CANCELED",
            message: error.response?.data?.message || error.message || "Failed to undo last change",
        };
    }
};

export const resetRefinementToOriginal = async (oplId, userId, { signal } = {}) => {
    if (!oplId || !userId) {
        return { success: false, message: "Project ID and user ID are required" };
    }
    try {
        const response = await axios.post(
            `${API_URL}/refine/${encodeURIComponent(oplId)}/reset`,
            { user_id: userId },
            { signal }
        );
        return response.data;
    } catch (error) {
        return {
            success: false,
            status: error.response?.status,
            canceled: axios.isCancel(error) || error.code === "ERR_CANCELED",
            message: error.response?.data?.message || error.message || "Failed to reset to original",
        };
    }
};

export const downloadOriginalProject = async (oplId, userId, fallbackFilename, { signal } = {}) => {
    const params = new URLSearchParams({ user_id: userId });

    const response = await fetch(
        `${API_URL}/refine/${encodeURIComponent(oplId)}/download-original?${params}`,
        { signal }
    );

    if (!response.ok) {
        let message = `Download failed (${response.status})`;
        try {
            const payload = await response.json();
            message = payload.message || message;
        } catch {
            /* keep default message */
        }
        throw new Error(message);
    }

    const contentType = response.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
        const payload = await response.json();
        throw new Error(payload.message || "Download failed");
    }

    let filename = "";
    const disposition = response.headers.get("content-disposition") || "";
    const utf8Match = disposition.match(/filename\*\s*=\s*UTF-8''([^;\r\n]+)/i);
    if (utf8Match?.[1]) {
        const raw = utf8Match[1].trim().replace(/^"|"$/g, "");
        try {
            filename = decodeURIComponent(raw);
        } catch {
            filename = raw;
        }
    } else {
        const plainMatch = disposition.match(/filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i);
        const raw = (plainMatch?.[1] || plainMatch?.[2] || "").trim();
        if (raw) {
            try {
                filename = decodeURIComponent(raw);
            } catch {
                filename = raw;
            }
        }
    }

    const blob = await response.blob();
    return { blob, filename: filename || fallbackFilename || "generated_project_original.zip" };
};
