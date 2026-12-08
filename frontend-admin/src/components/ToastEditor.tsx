import { useEffect, useRef } from "react";
import { Editor, type EditorOptions } from "@toast-ui/editor";
import { uploadNoticeImage } from "../lib/api";
import { shrinkImageForUpload } from "../lib/imageResize";
import type { NoticeImageKind } from "../lib/types";
import { useToast } from "../toast/ToastProvider";

// 서버(services/notice_image.py)와 같은 제한. 서버가 다시 검사하므로 여기서는 빠른 안내용이다.
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
// 줄이기 전 원본은 이보다 커도 되지만, 브라우저가 지나치게 큰 파일을 펼치지 않게 막는다.
const MAX_SOURCE_BYTES = 30 * 1024 * 1024;
const ALLOWED_IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/webp", "image/gif"]);

type ToastEditorProps = {
  value: string;
  onChange: (value: string) => void;
  height?: string;
  // 지정하면 편집기 이미지 버튼·붙여넣기·끌어놓기 이미지를 Storage에 올리고 URL을 본문에 넣는다.
  // 지정하지 않으면 이미지를 받지 않는다(기본 동작인 base64 삽입을 막기 위해).
  imageKind?: NoticeImageKind;
};

function imageAltText(blob: Blob | File) {
  if (!(blob instanceof File) || !blob.name) {
    return "image";
  }
  return blob.name.replace(/\.[^.]+$/, "").replace(/[\[\]]/g, "") || "image";
}

export function ToastEditor({
  value,
  onChange,
  height = "420px",
  imageKind,
}: ToastEditorProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const editorRef = useRef<Editor | null>(null);
  const onChangeRef = useRef(onChange);
  const imageKindRef = useRef(imageKind);
  const { showToast } = useToast();
  const showToastRef = useRef(showToast);

  useEffect(() => {
    onChangeRef.current = onChange;
  }, [onChange]);

  useEffect(() => {
    imageKindRef.current = imageKind;
    showToastRef.current = showToast;
  }, [imageKind, showToast]);

  useEffect(() => {
    if (!containerRef.current || editorRef.current) {
      return undefined;
    }

    const options: EditorOptions = {
      el: containerRef.current,
      height,
      initialEditType: "markdown",
      initialValue: value,
      previewStyle: window.matchMedia("(max-width: 1024px)").matches
        ? "tab"
        : "vertical",
      hooks: {
        addImageBlobHook: (blob, callback) => {
          const kind = imageKindRef.current;
          const notify = showToastRef.current;
          if (!kind) {
            notify("이 편집기에서는 이미지를 넣을 수 없습니다.", "error");
            return;
          }
          if (!ALLOWED_IMAGE_TYPES.has(blob.type)) {
            notify("JPG, PNG, WebP, GIF 이미지만 올릴 수 있습니다.", "error");
            return;
          }
          if (blob.size > MAX_SOURCE_BYTES) {
            notify("이미지는 30MB 이하만 고를 수 있습니다.", "error");
            return;
          }
          notify("이미지를 올리는 중입니다.", "info");
          // 긴 변 2048px로 줄인 뒤 올린다. 크기 제한은 줄인 결과로 판단한다.
          shrinkImageForUpload(blob)
            .then((prepared) => {
              if (prepared.size > MAX_IMAGE_BYTES) {
                throw new Error("이미지는 5MB 이하만 올릴 수 있습니다.");
              }
              const named =
                prepared !== blob && blob instanceof File
                  ? new File([prepared], blob.name, { type: prepared.type })
                  : prepared;
              return uploadNoticeImage(named, kind);
            })
            .then((uploaded) => {
              callback(uploaded.url, imageAltText(blob));
            })
            .catch((error: unknown) => {
              notify(
                error instanceof Error ? error.message : "이미지를 올리지 못했습니다.",
                "error",
              );
            });
        },
      },
    };

    const editor = new Editor(options);
    editor.on("change", () => {
      onChangeRef.current(editor.getMarkdown());
    });
    editorRef.current = editor;

    return () => {
      editor.destroy();
      editorRef.current = null;
    };
  }, [height]);

  useEffect(() => {
    const editor = editorRef.current;
    if (!editor) {
      return;
    }
    const nextValue = value ?? "";
    if (editor.getMarkdown() !== nextValue) {
      editor.setMarkdown(nextValue, false);
    }
  }, [value]);

  return <div ref={containerRef} className="toast-editor-shell" />;
}
