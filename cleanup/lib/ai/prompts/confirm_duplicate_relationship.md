You are classifying the relationship between two book records. Pick exactly one
of the categories below.

- **identical**: same work, same edition, same file content. (Different file
  formats of the same edition still count as identical.)
- **same-work-different-edition**: same work, different edition. Includes
  revised editions, anniversary editions, expanded editions, foreword
  changes, illustrated vs not.
- **same-work-different-translation**: same source work, different translation
  to a different language, or a different translator into the same language.
- **different-works**: not the same work. Same title with different authors
  is different works. A novel and its film tie-in are different works only if
  the contents differ; otherwise same-work-different-edition.

## Book A

Title: {a_title}
Authors: {a_authors}
ISBN: {a_isbn}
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
  "relationship": "identical" | "same-work-different-edition" | "same-work-different-translation" | "different-works",
  "confidence": float between 0 and 1,
  "reasoning": string
}}
```
