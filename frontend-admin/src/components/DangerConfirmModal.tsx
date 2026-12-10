import { type ReactNode, useState } from "react";

import { AdminModal } from "./AdminModal";

/**
 * 되돌릴 수 없는 삭제용 확인창. typedConfirmation을 주면 그 글자를 그대로 입력해야 버튼이 켜진다.
 * extraActions에는 백업 내려받기, 비활성화처럼 삭제 대신 고를 수 있는 버튼을 넣는다.
 */
export function DangerConfirmModal({
  busy = false,
  children,
  confirmDisabled = false,
  confirmLabel,
  extraActions,
  onClose,
  onConfirm,
  title,
  typedConfirmation,
}: {
  busy?: boolean;
  children: ReactNode;
  confirmDisabled?: boolean;
  confirmLabel: string;
  extraActions?: ReactNode;
  onClose: () => void;
  onConfirm: () => void;
  title: string;
  typedConfirmation?: string;
}) {
  const [typed, setTyped] = useState("");
  const typedOk = typedConfirmation === undefined || typed.trim() === typedConfirmation;

  return (
    <AdminModal title={title} onClose={busy ? () => undefined : onClose}>
      <div className="space-y-4 text-sm text-slate-700">{children}</div>

      {typedConfirmation !== undefined && !confirmDisabled ? (
        <label className="mt-5 block text-sm text-slate-700">
          확인을 위해 <strong className="font-semibold text-rose-700">{typedConfirmation}</strong>
          을(를) 입력하세요.
          <input
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            className="mt-2 w-full rounded-lg border border-slate-300 bg-white px-4 py-3 text-sm text-slate-900 outline-none focus:border-rose-500 focus:ring-4 focus:ring-rose-100"
            autoFocus
            disabled={busy}
          />
        </label>
      ) : null}

      <div className="mt-6 flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap gap-2">{extraActions}</div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            onClick={onClose}
            disabled={busy}
            className="rounded-lg border border-slate-300 bg-white px-4 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-60"
          >
            취소
          </button>
          {confirmDisabled ? null : (
            <button
              type="button"
              onClick={onConfirm}
              disabled={busy || !typedOk}
              className="rounded-lg bg-rose-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-rose-700 disabled:bg-rose-300"
            >
              {busy ? "처리 중..." : confirmLabel}
            </button>
          )}
        </div>
      </div>
    </AdminModal>
  );
}
