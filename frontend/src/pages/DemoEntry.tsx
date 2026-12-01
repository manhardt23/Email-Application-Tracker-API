import { useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";

import { useStartDemo } from "../hooks/useAuth";

export function DemoEntry() {
  const navigate = useNavigate();
  const start = useStartDemo();
  const startRef = useRef(start.mutate);
  startRef.current = start.mutate;

  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "robots";
    meta.content = "noindex, nofollow";
    document.head.appendChild(meta);
    startRef.current(undefined, {
      onSuccess: () => navigate("/", { replace: true }),
      onError: () => navigate("/login", { replace: true }),
    });
    return () => {
      meta.remove();
    };
  }, [navigate]);

  return (
    <main className="flex min-h-screen items-center justify-center bg-page p-4">
      <p className="text-[13px] text-text-3">Opening the demo…</p>
    </main>
  );
}
