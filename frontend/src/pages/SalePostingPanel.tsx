import { useId, useRef, useState } from "react";
import { Button } from "../components";
import { DraftReferenceDialog, draftReferenceName } from "../components/DraftReferenceDialog";
import { draftLabels } from "../i18n/drafts";
import type { Language } from "../i18n/translations";
import { maxPostingAllocations, type PostingAllocation, type ReferenceOption, type SalePosting } from "../services/draftApi";
import { fieldStyle } from "../theme/sharedStyles";
import { displayDraftDate, normalizeDraftDigits, type DraftLine } from "./draftForm";

type Allocation = { key: number; quantity: string; warehouse?: ReferenceOption };
type PostingProps = {
  language: Language; lines: DraftLine[]; references: Record<string, ReferenceOption>; busy: boolean;
  onPost: (allocations: PostingAllocation[]) => void;
};

function allocationQuantity(value: string) {
  return /^[0-9]{1,10}$/.test(value) && Number(value) <= 2147483647 ? Number(value) : 0;
}

function productLabel(line: DraftLine, index: number, references: PostingProps["references"], language: Language) {
  const option = references[`product:${line.fields.product}`];
  return option ? draftReferenceName(option, language) : `${draftLabels[language].line} ${index + 1}`;
}

export function SalePostingEditor({ language, lines, references, busy, onPost }: PostingProps) {
  const d = draftLabels[language];
  const nextKey = useRef(lines.length);
  const [entered, setEntered] = useState<Record<number, Allocation[]>>(() => Object.fromEntries(
    lines.map((line, index) => [line.key, [{ key: index, quantity: line.fields.quantity ?? "" }]]),
  ));
  const [picker, setPicker] = useState<{ lineKey: number; allocation: Allocation } | null>(null);
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const plan = lines.map(line => {
    const rows = entered[line.key];
    const required = allocationQuantity(line.fields.quantity ?? "");
    const total = rows.reduce((sum, row) => sum + (row.warehouse ? allocationQuantity(row.quantity) : 0), 0);
    const valid = required > 0 && total === required && rows.every(row => row.warehouse && allocationQuantity(row.quantity) > 0) &&
      new Set(rows.map(row => row.warehouse?.value)).size === rows.length;
    return { line, rows, required, total, valid };
  });
  const count = plan.reduce((sum, item) => sum + item.rows.length, 0);
  const ready = count > 0 && count <= maxPostingAllocations && plan.every(item => item.line.id && item.valid);

  function change(lineKey: number, key: number, fields: Partial<Allocation>) {
    setEntered(current => ({ ...current, [lineKey]: current[lineKey].map(row => row.key === key ? { ...row, ...fields } : row) }));
  }

  return <details className="sale-posting">
    <summary>{d.openPosting}</summary>
    <form className="posting-form" onSubmit={event => {
      event.preventDefault();
      if (!ready || busy) return;
      onPost(plan.flatMap(({ line, rows }) => rows.map(row => ({
        line_id: line.id!, warehouse_id: Number(row.warehouse!.value), quantity: allocationQuantity(row.quantity),
      }))));
    }}>
      {plan.map(({ line, rows, required, total, valid }, index) => <fieldset key={line.key} className="posting-line">
        <legend><bdi>{productLabel(line, index, references, language)}</bdi></legend>
        <p className="posting-quantity" data-complete={valid}>{d.allocated} <bdi>{number.format(total)} / {number.format(required)}</bdi></p>
        {rows.map((allocation, rowIndex) => <div className="posting-allocation" key={allocation.key}>
          <Button type="button" variant="secondary" disabled={busy}
            aria-label={`${d.warehouse} · ${d.line} ${index + 1} · ${rowIndex + 1}`}
            onClick={() => setPicker({ lineKey: line.key, allocation })}>
            <bdi>{allocation.warehouse ? draftReferenceName(allocation.warehouse, language) : d.chooseWarehouse}</bdi>
          </Button>
          <label>{d.quantity}<input style={fieldStyle} data-allocation-quantity inputMode="numeric" maxLength={10}
            dir="ltr" required disabled={busy} value={allocation.quantity} onChange={event =>
              change(line.key, allocation.key, { quantity: normalizeDraftDigits(event.target.value) })} /></label>
          {rows.length > 1 && <Button type="button" variant="secondary" disabled={busy}
            onClick={() => setEntered(current => ({ ...current,
              [line.key]: current[line.key].filter(row => row.key !== allocation.key) }))}>{d.removeWarehouse}</Button>}
        </div>)}
        <Button type="button" variant="secondary" disabled={busy || count >= maxPostingAllocations} onClick={() => {
          const allocation = { key: nextKey.current++, quantity: "" };
          setEntered(current => ({ ...current, [line.key]: [...current[line.key], allocation] }));
        }}>{d.addWarehouse}</Button>
        {!valid && <p className="posting-help">{d.postingLineInvalid}</p>}
      </fieldset>)}
      <p className="posting-help">{d.postingEffects}</p>
      <Button type="submit" disabled={busy || !ready}>{d.confirmPosting}</Button>
    </form>
    {picker && <DraftReferenceDialog domain="sales" kind="warehouse" language={language} label={d.chooseWarehouse}
      value={picker.allocation.warehouse?.value ?? ""} onClose={() => setPicker(null)} onChoose={warehouse => {
        change(picker.lineKey, picker.allocation.key, { warehouse: warehouse ?? undefined });
        setPicker(null);
      }} />}
  </details>;
}

export function SalePostingReceipt({ language, lines, references, posting }: Pick<PostingProps, "language" | "lines" | "references"> & {
  posting: SalePosting;
}) {
  const d = draftLabels[language];
  const heading = useId();
  const number = new Intl.NumberFormat(language === "fa" ? "fa-AF" : "en");
  const allocations = posting.allocations ?? [];
  const lineLabels = new Map(lines.map((line, index) => [line.id, productLabel(line, index, references, language)]));
  return <>
    <section className="sale-posting posting-receipt" aria-labelledby={heading}>
      <h4 id={heading}>{d.salePosting}</h4>
      <dl className="commercial-approval-facts">
        <div><dt>{d.postedOn}</dt><dd><time dateTime={posting.posted_at}>
          <bdi>{displayDraftDate(posting.posted_at, language)}</bdi>
        </time></dd></div>
        {posting.journal_number && <div><dt>{d.postingJournal}</dt><dd><bdi>{posting.journal_number}</bdi></dd></div>}
      </dl>
    </section>
    {allocations.length > 0 && <section className="sale-posting warehouse-execution" aria-labelledby={`${heading}-warehouse`}>
      <h4 id={`${heading}-warehouse`}>{d.warehouseExecution}</h4>
      {allocations.some(allocation => allocation.checked_quantity !== undefined) &&
        <p className="posting-help">{d.warehouseExecutionHint}</p>}
      <ul className="warehouse-execution-list" role="list">
        {allocations.map(allocation => {
          const checked = allocation.checked_quantity;
          const warehouse = language === "fa" ? allocation.warehouse_name_fa || allocation.warehouse_name : allocation.warehouse_name;
          return <li key={`${allocation.sale_line_id}:${allocation.warehouse_id}`}>
            <div className="warehouse-execution-identity">
              <strong><bdi>{lineLabels.get(allocation.sale_line_id)}</bdi></strong>
              <bdi>{warehouse}</bdi>
            </div>
            <dl className="warehouse-execution-quantities">
              <div><dt>{d.allocated}</dt><dd><bdi>{number.format(allocation.quantity)}</bdi></dd></div>
              {checked !== undefined && <>
                <div><dt>{d.checkedQuantity}</dt><dd><bdi>{number.format(checked)}</bdi></dd></div>
                <div><dt>{d.remainingToCheck}</dt><dd><bdi>{number.format(allocation.quantity - checked)}</bdi></dd></div>
              </>}
              {allocation.delivered_quantity !== undefined && <div><dt>{d.deliveredQuantity}</dt>
                <dd><bdi>{number.format(allocation.delivered_quantity)}</bdi></dd></div>}
            </dl>
            {checked !== undefined && <progress max={allocation.quantity} value={checked} aria-hidden="true" />}
          </li>;
        })}
      </ul>
    </section>}
  </>;
}
