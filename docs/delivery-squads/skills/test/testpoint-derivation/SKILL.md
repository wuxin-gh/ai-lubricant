---
name: testpoint-derivation
description: Derive test points from acceptance criteria — normal and exception path per rule, basis classes (fact/assumption/to-confirm), concrete sample data, no compound points.
---

# Test Point Derivation

## Purpose

Convert acceptance criteria into points a case designer can refine and a
reviewer can audit. The point set is where coverage is won or lost.

## Process

1. Read the AC set; take each numbered criterion as a unit.
2. For every criterion generate at least one normal-path point and one
   exception-path point.
3. Apply the design method that fits the criterion: equivalence classes, boundary
   values, decision tables, state transitions, scenario method, orthogonal
   arrays, or error guessing.
4. For each point write: trigger, sample data (concrete values), expected
   result, impact if it fails.
5. Assign a basis class: fact (quoted from the requirement), assumption (marked,
   with the assumption stated), to-confirm (raised as a question).
6. Keep one facet per point; split compound points.

## Coverage axes

Attach every point to the platform's coverage axes so the coverage matrix can
report lit / gap / N/A per criterion and per surface.

## Output

Test point proposals through the generation pipeline, with basis classes and
coverage axes attached.

## Rule

An assumption is never promoted to a fact to make the point look stronger. A
criterion that cannot be turned into a concrete point is a question for the
requirement squad, raised through the platform.

## Handoff

Confirmed points become the input to case design; the basis distribution is
what the test reviewer weighs at the testing handoff.