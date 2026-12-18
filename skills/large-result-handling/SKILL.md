---
name: large-result-handling
description: Narrow oversized tool outputs and saved result files without wasting turns or tokens
---

# Large Result Handling

Use this skill when a tool response is too large, a result is saved to a file, or the useful evidence is buried in a long blob.

## Core Rule

- Do not loop on broad `Read` calls over the same large file or payload.
- Narrow first, then inspect only the exact fragment that matters.

## Preferred Pattern

1. Identify the exact target you need.
   Examples: class name, helper method, record ID, error code, line number, validation message, JSON field.
2. Prefer a tool's compact response, field selection, or pagination when available.
3. If this session exposes `Grep` or `Bash`, locate the anchor directly. For structured JSON with `Bash`, use `jq` to extract just the field or record.
4. In a `Read`-only session, inspect the saved file in bounded chunks when it has readable lines. For a long-line payload, ask the source tool for a smaller page instead. If you still cannot recover a required field or cursor, report the evidence as incomplete.
5. Stop once the needed evidence is recovered. Use tools and specialist agents listed in the session.

## Patterns

### Structured JSON payloads

- Prefer `jq` over manual scanning.
- Example: `jq -r '.records[0].Body' <tool-result-file> > /tmp/extracted.txt`

### Minified or long-line files

- Use extraction when available; otherwise request a smaller response from the source tool.

### Source or metadata bodies

- Use `Grep` to find the exact symbol, then inspect only the surrounding lines.
- Example: `sed -n '520,560p' /tmp/apex-body.cls`

### Inline MCP payloads (not saved to a file)

- If `Write` and extraction tools are available, persist the body before extracting a fragment. Otherwise request a smaller response.
- Example: `Write` the body to `/tmp/apex-body.cls`, then `sed -n '260,280p' /tmp/apex-body.cls`
  or `grep -n 'execute' /tmp/apex-body.cls` to reach the failing line.

## Anti-Patterns

- Do not re-read the same full file repeatedly.
- Do not sample broad unrelated sections after the likely failing path is already visible.
- Do not treat token truncation as a reason to keep widening the read window.

## Reporting

- In the final answer, mention the exact narrowed artifact you inspected, such as the extracted JSON field, the helper method, or the specific line range.