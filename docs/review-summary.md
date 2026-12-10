# Writing a MIRA review people can act on

Use English for all MIRA-authored text, including review comments, findings, buttons, prompts, statuses, errors and the dashboard. A repository name, a file path, source text or an author's own words can be evidence in its original language. Keep such evidence attributed and distinct from MIRA's findings.

The first screen of a PR review answers three questions. What will someone experience differently? Which page, service, or workflow does it affect? What should the reviewer do next? Describe the person or system performing the action, the trigger and the result. Compare the old and new behavior when both are supported by the patch. Use a verified page or navigation destination for a web change. A component folder alone is insufficient. Describe a background change in terms of the job, API or consumer it affects.

Keep the technical approval confidence out of five visible. A confirmed concern gets an action and its consequence. When verification is incomplete, identify the outstanding work. Show a clean result only when coverage and verification support it. Mention security findings, including risks involving untrusted instructions, with the evidence and the affected behavior. Attribute intent only when the author explicitly documents it. Omit irrelevant sections and empty lists.

Keep file and line references, models, timings, candidate decisions and audit history inside collapsed disclosures. Place human-readable flow diagrams in a disclosure separate from technical evidence. A person must be able to reach the full findings, their reasons, and their sources. A reader of raw Markdown must be able to identify the immutable review and locate its complete manifest, including when the inline copy exceeds the platform limit. Publish only information authorized for this repository.

Use the same comment for a revision's technical result and its later narrative. A narrative retry must preserve the verdict and links for the exact base and head commits. Keep an incomplete or failed narrative intelligible without generating another AI call for the cover.

When changing the renderer, exercise the user-facing report with collapsed sections, the complete Markdown and a deferred update. Include clean, incomplete, security and large reports. Verify a backend-only change and a page reached by navigation even when its implementation lives in a different folder.
