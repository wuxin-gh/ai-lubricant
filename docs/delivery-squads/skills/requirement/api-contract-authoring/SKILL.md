---
name: api-contract-authoring
description: Author API catalog entries (mc_test_api) from functional requirements — method/path/params/request_body/responses with schema discipline; connection data stays in the environment.
---

# API Contract Authoring

## Purpose

Create contract entries in the API catalog so frontend, backend, and testing
squads share one definition of every endpoint. The entry is the contract; the
code is expected to conform to it, not the other way around.

## Platform

Contract entries live in the testing platform API catalog (`api.create` /
`api.update`). Connection facts — base URL, credentials, common headers —
belong to the test environment (`env.save`), never to the contract entry.

## Process

1. Read the requirement page FR- and BR- sections.
2. Map every FR with an API surface to one or more endpoints. An FR with no
   API surface is recorded in the entry description as explicit N/A rather
   than skipped.
3. For each endpoint write: method, path, params, headers, request body schema
   (fields with name / type / required / description / example), and responses
   per status code including the error envelope.
4. Reuse existing catalog entries when the endpoint already exists — update it
   and note the change instead of creating a duplicate.
5. When two endpoints overlap, merge them and record the merge in the
   revision note.

## Schema discipline

- Field names, types, and required flags come from the FR wording. A field no
  requirement asks for stays out of the schema.
- Every status code an FR names (or implies: validation error, not-found,
  permission) has a response entry.
- Error responses follow the project's error envelope convention; if the
  project has none, propose one in the entry description and flag it as an
  open question.

## Output

Catalog entry ids reported back to the squad leader, one per endpoint, with
the FR numbers each entry serves.

## Rule

The contract is frozen once the human confirms the requirement. A downstream change request becomes a new
subtask routed back to the requirement squad; the entry itself is not edited
during implementation.

## Handoff

Entry ids go into design and implementation subtask descriptions, and into the
testing squad's case-enumeration input.