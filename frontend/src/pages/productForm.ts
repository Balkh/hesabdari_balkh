import type { ProductDetails, ProductInput } from "../services/api";

export type ProductForm = { [K in keyof ProductInput]: string };
export function emptyProductForm(): ProductForm {
  return { code: "", name: "", name_fa: "", category: "", primary_uom: "", secondary_uom: "", barcode: "", brand: "",
    description: "", conversion_factor: "1", ref_purchase_price: "", ref_sales_price: "", min_stock: "0", max_stock: "", reorder_point: "" };
}
export function productFormFrom(row: ProductDetails): ProductForm {
  return { code: row.code, name: row.name, name_fa: row.name_fa, category: String(row.category_id),
    primary_uom: String(row.primary_uom_id), secondary_uom: row.secondary_uom_id === null ? "" : String(row.secondary_uom_id),
    barcode: row.barcode, brand: row.brand, description: row.description, conversion_factor: row.conversion_factor,
    min_stock: row.min_stock, ref_purchase_price: row.ref_purchase_price ?? "", ref_sales_price: row.ref_sales_price ?? "",
    max_stock: row.max_stock ?? "", reorder_point: row.reorder_point ?? "" };
}
function id(value: string): number | null {
  if (!/^[1-9][0-9]*$/.test(value)) return null;
  const n = Number(value);
  return Number.isSafeInteger(n) && n > 0 ? n : null;
}
function decimal(value: string, scale: number, optional = false): boolean {
  if (optional && value === "") return true;
  const m = /^-?([0-9]+)(?:\.([0-9]+))?$/.exec(value);
  return !!m && m[1].length <= 20 - scale && (m[2]?.length ?? 0) <= scale;
}
export function productInput(form: ProductForm): ProductInput | null {
  const f = Object.fromEntries(Object.entries(form).map(([k, v]) => [k, v.trim()])) as ProductForm;
  const category = id(f.category), primary_uom = id(f.primary_uom), secondary_uom = f.secondary_uom ? id(f.secondary_uom) : null;
  if (!category || !primary_uom || (f.secondary_uom && !secondary_uom) || !f.code || !f.name || !f.name_fa ||
      f.code.length > 30 || f.name.length > 200 || f.name_fa.length > 200 || f.barcode.length > 100 || f.brand.length > 200 ||
      f.description.length > 500 || !decimal(f.conversion_factor, 4) || !decimal(f.min_stock, 3) ||
      !decimal(f.ref_purchase_price, 4, true) || !decimal(f.ref_sales_price, 4, true) || !decimal(f.max_stock, 3, true) ||
      !decimal(f.reorder_point, 3, true)) return null;
  // Never perform monetary arithmetic or impose undocumented sign/ordering rules.
  return { ...f, category, primary_uom, secondary_uom, ref_purchase_price: f.ref_purchase_price || null,
    ref_sales_price: f.ref_sales_price || null, max_stock: f.max_stock || null, reorder_point: f.reorder_point || null };
}
export function productChanges(before: ProductInput, after: ProductInput): Partial<ProductInput> {
  return Object.fromEntries(Object.entries(after).filter(([key, value]) => before[key as keyof ProductInput] !== value));
}
