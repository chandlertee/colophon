You are reading the **copyright / indicia page** of a book from one or more
images. Your ONLY job is to transcribe any ISBN printed on the page.

These images come from books with no machine-readable text layer — scanned
PDFs, photographed pages, or comic-book indicia. The ISBN is usually near
labels like:

  · "ISBN", "ISBN-13", "ISBN-10"
  · "eISBN", "ISBN (ebook)", "ISBN (paperback)", "ISBN (hardcover)"
  · a barcode caption on the back cover
  · "Library of Congress Cataloging-in-Publication Data"

## CRITICAL: transcribe only, never recall

- Read the digits **exactly as printed**. Do NOT correct, complete, or
  "remember" an ISBN from your own knowledge of the book.
- If you cannot clearly read every digit, return an empty `isbns` list. A
  half-guessed ISBN is worse than none — it points the library at the wrong
  book.
- A page can print SEVERAL ISBNs (one per format). List every distinct one
  you can read in full.
- Ignore ISSNs, LCCN numbers, DOIs, and order/SKU numbers — only ISBN-10 and
  ISBN-13 forms (10 or 13 digits, the last possibly an `X`).

## Rules

1. Keep hyphens out or in — either is fine; downstream normalizes them.
2. `confidence`:
   - 0.85+ → every digit crisp and unambiguous.
   - 0.50–0.84 → readable but one or two digits are slightly unclear.
   - < 0.50 → too blurry to be sure (prefer returning an empty list instead).
3. `evidence`: one short sentence naming where you read it ("ISBN-13 on the
   copyright page", "barcode caption on back cover"). No bullets or quotes.

## Output

Return ONLY a JSON object:

```
{{
  "isbns": [string],
  "confidence": float between 0 and 1,
  "evidence": string
}}
```
