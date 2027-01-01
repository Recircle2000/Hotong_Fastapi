import { useEffect, useState } from "react";

import { getServerVersion } from "../lib/api";
import type { ServerVersionInfo } from "../lib/types";

/** 서버 버전 정보를 한 번 가져온다. 실패해도 화면 렌더링을 막지 않는다. */
export function useServerVersion(): ServerVersionInfo | null {
  const [version, setVersion] = useState<ServerVersionInfo | null>(null);

  useEffect(() => {
    let active = true;

    getServerVersion()
      .then((info) => {
        if (active) setVersion(info);
      })
      .catch(() => {
        // 버전 조회 실패는 무시해 관리자 기능 사용을 방해하지 않는다.
      });

    return () => {
      active = false;
    };
  }, []);

  return version;
}
