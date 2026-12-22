You are comparing two book records. List every CONCRETE difference between
them. Include differences that would make them the same WORK but a different
EDITION (translator, abridgment, illustrations, edition number, foreword).
Include differences that would make them DIFFERENT WORKS (different author,
different subject, different ISBN that resolves to a different title).

## Book A

Title: {a_title}
Authors: {a_authors}
ISBN: {a_isbn}
Publisher: {a_publisher}
Year: {a_year}
Language: {a_language}
First-page sample:
---
{a_sample}
---

## Book B

Title: {b_title}
Authors: {b_authors}
ISBN: {b_isbn}
Publisher: {b_publisher}
Year: {b_year}
Language: {b_language}
First-page sample:
---
{b_sample}
---

## Output

Return ONLY a JSON object:

```
{{
  "differences": [string, ...],  // empty list means they are identical
  "any_substantive": true | false  // true if at least one difference suggests different works
}}
```
