// Presentation only: server authorization remains authoritative.
export function workspaceVisible(logoutPending: boolean, logoutUnconfirmed: boolean): boolean {
  return !logoutPending && !logoutUnconfirmed;
}
