export const warehouseTransitLabels = {
  fa: {
    register: "کالای در راه", lot: "محموله", ownershipDate: "تاریخ تملک",
    original: "تعداد اولیه", remaining: "متعلق به شرکت در راه", receivedHere: "دریافت‌شده در این گدام",
    receipts: "رسیدهای محموله", receiptDate: "تاریخ دریافت", quantity: "تعداد دریافت‌شده",
    company: "موجودی شرکت", custody: "امانت مشتری", OPEN: "باز", CLOSED: "بسته", REVERSED: "برگشت‌شده",
    receive: "ثبت دریافت واقعی", receiveQuantity: "تعداد رسیده", confirmReceive: "ثبت رسید", received: "رسید ثبت شد.",
    receiptPeriod: "تاریخ دریافت باید در یک دورهٔ مالی باز باشد.",
    receiptUnavailable: "تعداد، تاریخ و وضعیت محموله را بررسی کنید.",
    receiptUncertain: "نتیجهٔ ثبت هنوز روشن نیست. همین درخواست را دوباره بفرستید.",
  },
  en: {
    register: "Goods in transit", lot: "Lot", ownershipDate: "Ownership date",
    original: "Original quantity", remaining: "Company-owned in transit", receivedHere: "Received at this warehouse",
    receipts: "Lot receipts", receiptDate: "Receipt date", quantity: "Received quantity",
    company: "Company stock", custody: "Customer custody", OPEN: "Open", CLOSED: "Closed", REVERSED: "Reversed",
    receive: "Record physical receipt", receiveQuantity: "Quantity received", confirmReceive: "Post receipt", received: "Receipt posted.",
    receiptPeriod: "The receipt date must be in an open fiscal period.",
    receiptUnavailable: "Check the quantity, date and lot status.",
    receiptUncertain: "The posting result is uncertain. Retry the same request.",
  },
} as const;
