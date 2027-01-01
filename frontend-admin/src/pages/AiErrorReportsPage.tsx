import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";
import { AdminShell } from "../components/AdminShell";
import { DangerConfirmModal } from "../components/DangerConfirmModal";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import {
  ApiError,
  deleteAdminAiErrorReport,
  getAdminAiErrorReports,
  updateAdminAiErrorReport,
} from "../lib/api";
import type {
  AdminAiErrorReport,
  AdminAiErrorReportReason,
  AdminAiErrorReportStatus,
} from "../lib/types";
import { useToast } from "../toast/ToastProvider";

const STATUS_OPTIONS: Array<{ value: AdminAiErrorReportStatus | "all"; label: string }> = [
  { value: "all", label: "전체" },
  { value: "open", label: "미처리" },
  { value: "resolved", label: "해결됨" },
  { value: "dismissed", label: "무시·보류" },
];

const REASON_LABELS: Record<AdminAiErrorReportReason, string> = {
  wrong_timetable: "시간표·정보 오류",
  misunderstood: "질문 오해",
  wrong_guide: "엉뚱한 안내",
  other: "기타",
};

const REASON_OPTIONS: Array<{ value: AdminAiErrorReportReason | "all"; label: string }> = [
  { value: "all", label: "전체 사유" },
  { value: "wrong_timetable", label: REASON_LABELS.wrong_timetable },
  { value: "misunderstood", label: REASON_LABELS.misunderstood },
  { value: "wrong_guide", label: REASON_LABELS.wrong_guide },
  { value: "other", label: REASON_LABELS.other },
];

const STATUS_BADGE: Record<AdminAiErrorReportStatus, { label: string; className: string }> = {
  open: {
    label: "미처리",
    className: "bg-rose-50 text-rose-700 border border-rose-200",
  },
  resolved: {
    label: "해결됨",
    className: "bg-emerald-50 text-emerald-700 border border-emerald-200",
  },
  dismissed: {
    label: "무시·보류",
    className: "bg-slate-100 text-slate-600 border border-slate-200",
  },
};

function formatKst(iso: string | null): string {
  if (!iso) return "-";
  try {
    return new Intl.DateTimeFormat("ko-KR", {
      timeZone: "Asia/Seoul",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(new Date(iso));
  } catch {
    return iso;
  }
}

function reasonLabel(reason: string): string {
  return REASON_LABELS[reason as AdminAiErrorReportReason] ?? reason;
}

export function AiErrorReportsPage() {
  useDocumentTitle("호통 AI 오류 제보");
  const navigate = useNavigate();
  const { logout } = useAuth();
  const { showToast } = useToast();

  const [reports, setReports] = useState<AdminAiErrorReport[]>([]);
  const [statusFilter, setStatusFilter] = useState<AdminAiErrorReportStatus | "all">("open");
  const [reasonFilter, setReasonFilter] = useState<AdminAiErrorReportReason | "all">("all");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [selected, setSelected] = useState<AdminAiErrorReport | null>(null);
  const [editStatus, setEditStatus] = useState<AdminAiErrorReportStatus>("open");
  const [editNote, setEditNote] = useState("");
  const [saving, setSaving] = useState(false);

  const [deleteTarget, setDeleteTarget] = useState<AdminAiErrorReport | null>(null);
  const [deleting, setDeleting] = useState(false);

  const handleUnauthorized = useCallback(async () => {
    await logout();
    navigate("/login", { replace: true, state: { from: "/ai/reports" } });
  }, [logout, navigate]);

  const loadReports = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const items = await getAdminAiErrorReports({
        status: statusFilter,
        reason: reasonFilter,
        limit: 100,
      });
      setReports(items);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        await handleUnauthorized();
        return;
      }
      setError(err instanceof ApiError ? err.message : "오류 제보 목록을 불러오지 못했습니다.");
    } finally {
      setLoading(false);
    }
  }, [statusFilter, reasonFilter, handleUnauthorized]);

  useEffect(() => {
    void loadReports();
  }, [loadReports]);

  function openDetail(report: AdminAiErrorReport) {
    setSelected(report);
    setEditStatus(report.status);
    setEditNote(report.admin_note ?? "");
  }

  async function handleSave() {
    if (!selected || saving) return;
    setSaving(true);
    try {
      const updated = await updateAdminAiErrorReport(selected.id, {
        status: editStatus,
        admin_note: editNote,
      });
      setSelected(updated);
      setReports((prev) =>
        prev
          .map((item) => (item.id === updated.id ? updated : item))
          .filter((item) => statusFilter === "all" || item.status === statusFilter)
      );
      showToast("제보 상태를 저장했습니다.");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(err instanceof ApiError ? err.message : "저장에 실패했습니다.", "error");
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete() {
    if (!deleteTarget || deleting) return;
    setDeleting(true);
    try {
      await deleteAdminAiErrorReport(deleteTarget.id);
      setReports((prev) => prev.filter((item) => item.id !== deleteTarget.id));
      if (selected?.id === deleteTarget.id) {
        setSelected(null);
      }
      setDeleteTarget(null);
      showToast("오류 제보를 삭제했습니다.");
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(err instanceof ApiError ? err.message : "삭제에 실패했습니다.", "error");
    } finally {
      setDeleting(false);
    }
  }

  return (
    <AdminShell
      title="호통 AI 오류 제보"
      description="사용자가 동의 하에 제보한 대화 오류와 AI 조회 과정을 확인하고 처리합니다."
      actions={
        <button
          type="button"
          onClick={() => void loadReports()}
          className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50"
        >
          새로고침
        </button>
      }
    >
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1.5">
          {STATUS_OPTIONS.map((opt) => {
            const active = statusFilter === opt.value;
            return (
              <button
                key={opt.value}
                type="button"
                onClick={() => setStatusFilter(opt.value)}
                className={`rounded-lg px-3 py-1.5 text-sm font-medium transition ${
                  active
                    ? "bg-slate-900 text-white"
                    : "border border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                }`}
              >
                {opt.label}
              </button>
            );
          })}
        </div>

        <select
          value={reasonFilter}
          onChange={(e) => setReasonFilter(e.target.value as AdminAiErrorReportReason | "all")}
          className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-700"
        >
          {REASON_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
      </div>

      {error && (
        <div className="mb-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {error}
        </div>
      )}

      {loading ? (
        <div className="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-500">
          오류 제보를 불러오는 중...
        </div>
      ) : reports.length === 0 ? (
        <div className="rounded-2xl border border-slate-200 bg-white p-10 text-center text-sm text-slate-500">
          표시할 오류 제보가 없습니다.
        </div>
      ) : (
        <div className="space-y-3">
          {reports.map((report) => {
            const badge = STATUS_BADGE[report.status] ?? STATUS_BADGE.open;
            return (
              <div
                key={report.id}
                onClick={() => openDetail(report)}
                className="cursor-pointer rounded-2xl border border-slate-200 bg-white p-4 transition hover:border-slate-300 hover:shadow-sm"
              >
                <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-xs font-semibold text-slate-400">#{report.id}</span>
                    <span
                      className={`inline-flex items-center rounded-full px-2.5 py-0.5 text-xs font-medium ${badge.className}`}
                    >
                      {badge.label}
                    </span>
                    <span className="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 text-xs font-medium text-slate-700">
                      {reasonLabel(report.reason)}
                    </span>
                    {report.campus && (
                      <span className="text-xs text-slate-500">{report.campus}캠퍼스</span>
                    )}
                    {report.platform && (
                      <span className="text-xs text-slate-400">
                        {report.platform}
                        {report.app_version ? ` ${report.app_version}` : ""}
                      </span>
                    )}
                  </div>
                  <span className="text-xs text-slate-400">{formatKst(report.created_at)}</span>
                </div>

                <p className="text-sm font-semibold text-slate-900">
                  Q. {report.user_message}
                </p>
                <p className="mt-1 line-clamp-2 text-sm text-slate-600">
                  A. {report.ai_answer}
                </p>

                {report.comment && (
                  <div className="mt-2 rounded-lg bg-amber-50/70 px-3 py-2 text-xs text-amber-900">
                    메모: {report.comment}
                  </div>
                )}

                <div className="mt-2.5 flex flex-wrap items-center gap-3 text-xs text-slate-400">
                  <span>이전 대화 {report.history.length}건</span>
                  <span>생각 과정 {report.steps.length}단계</span>
                  <span>카드 {report.cards.length}개</span>
                  {report.admin_note && (
                    <span className="text-emerald-700">관리자 메모 있음</span>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {selected &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
            onClick={() => !saving && setSelected(null)}
          >
            <div
              className="max-h-[90vh] w-full max-w-3xl overflow-y-auto rounded-2xl bg-white p-6 shadow-xl"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="mb-4 flex items-start justify-between gap-4 border-b border-slate-100 pb-4">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <h2 className="text-lg font-bold text-slate-900">
                      오류 제보 #{selected.id}
                    </h2>
                    <span className="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-2.5 py-0.5 text-xs font-medium text-slate-700">
                      {reasonLabel(selected.reason)}
                    </span>
                  </div>
                  <p className="mt-1 text-xs text-slate-500">
                    접수: {formatKst(selected.created_at)}
                    {selected.campus ? ` · ${selected.campus}캠퍼스` : ""}
                    {selected.platform ? ` · ${selected.platform}` : ""}
                    {selected.app_version ? ` ${selected.app_version}` : ""}
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setSelected(null)}
                  className="rounded-lg px-2 py-1 text-sm text-slate-400 hover:bg-slate-100 hover:text-slate-600"
                >
                  닫기
                </button>
              </div>

              <div className="space-y-4">
                {selected.comment && (
                  <div className="rounded-xl border border-amber-200 bg-amber-50 p-3.5">
                    <div className="text-xs font-semibold text-amber-800">사용자 메모</div>
                    <p className="mt-1 whitespace-pre-wrap text-sm text-amber-950">
                      {selected.comment}
                    </p>
                  </div>
                )}

                <div className="rounded-xl border border-slate-200 bg-slate-50 p-3.5">
                  <div className="text-xs font-semibold text-slate-500">사용자 질문</div>
                  <p className="mt-1 whitespace-pre-wrap text-sm font-medium text-slate-900">
                    {selected.user_message}
                  </p>
                </div>

                <div className="rounded-xl border border-slate-200 bg-white p-3.5">
                  <div className="text-xs font-semibold text-slate-500">AI 답변</div>
                  <p className="mt-1 whitespace-pre-wrap text-sm text-slate-800">
                    {selected.ai_answer}
                  </p>
                </div>

                {selected.history.length > 0 && (
                  <div className="rounded-xl border border-slate-200 p-3.5">
                    <div className="mb-2 text-xs font-semibold text-slate-500">
                      직전 대화 ({selected.history.length}건)
                    </div>
                    <div className="space-y-1.5">
                      {selected.history.map((item, idx) => (
                        <div key={idx} className="text-xs text-slate-700">
                          <span className="mr-1.5 font-semibold text-slate-500">
                            {item.role === "user" ? "사용자" : "호통"}:
                          </span>
                          <span className="whitespace-pre-wrap">{item.text}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {selected.steps.length > 0 && (
                  <div className="rounded-xl border border-slate-200 p-3.5">
                    <div className="mb-2 text-xs font-semibold text-slate-500">
                      AI 조회·생각 과정 ({selected.steps.length}단계)
                    </div>
                    <div className="space-y-1.5">
                      {selected.steps.map((step, idx) => (
                        <div
                          key={`${step.id}-${idx}`}
                          className="flex flex-wrap items-baseline justify-between gap-2 rounded-lg bg-slate-50 px-3 py-1.5 text-xs"
                        >
                          <div>
                            <span className="font-medium text-slate-800">{step.label}</span>
                            {step.detail && (
                              <span className="ml-2 text-slate-500">{step.detail}</span>
                            )}
                          </div>
                          {step.elapsed_ms != null && (
                            <span className="text-slate-400">{step.elapsed_ms}ms</span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {selected.cards.length > 0 && (
                  <div className="rounded-xl border border-slate-200 p-3.5">
                    <div className="mb-2 text-xs font-semibold text-slate-500">
                      표시된 카드 ({selected.cards.length}개)
                    </div>
                    <div className="space-y-1.5">
                      {selected.cards.map((card, idx) => (
                        <div key={idx} className="text-xs text-slate-700">
                          <span className="mr-2 rounded bg-slate-100 px-1.5 py-0.5 font-mono text-[11px] text-slate-600">
                            {card.type}
                          </span>
                          <span className="font-medium">{card.title}</span>
                          {card.subtitle && (
                            <span className="ml-1.5 text-slate-500">· {card.subtitle}</span>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                <div className="rounded-xl border border-slate-200 bg-slate-50 p-4">
                  <div className="mb-2 text-xs font-semibold text-slate-600">처리 상태</div>
                  <div className="flex flex-wrap gap-2">
                    {(["open", "resolved", "dismissed"] as AdminAiErrorReportStatus[]).map(
                      (st) => (
                        <button
                          key={st}
                          type="button"
                          onClick={() => setEditStatus(st)}
                          className={`rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                            editStatus === st
                              ? "bg-slate-900 text-white"
                              : "border border-slate-300 bg-white text-slate-700 hover:bg-slate-100"
                          }`}
                        >
                          {STATUS_BADGE[st].label}
                        </button>
                      )
                    )}
                  </div>

                  <label className="mt-3 block text-xs font-semibold text-slate-600">
                    관리자 메모
                  </label>
                  <textarea
                    value={editNote}
                    onChange={(e) => setEditNote(e.target.value)}
                    rows={2}
                    maxLength={1000}
                    placeholder="원인 분석이나 수정 커밋 메모를 남겨두세요."
                    className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800"
                  />

                  <div className="mt-4 flex items-center justify-between">
                    <button
                      type="button"
                      onClick={() => setDeleteTarget(selected)}
                      className="rounded-lg border border-rose-200 bg-white px-3 py-1.5 text-xs font-medium text-rose-600 hover:bg-rose-50"
                    >
                      삭제
                    </button>
                    <div className="flex items-center gap-2">
                      {selected.reviewed_at && (
                        <span className="text-xs text-slate-400">
                          처리: {formatKst(selected.reviewed_at)}
                        </span>
                      )}
                      <button
                        type="button"
                        disabled={saving}
                        onClick={() => void handleSave()}
                        className="rounded-lg bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                      >
                        {saving ? "저장 중..." : "저장"}
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </div>,
          document.body
        )}

      {deleteTarget && (
        <DangerConfirmModal
          title="오류 제보 삭제"
          confirmLabel="삭제"
          busy={deleting}
          onClose={() => setDeleteTarget(null)}
          onConfirm={() => void handleDelete()}
        >
          <p className="text-sm text-slate-600">
            #{deleteTarget.id} 오류 제보를 영구적으로 삭제합니다.
          </p>
        </DangerConfirmModal>
      )}
    </AdminShell>
  );
}
