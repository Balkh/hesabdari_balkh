export const warehouseTransitLabels = {
  fa: {
    register: "کالای در راه", lot: "محموله", ownershipDate: "تاریخ تملک",
    original: "تعداد اولیه", remaining: "متعلق به شرکت در راه", receivedHere: "دریافت‌شده در این گدام",
    receipts: "رسیدهای محموله", receiptDate: "تاریخ دریافت", quantity: "تعداد دریافت‌شده",
    company: "موجودی شرکت", custody: "امانت مشتری", OPEN: "باز", CLOSED: "بسته", REVERSED: "برگشت‌شده",
  },
  en: {
    register: "Goods in transit", lot: "Lot", ownershipDate: "Ownership date",
    original: "Original quantity", remaining: "Company-owned in transit", receivedHere: "Received at this warehouse",
    receipts: "Lot receipts", receiptDate: "Receipt date", quantity: "Received quantity",
    company: "Company stock", custody: "Customer custody", OPEN: "Open", CLOSED: "Closed", REVERSED: "Reversed",
  },
} as const;
