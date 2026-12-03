// Shared token-driven primitives. Keep business pages free of duplicate style definitions.
import { tokens } from "./tokens";

export const fieldStyle = { padding: tokens.spacing.sm, border: tokens.border.thin + " solid " + tokens.colors.border,
  borderRadius: tokens.radius.sm, width: "100%", boxSizing: "border-box" as const,
  color: tokens.colors.text, background: tokens.colors.surface, font: "inherit" };
export const gridStyle = { display: "grid", gap: tokens.spacing.md,
  gridTemplateColumns: `repeat(auto-fit, minmax(min(100%, ${tokens.layout.fieldMin}), 1fr))` };
export const actionsStyle = { display: "flex", flexWrap: "wrap" as const, gap: tokens.spacing.sm, alignItems: "center" };
export const cellStyle = { padding: tokens.spacing.sm, textAlign: "start" as const, borderBottom: tokens.border.thin + " solid " + tokens.colors.border };

export const stackStyle = { display: "grid", gridTemplateColumns: "minmax(0, 1fr)", gap: tokens.spacing.md } as const;
export const loginFormStyle = { ...stackStyle, maxWidth: tokens.layout.loginFormMax } as const;
export const tableScrollStyle = { overflowX: "auto" } as const;
export const tableStyle = { width: "100%", borderCollapse: "collapse" } as const;
export const noWrapStyle = { whiteSpace: "nowrap" } as const;

export const toolbarStyle = { ...actionsStyle, justifyContent: "space-between" } as const;
export const fieldsetStyle = { ...gridStyle, border: 0, padding: 0, margin: 0, minWidth: 0 } as const;
export const helpStyle = { color: tokens.colors.muted, fontSize: tokens.typography.small } as const;
export const noticeStyle = (kind: "success" | "muted" | "danger") => ({ color: tokens.colors[kind] });

export const referenceDialogStyle = {
  width: `min(90%, ${tokens.layout.loginFormMax})`, padding: tokens.spacing.lg,
  boxSizing: "border-box",
  border: tokens.border.thin + " solid " + tokens.colors.border, borderRadius: tokens.radius.sm,
  color: tokens.colors.text, background: tokens.colors.surface,
} as const;
