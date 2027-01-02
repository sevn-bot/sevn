import { expect, test, vi } from "vitest";
import { z } from "zod";

test("A2UI validates normal lists and rejects oversized arrays before parsing their items", async () => {
  const visit = vi.fn((value: string) => value);
  const items = z.array(z.string().transform(visit));
  expect(items.parse(["Ada", "Grace"])).toEqual(["Ada", "Grace"]);
  expect(visit).toHaveBeenCalledTimes(2);

  visit.mockClear();
  expect(items.max(1).safeParse(["Ada", "Grace"]).success).toBe(false);
  const result = await items.safeParseAsync(Array(4097).fill("value"));
  expect(result.success).toBe(false);
  expect(result.error?.issues).toHaveLength(1);
  expect(visit).not.toHaveBeenCalled();
});
