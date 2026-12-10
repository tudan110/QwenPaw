import { useEffect, useState } from "react";
import { ensureKnowledgeBaseEmbedSession } from "../auth/ssoConfig";
import "./digital-employee.css";
import { KnowledgeBasePanel } from "./digital-employee/knowledgeBasePanel";
import "./knowledge-base-embed.css";

const statusText = {
  loading: "正在加载知识库…",
  unauthenticated: "未能确认 INOE 登录状态，请确认已登录 INOE 后重试。",
  error: "暂时无法完成登录校验，请重试。",
};

export default function KnowledgeBaseEmbedPage() {
  const [phase, setPhase] = useState<keyof typeof statusText | "ready">("loading");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    void ensureKnowledgeBaseEmbedSession().then(
      () => {
        if (active) setPhase("ready");
      },
      (error: unknown) => {
        if (active) {
          setPhase((error as { status?: number })?.status === 401 ? "unauthenticated" : "error");
        }
      },
    );
    return () => {
      active = false;
    };
  }, [attempt]);

  function retry() {
    setPhase("loading");
    setAttempt((value) => value + 1);
  }

  return (
    <main className="portal-digital-employee portal-knowledge-embed" data-embed-surface="knowledge-base">
      <div className="knowledge-base-embed-content">
        {phase === "ready" ? (
          <KnowledgeBasePanel />
        ) : (
          <div className="knowledge-base-embed-status">
            <p role="status">{statusText[phase]}</p>
            {phase !== "loading" && (
              <button type="button" onClick={retry}>重试</button>
            )}
          </div>
        )}
      </div>
    </main>
  );
}
