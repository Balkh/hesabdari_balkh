export const warehouseStockLabels = {
  fa: {
    stock: "موجودی گدام", search: "نام یا کد کالا", onHand: "موجودی ثبت‌شده",
    nonzero: "موجودی غیرصفر", allStock: "همهٔ اقلام دارای گردش",
    movements: "گردش کالا", type: "نوع گردش", change: "تغییر تعداد", day: "تاریخ گردش",
    from: "از تاریخ (میلادی)", to: "تا تاریخ (میلادی)", invalidDates: "بازهٔ تاریخ را بررسی کنید.",
    OPENING: "موجودی آغازین", PURCHASE_RECEIPT: "رسید خرید", PURCHASE_RETURN: "برگشت خرید",
    SALES_ISSUE: "خروج فروش", SALES_RETURN: "برگشت فروش", TRANSFER_IN: "انتقال ورودی",
    TRANSFER_OUT: "انتقال خروجی", ADJUSTMENT_IN: "اصلاح افزایشی", ADJUSTMENT_OUT: "اصلاح کاهشی", SHORTAGE: "کسری",
  },
  en: {
    stock: "Warehouse stock", search: "Product name or code", onHand: "Recorded on hand",
    nonzero: "Nonzero stock", allStock: "All items with movements",
    movements: "Stock movements", type: "Movement type", change: "Quantity change", day: "Movement date",
    from: "From date", to: "Through date", invalidDates: "Check the date range.",
    OPENING: "Opening stock", PURCHASE_RECEIPT: "Purchase receipt", PURCHASE_RETURN: "Purchase return",
    SALES_ISSUE: "Sales issue", SALES_RETURN: "Sales return", TRANSFER_IN: "Transfer in",
    TRANSFER_OUT: "Transfer out", ADJUSTMENT_IN: "Increase adjustment", ADJUSTMENT_OUT: "Decrease adjustment", SHORTAGE: "Shortage",
  },
} as const;
