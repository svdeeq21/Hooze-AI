// The column-matching step of the listings import (CSV, pasted text or Excel all go through it). Pure logic: no server needed.
import { describe, expect, it } from "vitest";
import { detectColumns, rowsToListings } from "../src/portal/listingCsv";
import type { Attribute } from "../src/portal/api";

const attributes = [{ name: "bedrooms", label: "Bedrooms", type: "number" }, { name: "plot_size", label: "Plot size", type: "number" }] as Attribute[];
const opts = { categories: ["rent", "sale"], attributes, currency: "NGN" };

describe("listing import: matching columns", () => {
  it("recognises the usual headings in any order and case, agency attributes included", () => {
    expect(detectColumns(["Property Name", "PRICE", "Area", "Notes", "Plot_Size", "Bedrooms"], attributes))
      .toEqual([null, "price", "location", "internal_notes", "attr:plot_size", "attr:bedrooms"]);
  });

  it("understands the short forms people type, and an exact heading beats a short one", () => {
    expect(detectColumns(["Property", "Asking", "Beds", "Plot"], attributes)).toEqual(["title", "price", "attr:bedrooms", "attr:plot_size"]);
    expect(detectColumns(["Beds", "Bedrooms"], attributes)).toEqual([null, "attr:bedrooms"]);
    expect(detectColumns(["Be", "Xyz"], attributes)).toEqual([null, null]);           // too short to guess from
  });

  it("never gives two columns the same field: the first heading wins", () => {
    expect(detectColumns(["Title", "Name", "Price", "Amount"], attributes)).toEqual(["title", null, "price", null]);
  });

  it("a mapping chosen on screen overrides the headings (for sheets whose headings mean nothing)", () => {
    const rows = [["Col A", "Col B", "Col C", "Col D"], ["2-Bed Flat, Jabi", "45m", "Jabi", "2"], ["", "10m", "Nowhere", "1"]];
    const auto = rowsToListings(rows, opts);
    expect(auto.items).toHaveLength(0);                     // nothing is called "title": every row would be skipped
    const r = rowsToListings(rows, opts, ["title", "price", "location", "attr:bedrooms"]);
    expect(r.skipped).toBe(1);
    expect(r.items[0]).toMatchObject({ title: "2-Bed Flat, Jabi", price_minor: 45_000_000_00, location: "Jabi", attributes: { bedrooms: 2 } });
  });

  it("ignores a mapping to an attribute the agency doesn't have", () => {
    const r = rowsToListings([["a", "b"], ["Plot in Kuje", "600"]], opts, ["title", "attr:swimming_pool"]);
    expect(r.items[0].attributes ?? {}).toEqual({});
  });
});
