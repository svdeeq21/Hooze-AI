import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, beforeAll } from "vitest";

// Every test file starts from the same seeded demo data: one file's changes can't make another pass or fail (HZ-036).
beforeAll(async () => {
  const r = await fetch("http://127.0.0.1:8765/demo/reset", { method: "POST", headers: { "x-api-key": "test-key" } });
  if (!r.ok) throw new Error(`demo reset failed: ${r.status}`);
});

afterEach(() => { cleanup(); sessionStorage.clear(); });
window.confirm = () => true;                       // destructive buttons ask first; tests accept
window.HTMLElement.prototype.scrollIntoView = () => {};
Object.assign(navigator, { clipboard: { writeText: async () => {} } });
