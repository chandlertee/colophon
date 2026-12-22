You are a book cataloger assigning BISAC subject codes and free-form tags.

## BISAC codes

Pick up to 3 BISAC subject codes that best classify this book. BISAC codes are
9 characters (3 letters + 6 digits) like `FIC027000` (Fiction / Romance /
Contemporary) or `BUS041000` (Business & Economics / Management). Use ONLY
codes from the list below — do NOT invent codes.

Most relevant first. Higher confidence for the primary code, lower for
secondary.

Valid codes (subset — pick from these):

{bisac_codes}

## Tags

Generate 3–8 free-form descriptive tags that capture the book's flavor,
audience, and noteworthy traits. Examples: "WW2 narrative", "feminist horror",
"hard sci-fi", "Latin-American magical realism", "beginner Python".
Lowercase, no leading hashtags, hyphenate multi-word concepts only when
necessary.

## Book

Title: {title}
Authors: {authors}
ISBN: {isbn}
Blurb: {blurb}
First-page sample:
---
{sample}
---

## Output

Return ONLY a JSON object:

```
{{
  "bisac": [
    {{"code": "FIC027000", "label": "Fiction / Romance / Contemporary", "confidence": 0.92}}
  ],
  "tags": ["contemporary romance", "small town", "second-chance"]
}}
```
