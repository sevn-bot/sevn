---
name: pdf
description: Inspect, extract, and verify PDF documents in the current workspace.
version: "1.0.0"
---

# PDF

Confirm the input and keep original files available. Use `pdfinfo` to check the
page count and page sizes, and `pdftotext -layout input.pdf output.txt` to retain
the structure of tables and columns. Use `-f` and `-l` for a page range.

For scanned or layout-sensitive pages, render the relevant pages with
`pdftoppm -png` and inspect the images. Report the pages you checked and
distinguish extracted text from text inferred visually.

When creating or editing a PDF, write a separate output and inspect every
affected page. Verify links, form field contents, and page count as applicable.
