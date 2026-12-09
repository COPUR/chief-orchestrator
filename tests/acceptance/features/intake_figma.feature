@intake @figma
Feature: Figma design requests become canonical work items
  A "#chief <family>" comment or a Ready-for-dev frame becomes a work item with design references and an image export
  URL (never downloaded); the status reply is recorded while intake is in dry run.

  Scenario: A tagged comment with acceptance is handed off and a ready frame waits for refinement
    Given the intake worker runs on the acceptance Temporal
    And a fake Figma file with a tagged comment and a Ready for dev frame
    When the "figma" source is polled
    Then work item "FIGMAFAKEFILE0000000:comment:900001" from "figma" is "handed_off"
    And the hand-off for "FIGMAFAKEFILE0000000:comment:900001" from "figma" targets queue "chief-opf" as a recorded dry run
    And work item "FIGMAFAKEFILE0000000:node:12:34" from "figma" is "needs_refinement"
    And work item "FIGMAFAKEFILE0000000:node:12:34" from "figma" carries a design reference with an image export URL
    And the "figma-status" write-back for "FIGMAFAKEFILE0000000:node:12:34" from "figma" is "would_write"
    And nothing was written to the fake "figma" site
