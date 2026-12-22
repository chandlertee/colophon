You are comparing two book records to decide whether they refer to the same
work. Be conservative — books with the same title but different authors are
common and must NOT be marked the same. Editions, translations, and
abridgments of the same work ARE the same work for our purposes; reprints with
different ISBNs ARE the same work.

## Book A

Title: {a_title}
Authors: {a_authors}
ISBN: {a_isbn}
Publisher: {a_publisher}
Year: {a_year}
Language: {a_language}
File: {a_format}, {a_size}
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
File: {b_format}, {b_size}
First-page sample:
---
{b_sample}
---

## Output

Return ONLY a JSON object:

```
{{
  "same_work": true | false,
  "confidence": float between 0 and 1,
  "reasoning": string  // 1-3 sentences citing concrete evidence
}}
```
