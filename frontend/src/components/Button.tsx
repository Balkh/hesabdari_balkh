import type { ComponentPropsWithRef } from "react";
type Props = ComponentPropsWithRef<"button"> & { variant?: "primary" | "secondary" | "danger" };
export function Button({ variant = "primary", className, ...props }: Props) {
  return <button {...props} className={["button", `button--${variant}`, className].filter(Boolean).join(" ")} />;
}
