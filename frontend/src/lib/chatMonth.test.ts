import { describe, expect, it } from "vitest";

import {
  chatBucketCountsTotal,
  currentYearMonth,
  formatChatMonthLabel,
  pickDefaultChatMonth,
  shiftYearMonth,
} from "./chatMonth";

describe("chatMonth", () => {
  it("currentYearMonth uses Asia/Dushanbe calendar month", () => {
    // 2026-11-30 22:00 UTC = 2026-12-01 03:00 Asia/Dushanbe → декабрь
    const decLocal = new Date("2026-11-30T22:00:00.000Z");
    expect(currentYearMonth(decLocal)).toBe("2026-12");
    // 2026-11-30 18:00 UTC = 2026-11-30 23:00 Asia/Dushanbe → ноябрь
    const novLocal = new Date("2026-11-30T18:00:00.000Z");
    expect(currentYearMonth(novLocal)).toBe("2026-11");
  });

  it("shiftYearMonth crosses year boundary", () => {
    expect(shiftYearMonth("2026-12", -1)).toBe("2026-11");
    expect(shiftYearMonth("2026-01", -1)).toBe("2025-12");
  });

  it("formatChatMonthLabel is Russian", () => {
    expect(formatChatMonthLabel("2026-12")).toBe("декабрь 2026");
    expect(formatChatMonthLabel("2026-11")).toBe("ноябрь 2026");
  });

  it("pickDefaultChatMonth prefers previous when current empty", () => {
    expect(
      pickDefaultChatMonth({ currentYm: "2026-12", currentTotal: 0, previousTotal: 12 }),
    ).toBe("2026-11");
    expect(
      pickDefaultChatMonth({ currentYm: "2026-12", currentTotal: 3, previousTotal: 12 }),
    ).toBe("2026-12");
    expect(
      pickDefaultChatMonth({ currentYm: "2026-12", currentTotal: 0, previousTotal: 0 }),
    ).toBe("2026-12");
  });

  it("chatBucketCountsTotal prefers sales_stages sum", () => {
    expect(
      chatBucketCountsTotal({
        transferred: 0,
        own: 0,
        awaiting_reply: 2,
        sold: 0,
        sales_stages: { new: 4, waiting: 1 },
      }),
    ).toBe(5);
  });
});
