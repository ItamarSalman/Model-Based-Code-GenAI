import { useEffect, useRef, useState } from "react";
import {
    downloadGeneratedProject,
    downloadOriginalProject,
    downloadStoredProject,
    getRefinementHistory,
    launchProjectInVscode,
    launchStoredProjectInVscode,
    resetRefinementToOriginal,
    revertLastRefinement,
    streamRefineProject,
} from "../../services/UserService";
import OpenInVscodeButton from "../OpenInVscodeButton";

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

const triggerDownloadBlob = (blob, targetFilename) => {
    if (!blob) return;
    const url = window.URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = targetFilename || "project.zip";
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(url);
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
    downloadId = null,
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
    const [hasOriginal, setHasOriginal] = useState(false);
    const [localDownloadId, setLocalDownloadId] = useState(null);
    const [currentFilename, setCurrentFilename] = useState(() => toZipFilename(filename));
    const [draft, setDraft] = useState("");
    const [isStreaming, setIsStreaming] = useState(false);
    const [isApplyingAction, setIsApplyingAction] = useState(false);
    const [pendingAction, setPendingAction] = useState(null);
    const [pendingUserMessage, setPendingUserMessage] = useState("");
    const [liveProgress, setLiveProgress] = useState(null);
    const [errorMessage, setErrorMessage] = useState("");
    const [isDownloadingOriginal, setIsDownloadingOriginal] = useState(false);
    const [isDownloadingLatest, setIsDownloadingLatest] = useState(false);
    const [expandedErrorMap, setExpandedErrorMap] = useState({});

    const chatAbortRef = useRef(null);
    const actionAbortRef = useRef(null);
    const activeOplRef = useRef(oplId);
    const threadScrollRef = useRef(null);
    const isMountedRef = useRef(true);
    const filenameRef = useRef(filename);

    const isLoadingHistory = Boolean(requestKey) && loadedKey !== requestKey;
    const isBusy = isLoadingHistory || isStreaming || isApplyingAction;
    const effectiveDownloadId = localDownloadId || downloadId || null;
    const displayFilename = currentFilename || toZipFilename(filename) || "project.zip";

    const sectionPad = compact ? "px-3.5 py-2.5" : "px-4 py-3";
    const threadPad = compact ? "p-3.5" : "p-4";
    const latestDownloadLabel = activeIteration > 0 ? "Download Updated ZIP" : "Download Latest";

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
                    setHistory(Array.isArray(data.history) ? data.history : []);
                    setActiveIteration(Number(data.active_iteration ?? 0));
                    setRefinementIterations(Number(data.refinement_iterations ?? 0));
                    setRevertCount(Number(data.revert_count ?? 0));
                    setCanRevert(Boolean(data.can_revert));
                    setHasOriginal(Boolean(data.has_original));
                    setLocalDownloadId(null);
                    setCurrentFilename(
                        toZipFilename(data.file_name) || toZipFilename(filenameRef.current)
                    );
                    setErrorMessage("");
                    setPendingAction(null);
                    setExpandedErrorMap({});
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

    const launchLatest = () => {
        if (effectiveDownloadId) {
            return launchProjectInVscode(effectiveDownloadId, userId);
        }
        return launchStoredProjectInVscode(oplId, userId);
    };

    const handleDownloadOriginal = async () => {
        if (isBusy || isDownloadingOriginal || !oplId || !userId) return;
        setIsDownloadingOriginal(true);
        setErrorMessage("");

        try {
            const result = await downloadOriginalProject(oplId, userId, displayFilename);
            if (!isMountedRef.current) return;
            if (!result?.blob) {
                setErrorMessage("Original project archive is unavailable.");
                return;
            }
            triggerDownloadBlob(result.blob, result.filename || displayFilename);
        } catch (err) {
            if (isMountedRef.current && err?.name !== "AbortError") {
                setErrorMessage(err?.message || "Failed to download original project.");
            }
        } finally {
            if (isMountedRef.current) {
                setIsDownloadingOriginal(false);
            }
        }
    };

    const handleDownloadLatest = async () => {
        if (isBusy || isDownloadingLatest || !oplId || !userId) return;
        setIsDownloadingLatest(true);
        setErrorMessage("");

        try {
            const result = effectiveDownloadId
                ? await downloadGeneratedProject(effectiveDownloadId, userId, displayFilename)
                : await downloadStoredProject(oplId, userId, displayFilename);
            if (!isMountedRef.current) return;
            if (!result?.blob) {
                setErrorMessage("Project archive is unavailable.");
                return;
            }
            triggerDownloadBlob(result.blob, result.filename || displayFilename);
        } catch (err) {
            if (isMountedRef.current && err?.name !== "AbortError") {
                setErrorMessage(err?.message || "Failed to download project archive.");
            }
        } finally {
            if (isMountedRef.current) {
                setIsDownloadingLatest(false);
            }
        }
    };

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
            if (typeof data.has_original === "boolean") {
                setHasOriginal(data.has_original);
            }
            setLocalDownloadId(nextDownloadId);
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
                        reverted: false,
                    };

                    setHistory((prev) => [...prev, newEntry]);
                    setActiveIteration(nextActive);
                    setRefinementIterations(nextIterations);
                    setRevertCount(nextReverts);
                    setCanRevert(Boolean(payload?.can_revert));
                    setHasOriginal(true);
                    setLocalDownloadId(nextDownloadId);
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

    const toggleVerificationErrors = (entryKey) => {
        setExpandedErrorMap((prev) => ({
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
        const errors = Array.isArray(verification.errors) ? verification.errors : [];

        if (!hasCheckFlags && errors.length === 0) return null;

        const isExpanded = Boolean(expandedErrorMap[entryKey]);

        return (
            <div className="mt-2.5 space-y-2">
                {hasCheckFlags && (
                    <div className="flex flex-wrap items-center gap-1.5">
                        {VERIFICATION_CHECKS.map(({ key, label }) => {
                            const passed = Boolean(verification[key]);
                            return (
                                <span
                                    key={key}
                                    className={
                                        passed
                                            ? "inline-flex items-center gap-1 rounded-full border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700"
                                            : "inline-flex items-center gap-1 rounded-full border border-rose-200 bg-rose-50 px-2 py-0.5 text-[11px] font-medium text-rose-700"
                                    }
                                >
                                    <span>{passed ? "✓" : "✕"}</span>
                                    <span>{label}</span>
                                </span>
                            );
                        })}
                    </div>
                )}

                {errors.length > 0 && (
                    <div>
                        <button
                            type="button"
                            onClick={() => toggleVerificationErrors(entryKey)}
                            className="text-[11px] font-medium text-rose-600 underline decoration-rose-300 underline-offset-2 transition hover:text-rose-700"
                        >
                            {isExpanded
                                ? `Hide verification errors (${errors.length})`
                                : `Show verification errors (${errors.length})`}
                        </button>
                        {isExpanded && (
                            <ul className="mt-1.5 space-y-1 rounded-xl border border-rose-200 bg-rose-50/80 p-2.5 text-[11px] text-rose-700">
                                {errors.map((errText, idx) => (
                                    <li
                                        key={`${entryKey}-err-${idx}`}
                                        className="whitespace-pre-wrap break-words font-mono"
                                    >
                                        {String(errText)}
                                    </li>
                                ))}
                            </ul>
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
                <button
                    type="button"
                    onClick={handleDownloadOriginal}
                    disabled={isBusy || isDownloadingOriginal || !oplId || !userId}
                    title={
                        hasOriginal
                            ? "Download original generated version (v0)"
                            : "Download original project archive"
                    }
                    className="rounded-xl border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50"
                >
                    {isDownloadingOriginal ? "Downloading..." : "Download Original"}
                </button>
                <button
                    type="button"
                    onClick={handleDownloadLatest}
                    disabled={isBusy || isDownloadingLatest || !oplId || !userId}
                    className="rounded-xl bg-gradient-to-r from-violet-400 to-fuchsia-400 px-3 py-1.5 text-xs font-semibold text-white shadow-sm shadow-violet-200/50 transition hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-50"
                >
                    {isDownloadingLatest ? "Downloading..." : latestDownloadLabel}
                </button>
                <OpenInVscodeButton
                    launch={launchLatest}
                    disabled={isBusy || !oplId || !userId}
                    className="rounded-xl border border-violet-300 bg-violet-50 px-3 py-1.5 text-xs font-semibold text-violet-700 transition hover:bg-violet-100 disabled:cursor-not-allowed disabled:opacity-50"
                />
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
                    const isActiveUpdatedTurn =
                        entry.iteration === activeIteration && !isReverted;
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

                                    <p className="mt-2 text-[11px] text-slate-400">
                                        {metaParts.join(" · ")}
                                    </p>

                                    {isActiveUpdatedTurn && (
                                        <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-violet-100 pt-2.5">
                                            <button
                                                type="button"
                                                onClick={handleDownloadLatest}
                                                disabled={
                                                    isBusy ||
                                                    isDownloadingLatest ||
                                                    !oplId ||
                                                    !userId
                                                }
                                                className="rounded-lg bg-gradient-to-r from-violet-400 to-fuchsia-400 px-2.5 py-1 text-xs font-semibold text-white shadow-xs transition hover:brightness-105 disabled:cursor-not-allowed disabled:opacity-50"
                                            >
                                                {isDownloadingLatest
                                                    ? "Downloading..."
                                                    : "Download Updated ZIP"}
                                            </button>
                                            <OpenInVscodeButton
                                                launch={launchLatest}
                                                disabled={isBusy || !oplId || !userId}
                                                className="rounded-lg border border-violet-300 bg-violet-50 px-2.5 py-1 text-xs font-semibold text-violet-700 transition hover:bg-violet-100 disabled:cursor-not-allowed disabled:opacity-50"
                                            />
                                        </div>
                                    )}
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
