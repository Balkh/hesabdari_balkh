export const tokens = {
  colors: {
    onPrimary: "var(--on-primary)", primary: "var(--primary)", primaryStrong: "var(--primary-strong)",
    surface: "var(--surface)", background: "var(--canvas)", text: "var(--ink)", muted: "var(--muted)",
    border: "var(--border)", success: "var(--success)", danger: "var(--danger)", warning: "var(--warning)",
  },
  spacing: { xs: "0.25rem", sm: "0.5rem", md: "1rem", lg: "1.5rem", xl: "2rem" },
  radius: { sm: "var(--radius-sm)", md: "var(--radius-md)", lg: "var(--radius-lg)" },
  border: { thin: "1px" },
  layout: { fieldMin: "220px", loginFormMax: "420px" },
  typography: { body: "1rem", small: "0.875rem", heading: "1.75rem" },
} as const;
