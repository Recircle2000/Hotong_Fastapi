// 공지 이미지를 올리기 전에 브라우저에서 줄인다.
// 서버(services/notice_image.py)도 긴 변 2048px로 줄이고 메타데이터를 버리지만, 큰 원본을 그대로 보내면
// 서버가 원본 크기로 디코딩해야 해서 메모리를 많이 쓴다(PNG는 600만 화소를 넘으면 거절된다).
// 여기서 먼저 줄여 보내면 A4 300dpi로 내보낸 공지문도 그대로 올릴 수 있고, 업로드도 빨라진다.

// 서버의 MAX_OUTPUT_SIDE와 같은 값.
export const MAX_IMAGE_SIDE = 2048;
const ENCODE_QUALITY = 0.9;

// 같은 형식으로 다시 만든다. GIF는 캔버스를 거치면 움직임이 사라지므로 줄이지 않는다.
const RESIZABLE_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);

function createCanvas(width: number, height: number) {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  return canvas;
}

function drawScaled(source: CanvasImageSource, width: number, height: number) {
  const canvas = createCanvas(width, height);
  const context = canvas.getContext("2d");
  if (!context) {
    throw new Error("canvas 2d context unavailable");
  }
  context.imageSmoothingEnabled = true;
  context.imageSmoothingQuality = "high";
  context.drawImage(source, 0, 0, width, height);
  return canvas;
}

function canvasToBlob(canvas: HTMLCanvasElement, type: string) {
  return new Promise<Blob | null>((resolve) => {
    canvas.toBlob(resolve, type, ENCODE_QUALITY);
  });
}

export function fitWithin(width: number, height: number, maxSide = MAX_IMAGE_SIDE) {
  const longest = Math.max(width, height);
  if (longest <= maxSide) {
    return { width, height };
  }
  const scale = maxSide / longest;
  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  };
}

/**
 * 긴 변이 2048px보다 크면 비율을 유지해 줄인 새 이미지를, 아니면 원본을 돌려준다.
 * EXIF 회전은 픽셀에 반영된다(createImageBitmap의 from-image). 브라우저가 읽지 못하는 파일은
 * 원본을 그대로 돌려줘 서버가 판단하게 한다.
 */
export async function shrinkImageForUpload(file: Blob): Promise<Blob> {
  if (!RESIZABLE_TYPES.has(file.type) || typeof createImageBitmap !== "function") {
    return file;
  }

  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
  } catch {
    return file;
  }

  try {
    const target = fitWithin(bitmap.width, bitmap.height);
    if (target.width === bitmap.width && target.height === bitmap.height) {
      return file;
    }

    // 한 번에 크게 줄이면 글자 획이 깨지므로 절반씩 줄인 뒤 마지막에 목표 크기로 맞춘다.
    let source: CanvasImageSource = bitmap;
    let width = bitmap.width;
    let height = bitmap.height;
    while (width / 2 >= target.width && height / 2 >= target.height) {
      width = Math.round(width / 2);
      height = Math.round(height / 2);
      source = drawScaled(source, width, height);
    }
    const output = drawScaled(source, target.width, target.height);
    return (await canvasToBlob(output, file.type)) ?? file;
  } catch {
    return file;
  } finally {
    bitmap.close();
  }
}
