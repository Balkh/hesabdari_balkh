import type { PartyDetail, PartyInput } from "../services/api";

export function emptyParty(): PartyInput {
  return { name: "", name_fa: "", is_customer: true, is_supplier: false, phone: "", address: "", note: "" };
}

export function editableParty(row: PartyDetail): PartyInput | null {
  if (typeof row.phone !== "string" || typeof row.address !== "string" || typeof row.note !== "string") return null;
  return { name: row.name, name_fa: row.name_fa, is_customer: row.is_customer, is_supplier: row.is_supplier,
    phone: row.phone, address: row.address, note: row.note };
}

export function validPartyInput(input: PartyInput): boolean {
  return Boolean(input.name.trim()) && (input.is_customer || input.is_supplier) &&
    input.name.trim().length <= 200 && input.name_fa.trim().length <= 200 &&
    input.phone.trim().length <= 50 && input.address.trim().length <= 500 && input.note.trim().length <= 500;
}

export function cleanPartyInput(input: PartyInput): PartyInput {
  return { name: input.name.trim(), name_fa: input.name_fa.trim(), is_customer: input.is_customer,
    is_supplier: input.is_supplier, phone: input.phone.trim(), address: input.address.trim(), note: input.note.trim() };
}

export function changedPartyInput(before: PartyInput, after: PartyInput): Partial<PartyInput> {
  const a = cleanPartyInput(after);
  const b = cleanPartyInput(before);
  return {
    ...(a.name !== b.name ? { name: a.name } : {}),
    ...(a.name_fa !== b.name_fa ? { name_fa: a.name_fa } : {}),
    ...(a.is_customer !== b.is_customer ? { is_customer: a.is_customer } : {}),
    ...(a.is_supplier !== b.is_supplier ? { is_supplier: a.is_supplier } : {}),
    ...(a.phone !== b.phone ? { phone: a.phone } : {}),
    ...(a.address !== b.address ? { address: a.address } : {}),
    ...(a.note !== b.note ? { note: a.note } : {}),
  };
}
