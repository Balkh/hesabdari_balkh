import { useState } from "react";
import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { DraftDomain } from "../services/draftApi";
import { fieldStyle } from "../theme/sharedStyles";

export function ReviewReturnAction({ domain, language, busy, onReturn }: {
  domain: DraftDomain; language: Language; busy: boolean; onReturn: (reason: string) => void;
}) {
  const [reason, setReason] = useState("");
  const d = draftLabels[language];
  return <details className="review-return-action">
    <summary>{d.returnAction}</summary>
    <form onSubmit={event => {
      event.preventDefault();
      if (reason.trim() && !busy) onReturn(reason.trim());
    }}>
      <label>{d.returnReason}
        <textarea style={fieldStyle} name="return_reason" dir="auto" rows={3} maxLength={500} required
          value={reason} onChange={event => setReason(event.target.value)} disabled={busy} />
      </label>
      <Button type="submit" disabled={busy || !reason.trim()}>
        {domain === "purchases" ? d.confirmPurchaseReturn : d.confirmReturn}
      </Button>
    </form>
  </details>;
}
