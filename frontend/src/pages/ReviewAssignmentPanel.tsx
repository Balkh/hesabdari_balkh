import { Button } from "../components";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import type { ReviewAssignment } from "../services/draftApi";
import { fieldStyle, stackStyle } from "../theme/sharedStyles";
import { displayDraftDate } from "./draftForm";

export function ReviewAssignmentPanel({ assignment, onAssign, busy, language }: {
  assignment?: ReviewAssignment | null; onAssign?: (reviewer: string, reason: string) => void;
  busy: boolean; language: Language;
}) {
  if (!assignment && !onAssign) return null;
  const d = draftLabels[language];
  return <div className="review-assignment" style={stackStyle}>
    <h4>{d.reviewAssignment}</h4>
    {assignment && <dl>
      <div><dt>{d.reviewer}</dt><dd><bdi>{assignment.reviewer}</bdi></dd></div>
      <div><dt>{d.assignedOn}</dt><dd><bdi>{displayDraftDate(assignment.assigned_at, language)}</bdi></dd></div>
      <div><dt>{d.assignmentReason}</dt><dd dir="auto">{assignment.reason}</dd></div>
    </dl>}
    {onAssign && <form key={assignment?.id} style={stackStyle} onSubmit={event => {
      event.preventDefault();
      const form = new FormData(event.currentTarget);
      const reviewer = String(form.get("reviewer") ?? "").trim();
      const reason = String(form.get("reason") ?? "").trim();
      if (reviewer && reason && !busy) onAssign(reviewer, reason);
    }}>
      <label>{d.reviewerUsername}<input style={fieldStyle} name="reviewer" dir="auto" maxLength={150} required disabled={busy} /></label>
      <label>{d.assignmentReason}<textarea style={fieldStyle} name="reason" dir="auto" maxLength={500} required disabled={busy} /></label>
      <Button type="submit" disabled={busy}>{assignment ? d.replaceReviewer : d.assignReviewer}</Button>
    </form>}
  </div>;
}
