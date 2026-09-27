---
description: Research documented external API behavior for a question, without changing the repository
agent: api-researcher
---

Research documented external API behavior for the question below, without changing the
repository.

Question: $ARGUMENTS

Example: `/api-research Pinterest API HTTP 429 semantics for POST /pins`

If no argument is given, ask what to research rather than guessing.

Delegate the whole task to the `api-researcher` subagent. The subagent owns the method
and the report format. Do not duplicate them here.
