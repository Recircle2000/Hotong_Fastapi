import { useCallback, useEffect, useState } from "react";

import { AdminShell } from "../components/AdminShell";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import {
  ApiError,
  getAdminAiUsage,
  getAdminAppSettings,
  updateAdminAiSettings,
} from "../lib/api";
import type {
  AdminAiAppCheckMode,
  AdminAiHandlingCounts,
  AdminAiUsage,
  AdminAppSettings,
} from "../lib/types";
import { useToast } from "../toast/ToastProvider";

const APP_CHECK_OPTIONS: Array<{
  value: AdminAiAppCheckMode;
  label: string;
  desc: string;
}> = [
  { value: "off", label: "끄기 (off)", desc: "로컬 개발·테스트용. App Check 토큰을 검사하지 않습니다." },
  { value: "monitor", label: "관찰 (monitor)", desc: "토큰 누락·오류를 로그로만 기록하고 요청은 통과시킵니다." },
  { value: "enforce", label: "강제 (enforce)", desc: "유효한 Firebase App Check 토큰이 없으면 401로 차단합니다." },
];

const HANDLINGS: Array<{ key: keyof AdminAiHandlingCounts; label: string; desc: string }> = [
  { key: "sentence", label: "서버 문장으로 답변", desc: "Decision 2가 이해하고 서버가 문장을 씀" },
  { key: "light", label: "문장만 Gemini가 작성", desc: "Decision 2가 이해하고 조회까지 마침" },
  { key: "app", label: "앱에서 답변", desc: "현재 위치 시내버스, 택시팟" },
  { key: "passed", label: "Gemini가 처음부터", desc: "Decision 2가 확신하지 못해 넘김" },
];

const MODEL_NAMES: Record<string, string> = {
  "gemini-decision-2": "Gemini Decision 2",
  "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
  "gemini-3.1-flash-lite-preview": "Gemini 3.1 Flash-Lite",
};

function formatCost(krw: number) {
  return `${krw.toLocaleString("ko-KR", { maximumFractionDigits: 1 })}원`;
}

export function AiSettingsPage() {
  useDocumentTitle("호통 AI 운영 설정");
  const { showToast } = useToast();
  const [settings, setSettings] = useState<AdminAppSettings | null>(null);
  const [usage, setUsage] = useState<AdminAiUsage | null>(null);
  const [budgetInput, setBudgetInput] = useState("12000");
  const [dailyLimitInput, setDailyLimitInput] = useState("30");
  const [appCheckMode, setAppCheckMode] = useState<AdminAiAppCheckMode>("monitor");
  const [saving, setSaving] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    setRefreshing(true);
    setError(null);
    try {
      const [s, u] = await Promise.all([getAdminAppSettings(), getAdminAiUsage()]);
      setSettings(s);
      setUsage(u);
      setBudgetInput(String(s.ai_monthly_budget_krw ?? 12000));
      setDailyLimitInput(String(s.ai_daily_device_limit ?? 30));
      setAppCheckMode(s.ai_app_check_mode ?? "monitor");
    } catch (reason) {
      setError(
        reason instanceof ApiError
          ? reason.message
          : "AI 운영 설정과 사용량을 불러오지 못했습니다."
      );
    } finally {
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  async function toggleEnabled() {
    if (!settings) return;
    const next = !settings.ai_enabled;
    const message = next
      ? "호통 AI 서버 API를 켤까요? 앱에서 서버 AI 채팅(Gemini 3.1 Flash-Lite)이 활성화됩니다."
      : "호통 AI 서버 API를 끌까요? 서버 AI 호출이 차단되고 지원 기기는 온디바이스로 폴백됩니다.";
    if (!window.confirm(message)) return;
    setSaving(true);
    try {
      const updated = await updateAdminAiSettings({ ai_enabled: next });
      setSettings(updated);
      setUsage((prev) => (prev ? { ...prev, ai_enabled: updated.ai_enabled } : prev));
      showToast(next ? "호통 AI 서버를 켰습니다." : "호통 AI 서버를 껐습니다.", "success");
    } catch (reason) {
      showToast(
        reason instanceof ApiError ? reason.message : "운영 상태를 바꾸지 못했습니다.",
        "error"
      );
    } finally {
      setSaving(false);
    }
  }

  async function saveGuardSettings(event: React.FormEvent) {
    event.preventDefault();
    const budget = Number.parseInt(budgetInput, 10);
    const dailyLimit = Number.parseInt(dailyLimitInput, 10);
    if (!Number.isFinite(budget) || budget < 0 || budget > 1000000) {
      showToast("월간 예산은 0~1,000,000원 사이 정수로 입력해 주세요.", "error");
      return;
    }
    if (!Number.isFinite(dailyLimit) || dailyLimit < 1 || dailyLimit > 1000) {
      showToast("기기 일일 한도는 1~1,000회 사이 정수로 입력해 주세요.", "error");
      return;
    }

    setSaving(true);
    try {
      const updated = await updateAdminAiSettings({
        ai_monthly_budget_krw: budget,
        ai_daily_device_limit: dailyLimit,
        ai_app_check_mode: appCheckMode,
      });
      setSettings(updated);
      const latestUsage = await getAdminAiUsage();
      setUsage(latestUsage);
      showToast("AI 예산 및 보안 설정을 저장했습니다.", "success");
    } catch (reason) {
      showToast(
        reason instanceof ApiError ? reason.message : "설정을 저장하지 못했습니다.",
        "error"
      );
    } finally {
      setSaving(false);
    }
  }

  const enabled = settings?.ai_enabled ?? false;
  const spent = usage?.estimated_cost_krw ?? 0;
  const budget = usage?.monthly_budget_krw ?? settings?.ai_monthly_budget_krw ?? 12000;
  const models = usage?.models ?? null;
  const handling = usage?.handling ?? null;
  const handledTotal = handling ? HANDLINGS.reduce((sum, item) => sum + handling[item.key], 0) : 0;
  const pct = budget > 0 ? Math.min(100, Math.round((spent / budget) * 100)) : 100;

  return (
    <AdminShell
      title="호통 AI 운영 설정"
      description="Gemini 3.1 Flash-Lite 서버 AI 활성화, 월간 예산 하드캡, 보안 모드를 관리합니다."
    >
      <div className="space-y-5">
        {/* 1. 활성화 스위치 */}
        <section className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-semibold text-slate-900">호통 AI 서버 API</h2>
              {settings ? (
                <span
                  className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${
                    enabled
                      ? "bg-emerald-50 text-emerald-700"
                      : "bg-slate-100 text-slate-600"
                  }`}
                >
                  {enabled ? "운영 중" : "중지됨"}
                </span>
              ) : null}
            </div>
            <p className="mt-1 text-sm text-slate-500">
              끄면 POST /api/ai/chat 호출이 즉시 차단(503)되고 앱은 온디바이스 AI로 자동 폴백됩니다.
            </p>
            {error ? <p className="mt-1 text-sm text-rose-600">{error}</p> : null}
          </div>
          <button
            type="button"
            role="switch"
            aria-checked={enabled}
            aria-label="호통 AI 서버 API"
            disabled={!settings || saving}
            onClick={() => void toggleEnabled()}
            className={`relative inline-flex h-7 w-12 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 ${
              enabled ? "bg-emerald-500" : "bg-slate-300"
            }`}
          >
            <span
              className={`inline-block h-5 w-5 rounded-full bg-white shadow transition-transform ${
                enabled ? "translate-x-6" : "translate-x-1"
              }`}
            />
          </button>
        </section>

        {/* 2. 월간 사용량 & 예산 현황 */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-base font-semibold text-slate-900">
                월간 사용량 ({usage?.year_month ?? "-"})
              </h2>
              <p className="mt-0.5 text-xs text-slate-500">
                추정 비용이 월간 예산에 도달하면 서버가 자동으로 429 차단합니다.
              </p>
            </div>
            <button
              type="button"
              disabled={refreshing}
              onClick={() => void loadAll()}
              className="rounded-lg border border-slate-200 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
            >
              {refreshing ? "새로고침 중..." : "새로고침"}
            </button>
          </div>

          <div className="mt-4">
            <div className="flex items-baseline justify-between text-sm">
              <span className="font-semibold text-slate-900">
                {spent.toLocaleString()}원 / {budget.toLocaleString()}원 ({pct}%)
              </span>
              <span className="text-xs text-slate-500">
                잔여 {(usage?.remaining_budget_krw ?? Math.max(0, budget - spent)).toLocaleString()}원
              </span>
            </div>
            <div className="mt-2 h-2.5 w-full overflow-hidden rounded-full bg-slate-100">
              <div
                className={`h-full rounded-full transition-all ${
                  pct >= 90 ? "bg-rose-500" : pct >= 70 ? "bg-amber-500" : "bg-emerald-500"
                }`}
                style={{ width: `${pct}%` }}
              />
            </div>
          </div>

          <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-xs text-slate-500">총 요청 / 캐시 적중</p>
              <p className="mt-1 text-sm font-semibold text-slate-900">
                {(usage?.request_count ?? 0).toLocaleString()}회 /{" "}
                {(usage?.cache_hit_count ?? 0).toLocaleString()}회
              </p>
            </div>
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-xs text-slate-500">입력 토큰</p>
              <p className="mt-1 text-sm font-semibold text-slate-900">
                {(usage?.input_tokens ?? 0).toLocaleString()}
              </p>
            </div>
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-xs text-slate-500">캐시 입력 토큰</p>
              <p className="mt-1 text-sm font-semibold text-slate-900">
                {(usage?.cached_input_tokens ?? 0).toLocaleString()}
              </p>
            </div>
            <div className="rounded-xl bg-slate-50 p-3">
              <p className="text-xs text-slate-500">출력 토큰</p>
              <p className="mt-1 text-sm font-semibold text-slate-900">
                {(usage?.output_tokens ?? 0).toLocaleString()}
              </p>
            </div>
          </div>
        </section>

        {/* 3. 모델별 사용량 */}
        <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
          <h2 className="text-base font-semibold text-slate-900">모델별 사용량</h2>
          <p className="mt-0.5 text-xs text-slate-500">
            이 서버가 기록을 시작한 뒤부터 센 값이라 월간 사용량과 다를 수 있습니다. 월간 사용량의 입력 토큰에는
            Decision 2 토큰이 같은 값의 Gemini 3.1 토큰으로 바뀌어 더해집니다.
          </p>
          {models === null ? (
            <p className="mt-4 text-sm text-slate-500">
              {usage ? "Redis에 연결할 수 없어 기록을 읽지 못했습니다." : "불러오는 중..."}
            </p>
          ) : models.length === 0 ? (
            <p className="mt-4 text-sm text-slate-500">아직 기록이 없습니다.</p>
          ) : (
            <div className="mt-4 overflow-x-auto">
              <table className="w-full min-w-[640px] text-right text-sm tabular-nums">
                <thead className="text-xs text-slate-500">
                  <tr className="border-b border-slate-200">
                    <th className="py-2 text-left font-medium">모델</th>
                    <th className="py-2 font-medium">질문</th>
                    <th className="py-2 font-medium">입력 토큰</th>
                    <th className="py-2 font-medium">캐시 입력</th>
                    <th className="py-2 font-medium">출력 토큰</th>
                    <th className="py-2 font-medium">추정 비용</th>
                    <th className="py-2 font-medium">질문당</th>
                  </tr>
                </thead>
                <tbody className="text-slate-900">
                  {models.map((item) => (
                    <tr key={item.model} className="border-b border-slate-100 last:border-0">
                      <td className="py-2.5 text-left font-semibold">{MODEL_NAMES[item.model] ?? item.model}</td>
                      <td className="py-2.5">{item.question_count.toLocaleString()}회</td>
                      <td className="py-2.5">{item.input_tokens.toLocaleString()}</td>
                      <td className="py-2.5">{item.cached_input_tokens.toLocaleString()}</td>
                      <td className="py-2.5">{item.output_tokens.toLocaleString()}</td>
                      <td className="py-2.5 font-semibold">{formatCost(item.estimated_cost_krw)}</td>
                      <td className="py-2.5">
                        {item.question_count > 0
                          ? `${(item.estimated_cost_krw / item.question_count).toFixed(2)}원`
                          : "-"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {handling && handledTotal > 0 ? (
            <>
              <h3 className="mt-5 text-sm font-semibold text-slate-900">
                Decision 2가 읽은 질문 {handledTotal.toLocaleString()}건의 처리 방식
              </h3>
              <div className="mt-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
                {HANDLINGS.map((item) => (
                  <div key={item.key} className="rounded-xl bg-slate-50 p-3">
                    <p className="text-xs text-slate-500">{item.label}</p>
                    <p className="mt-1 text-sm font-semibold text-slate-900">
                      {handling[item.key].toLocaleString()}건 (
                      {Math.round((handling[item.key] / handledTotal) * 100)}%)
                    </p>
                    <p className="mt-1 text-[11px] leading-relaxed text-slate-500">{item.desc}</p>
                  </div>
                ))}
              </div>
            </>
          ) : null}
        </section>

        {/* 4. 예산·보안 한도 설정 */}
        <form
          onSubmit={(e) => void saveGuardSettings(e)}
          className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm"
        >
          <h2 className="text-base font-semibold text-slate-900">예산 · 보안 한도</h2>
          <div className="mt-4 grid gap-4 sm:grid-cols-2">
            <label className="block">
              <span className="text-xs font-medium text-slate-700">월간 예산 하드캡 (원)</span>
              <input
                type="number"
                min={0}
                max={1000000}
                step={500}
                value={budgetInput}
                onChange={(e) => setBudgetInput(e.target.value)}
                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
              />
            </label>
            <label className="block">
              <span className="text-xs font-medium text-slate-700">기기당 일일 호출 한도 (회)</span>
              <input
                type="number"
                min={1}
                max={1000}
                value={dailyLimitInput}
                onChange={(e) => setDailyLimitInput(e.target.value)}
                className="mt-1 w-full rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-900 focus:border-slate-400 focus:outline-none"
              />
            </label>
          </div>

          <div className="mt-4">
            <span className="text-xs font-medium text-slate-700">Firebase App Check 모드</span>
            <div className="mt-2 grid gap-2 sm:grid-cols-3">
              {APP_CHECK_OPTIONS.map((opt) => {
                const active = appCheckMode === opt.value;
                return (
                  <button
                    key={opt.value}
                    type="button"
                    onClick={() => setAppCheckMode(opt.value)}
                    className={`rounded-xl border p-3 text-left transition-colors ${
                      active
                        ? "border-slate-900 bg-slate-900 text-white"
                        : "border-slate-200 bg-white text-slate-800 hover:bg-slate-50"
                    }`}
                  >
                    <div className="text-xs font-semibold">{opt.label}</div>
                    <p
                      className={`mt-1 text-[11px] leading-relaxed ${
                        active ? "text-slate-300" : "text-slate-500"
                      }`}
                    >
                      {opt.desc}
                    </p>
                  </button>
                );
              })}
            </div>
          </div>

          <div className="mt-5 flex justify-end">
            <button
              type="submit"
              disabled={!settings || saving}
              className="rounded-xl bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-50"
            >
              {saving ? "저장 중..." : "설정 저장"}
            </button>
          </div>
        </form>
      </div>
    </AdminShell>
  );
}
