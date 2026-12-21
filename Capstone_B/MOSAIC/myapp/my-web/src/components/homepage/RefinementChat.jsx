import { useEffect, useRef, useState } from "react";
import {
    getRefinementHistory,
    getRefinementScreenshotUrl,
    resetRefinementToOriginal,
    revertLastRefinement,
    streamRefineProject,
} from "../../services/UserService";

const STORAGE_KEY_CODE_MODEL = "mosaic_refine_code_model";
const STORAGE_KEY_VISION_MODEL = "mosaic_refine_vision_model";

const readStoredModel = (key) => {
    try {
        const value = window.localStorage.getItem(key);
        return typeof value === "string" && value.trim() ? value.trim() : "";
    } catch {
        return "";
    }
};

const writeStoredModel = (key, value) => {
    try {
        if (typeof value === "string" && value.trim()) {
            window.localStorage.setItem(key, value.trim());
        } else {
            window.localStorage.removeItem(key);
        }
    } catch {
        /* ignore storage errors */
    }
};

const STEP_LABELS = {
    reading: "Reading",
    editing: "Editing",
    verifying: "Verifying",
    packaging: "Packaging",
};

const VERIFICATION_CHECKS = [
    { key: "syntax_ok", label: "Syntax" },
    { key: "vite_build_ok", label: "Vite Build" },
    { key: "backend_boot_ok", label: "Backend Boot" },
    { key: "route_alignment_ok", label: "API Routes" },
];

const toZipFilename = (name) => {
    if (!name || typeof name !== "string") return "";
    const trimmed = name.trim();
    if (!trimmed) return "";
    if (trimmed.toLowerCase().endsWith(".zip")) return trimmed;
    const base = trimmed.includes(".") ? trimmed.replace(/\.[^.]+$/, "") : trimmed;
    return `${base || trimmed}.zip`;
};

const formatTime = (timestamp) => {
    if (!timestamp) return "";
    const date = new Date(timestamp);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
};

const formatDuration = (durationSeconds) => {
    if (durationSeconds === null || durationSeconds === undefined || Number.isNaN(Number(durationSeconds))) {
        return null;
    }
    return `${Number(durationSeconds).toFixed(1)}s`;
};

const RefinementChat = ({
    oplId,
    userId,
    filename,
    onProjectUpdated,
    compact = false,
}) => {
    const requestKey = oplId && userId ? `${oplId}::${userId}` : "";

    const [loadedKey, setLoadedKey] = useState("");
    const [history, setHistory] = useState([]);
    const [activeIteration, setActiveIteration] = useState(0);
    const [refinementIterations, setRefinementIterations] = useState(0);
    const [revertCount, setRevertCount] = useState(0);
    const [canRevert, setCanRevert] = useState(false);
    const [currentFilename, setCurrentFilename] = useState(() => toZipFilename(filename));
    const [draft, setDraft] = useState("");
    const [isStreaming, setIsStreaming] = useState(false);
    const [isApplyingAction, setIsApplyingAction] = useState(false);
    const [pendingAction, setPendingAction] = useState(null);
    const [pendingUserMessage, setPendingUserMessage] = useState("");
    const [liveProgress, setLiveProgress] = useState(null);
    const [errorMessage, setErrorMessage] = useState("");
    const [expandedErrorMap, setExpandedErrorMap] = useState({});
    const [runBrowserCheck, setRunBrowserCheck] = useState(true);
    const [availableModels, setAvailableModels] = useState([]);
    const [selectedModel, setSelectedModel] = useState("");
    const [selectedVisionModel, setSelectedVisionModel] = useState("");
    const [expandedPreviewMap, setExpandedPreviewMap] = useState({});
    const [previewErrorMap, setPreviewErrorMap] = useState({});

    const chatAbortRef = useRef(null);
    const actionAbortRef = useRef(null);
    const activeOplRef = useRef(oplId);
    const threadScrollRef = useRef(null);
    const isMountedRef = useRef(true);
    const filenameRef = useRef(filename);

    const isLoadingHistory = Boolean(requestKey) && loadedKey !== requestKey;
    const isBusy = isLoadingHistory || isStreaming || isApplyingAction;
    const displayFilename = currentFilename || toZipFilename(filename) || "project.zip";

    const sectionPad = compact ? "px-3.5 py-2.5" : "px-4 py-3";
    const threadPad = compact ? "p-3.5" : "p-4";

    useEffect(() => {
        filenameRef.current = filename;
    }, [filename]);

    useEffect(() => {
        activeOplRef.current = oplId;
        isMountedRef.current = true;
        const historyController = new AbortController();
        const currentRequestKey = oplId && userId ? `${oplId}::${userId}` : "";

        async function loadHistory() {
            if (!oplId || !userId) {
                return;
            }

            try {
                const result = await getRefinementHistory(oplId, userId, {
                    signal: historyController.signal,
                });

                if (historyController.signal.aborted || activeOplRef.current !== oplId) {
                    return;
                }

                if (result?.success && result.data) {
                    const data = result.data;
                    const models = Array.isArray(data.available_models)
                        ? data.available_models.filter(
                              (m) => typeof m === "string" && m.trim()
                          )
                        : [];
                    const defaultModel =
                        typeof data.default_model === "string" ? data.default_model : "";
                    const defaultVisionModel =
                        typeof data.default_vision_model === "string"
                            ? data.default_vision_model
                            : "";
                    const storedCode = readStoredModel(STORAGE_KEY_CODE_MODEL);
                    const storedVision = readStoredModel(STORAGE_KEY_VISION_MODEL);

                    setHistory(Array.isArray(data.history) ? data.history : []);
                    setActiveIteration(Number(data.active_iteration ?? 0));
                    setRefinementIterations(Number(data.refinement_iterations ?? 0));
                    setRevertCount(Number(data.revert_count ?? 0));
                    setCanRevert(Boolean(data.can_revert));
                    setCurrentFilename(
                        toZipFilename(data.file_name) || toZipFilename(filenameRef.current)
                    );
                    setAvailableModels(models);
                    setSelectedModel(
                        storedCode && models.includes(storedCode)
                            ? storedCode
                            : defaultModel || models[0] || ""
                    );
                    setSelectedVisionModel(
                        storedVision && models.includes(storedVision)
                            ? storedVision
                            : defaultVisionModel || defaultModel || models[0] || ""
                    );
                    setErrorMessage("");
                    setPendingAction(null);
                    setExpandedErrorMap({});
                    setExpandedPreviewMap({});
                    setPreviewErrorMap({});
                } else if (!result?.canceled) {
                    setErrorMessage(result?.message || "Failed to load refinement history.");
                }
            } catch (err) {
                if (
                    historyController.signal.aborted ||
                    err?.name === "AbortError" ||
                    activeOplRef.current !== oplId
                ) {
                    return;
                }
                setErrorMessage(err?.message || "Failed to load refinement history.");
            } finally {
                if (!historyController.signal.aborted && activeOplRef.current === oplId) {
                    setIsStreaming(false);
                    setIsApplyingAction(false);
                    setPendingUserMessage("");
                    setLiveProgress(null);
                    setLoadedKey(currentRequestKey);
                }
            }
        }

        loadHistory();

        return () => {
            isMountedRef.current = false;
            historyController.abort();
            chatAbortRef.current?.abort();
            actionAbortRef.current?.abort();
        };
    }, [oplId, userId]);

    useEffect(() => {
        const container = threadScrollRef.current;
        if (!container) return;
        container.scrollTo({
            top: container.scrollHeight,
            behavior: isStreaming ? "auto" : "smooth",
        });
    }, [history.length, pendingUserMessage, liveProgress?.message, isStreaming]);

    const handleConfirmAction = async () => {
        if (!pendingAction || isBusy || !oplId || !userId) return;

        const action = pendingAction;
        const targetOplId = oplId;

        actionAbortRef.current?.abort();
        const controller = new AbortController();
        actionAbortRef.current = controller;

        setIsApplyingAction(true);
        setErrorMessage("");

        try {
            const result =
                action === "revert"
                    ? await revertLastRefinement(targetOplId, userId, { signal: controller.signal })
                    : await resetRefinementToOriginal(targetOplId, userId, {
                          signal: controller.signal,
                      });

            if (
                controller.signal.aborted ||
                activeOplRef.current !== targetOplId ||
                !isMountedRef.current
            ) {
                return;
            }

            if (result?.canceled) {
                return;
            }

            if (!result?.success || !result.data) {
                setErrorMessage(
                    result?.message ||
                        (action === "revert"
                            ? "Failed to undo the last change."
                            : "Failed to reset to original version.")
                );
                setPendingAction(null);
                return;
            }

            const data = result.data;
            const nextActive = Number(data.active_iteration ?? 0);
            const nextIterations = Number(data.refinement_iterations ?? 0);
            const nextReverts = Number(data.revert_count ?? 0);
            const nextDownloadId = data.download_id || null;
            const nextFilename = toZipFilename(data.filename) || displayFilename;

            setActiveIteration(nextActive);
            setRefinementIterations(nextIterations);
            setRevertCount(nextReverts);
            setCanRevert(Boolean(data.can_revert));
            setCurrentFilename(nextFilename);
            setHistory(Array.isArray(data.history) ? data.history : []);
            setPendingAction(null);

            onProjectUpdated?.({
                downloadId: nextDownloadId,
                filename: nextFilename,
                evaluation: data.evaluation,
                refinementIterations: nextIterations,
                activeIteration: nextActive,
                revertCount: nextReverts,
            });
        } catch (err) {
            if (
                controller.signal.aborted ||
                err?.name === "AbortError" ||
                activeOplRef.current !== targetOplId ||
                !isMountedRef.current
            ) {
                return;
            }
            setErrorMessage(
                err?.message ||
                    (action === "revert"
                        ? "Failed to undo the last change."
                        : "Failed to reset to original version.")
            );
            setPendingAction(null);
        } finally {
            if (
                !controller.signal.aborted &&
                activeOplRef.current === targetOplId &&
                isMountedRef.current
            ) {
                setIsApplyingAction(false);
            }
        }
    };

    const handleSend = async () => {
        const trimmed = draft.trim();
        if (!trimmed || isBusy || !oplId || !userId) return;

        const targetOplId = oplId;
        let doneReceived = false;
        let errorReceived = false;

        setErrorMessage("");
        setPendingAction(null);
        setIsStreaming(true);
        setPendingUserMessage(trimmed);
        setLiveProgress({
            step: "reading",
            message: "Starting refinement...",
            tool: null,
        });
        setDraft("");

        chatAbortRef.current?.abort();
        const controller = new AbortController();
        chatAbortRef.current = controller;

        try {
            const streamResult = await streamRefineProject({
                oplId: targetOplId,
                userId,
                message: trimmed,
                runBrowserCheck,
                model: selectedModel || undefined,
                visionModel: runBrowserCheck ? selectedVisionModel || undefined : undefined,
                signal: controller.signal,
                onProgress: (payload) => {
                    if (
                        controller.signal.aborted ||
                        activeOplRef.current !== targetOplId ||
                        !isMountedRef.current
                    ) {
                        return;
                    }
                    setLiveProgress(payload || null);
                },
                onError: (payload) => {
                    if (
                        controller.signal.aborted ||
                        activeOplRef.current !== targetOplId ||
                        !isMountedRef.current
                    ) {
                        return;
                    }
                    errorReceived = true;
                    setErrorMessage(payload?.message || "Refinement failed.");
                    setDraft(trimmed);
                },
                onDone: (payload) => {
                    if (
                        controller.signal.aborted ||
                        activeOplRef.current !== targetOplId ||
                        !isMountedRef.current
                    ) {
                        return;
                    }
                    doneReceived = true;

                    const nextIteration = Number(
                        payload?.iteration ?? payload?.active_iteration ?? 0
                    );
                    const nextActive = Number(payload?.active_iteration ?? nextIteration);
                    const nextIterations = Number(
                        payload?.refinement_iterations ?? nextIteration
                    );
                    const nextReverts = Number(payload?.revert_count ?? 0);
                    const nextDownloadId = payload?.download_id || null;
                    const nextFilename = toZipFilename(payload?.filename) || displayFilename;

                    const newEntry = {
                        iteration: nextIteration,
                        event_type: "refine",
                        timestamp: new Date().toISOString(),
                        user_message: trimmed,
                        assistant_message: payload?.assistant_message || "Refinement completed.",
                        changed_files: Array.isArray(payload?.changed_files)
                            ? payload.changed_files
                            : [],
                        diff_summary: payload?.diff_summary || {},
                        verification: payload?.verification || {},
                        duration_seconds: payload?.duration_seconds,
                        tool_calls_count: payload?.tool_calls_count,
                        has_screenshot: Boolean(payload?.has_screenshot),
                        reverted: false,
                    };

                    setHistory((prev) => [...prev, newEntry]);
                    setActiveIteration(nextActive);
                    setRefinementIterations(nextIterations);
                    setRevertCount(nextReverts);
                    setCanRevert(Boolean(payload?.can_revert));
                    setCurrentFilename(nextFilename);

                    onProjectUpdated?.({
                        downloadId: nextDownloadId,
                        filename: nextFilename,
                        evaluation: payload?.evaluation,
                        refinementIterations: nextIterations,
                        activeIteration: nextActive,
                        revertCount: nextReverts,
                    });
                },
            });

            if (
                !controller.signal.aborted &&
                activeOplRef.current === targetOplId &&
                isMountedRef.current &&
                !doneReceived &&
                !streamResult?.doneReceived &&
                !errorReceived
            ) {
                setErrorMessage("Refinement stream closed before completion.");
                setDraft(trimmed);
            }
        } catch (err) {
            if (
                controller.signal.aborted ||
                err?.name === "AbortError" ||
                activeOplRef.current !== targetOplId ||
                !isMountedRef.current
            ) {
                return;
            }
            setErrorMessage(err?.message || "Failed to send refinement request.");
            if (!doneReceived) {
                setDraft(trimmed);
            }
        } finally {
            if (
                !controller.signal.aborted &&
                activeOplRef.current === targetOplId &&
                isMountedRef.current
            ) {
                setIsStreaming(false);
                setPendingUserMessage("");
                setLiveProgress(null);
            }
        }
    };

    const handleKeyDown = (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            handleSend();
        }
    };

    const handleCodeModelChange = (event) => {
        const value = event.target.value;
        setSelectedModel(value);
        writeStoredModel(STORAGE_KEY_CODE_MODEL, value);
    };

    const handleVisionModelChange = (event) => {
        const value = event.target.value;
        setSelectedVisionModel(value);
        writeStoredModel(STORAGE_KEY_VISION_MODEL, value);
    };

    const toggleVerificationErrors = (entryKey) => {
        setExpandedErrorMap((prev) => ({
            ...prev,
            [entryKey]: !prev[entryKey],
        }));
    };

    const togglePreview = (entryKey) => {
        setExpandedPreviewMap((prev) => ({
            ...prev,
            [entryKey]: !prev[entryKey],
        }));
    };

    const renderDiffSummary = (diffSummary) => {
        if (!diffSummary || typeof diffSummary !== "object") return null;

        const linesAdded = Number(diffSummary.lines_added ?? 0);
        const linesRemoved = Number(diffSummary.lines_removed ?? 0);
        const filesModified = Number(diffSummary.files_modified ?? 0);
        const filesAdded = Number(diffSummary.files_added ?? 0);
        const filesDeleted = Number(diffSummary.files_deleted ?? 0);

        const hasValues =
            linesAdded > 0 ||
            linesRemoved > 0 ||
            filesModified > 0 ||
            filesAdded > 0 ||
            filesDeleted > 0;

        if (!hasValues) return null;

        const details = [];
        if (filesModified > 0) details.push(`${filesModified} modified`);
        if (filesAdded > 0) details.push(`${filesAdded} added`);
        if (filesDeleted > 0) details.push(`${filesDeleted} deleted`);

        return (
            <div className="mt-2 flex flex-wrap items-center gap-1.5 text-[11px]">
                <span className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 font-medium text-slate-600">
                    <span className="text-emerald-600">+{linesAdded}</span>
                    <span className="text-slate-300">/</span>
                    <span className="text-rose-600">-{linesRemoved}</span>
                </span>
                {details.length > 0 && (
                    <span className="rounded-full border border-violet-100 bg-violet-50/70 px-2 py-0.5 text-violet-700">
                        {details.join(" · ")}
                    </span>
                )}
            </div>
        );
    };

    const renderVerificationBadges = (verification, entryKey) => {
        if (!verification || typeof verification !== "object") return null;

        const hasCheckFlags = VERIFICATION_CHECKS.some(
            ({ key }) => typeof verification[key] === "boolean"
        );
        const hasPhase2Fields =
            typeof verification.browser_check_skipped === "boolean" ||
            typeof verification.browser_ok === "boolean";
        const errors = Array.isArray(verification.errors) ? verification.errors : [];
        const consoleErrors = Array.isArray(verification.console_errors)
            ? verification.console_errors
            : [];
        const networkErrors = Array.isArray(verification.network_errors)
            ? verification.network_errors
            : [];
        const visualIssues = Array.isArray(verification.visual_issues)
            ? verification.visual_issues
            : [];
        const visualSummary =
            typeof verification.visual_summary === "string"
                ? verification.visual_summary.trim()
                : "";

        const issueCount =
            errors.length +
            consoleErrors.length +
            networkErrors.length +
            visualIssues.length;
        const hasDetails = issueCount > 0 || Boolean(visualSummary);

        if (!hasCheckFlags && !hasPhase2Fields && !hasDetails) return null;

        const isExpanded = Boolean(expandedErrorMap[entryKey]);
        const browserSkipped = verification.browser_check_skipped === true;
        const browserPassed = Boolean(verification.browser_ok);
        const visualPassed =
            typeof verification.visual_ok === "boolean" ? verification.visual_ok : true;

        const pillClass = (passed) =>
            passed
                ? "inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                : "inline-flex items-center gap-1 rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700";

        return (
            <div className="mt-2.5 space-y-2">
                {(hasCheckFlags || hasPhase2Fields) && (
                    <div className="flex flex-wrap items-center gap-1.5">
                        {VERIFICATION_CHECKS.map(({ key, label }) => {
                            if (!hasCheckFlags) return null;
                            const passed = Boolean(verification[key]);
                            return (
                                <span key={key} className={pillClass(passed)}>
                                    <span>{passed ? "✓" : "✕"}</span>
                                    <span>{label}</span>
                                </span>
                            );
                        })}

                        {hasPhase2Fields &&
                            (browserSkipped ? (
                                <span className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">
                                    Visual: skipped
                                </span>
                            ) : (
                                <>
                                    <span className={pillClass(browserPassed)}>
                                        <span>{browserPassed ? "✓" : "✕"}</span>
                                        <span>Browser</span>
                                    </span>
                                    <span className={pillClass(visualPassed)}>
                                        <span>{visualPassed ? "✓" : "✕"}</span>
                                        <span>Visual</span>
                                    </span>
                                </>
                            ))}
                    </div>
                )}

                {hasDetails && (
                    <div>
                        <button
                            type="button"
                            onClick={() => toggleVerificationErrors(entryKey)}
                            className={
                                issueCount > 0
                                    ? "text-[11px] font-medium text-rose-600 underline decoration-rose-300 underline-offset-2 transition hover:text-rose-700"
                                    : "text-[11px] font-medium text-violet-600 underline decoration-violet-300 underline-offset-2 transition hover:text-violet-700"
                            }
                        >
                            {issueCount > 0
                                ? isExpanded
                                    ? `Hide verification details (${issueCount})`
                                    : `Show verification details (${issueCount})`
                                : isExpanded
                                  ? "Hide visual details"
                                  : "Show visual details"}
                        </button>
                        {isExpanded && (
                            <div
                                className={`mt-1.5 space-y-2 rounded-xl border p-2.5 text-[11px] ${
                                    issueCount > 0
                                        ? "border-rose-200 bg-rose-50/80 text-rose-800"
                                        : "border-violet-100 bg-violet-50/60 text-slate-700"
                                }`}
                            >
                                {visualSummary && (
                                    <div>
                                        <p className="font-semibold text-slate-700">
                                            Visual Summary
                                        </p>
                                        <p className="mt-0.5 whitespace-pre-wrap break-words text-slate-600">
                                            {visualSummary}
                                        </p>
                                    </div>
                                )}

                                {visualIssues.length > 0 && (
                                    <div>
                                        <p className="font-semibold text-rose-700">
                                            Visual Issues
                                        </p>
                                        <ul className="mt-0.5 list-disc space-y-0.5 pl-4">
                                            {visualIssues.map((item, idx) => (
                                                <li
                                                    key={`${entryKey}-visual-${idx}`}
                                                    className="whitespace-pre-wrap break-words"
                                                >
                                                    {String(item)}
                                                </li>
                                            ))}
                                        </ul>
                                    </div>
                                )}

                                {consoleErrors.length > 0 && (
                                    <div>
                                        <p className="font-semibold text-rose-700">
                                            Console Errors
                                        </p>
                                        <ul className="mt-0.5 space-y-0.5">
                                            {consoleErrors.map((errText, idx) => (
                                                <li
                                                    key={`${entryKey}-console-${idx}`}
                                                    className="whitespace-pre-wrap break-words font-mono"
                                                >
                                                    {String(errText)}
                                                </li>
                                            ))}
                                        </ul>
                                    </div>
                                )}

                                {networkErrors.length > 0 && (
                                    <div>
                                        <p className="font-semibold text-rose-700">
                                            Network Errors
                                        </p>
                                        <ul className="mt-0.5 space-y-0.5">
                                            {networkErrors.map((errText, idx) => (
                                                <li
                                                    key={`${entryKey}-network-${idx}`}
                                                    className="whitespace-pre-wrap break-words font-mono"
                                                >
                                                    {String(errText)}
                                                </li>
                                            ))}
                                        </ul>
                                    </div>
                                )}

                                {errors.length > 0 && (
                                    <div>
                                        <p className="font-semibold text-rose-700">
                                            Verification Errors
                                        </p>
                                        <ul className="mt-0.5 space-y-0.5">
                                            {errors.map((errText, idx) => (
                                                <li
                                                    key={`${entryKey}-err-${idx}`}
                                                    className="whitespace-pre-wrap break-words font-mono"
                                                >
                                                    {String(errText)}
                                                </li>
                                            ))}
                                        </ul>
                                    </div>
                                )}
                            </div>
                        )}
                    </div>
                )}
            </div>
        );
    };

    const renderScreenshotPreview = (entry, entryKey) => {
        if (entry?.has_screenshot !== true || !oplId || !userId || !(Number(entry.iteration) > 0)) {
            return null;
        }

        const isExpanded = Boolean(expandedPreviewMap[entryKey]);
        const hasError = Boolean(previewErrorMap[entryKey]);
        const url = isExpanded
            ? getRefinementScreenshotUrl(oplId, entry.iteration, userId)
            : "";

        return (
            <div className="mt-2.5">
                <button
                    type="button"
                    onClick={() => togglePreview(entryKey)}
                    className="inline-flex items-center gap-1 rounded-lg border border-violet-200 bg-violet-50/70 px-2.5 py-1 text-[11px] font-medium text-violet-700 transition hover:bg-violet-100/80"
                >
                    <span>{isExpanded ? "Hide Preview" : "Show Preview"}</span>
                </button>

                {isExpanded && (
                    <div className="mt-2">
                        {hasError ? (
                            <p className="text-[11px] text-slate-500">
                                Preview image unavailable.
                            </p>
                        ) : (
                            <a
                                href={url}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="group inline-flex flex-col items-start gap-1"
                            >
                                <img
                                    src={url}
                                    alt={`Rendered preview for v${entry.iteration}`}
                                    loading="lazy"
                                    className="max-h-60 w-auto rounded-lg border border-violet-100 bg-white object-contain shadow-xs transition group-hover:border-violet-300"
                                    onError={() =>
                                        setPreviewErrorMap((prev) => ({
                                            ...prev,
                                            [entryKey]: true,
                                        }))
                                    }
                                />
                                <span className="text-[11px] font-medium text-violet-600 group-hover:underline">
                                    Open full size ↗
                                </span>
                            </a>
                        )}
                    </div>
                )}
            </div>
        );
    };

    const toolbarButtonClass =
        "rounded-xl border border-violet-200 bg-white px-3 py-1.5 text-xs font-semibold text-violet-700 transition hover:bg-violet-50 disabled:cursor-not-allowed disabled:opacity-50";

    const visibleHistory = isLoadingHistory ? [] : history;
    const activeStepLabel = liveProgress?.step
        ? STEP_LABELS[liveProgress.step] || liveProgress.step
        : "Working";

    return (
        <div className="flex h-full min-h-0 flex-col overflow-hidden rounded-2xl border border-violet-100 bg-white/80 shadow-sm">
            {/* Header bar */}
            <div
                className={`flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-violet-100 bg-violet-50/40 ${sectionPad}`}
            >
                <div className="flex items-center gap-2">
                    <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-xl bg-gradient-to-br from-violet-400 to-fuchsia-400 text-white shadow-sm">
                        <svg
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                            className="h-4 w-4"
                            aria-hidden="true"
                        >
                            <path d="M12 3l1.9 5.8a2 2 0 0 0 1.3 1.3L21 12l-5.8 1.9a2 2 0 0 0-1.3 1.3L12 21l-1.9-5.8a2 2 0 0 0-1.3-1.3L3 12l5.8-1.9a2 2 0 0 0 1.3-1.3L12 3z" />
                        </svg>
                    </span>
                    <h3 className="text-sm font-semibold text-slate-800">Refine App</h3>
                </div>

                <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium">
                    <span className="rounded-full border border-violet-200 bg-white px-2.5 py-0.5 text-violet-700">
                        {activeIteration > 0 ? `Active: v${activeIteration}` : "Active: Original"}
                    </span>
                    <span className="rounded-full border border-fuchsia-200 bg-fuchsia-50/70 px-2.5 py-0.5 text-fuchsia-700">
                        Iterations: {refinementIterations}
                    </span>
                    {revertCount > 0 && (
                        <span className="rounded-full border border-amber-200 bg-amber-50 px-2.5 py-0.5 text-amber-700">
                            Reverts: {revertCount}
                        </span>
                    )}
                </div>
            </div>

            {/* Action toolbar */}
            <div
                className={`flex shrink-0 flex-wrap items-center gap-2 border-b border-violet-100 bg-white/70 ${sectionPad}`}
            >
                <button
                    type="button"
                    onClick={() => setPendingAction("revert")}
                    disabled={!canRevert || isBusy}
                    className={toolbarButtonClass}
                >
                    Undo Last Change
                </button>
                <button
                    type="button"
                    onClick={() => setPendingAction("reset")}
                    disabled={activeIteration <= 0 || isBusy}
                    className="rounded-xl border border-amber-200 bg-amber-50/70 px-3 py-1.5 text-xs font-semibold text-amber-700 transition hover:bg-amber-100/80 disabled:cursor-not-allowed disabled:opacity-50"
                >
                    Reset to Original
                </button>

                <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
                    <div
                        className="inline-flex items-center gap-1.5 rounded-xl border border-violet-100 bg-violet-50/50 px-2.5 py-1"
                        title="Run Layer 2 Playwright headless browser & Gemini Vision check after edits (toggle off for faster ~3s Layer-1-only tweaks)"
                    >
                        <span className="text-[11px] font-semibold text-slate-700">
                            Visual Check
                        </span>
                        <button
                            type="button"
                            role="switch"
                            aria-checked={runBrowserCheck}
                            aria-label="Visual Check"
                            disabled={isBusy}
                            onClick={() => setRunBrowserCheck((prev) => !prev)}
                            title="Run Layer 2 Playwright headless browser & Gemini Vision check after edits (toggle off for faster ~3s Layer-1-only tweaks)"
                            className={`relative inline-flex h-5 w-9 shrink-0 cursor-pointer items-center rounded-full transition-colors focus:outline-none focus:ring-2 focus:ring-violet-300 disabled:cursor-not-allowed disabled:opacity-50 ${
                                runBrowserCheck ? "bg-violet-500" : "bg-slate-300"
                            }`}
                        >
                            <span
                                className={`inline-block h-3.5 w-3.5 transform rounded-full bg-white shadow-sm transition-transform ${
                                    runBrowserCheck ? "translate-x-5" : "translate-x-0.5"
                                }`}
                            />
                        </button>
                    </div>

                    <label
                        className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-600"
                        title="Gemini model used for code refinement"
                    >
                        <span>Code</span>
                        <select
                            aria-label="Code model"
                            title="Gemini model used for code refinement"
                            value={selectedModel}
                            onChange={handleCodeModelChange}
                            disabled={isBusy || availableModels.length === 0}
                            className="max-w-[165px] rounded-xl border border-violet-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 focus:border-violet-400 focus:outline-none focus:ring-2 focus:ring-violet-200 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:opacity-50"
                        >
                            {availableModels.length === 0 ? (
                                <option value="">Default</option>
                            ) : (
                                availableModels.map((modelName) => (
                                    <option key={modelName} value={modelName}>
                                        {modelName}
                                    </option>
                                ))
                            )}
                        </select>
                    </label>

                    <label
                        className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-slate-600"
                        title={
                            runBrowserCheck
                                ? "Gemini model used for visual screenshot review"
                                : "Enable Visual Check to select a vision model"
                        }
                    >
                        <span className={!runBrowserCheck ? "opacity-50" : ""}>
                            Vision
                        </span>
                        <select
                            aria-label="Vision model"
                            title={
                                runBrowserCheck
                                    ? "Gemini model used for visual screenshot review"
                                    : "Enable Visual Check to select a vision model"
                            }
                            value={selectedVisionModel}
                            onChange={handleVisionModelChange}
                            disabled={
                                isBusy || !runBrowserCheck || availableModels.length === 0
                            }
                            className="max-w-[165px] rounded-xl border border-violet-200 bg-white px-2 py-1 text-[11px] font-medium text-slate-700 focus:border-violet-400 focus:outline-none focus:ring-2 focus:ring-violet-200 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:opacity-50"
                        >
                            {availableModels.length === 0 ? (
                                <option value="">Default</option>
                            ) : (
                                availableModels.map((modelName) => (
                                    <option key={modelName} value={modelName}>
                                        {modelName}
                                    </option>
                                ))
                            )}
                        </select>
                    </label>
                </div>
            </div>

            {/* Inline confirmation bar */}
            {(pendingAction === "revert" || pendingAction === "reset") && (
                <div
                    className={`flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-amber-200 bg-amber-50/90 ${sectionPad}`}
                >
                    <p className="text-xs font-medium text-amber-900">
                        {pendingAction === "revert"
                            ? "Undo the last change and restore the previous version? History will be preserved."
                            : "Reset to the original generated version (v0)? History will be preserved."}
                    </p>
                    <div className="flex items-center gap-2">
                        <button
                            type="button"
                            onClick={handleConfirmAction}
                            disabled={isApplyingAction}
                            className="rounded-lg bg-amber-600 px-3 py-1 text-xs font-semibold text-white transition hover:bg-amber-700 disabled:cursor-not-allowed disabled:opacity-60"
                        >
                            {isApplyingAction
                                ? "Applying..."
                                : pendingAction === "revert"
                                  ? "Confirm Undo"
                                  : "Confirm Reset"}
                        </button>
                        <button
                            type="button"
                            onClick={() => setPendingAction(null)}
                            disabled={isApplyingAction}
                            className="rounded-lg border border-amber-300 bg-white px-3 py-1 text-xs font-semibold text-amber-800 transition hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-60"
                        >
                            Cancel
                        </button>
                    </div>
                </div>
            )}

            {/* Inline error banner */}
            {errorMessage && (
                <div
                    role="alert"
                    className={`flex shrink-0 items-start justify-between gap-2 border-b border-rose-200 bg-rose-50 text-xs text-rose-700 ${sectionPad}`}
                >
                    <span className="whitespace-pre-wrap break-words">{errorMessage}</span>
                    <button
                        type="button"
                        onClick={() => setErrorMessage("")}
                        aria-label="Dismiss error"
                        className="shrink-0 rounded-md px-1.5 py-0.5 font-semibold text-rose-600 transition hover:bg-rose-100 hover:text-rose-800"
                    >
                        ✕
                    </button>
                </div>
            )}

            {/* Scrollable chat thread */}
            <div
                ref={threadScrollRef}
                className={`min-h-0 flex-1 space-y-3 overflow-y-auto ${threadPad}`}
            >
                {/* Initial assistant greeting */}
                <div className="flex justify-start">
                    <div className="max-w-[90%] rounded-2xl rounded-tl-md border border-violet-100 bg-violet-50/70 px-3.5 py-2.5 text-sm text-slate-700 shadow-xs">
                        Do you have any comments or changes you&apos;d like me to make to the
                        generated app? (For example: &quot;change the background color to soft
                        light blue&quot; or &quot;add a Teacher Notes field&quot;.)
                    </div>
                </div>

                {isLoadingHistory && (
                    <div className="flex items-center gap-2 rounded-xl border border-violet-100 bg-white/90 px-3.5 py-2.5 text-xs font-medium text-violet-700">
                        <span className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-violet-200 border-t-violet-500" />
                        <span>Loading refinement history...</span>
                    </div>
                )}

                {visibleHistory.map((entry, index) => {
                    const entryKey = `${entry.event_type}-${entry.iteration}-${entry.timestamp || index}`;
                    const formattedTime = formatTime(entry.timestamp);

                    if (entry.event_type === "revert" || entry.event_type === "reset") {
                        const fallbackLabel =
                            entry.event_type === "reset"
                                ? "Reset to original version"
                                : "Reverted last change";
                        return (
                            <div key={entryKey} className="flex justify-center py-0.5">
                                <div className="inline-flex max-w-[92%] flex-wrap items-center justify-center gap-1.5 rounded-full border border-amber-200 bg-amber-50/80 px-3 py-1 text-[11px] font-medium text-amber-800">
                                    <span>{entry.assistant_message || fallbackLabel}</span>
                                    {formattedTime && (
                                        <span className="text-amber-600/80">· {formattedTime}</span>
                                    )}
                                </div>
                            </div>
                        );
                    }

                    const changedFiles = Array.isArray(entry.changed_files)
                        ? entry.changed_files
                        : [];
                    const isReverted = entry.reverted === true;
                    const durationLabel = formatDuration(entry.duration_seconds);
                    const hasToolCount =
                        entry.tool_calls_count !== null &&
                        entry.tool_calls_count !== undefined &&
                        !Number.isNaN(Number(entry.tool_calls_count));
                    const toolCount = hasToolCount ? Number(entry.tool_calls_count) : null;

                    const metaParts = [`v${entry.iteration}`];
                    if (durationLabel) metaParts.push(durationLabel);
                    if (toolCount !== null) {
                        metaParts.push(`${toolCount} tool${toolCount === 1 ? "" : "s"}`);
                    }
                    if (formattedTime) metaParts.push(formattedTime);

                    return (
                        <div key={entryKey} className="space-y-2">
                            {entry.user_message && (
                                <div className="flex justify-end">
                                    <div className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-tr-md bg-gradient-to-r from-violet-100 to-fuchsia-100 px-3.5 py-2 text-sm text-slate-800 shadow-xs">
                                        {entry.user_message}
                                    </div>
                                </div>
                            )}

                            <div className="flex justify-start">
                                <div
                                    className={`w-full max-w-[94%] rounded-2xl rounded-tl-md border border-violet-100 bg-white px-3.5 py-2.5 shadow-xs transition ${
                                        isReverted ? "opacity-65" : ""
                                    }`}
                                >
                                    <div className="mb-1 flex flex-wrap items-center gap-1.5">
                                        <span className="rounded-full bg-violet-100 px-2 py-0.5 text-[11px] font-semibold text-violet-700">
                                            v{entry.iteration}
                                        </span>
                                        {isReverted && (
                                            <span className="rounded-full border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] font-medium text-amber-700">
                                                Reverted
                                            </span>
                                        )}
                                    </div>

                                    <p className="whitespace-pre-wrap break-words text-sm text-slate-700">
                                        {entry.assistant_message}
                                    </p>

                                    {changedFiles.length > 0 && (
                                        <div className="mt-2 flex flex-wrap gap-1.5">
                                            {changedFiles.map((filePath) => (
                                                <span
                                                    key={`${entryKey}-${filePath}`}
                                                    className="rounded-lg border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-[11px] text-slate-600"
                                                >
                                                    {filePath}
                                                </span>
                                            ))}
                                        </div>
                                    )}

                                    {renderDiffSummary(entry.diff_summary)}
                                    {renderVerificationBadges(entry.verification, entryKey)}
                                    {renderScreenshotPreview(entry, entryKey)}

                                    <p className="mt-2 text-[11px] text-slate-400">
                                        {metaParts.join(" · ")}
                                    </p>
                                </div>
                            </div>
                        </div>
                    );
                })}

                {isStreaming && (
                    <div className="space-y-2">
                        {pendingUserMessage && (
                            <div className="flex justify-end">
                                <div className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-tr-md bg-gradient-to-r from-violet-100 to-fuchsia-100 px-3.5 py-2 text-sm text-slate-800 shadow-xs">
                                    {pendingUserMessage}
                                </div>
                            </div>
                        )}

                        <div className="flex justify-start">
                            <div className="flex max-w-[90%] flex-wrap items-center gap-2 rounded-2xl rounded-tl-md border border-violet-200 bg-violet-50/70 px-3.5 py-2.5 text-xs text-slate-700 shadow-xs">
                                <span className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-violet-200 border-t-violet-500" />
                                <span className="rounded-full bg-violet-200/70 px-2 py-0.5 text-[11px] font-semibold text-violet-800">
                                    {activeStepLabel}
                                </span>
                                <span className="font-medium text-slate-700">
                                    {liveProgress?.message || "Refining project..."}
                                </span>
                                {liveProgress?.tool && (
                                    <span className="rounded-md border border-fuchsia-200 bg-white/80 px-1.5 py-0.5 font-mono text-[10px] text-fuchsia-700">
                                        {liveProgress.tool}
                                    </span>
                                )}
                            </div>
                        </div>
                    </div>
                )}
            </div>

            {/* Pinned composer footer */}
            <div className={`shrink-0 border-t border-violet-100 bg-white/90 ${sectionPad}`}>
                <div className="flex items-end gap-2">
                    <textarea
                        value={draft}
                        onChange={(event) => setDraft(event.target.value)}
                        onKeyDown={handleKeyDown}
                        placeholder="Describe a change or fix for the generated app..."
                        rows={2}
                        maxLength={10000}
                        disabled={isBusy || !oplId || !userId}
                        className="min-h-[44px] flex-1 resize-none rounded-xl border border-violet-200 bg-white px-3 py-2 text-sm text-slate-800 placeholder:text-slate-400 focus:border-violet-400 focus:outline-none focus:ring-2 focus:ring-violet-200 disabled:cursor-not-allowed disabled:bg-slate-50 disabled:opacity-60"
                    />
                    <button
                        type="button"
                        onClick={handleSend}
                        disabled={isBusy || !draft.trim() || !oplId || !userId}
                        className="shrink-0 rounded-xl bg-gradient-to-r from-violet-400 to-fuchsia-400 px-4 py-2.5 text-sm font-semibold text-white shadow-sm shadow-violet-200/50 transition hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                        {isStreaming ? "Sending..." : "Send"}
                    </button>
                </div>
            </div>
        </div>
    );
};

export default RefinementChat;
