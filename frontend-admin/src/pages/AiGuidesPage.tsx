import { type FormEvent, useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router-dom";

import { useAuth } from "../auth/AuthProvider";
import { AdminShell } from "../components/AdminShell";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import {
  ApiError,
  createAdminAiGuide,
  deleteAdminAiGuide,
  deleteAdminAiGuideMiss,
  getAdminAiGuideMisses,
  getAdminAiGuides,
  updateAdminAiGuide,
} from "../lib/api";
import type { AdminAiGuide, AdminAiGuideCategory, AdminAiGuideMiss } from "../lib/types";
import { useToast } from "../toast/ToastProvider";

const CATEGORY_OPTIONS: Array<{ value: AdminAiGuideCategory; label: string }> = [
  { value: "shuttle_fare", label: "셔틀 요금" },
  { value: "boarding_rules", label: "탑승 조건" },
  { value: "academic_calendar", label: "학사일정" },
  { value: "shuttle_policy", label: "셔틀 운영" },
  { value: "city_bus_guide", label: "시내버스" },
  { value: "transfer_guide", label: "환승·이동" },
  { value: "app_guide", label: "앱 안내" },
];

const CATEGORY_LABEL_MAP = new Map<AdminAiGuideCategory, string>(
  CATEGORY_OPTIONS.map((o) => [o.value, o.label])
);

const CATEGORY_BADGE_CLASS: Record<AdminAiGuideCategory, string> = {
  shuttle_fare: "bg-rose-50 text-rose-700 border border-rose-200",
  boarding_rules: "bg-amber-50 text-amber-700 border border-amber-200",
  academic_calendar: "bg-indigo-50 text-indigo-700 border border-indigo-200",
  shuttle_policy: "bg-orange-50 text-orange-700 border border-orange-200",
  city_bus_guide: "bg-sky-50 text-sky-700 border border-sky-200",
  transfer_guide: "bg-teal-50 text-teal-700 border border-teal-200",
  app_guide: "bg-slate-100 text-slate-700 border border-slate-200",
};

interface GuideFormState {
  category: AdminAiGuideCategory;
  title: string;
  keywordsText: string;
  content: string;
  sortOrder: string;
  validFrom: string;
  validUntil: string;
  isActive: boolean;
}

const EMPTY_FORM: GuideFormState = {
  category: "shuttle_fare",
  title: "",
  keywordsText: "",
  content: "",
  sortOrder: "100",
  validFrom: "",
  validUntil: "",
  isActive: true,
};

/** 서버와 같은 KST 날짜(yyyy-MM-dd) */
function todayKst() {
  return new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Seoul" }).format(new Date());
}

function periodStatus(guide: AdminAiGuide): "scheduled" | "expired" | null {
  const today = todayKst();
  if (guide.valid_from && today < guide.valid_from) return "scheduled";
  if (guide.valid_until && today > guide.valid_until) return "expired";
  return null;
}

export function AiGuidesPage() {
  useDocumentTitle("호통 AI 안내·FAQ 관리");
  const navigate = useNavigate();
  const { logout } = useAuth();
  const { showToast } = useToast();

  const [guides, setGuides] = useState<AdminAiGuide[]>([]);
  const [misses, setMisses] = useState<AdminAiGuideMiss[]>([]);
  const [missesError, setMissesError] = useState(false);
  // 답 못한 질문에서 시작한 등록이면 저장 후 그 검색어를 목록에서 지운다.
  const [sourceMiss, setSourceMiss] = useState<AdminAiGuideMiss | null>(null);
  const [selectedCategory, setSelectedCategory] = useState<AdminAiGuideCategory | "all">("all");
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [modalOpen, setModalOpen] = useState(false);
  const [editingGuide, setEditingGuide] = useState<AdminAiGuide | null>(null);
  const [form, setForm] = useState<GuideFormState>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);

  const handleUnauthorized = useCallback(async () => {
    await logout();
    navigate("/login", { replace: true, state: { from: "/ai/guides" } });
  }, [logout, navigate]);

  const loadGuides = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const items = await getAdminAiGuides({
        category: selectedCategory,
        q: search,
      });
      setGuides(items);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      setError(
        reason instanceof ApiError ? reason.message : "안내·FAQ 목록을 불러오지 못했습니다."
      );
    } finally {
      setLoading(false);
    }
  }, [selectedCategory, search, handleUnauthorized]);

  useEffect(() => {
    void loadGuides();
  }, [loadGuides]);

  const loadMisses = useCallback(async () => {
    try {
      setMisses(await getAdminAiGuideMisses());
      setMissesError(false);
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      setMissesError(true);
    }
  }, [handleUnauthorized]);

  useEffect(() => {
    void loadMisses();
  }, [loadMisses]);

  useEffect(() => {
    if (!modalOpen) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape" && !saving) setModalOpen(false);
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [modalOpen, saving]);

  function openCreateModal() {
    setEditingGuide(null);
    setSourceMiss(null);
    setForm({
      ...EMPTY_FORM,
      category: selectedCategory === "all" ? "shuttle_fare" : selectedCategory,
    });
    setModalOpen(true);
  }

  function openCreateFromMiss(miss: AdminAiGuideMiss) {
    setEditingGuide(null);
    setSourceMiss(miss);
    setForm({
      ...EMPTY_FORM,
      category: miss.topic ?? "shuttle_policy",
      title: miss.query,
      keywordsText: miss.query.split(" ").join(", "),
    });
    setModalOpen(true);
  }

  function openEditModal(guide: AdminAiGuide) {
    setEditingGuide(guide);
    setSourceMiss(null);
    setForm({
      category: guide.category,
      title: guide.title,
      keywordsText: guide.keywords.join(", "),
      content: guide.content,
      sortOrder: String(guide.sort_order),
      validFrom: guide.valid_from ?? "",
      validUntil: guide.valid_until ?? "",
      isActive: guide.content.trim() ? guide.is_active : true,
    });
    setModalOpen(true);
  }

  async function handleSave(event: FormEvent) {
    event.preventDefault();
    const title = form.title.trim();
    if (!title) {
      showToast("제목을 입력해 주세요.", "error");
      return;
    }
    const keywords = form.keywordsText
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
    const content = form.content.trim();
    const sortOrder = Number.parseInt(form.sortOrder, 10);
    if (!Number.isFinite(sortOrder) || sortOrder < 0 || sortOrder > 10000) {
      showToast("정렬 순서는 0~10,000 사이 정수로 입력해 주세요.", "error");
      return;
    }
    if (form.validFrom && form.validUntil && form.validUntil < form.validFrom) {
      showToast("종료일은 시작일과 같거나 늦어야 합니다.", "error");
      return;
    }

    setSaving(true);
    try {
      const payload = {
        category: form.category,
        title,
        keywords,
        content,
        is_active: content ? form.isActive : false,
        sort_order: sortOrder,
        valid_from: form.validFrom || null,
        valid_until: form.validUntil || null,
      };
      if (editingGuide) {
        await updateAdminAiGuide(editingGuide.id, payload);
        showToast("안내 항목을 수정했습니다.", "success");
      } else {
        await createAdminAiGuide(payload);
        showToast("안내 항목을 추가했습니다.", "success");
        // 본문이 비어 비활성으로 저장됐다면 아직 답할 수 없으므로 목록에 남겨 둔다.
        if (sourceMiss && content) {
          await deleteAdminAiGuideMiss(sourceMiss.id).catch(() => undefined);
          await loadMisses();
        }
      }
      setModalOpen(false);
      await loadGuides();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(
        reason instanceof ApiError ? reason.message : "안내 항목을 저장하지 못했습니다.",
        "error"
      );
    } finally {
      setSaving(false);
    }
  }

  async function handleToggleActive(guide: AdminAiGuide) {
    if (!guide.content.trim() && !guide.is_active) {
      showToast("본문을 먼저 작성한 뒤 활성화할 수 있습니다.", "error");
      openEditModal(guide);
      return;
    }
    try {
      await updateAdminAiGuide(guide.id, {
        category: guide.category,
        title: guide.title,
        keywords: guide.keywords,
        content: guide.content,
        is_active: !guide.is_active,
        sort_order: guide.sort_order,
        valid_from: guide.valid_from,
        valid_until: guide.valid_until,
      });
      showToast(
        !guide.is_active ? "안내 항목을 활성화했습니다." : "안내 항목을 비활성화했습니다.",
        "success"
      );
      await loadGuides();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(
        reason instanceof ApiError ? reason.message : "상태를 변경하지 못했습니다.",
        "error"
      );
    }
  }

  async function handleDelete(guide: AdminAiGuide) {
    if (!window.confirm(`"${guide.title}" 항목을 삭제할까요?`)) return;
    try {
      await deleteAdminAiGuide(guide.id);
      showToast("안내 항목을 삭제했습니다.", "success");
      await loadGuides();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(
        reason instanceof ApiError ? reason.message : "안내 항목을 삭제하지 못했습니다.",
        "error"
      );
    }
  }

  async function handleDismissMiss(miss: AdminAiGuideMiss) {
    try {
      await deleteAdminAiGuideMiss(miss.id);
      await loadMisses();
    } catch (reason) {
      if (reason instanceof ApiError && reason.status === 401) {
        await handleUnauthorized();
        return;
      }
      showToast(
        reason instanceof ApiError ? reason.message : "검색어를 지우지 못했습니다.",
        "error"
      );
    }
  }

  const activeCount = guides.filter(
    (g) => g.is_active && g.content.trim() && periodStatus(g) === null
  ).length;
  const blankCount = guides.filter((g) => !g.content.trim()).length;

  return (
    <AdminShell
      title="호통 AI 안내·FAQ 관리"
      description="셔틀 요금·탑승 조건·학사일정·분실물 문의처 등 질문성 안내 항목을 관리합니다. 수정 시 공용 캐시가 자동으로 갱신됩니다."
      actions={
        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={loading}
            onClick={() => {
              void loadGuides();
              void loadMisses();
            }}
            className="rounded-xl border border-slate-200 bg-white px-3.5 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
          >
            새로고침
          </button>
          <button
            type="button"
            onClick={openCreateModal}
            className="rounded-xl bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800"
          >
            항목 추가
          </button>
        </div>
      }
    >
      <div className="space-y-4">
        {/* 요약 지표 + 필터/검색 */}
        <section className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className="rounded-lg bg-slate-100 px-2.5 py-1 font-semibold text-slate-700">
                전체 {guides.length}건
              </span>
              <span className="rounded-lg bg-emerald-50 px-2.5 py-1 font-semibold text-emerald-700">
                활성 {activeCount}건
              </span>
              {blankCount > 0 ? (
                <span className="rounded-lg bg-amber-50 px-2.5 py-1 font-semibold text-amber-700">
                  미작성 {blankCount}건
                </span>
              ) : null}
            </div>
            <input
              type="search"
              placeholder="제목·키워드·본문 검색"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="w-full sm:w-64 rounded-xl border border-slate-200 px-3 py-1.5 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-400 focus:outline-none"
            />
          </div>

          <div className="flex flex-wrap gap-1.5">
            <button
              type="button"
              onClick={() => setSelectedCategory("all")}
              className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${
                selectedCategory === "all"
                  ? "bg-slate-900 text-white"
                  : "bg-slate-100 text-slate-600 hover:bg-slate-200"
              }`}
            >
              전체
            </button>
            {CATEGORY_OPTIONS.map((opt) => (
              <button
                key={opt.value}
                type="button"
                onClick={() => setSelectedCategory(opt.value)}
                className={`rounded-lg px-3 py-1.5 text-xs font-semibold transition-colors ${
                  selectedCategory === opt.value
                    ? "bg-slate-900 text-white"
                    : "bg-slate-100 text-slate-600 hover:bg-slate-200"
                }`}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </section>

        {error ? (
          <div className="rounded-2xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-700">
            {error}
          </div>
        ) : null}

        {/* 답 못한 질문 */}
        {missesError ? (
          <p className="px-1 text-xs text-slate-500">답 못한 질문을 불러오지 못했습니다.</p>
        ) : misses.length > 0 ? (
          <section className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
            <h2 className="text-sm font-semibold text-slate-900">답 못한 질문 {misses.length}건</h2>
            <p className="mt-1 text-xs text-slate-500">
              등록된 안내가 없어 답하지 못한 검색어입니다. 90일 동안 다시 나오지 않으면 지워집니다.
            </p>
            <ul className="mt-2 max-h-72 divide-y divide-slate-100 overflow-y-auto">
              {misses.map((miss) => (
                <li key={miss.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <div className="min-w-0">
                    <span className="text-sm text-slate-800">{miss.query}</span>
                    <span className="ml-2 text-xs text-slate-400">
                      {miss.count}회 · 최근{" "}
                      {new Date(miss.last_seen_at).toLocaleDateString("ko-KR", {
                        timeZone: "Asia/Seoul",
                      })}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => openCreateFromMiss(miss)}
                      className="rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      안내로 등록
                    </button>
                    <button
                      type="button"
                      aria-label={`${miss.query} 지우기`}
                      onClick={() => void handleDismissMiss(miss)}
                      className="rounded-lg px-2.5 py-1 text-xs font-medium text-slate-500 hover:bg-slate-100"
                    >
                      지우기
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </section>
        ) : null}

        {/* 목록 */}
        <section className="rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
          {loading && guides.length === 0 ? (
            <p className="py-8 text-center text-sm text-slate-500">불러오는 중...</p>
          ) : guides.length === 0 ? (
            <p className="py-8 text-center text-sm text-slate-500">표시할 안내 항목이 없습니다.</p>
          ) : (
            <div className="divide-y divide-slate-100">
              {guides.map((guide) => {
                const isBlank = !guide.content.trim();
                const period = periodStatus(guide);
                return (
                  <div
                    key={guide.id}
                    className={`py-4 first:pt-1 last:pb-1 transition-opacity ${
                      guide.is_active ? "opacity-100" : "opacity-75"
                    }`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="flex flex-wrap items-center gap-2">
                        <span
                          className={`rounded-md px-2 py-0.5 text-[11px] font-semibold ${
                            CATEGORY_BADGE_CLASS[guide.category]
                          }`}
                        >
                          {CATEGORY_LABEL_MAP.get(guide.category) ?? guide.category}
                        </span>
                        <h3 className="text-sm font-semibold text-slate-900">{guide.title}</h3>
                        {isBlank ? (
                          <span className="rounded-full bg-amber-50 px-2 py-0.5 text-[11px] font-semibold text-amber-700">
                            미작성 · 비활성
                          </span>
                        ) : guide.is_active && period !== null ? (
                          <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
                            {period === "scheduled" ? "예정" : "만료"}
                          </span>
                        ) : guide.is_active ? (
                          <span className="rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold text-emerald-700">
                            활성
                          </span>
                        ) : (
                          <span className="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-semibold text-slate-600">
                            비활성
                          </span>
                        )}
                      </div>

                      <div className="flex items-center gap-2">
                        <button
                          type="button"
                          role="switch"
                          aria-checked={guide.is_active}
                          aria-label={`${guide.title} 활성화`}
                          onClick={() => void handleToggleActive(guide)}
                          className={`relative inline-flex h-6 w-10 shrink-0 items-center rounded-full transition-colors ${
                            guide.is_active ? "bg-emerald-500" : "bg-slate-300"
                          }`}
                        >
                          <span
                            className={`inline-block h-4 w-4 rounded-full bg-white shadow transition-transform ${
                              guide.is_active ? "translate-x-5" : "translate-x-1"
                            }`}
                          />
                        </button>
                        <button
                          type="button"
                          onClick={() => openEditModal(guide)}
                          className="rounded-lg border border-slate-200 px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                        >
                          {isBlank ? "작성" : "수정"}
                        </button>
                        <button
                          type="button"
                          onClick={() => void handleDelete(guide)}
                          className="rounded-lg border border-rose-200 px-2.5 py-1 text-xs font-medium text-rose-600 hover:bg-rose-50"
                        >
                          삭제
                        </button>
                      </div>
                    </div>

                    <p
                      className={`mt-2 text-sm leading-relaxed whitespace-pre-wrap ${
                        isBlank ? "italic text-slate-400" : "text-slate-700"
                      }`}
                    >
                      {isBlank
                        ? "아직 본문이 비어 있습니다. '작성' 버튼을 눌러 내용을 입력하고 활성화하세요."
                        : guide.content}
                    </p>

                    <div className="mt-2 flex flex-wrap items-center gap-2 text-xs text-slate-400">
                      <span>
                        키워드: {guide.keywords.length > 0 ? guide.keywords.join(", ") : "없음"}
                      </span>
                      <span>·</span>
                      <span>순서 {guide.sort_order}</span>
                      {guide.valid_from || guide.valid_until ? (
                        <>
                          <span>·</span>
                          <span>
                            기간 {guide.valid_from ?? ""} ~ {guide.valid_until ?? ""}
                          </span>
                        </>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      </div>

      {modalOpen
        ? createPortal(
            <div
              className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4 backdrop-blur-[1px]"
              onClick={(e) => {
                if (e.target === e.currentTarget && !saving) setModalOpen(false);
              }}
            >
              <form
                onSubmit={(e) => void handleSave(e)}
                className="w-full max-w-lg max-h-[90vh] overflow-y-auto rounded-2xl border border-slate-200 bg-white p-6 shadow-xl space-y-4"
              >
                <div className="flex items-center justify-between">
                  <h2 className="text-base font-semibold text-slate-900">
                    {editingGuide ? "안내·FAQ 수정" : "새 안내·FAQ 추가"}
                  </h2>
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() => setModalOpen(false)}
                    className="rounded-lg px-2 py-1 text-xs text-slate-500 hover:bg-slate-100"
                  >
                    닫기
                  </button>
                </div>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">카테고리</span>
                  <select
                    value={form.category}
                    onChange={(e) =>
                      setForm((prev) => ({
                        ...prev,
                        category: e.target.value as AdminAiGuideCategory,
                      }))
                    }
                    className="mt-1 w-full rounded-xl border border-slate-200 bg-white px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                  >
                    {CATEGORY_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">제목</span>
                  <input
                    type="text"
                    maxLength={120}
                    required
                    value={form.title}
                    onChange={(e) => setForm((prev) => ({ ...prev, title: e.target.value }))}
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                  />
                </label>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">
                    검색 키워드 (쉼표로 구분)
                  </span>
                  <input
                    type="text"
                    placeholder="예: 요금, 얼마, 가격, 무료, 교통카드"
                    value={form.keywordsText}
                    onChange={(e) =>
                      setForm((prev) => ({ ...prev, keywordsText: e.target.value }))
                    }
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                  />
                </label>

                <label className="block">
                  <span className="text-xs font-medium text-slate-700">
                    답변 본문 (비워 두면 자동으로 비활성 저장)
                  </span>
                  <textarea
                    rows={5}
                    maxLength={2000}
                    value={form.content}
                    onChange={(e) => setForm((prev) => ({ ...prev, content: e.target.value }))}
                    placeholder="호통 AI가 참고해 답할 정확한 내용을 입력하세요."
                    className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm leading-relaxed text-slate-900 focus:border-slate-400 focus:outline-none"
                  />
                </label>

                <fieldset>
                  <legend className="text-xs font-medium text-slate-700">
                    노출 기간 (비워 두면 계속 사용, 종료일 다음 날부터 제외)
                  </legend>
                  <div className="mt-1 flex items-center gap-2">
                    <input
                      type="date"
                      aria-label="시작일"
                      value={form.validFrom}
                      onChange={(e) =>
                        setForm((prev) => ({ ...prev, validFrom: e.target.value }))
                      }
                      className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                    />
                    <span className="text-sm text-slate-400">~</span>
                    <input
                      type="date"
                      aria-label="종료일"
                      min={form.validFrom || undefined}
                      value={form.validUntil}
                      onChange={(e) =>
                        setForm((prev) => ({ ...prev, validUntil: e.target.value }))
                      }
                      className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                    />
                  </div>
                </fieldset>

                <div className="flex flex-wrap items-center gap-5">
                  <label className="block w-28">
                    <span className="text-xs font-medium text-slate-700">정렬 순서</span>
                    <input
                      type="number"
                      min={0}
                      max={10000}
                      value={form.sortOrder}
                      onChange={(e) =>
                        setForm((prev) => ({ ...prev, sortOrder: e.target.value }))
                      }
                      className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
                    />
                  </label>

                  <label className="mt-4 flex cursor-pointer items-center gap-2 text-sm text-slate-700">
                    <input
                      type="checkbox"
                      checked={form.isActive}
                      onChange={(e) =>
                        setForm((prev) => ({ ...prev, isActive: e.target.checked }))
                      }
                      className="h-4 w-4 rounded border-slate-300 text-slate-900 focus:ring-slate-500"
                    />
                    <span>활성화 (AI가 응답에 사용)</span>
                  </label>
                </div>

                <div className="flex justify-end gap-2 pt-2">
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() => setModalOpen(false)}
                    className="rounded-xl border border-slate-200 px-4 py-2 text-xs font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                  >
                    취소
                  </button>
                  <button
                    type="submit"
                    disabled={saving}
                    className="rounded-xl bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
                  >
                    {saving ? "저장 중..." : "저장"}
                  </button>
                </div>
              </form>
            </div>,
            document.body
          )
        : null}
    </AdminShell>
  );
}
