import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { Button } from "../components";
import { DraftReferenceDialog, draftReferenceName } from "../components/DraftReferenceDialog";
import { draftLabels } from "../i18n/drafts";
import { translations, type Language } from "../i18n/translations";
import type { DraftDomain, ReferenceKind, ReferenceOption } from "../services/draftApi";
import { actionsStyle, cellStyle, fieldsetStyle, fieldStyle, helpStyle, stackStyle, tableScrollStyle, tableStyle } from "../theme/sharedStyles";
import { displayDraftDate, MAX_DRAFT_LINES, normalizeDraftDigits } from "./draftForm";
import type { DraftLine, DraftValues, HeaderField, LineField } from "./draftForm";

type ReferenceTarget =
  | { kind: "supplier" | "customer" | "warehouse" | "currency"; label: string; field: HeaderField; value: string }
  | { kind: "product" | "unit"; label: string; field: LineField; line: number; value: string };

export function DraftEditor({ domain, language, values, onChange, onSave, saveLabel, canSave, busy, references, extraActions }: {
  domain: DraftDomain; language: Language; values: DraftValues; onChange: (values: DraftValues) => void;
  onSave: () => void; saveLabel: string; canSave: boolean; busy: boolean;
  references?: Record<string, ReferenceOption>; extraActions?: ReactNode;
}) {
  const t = translations[language], d = draftLabels[language];
  const purchase = domain === "purchases";
  const disabled = busy || !canSave;
  const [reference, setReference] = useState<ReferenceTarget | null>(null);
  const [labels, setLabels] = useState<Record<string, ReferenceOption>>({});
  useEffect(() => { setLabels({}); }, [references]);

  function headerChange(field: HeaderField, value: string) {
    onChange({ ...values, header: { ...values.header, [field]: value } });
  }
  function lineChange(key: number, fields: DraftLine["fields"]) {
    onChange({ ...values, lines: values.lines.map(line => line.key === key ? { ...line, fields: { ...line.fields, ...fields } } : line) });
  }
  function choose(option: ReferenceOption | null) {
    if (!reference) return;
    const value = option?.value ?? "";
    if (option) setLabels(current => ({ ...current, [reference.kind + ":" + value]: option }));
    if ("line" in reference) {
      const changes: DraftLine["fields"] = { [reference.field]: value };
      if (!purchase && reference.kind === "product" && value !== reference.value) changes.unit = option?.primaryUnit ?? "";
      lineChange(reference.line, changes);
    } else headerChange(reference.field, value);
    setReference(null);
  }
  function referenceButton(target: ReferenceTarget) {
    const lookup = target.kind + ":" + target.value;
    const option = labels[lookup] ?? references?.[lookup];
    const label = option ? draftReferenceName(option, language) : target.value || t.chooseReference;
    return <Button type="button" variant="secondary" aria-label={target.label} disabled={disabled} onClick={() => setReference(target)}>
      <bdi>{label}</bdi>
    </Button>;
  }
  function headerReference(kind: ReferenceKind & ("supplier" | "customer" | "warehouse" | "currency"), label: string) {
    return <div>{label}<div>{referenceButton({ kind, field: kind, label, value: values.header[kind] ?? "" })}</div></div>;
  }
  function dateInput(field: HeaderField, label: string) {
    const value = values.header[field] ?? "";
    return <label>{label}<input name={field} type="date" dir="ltr" style={fieldStyle} value={value}
      onChange={event => headerChange(field, event.target.value)} />
      {language === "fa" && value && <span style={helpStyle}><bdi>{displayDraftDate(value, language)}</bdi></span>}
    </label>;
  }
  function decimalInput(field: HeaderField, label: string) {
    return <label>{label}<input name={field} style={fieldStyle} dir="ltr" inputMode="decimal" maxLength={21}
      value={values.header[field] ?? ""} onChange={event => headerChange(field, normalizeDraftDigits(event.target.value))} /></label>;
  }
  function choice(field: HeaderField, label: string, options: [string, string][]) {
    return <label>{label}<select name={field} style={fieldStyle} value={values.header[field] ?? ""}
      onChange={event => headerChange(field, event.target.value)}>
      <option value="">{t.chooseReference}</option>
      {options.map(([key, text]) => <option key={key} value={key}>{text}</option>)}
    </select></label>;
  }
  function lineInput(line: DraftLine, field: LineField, label: string, index: number) {
    return <input aria-label={label + " · " + d.line + " " + index} data-line-field={field}
      style={fieldStyle} dir="ltr" inputMode={field === "quantity" ? "numeric" : "decimal"}
      maxLength={field === "quantity" ? 10 : 21} value={line.fields[field] ?? ""} disabled={disabled}
      onChange={event => lineChange(line.key, { [field]: normalizeDraftDigits(event.target.value) })} />;
  }
  function addLine() {
    const key = Math.max(0, ...values.lines.map(line => line.key)) + 1;
    onChange({ ...values, lines: [...values.lines, { key, fields: {} }] });
  }

  return <>
    <form className="edit-form" style={stackStyle} onSubmit={event => { event.preventDefault(); if (!disabled) onSave(); }}>
      <fieldset style={fieldsetStyle} disabled={disabled}>
        {headerReference(purchase ? "supplier" : "customer", purchase ? t.supplier : t.customer)}
        {dateInput(purchase ? "purchase_date" : "sale_date", t.dateGregorian)}
        {headerReference("currency", t.currency)}
        {purchase && headerReference("warehouse", d.warehouse)}
        {purchase ? choice("delivery_mode", d.delivery, [["IMMEDIATE", d.immediate], ["IN_TRANSIT", d.inTransit]]) :
          <>
            {choice("channel", d.channel, [["RETAIL", d.retail], ["WHOLESALE", d.wholesale]])}
            {choice("payment_mode", d.payment, [["CASH", d.cash], ["CREDIT", d.credit]])}
          </>}
        {decimalInput("rate", d.exchangeRate)}
        {dateInput("rate_date", d.rateDate)}
        {purchase && <>
          {decimalInput("discount", d.discount)}{decimalInput("freight", d.freight)}
          <label>{t.description}<textarea name="description" style={fieldStyle} dir="auto" maxLength={500}
            value={values.header.description ?? ""} onChange={event => headerChange("description", event.target.value)} /></label>
        </>}
      </fieldset>
      {values.lines.length > 0 && <div style={tableScrollStyle}>
        <table style={tableStyle}>
          <thead><tr>{[d.line, d.product, ...(purchase ? [] : [d.unit]), d.quantity, d.unitPrice,
            purchase ? d.weighing : d.discount, ...(canSave ? [d.removeLine] : [])].map(label =>
            <th key={label} style={cellStyle} scope="col">{label}</th>)}</tr></thead>
          <tbody>{values.lines.map((line, index) => <tr key={line.key}>
            <th style={cellStyle} scope="row">{index + 1}</th>
            <td style={cellStyle}>{referenceButton({
              kind: "product", label: d.product + " · " + d.line + " " + (index + 1),
              field: "product", value: line.fields.product ?? "", line: line.key,
            })}</td>
            {!purchase && <td style={cellStyle}>{referenceButton({
              kind: "unit", label: d.unit + " · " + d.line + " " + (index + 1),
              field: "unit", value: line.fields.unit ?? "", line: line.key,
            })}</td>}
            {(["quantity", "unit_price", purchase ? "measured_weight_kg" : "discount"] as const)
              .map((field, i) => <td key={field} style={cellStyle}>
                {!canSave ? <bdi>{line.fields[field] ?? "—"}</bdi> :
                  lineInput(line, field, [d.quantity, d.unitPrice, purchase ? d.weighing : d.discount][i], index + 1)}
              </td>)}
            {canSave && <td style={cellStyle}><Button type="button" variant="secondary" disabled={busy}
              aria-label={d.removeLine + " " + (index + 1)}
              onClick={() => onChange({ ...values, lines: values.lines.filter(item => item.key !== line.key) })}>{d.removeLine}</Button></td>}
          </tr>)}</tbody>
        </table>
      </div>}
      <div className="edit-actions" style={actionsStyle}>
        {canSave && <>
          <Button type="button" variant="secondary" disabled={busy || values.lines.length >= MAX_DRAFT_LINES} onClick={addLine}>{d.addLine}</Button>
          <Button type="submit" disabled={busy}>{saveLabel}</Button>
        </>}
        {extraActions}
      </div>
    </form>
    {reference && <DraftReferenceDialog domain={domain} kind={reference.kind} label={reference.label}
      language={language} value={reference.value} onChoose={choose} onClose={() => setReference(null)} />}
  </>;
}
