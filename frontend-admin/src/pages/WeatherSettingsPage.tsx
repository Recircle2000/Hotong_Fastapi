import { useEffect, useState } from "react";

import { AdminShell } from "../components/AdminShell";
import { useDocumentTitle } from "../hooks/useDocumentTitle";
import { ApiError, getAdminAppSettings, updateAdminWeatherEnabled } from "../lib/api";
import type { AdminAppSettings } from "../lib/types";
import { useToast } from "../toast/ToastProvider";

export function WeatherSettingsPage() {
  useDocumentTitle("날씨 운영 설정");
  const { showToast } = useToast();
  const [settings, setSettings] = useState<AdminAppSettings | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    getAdminAppSettings()
      .then(setSettings)
      .catch((reason) => setError(reason instanceof ApiError ? reason.message : "운영 상태를 불러오지 못했습니다."));
  }, []);

  async function toggle() {
    if (!settings) return;
    const next = !settings.weather_enabled;
    const message = next
      ? "캠퍼스 날씨를 켤까요? 날씨를 지원하는 앱의 홈 화면에 날씨가 나타납니다."
      : "캠퍼스 날씨를 끌까요? 앱 홈 화면에서 날씨가 사라집니다.";
    if (!window.confirm(message)) return;
    setSaving(true);
    try {
      setSettings(await updateAdminWeatherEnabled(next));
      showToast(next ? "캠퍼스 날씨를 켰습니다." : "캠퍼스 날씨를 껐습니다.", "success");
    } catch (reason) {
      showToast(reason instanceof ApiError ? reason.message : "운영 상태를 바꾸지 못했습니다.", "error");
    } finally {
      setSaving(false);
    }
  }

  const enabled = settings?.weather_enabled ?? false;

  return (
    <AdminShell title="날씨 운영 설정" description="앱 홈과 상세 화면에 보여줄 캠퍼스 날씨를 켜고 끕니다.">
      <section className="flex flex-wrap items-center justify-between gap-4 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-base font-semibold text-slate-900">캠퍼스 날씨</h2>
            {settings ? (
              <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${enabled ? "bg-emerald-50 text-emerald-700" : "bg-slate-100 text-slate-600"}`}>
                {enabled ? "운영 중" : "중지됨"}
              </span>
            ) : null}
          </div>
          <p className="mt-1 text-sm text-slate-500">
            끄면 앱에 날씨를 내려주지 않습니다. 기상청 자료는 꺼져 있어도 계속 받아 두므로 켜면 바로 보입니다.
          </p>
          {error ? <p className="mt-1 text-sm text-rose-600">{error}</p> : null}
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label="캠퍼스 날씨"
          disabled={!settings || saving}
          onClick={() => void toggle()}
          className={`relative inline-flex h-7 w-12 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 ${enabled ? "bg-emerald-500" : "bg-slate-300"}`}
        >
          <span className={`inline-block h-5 w-5 rounded-full bg-white shadow transition-transform ${enabled ? "translate-x-6" : "translate-x-1"}`} />
        </button>
      </section>
    </AdminShell>
  );
}
