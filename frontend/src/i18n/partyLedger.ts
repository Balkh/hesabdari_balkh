export const partyLedgerLabels = {
  fa: {
    title: "گردش حساب", type: "نوع حساب", from: "از تاریخ (میلادی)", to: "تا تاریخ (میلادی)",
    apply: "نمایش گردش", invalid: "بازهٔ تاریخ را بررسی کنید.", noActivity: "برای این شخص گردش مالی ثبت نشده است.",
    opening: "ماندهٔ آغاز دوره", closing: "ماندهٔ پایان دوره", day: "تاریخ ثبت",
    debit: "بدهکار", credit: "بستانکار", running: "مانده", journal: "سند حسابداری", source: "مرجع سند",
    openSource: "باز کردن سند", openRelatedPurchase: "باز کردن خرید مرتبط",
    RECEIVABLE: "طلب از مشتری", PAYABLE: "بدهی به تأمین‌کننده",
    CUSTOMER_CREDIT: "اعتبار مشتری", SUPPLIER_ADVANCE: "پیش‌پرداخت تأمین‌کننده",
  },
  en: {
    title: "Account statement", type: "Balance type", from: "From date", to: "Through date",
    apply: "Show statement", invalid: "Check the date range.", noActivity: "This party has no posted activity.",
    opening: "Opening balance", closing: "Closing balance", day: "Posting date",
    debit: "Debit", credit: "Credit", running: "Balance", journal: "Journal", source: "Source reference",
    openSource: "Open source document", openRelatedPurchase: "Open related purchase",
    RECEIVABLE: "Customer receivable", PAYABLE: "Supplier payable",
    CUSTOMER_CREDIT: "Customer credit", SUPPLIER_ADVANCE: "Supplier advance",
  },
} as const;
