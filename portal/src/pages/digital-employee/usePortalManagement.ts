import { useEffect, useState } from "react";
import { getPortalCapabilities } from "../../api/sso";

// Derived from the verified server-side session, not roles in browser storage.
export function usePortalManagement(): boolean {
  const [canManageAi, setCanManageAi] = useState(false);
  useEffect(() => {
    let active: AbortController | undefined;
    const refresh = () => {
      active?.abort();
      const request = new AbortController();
      active = request;
      void getPortalCapabilities(request.signal).then(
        (value) => {
          if (!request.signal.aborted) setCanManageAi(value.can_manage_ai === true);
        },
        () => {
          if (!request.signal.aborted) setCanManageAi(false);
        },
      );
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      window.removeEventListener("focus", refresh);
      active?.abort();
    };
  }, []);
  return canManageAi;
}
