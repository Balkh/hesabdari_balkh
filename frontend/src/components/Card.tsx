import type { PropsWithChildren } from "react";
export function Card({ children, className }: PropsWithChildren<{ className?: string }>) {
  return <section className={["surface-card", className].filter(Boolean).join(" ")}>{children}</section>;
}
