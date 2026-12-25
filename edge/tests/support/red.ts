import { test as base } from "vitest";

type TestFn = () => void | Promise<void>;

/** `test` when SEVN_RUN_MARKED=1, otherwise `test.skip`. Name suffix: ` [green after ${wave}]`. */
export function red(wave: string): (name: string, fn: TestFn) => void {
  return (name, fn) => {
    const run = (
      process.env.SEVN_RUN_MARKED === "1" ? base : base.skip
    ) as unknown as (title: string, body: TestFn) => void;
    run(`${name} [green after ${wave}]`, fn);
  };
}
