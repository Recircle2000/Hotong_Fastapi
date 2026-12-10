import { type ChangeEvent, type DragEvent, useState } from "react";

import { AdminPanel } from "../components/AdminPanel";
import { createShuttleSchedule } from "../lib/shuttleApi";
import { parseCsvRows, scheduleBlocksFromCsvRows } from "../lib/shuttleCsv";

/** CSV 파일 일괄 등록. 시간표 관리 화면에서 내보낸 백업 파일(노선 여러 개)도 그대로 받는다. */
export function ShuttleCsvImport({
  onError,
  onImported,
  onNotify,
}: {
  onError: (error: unknown, fallbackMessage: string) => Promise<void>;
  onImported: (scheduleType: string) => Promise<void>;
  onNotify: (tone: "success" | "error", message: string) => void;
}) {
  const [fileName, setFileName] = useState<string | null>(null);
  const [isDragOver, setIsDragOver] = useState(false);
  const [isUploading, setIsUploading] = useState(false);

  async function upload(file: File) {
    if (!file.name.toLowerCase().endsWith(".csv")) {
      onNotify("error", "CSV 파일만 업로드할 수 있습니다.");
      return;
    }

    setFileName(file.name);
    setIsUploading(true);
    let created = 0;

    try {
      const blocks = scheduleBlocksFromCsvRows(parseCsvRows(await file.text()));
      const total = blocks.reduce((sum, block) => sum + block.schedules.length, 0);
      if (
        blocks.length > 1 &&
        !window.confirm(`노선 ${blocks.length}개, 시간표 ${total}개를 등록하시겠습니까?`)
      ) {
        return;
      }

      for (const block of blocks) {
        for (const schedule of block.schedules) {
          await createShuttleSchedule(schedule);
          created += 1;
        }
      }
      setFileName(null);
      onNotify("success", `${created}개 시간표를 일괄 등록했습니다.`);
      await onImported(blocks[0].scheduleType);
    } catch (error) {
      await onError(
        error,
        created > 0 ? `${created}개 등록 후 실패했습니다.` : "CSV 처리에 실패했습니다.",
      );
      if (created > 0) {
        onNotify("error", `${created}개는 이미 등록되었습니다. 표를 확인하고 중복에 주의하세요.`);
      }
    } finally {
      setIsUploading(false);
    }
  }

  async function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0] ?? null;
    event.target.value = "";
    if (file && !isUploading) {
      await upload(file);
    }
  }

  function handleDragLeave(event: DragEvent<HTMLLabelElement>) {
    const nextTarget = event.relatedTarget;
    if (nextTarget instanceof Node && event.currentTarget.contains(nextTarget)) {
      return;
    }
    setIsDragOver(false);
  }

  async function handleDrop(event: DragEvent<HTMLLabelElement>) {
    event.preventDefault();
    setIsDragOver(false);
    const file = event.dataTransfer.files?.[0];
    if (file && !isUploading) {
      await upload(file);
    }
  }

  return (
    <AdminPanel
      title="CSV 일괄 등록"
      description="기존 CSV 형식과 이 화면에서 내보낸 백업 CSV를 모두 받습니다. 기존 회차는 지우지 않고 추가합니다."
    >
      <label
        className={`flex min-h-32 w-full cursor-pointer flex-col items-center justify-center rounded-xl border-2 border-dashed px-5 py-6 text-center transition ${
          isDragOver
            ? "border-blue-500 bg-blue-50"
            : "border-slate-300 bg-slate-50 hover:border-blue-400 hover:bg-blue-50/50"
        } ${isUploading ? "pointer-events-none opacity-70" : ""}`}
        onDragOver={(event) => {
          event.preventDefault();
          event.dataTransfer.dropEffect = "copy";
          setIsDragOver(true);
        }}
        onDragLeave={handleDragLeave}
        onDrop={(event) => void handleDrop(event)}
      >
        <input
          type="file"
          accept=".csv"
          className="hidden"
          onChange={(event) => void handleFileChange(event)}
          disabled={isUploading}
        />
        <div className="text-base font-semibold text-slate-800">
          {isUploading ? "CSV 처리 중..." : "CSV 파일을 여기로 끌어놓기"}
        </div>
        <div className="mt-1 text-sm text-slate-500">클릭해서 파일을 선택해도 바로 등록됩니다.</div>
        {fileName ? (
          <div className="mt-3 max-w-full truncate text-xs text-slate-500">선택한 파일: {fileName}</div>
        ) : null}
      </label>
    </AdminPanel>
  );
}
