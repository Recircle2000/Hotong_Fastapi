// 시간표 표 편집기에서 쓰는 순수 함수. 화면 상태와 분리해 두어 따로 이해하기 쉽게 한다.

const VALID_TIME = /^([01]\d|2[0-3]):[0-5]\d$/;

/** 입력을 HH:MM으로 맞춘다. "830", "8:30", "8.30" 모두 "08:30"이 된다. 해석할 수 없으면 그대로 둔다. */
export function normalizeTimeInput(value: string) {
  const trimmed = value.trim();
  if (trimmed === "" || trimmed === "—" || trimmed === "-") return "";

  const digits = /^(\d{1,2})(\d{2})$/.exec(trimmed);
  const separated = /^(\d{1,2})[:.](\d{2})$/.exec(trimmed);
  const match = separated ?? digits;
  if (!match) return trimmed;

  const candidate = `${match[1].padStart(2, "0")}:${match[2]}`;
  return VALID_TIME.test(candidate) ? candidate : trimmed;
}

export function isValidTime(value: string) {
  return VALID_TIME.test(value);
}

/** 채운 칸의 시각이 앞 정류장보다 이른지. 서버도 같은 규칙으로 막는다. */
export function hasTimeOrderError(times: string[]) {
  const filled = times.filter(isValidTime);
  return filled.some((value, index) => index > 0 && value < filled[index - 1]);
}

/** 엑셀·시트에서 복사한 영역을 칸 배열로 바꾼다. */
export function parseClipboardGrid(text: string) {
  const lines = text.replace(/\r/g, "").split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  return lines.map((line) => line.split("\t").map(normalizeTimeInput));
}
