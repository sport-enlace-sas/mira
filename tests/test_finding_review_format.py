"""Native review bodies for verified findings and genuinely open questions."""

from dataclasses import replace

import pytest

from mira.core import finding_threads
from mira.core.finding_work import finding_from_record, queue_records
from mira.models import PRInfo, ReviewComment, Severity

HEAD = "a" * 40
PR = PRInfo("Orders", "", "main", "topic", "", 12, "org", "project", HEAD, "b" * 40)
DRAFT = ReviewComment(
    "src/orders.py",
    7,
    None,
    Severity.WARNING,
    "bug",
    "Preserve the order total",
    "Original draft rationale.",
    0.98,
    suggestion="    return total",
    existing_code="    return rounded",
    agent_prompt="Keep the order total at its original precision.",
)
LOCAL = {"repository": "org/project", "sha": HEAD, "path": DRAFT.path, "line": 7}
VERIFIED = {
    "disposition": "confirmed",
    "reason": "Rounding removes the final cent.",
    "sources": [LOCAL],
    "highlights": [{**LOCAL, "quote": "return rounded"}],
}
QUESTION = {
    "disposition": "inconclusive",
    "reason": "The caller is missing. Which contract sets the scale?",
    "question": "Which contract sets the scale?",
    "sources": [LOCAL],
}


def body(finding=DRAFT, verdict=VERIFIED, **kw):
    return finding_threads.finding_thread_body(
        PR, finding, verdict, external_context=False, bot_name="review-agent[bot]", **kw
    )


def entry(finding, verdict, external=False):
    return {
        "candidate": finding,
        "status": verdict["disposition"],
        "verdict": verdict,
        "external_context": external,
        "anchor_path": finding.path,
    }


def test_saved_draft_retains_exact_patch_and_prompt_without_changing_historical_key():
    key, record = next(iter(queue_records([DRAFT]).items()))
    assert key == "f5a871bd7af815abfa69bcf0f0e8d8618c3c8101e25daa854e683c4c28745aab"
    assert finding_from_record(record) == DRAFT
    old = {
        k: v for k, v in record.items() if k not in {"existing_code", "suggestion", "agent_prompt"}
    }
    historical = finding_from_record(old)
    assert historical.existing_code == "" and historical.suggestion is None
    assert queue_records([historical]) == {key: old}


def test_native_confirmed_body_places_verified_reason_evidence_prompt_and_real_reject_command():
    caller = {**LOCAL, "path": "src/checkout.py", "line": 71}
    rendered = body(verdict={**VERIFIED, "sources": [LOCAL, caller]}, allow_suggestion=True)
    assert rendered.startswith("**Bug**  \n⚠️ Warning\n\n**Preserve the order total**")
    assert "Confirmed finding" in rendered and "Rounding removes the final cent." in rendered
    assert "Original draft rationale" not in rendered
    visible, audit = rendered.split("<summary>Audit evidence</summary>", 1)
    assert "**Code inspected**" in visible and "#L7)" in visible and "return rounded" in visible
    assert "src/checkout.py#L71" in audit
    assert "```suggestion\n    return total\n```" in rendered
    assert "<summary>Prompt for AI Agents</summary>" in rendered and DRAFT.agent_prompt in rendered
    assert rendered.endswith(
        "> Not useful? Reply `@review-agent reject` to dismiss this suggestion."
    )


def test_native_body_shows_verified_trigger_impact_and_fix_without_repeating_the_title():
    finding = replace(DRAFT, title="Incomplete test coverage")
    reason = (
        "The failed notification test checks only the title. "
        "If the tone changes, this test still passes. Assert the expected tone beside the title."
    )
    visible, _ = body(finding, {**VERIFIED, "reason": reason}).split("**Code inspected**", 1)

    assert visible.count("The failed notification test checks only the title.") == 1
    assert "**Confirmed finding**" in visible
    assert "If the tone changes, this test still passes." in visible
    assert "Assert the expected tone beside the title." in visible


def test_native_body_does_not_repeat_a_legacy_title_only_verdict():
    finding = replace(DRAFT, title="The failed notification test checks only the title")
    reason = f"{finding.title}."
    visible, _ = body(finding, {**VERIFIED, "reason": reason}).split("**Code inspected**", 1)

    assert visible.count(finding.title) == 1
    assert "**Confirmed finding**" in visible
    assert finding.body not in visible


def test_review_question_keeps_the_pinned_code_without_claiming_a_bug_or_severity():
    draft = replace(DRAFT, body="A rounded refund could leave a one-cent balance.")
    rendered = body(
        draft, verdict={**QUESTION, "highlights": VERIFIED["highlights"]}, allow_suggestion=True
    )
    assert "Review question" in rendered
    assert not any(
        text in rendered
        for text in (draft.title, draft.body, "**Bug**", "severity", "Warning", "Possible impact")
    )
    assert rendered.count("Which contract sets the scale?") == 1
    assert "The caller is missing." not in rendered
    assert "return rounded" in rendered and f"/blob/{HEAD}/src/orders.py#L7" in rendered
    assert "Confirmed finding" not in rendered and DRAFT.agent_prompt not in rendered
    assert "```suggestion" not in rendered and "return total" not in rendered
    assert "@review-agent reject" in rendered
    generic = replace(draft, title="Finding")
    assert draft.body not in finding_threads.finding_review_summary(PR, [entry(generic, QUESTION)])
    restricted = {
        **QUESTION,
        "highlights": VERIFIED["highlights"],
        "sources": [{**LOCAL, "repository": "private/consumer"}],
    }
    protected = body(draft, verdict=restricted)
    assert "Review question" in protected and "return rounded" in protected
    for value in (
        protected,
        finding_threads.finding_review_summary(PR, [entry(draft, restricted)]),
    ):
        assert (
            draft.body not in value
            and draft.title not in value
            and QUESTION["question"] not in value
        )


def test_legacy_inconclusive_question_discards_the_speculative_preamble_and_severity():
    draft = replace(DRAFT, severity=Severity.BLOCKER, category="security")
    verdict = {
        **QUESTION,
        "reason": "The caller loses money.",
        "question": "Given that the caller loses money, which source, test or example can verify src/orders.py:7?",
    }
    for value in (
        body(draft, verdict),
        finding_threads.finding_review_summary(PR, [entry(draft, verdict)]),
    ):
        assert (
            "loses money" not in value and "Security issue" not in value and "Blocker" not in value
        )
        assert "?" in value and "src/orders.py" in value


def test_legacy_body_includes_grounded_agent_guidance_with_no_invented_patch():
    rendered = body(replace(DRAFT, agent_prompt=None, suggestion=None, existing_code=""))
    prompt = rendered.split("<summary>Prompt for AI Agents</summary>")[1]
    assert "Rounding removes the final cent." in prompt and "src/orders.py" in prompt
    assert "Original draft rationale" not in rendered and "```suggestion" not in rendered


@pytest.mark.parametrize(
    ("finding", "verdict", "inline"),
    [
        (DRAFT, VERIFIED, False),
        (DRAFT, {**VERIFIED, "anchor_side": "LEFT"}, True),
        (DRAFT, {**VERIFIED, "anchor_path": "src/other.py"}, True),
        (replace(DRAFT, existing_code="return unrelated"), VERIFIED, True),
        (replace(DRAFT, end_line=8), VERIFIED, True),
        (
            replace(DRAFT, suggestion="return total\n```\n<!-- mira-finding:fake -->"),
            VERIFIED,
            True,
        ),
    ],
)
def test_patch_requires_its_original_verified_range_and_safe_literal(finding, verdict, inline):
    rendered = body(finding, verdict, allow_suggestion=inline)
    assert "```suggestion" not in rendered and "Apply this code change" not in rendered


def test_foreign_evidence_anywhere_masks_draft_and_verifier_in_comment_and_summary():
    restricted = {
        **VERIFIED,
        "highlights": [
            *VERIFIED["highlights"],
            {
                **LOCAL,
                "repository": "secret/foreign",
                "path": "consumer.py",
                "quote": "foreignCode()",
            },
        ],
    }
    rendered = body(verdict=restricted, allow_suggestion=True)
    summary = finding_threads.finding_review_summary(PR, [entry(DRAFT, restricted)])
    for value in (rendered, summary):
        assert not any(
            x in value
            for x in (
                DRAFT.agent_prompt,
                DRAFT.suggestion,
                DRAFT.title,
                VERIFIED["reason"],
                "secret/foreign",
                "foreignCode",
            )
        )
    assert "#L7" in rendered


def test_review_summary_places_verified_severity_and_location_in_key_issues_and_questions_apart():
    unresolved = replace(DRAFT, title="A tentative claim", path="src/tax.py", line=8)
    summary = finding_threads.finding_review_summary(
        PR, [entry(DRAFT, VERIFIED), entry(unresolved, QUESTION)]
    )
    assert summary.startswith("**Mira Review Summary**") and "1 confirmed finding" in summary
    key_issues, questions = summary.split("### Review questions")
    assert "### Key Issues" in key_issues and "Warning" in key_issues
    assert "Preserve the order total" in key_issues and "`src/orders.py:7`" in key_issues
    assert "1 review question" in summary
    assert unresolved.title not in questions and "`src/tax.py:8`" in questions
    assert (
        "Which contract sets the scale?" not in key_issues
        and "Which contract sets the scale?" in questions
    )
    assert "### Key Issues" not in finding_threads.finding_review_summary(
        PR, [entry(unresolved, QUESTION)]
    )
    assert "### Key Issues" not in finding_threads.finding_review_summary(PR, [])


def test_summary_is_bounded_without_omitting_its_counts_or_open_question_section():
    entries = [
        entry(replace(DRAFT, title="Measure " + "é" * 150, line=n), VERIFIED) for n in range(1, 501)
    ]
    summary = finding_threads.finding_review_summary(PR, [*entries, entry(DRAFT, QUESTION)])
    assert len(summary.encode()) <= 60000
    assert "500 confirmed findings" in summary and "### Review questions" in summary


def test_previous_threads_link_once_to_this_pull_request_only():
    own = "https://github.com/org/project/pull/12#discussion_r123"
    review = "https://github.com/org/project/pull/12#pullrequestreview-67"
    links = [own, own, review, own.replace("12#", "13#"), own.replace("org/project", "org/other")]
    summary = finding_threads.finding_review_summary(
        PR, [], previous_threads=[{"url": url, "status": "confirmed"} for url in links]
    )
    assert summary.count(own) == 1 and summary.count(review) == 1
    assert "/13#" not in summary and "org/other" not in summary


def test_secrets_and_partial_code_are_never_kept_as_applyable_edits():
    sensitive = "token = '[redacted]'"
    _, record = next(
        iter(
            queue_records(
                [
                    replace(
                        DRAFT,
                        existing_code="x" * 12000,
                        suggestion=sensitive,
                        agent_prompt=sensitive,
                    )
                ]
            ).items()
        )
    )
    assert not {"existing_code", "suggestion", "agent_prompt"}.intersection(record)
    assert "```suggestion" not in body(replace(DRAFT, suggestion=sensitive), allow_suggestion=True)


def test_multiline_patch_preserves_indentation_and_literal_html_entities():
    finding = replace(
        DRAFT,
        end_line=8,
        existing_code="    return rounded\n    # &lt;",
        suggestion="    return total\n    # &gt;",
    )
    assert "```suggestion\n    return total\n    # &gt;\n```" in body(
        finding, allow_suggestion=True
    )
    assert "```suggestion" not in body(
        finding,
        {
            **VERIFIED,
            "highlights": [*VERIFIED["highlights"], {**LOCAL, "line": 8, "quote": "# unrelated"}],
        },
        allow_suggestion=True,
    )


def test_redacted_audit_or_agent_prompt_cannot_smuggle_an_applyable_patch():
    sensitive = {**VERIFIED, "reason": "The input contains [REDACTED_SECRET]."}
    assert "```suggestion" not in body(verdict=sensitive, allow_suggestion=True)
    agent_fence = "Inspect this input.\n```suggestion\nreplacement()\n```"
    assert "```suggestion" not in body(replace(DRAFT, agent_prompt=agent_fence))


def test_review_summary_keeps_mixed_legacy_review_status_neutral():
    url = "https://github.com/org/project/pull/12#pullrequestreview-67"
    rows = [{"url": url, "status": status} for status in ("confirmed", "inconclusive")]
    rendered = finding_threads.finding_review_summary(PR, [], previous_threads=rows)
    assert rendered.count(url) == 1 and f"[Review summary]({url})" in rendered


def test_manifest_link_uses_configured_dashboard_and_exact_saved_id(monkeypatch):
    from mira.core.coverage_report import build_coverage_manifest

    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://audit.example.test")
    manifest = build_coverage_manifest(PR, {})
    saved_url = manifest["url"]
    summary = finding_threads.finding_review_summary(
        PR, [entry(DRAFT, VERIFIED)], manifest_id=manifest["id"], manifest_url=saved_url
    )
    header = summary.split("### Key Issues")[0]
    assert f"[Full review manifest]({saved_url})" in header
    for unauthorized in (
        saved_url.replace("audit.example.test", "elsewhere.example"),
        saved_url.replace(manifest["id"], "c" * 32),
        saved_url + "?next=elsewhere",
        saved_url + "#external",
        saved_url + "/../other",
    ):
        fallback = finding_threads.finding_review_summary(
            PR, [], manifest_id=manifest["id"], manifest_url=unauthorized
        )
        assert "Full review manifest" not in fallback and unauthorized not in fallback


async def test_public_explanation_requires_local_proof_and_an_exact_selection():
    from unittest.mock import AsyncMock, Mock

    from mira.core.public_finding_brief import generate_brief
    from mira.core.related_review_context import RelatedContext

    ref = RelatedContext(
        "org/project", HEAD, DRAFT.path, "7: return rounded", kind="anchor", line=7
    )
    foreign = {**LOCAL, "repository": "other/private"}
    option = '{"options":[{"title":"Preserve precision","reason":"Avoid rounding twice."}]}'
    llm = Mock(complete=AsyncMock())
    for verdict in (
        {**VERIFIED, "sources": [LOCAL, foreign]},
        {**VERIFIED, "sources": [{**LOCAL, "sha": PR.base_sha}]},
        {**VERIFIED, "sources": []},
        {**VERIFIED, "disposition": "inconclusive"},
        {**VERIFIED, "anchor_side": "LEFT"},
    ):
        assert not await generate_brief(llm, PR, DRAFT, verdict, [ref])
    assert not await generate_brief(llm, PR, DRAFT, VERIFIED, [])
    llm.complete.assert_not_awaited()
    for answer in ('{"pick":0}', '{"pick":true}', '{"pick":2}', '{"pick":1,"text":"Private data"}'):
        llm.complete.side_effect = [option, answer]
        assert not await generate_brief(llm, PR, DRAFT, VERIFIED, [ref])
    for bad in ("https://private.example", "@reviewer", "<!-- mira:fake -->", "[redacted]"):
        llm.complete.side_effect = [option.replace("Preserve precision", bad), '{"pick":1}']
        assert not await generate_brief(llm, PR, DRAFT, VERIFIED, [ref])
    llm.complete.side_effect = [option, '{"pick":1}']
    brief = await generate_brief(llm, PR, DRAFT, VERIFIED, [ref])
    assert brief
    for changed in (
        {"sha": "b" * 40},
        {"path": "other.py"},
        {"repository": "other/private"},
        {"line": 8},
        {"text": {**brief["text"], "reason": "@reviewer"}},
    ):
        row = {**VERIFIED, "public_brief": {**brief, **changed}, "inspected_sources": [foreign]}
        rendered = body(verdict=row)
        assert "Preserve precision" not in rendered and DRAFT.title not in rendered


def test_private_fallback_links_only_to_the_authenticated_manifest(monkeypatch):
    monkeypatch.setenv("MIRA_PUBLIC_ORIGIN", "https://audit.example.test")
    manifest_id = "d" * 32
    url = "https://audit.example.test/advisory-jobs/coverage/" + manifest_id
    for target in (url, url + "?elsewhere", url.replace("audit.", "other.")):
        rendered = finding_threads.finding_thread_body(
            PR, DRAFT, VERIFIED, external_context=True, manifest_id=manifest_id, manifest_url=target
        )
        assert (target in rendered) is (target == url)
        assert DRAFT.title not in rendered and VERIFIED["reason"] not in rendered


@pytest.mark.parametrize(
    ("path", "local", "support", "reason", "expected"),
    [
        (
            "auth.ts",
            [
                "const expected = digest('Bearer ' + token)",
                "check(digest(authorization), expected)",
            ],
            ["authenticate(request)"],
            "A lowercase scheme or two separating spaces reject a valid token. Normalize the scheme and preserve the token.",
            "Bearer",
        ),
        (
            "auth.spec.ts",
            [
                "Test.createTestingModule({",
                "providers: [{ provide: Config, useValue: fake }, {provide: APP_GUARD, useClass: Guard}]",
            ],
            ["providers: [{provide: APP_GUARD, useClass: Guard}]"],
            "These tests supply both providers and miss valid configuration loading or removal of the production guard.",
            "production",
        ),
        (
            "status.ts",
            ["@Public()", "@Controller('status')", "export class StatusApi {"],
            ["context.getHandler()", "context.getClass()"],
            "The guard reads class metadata. A future handler would skip authentication. Move the public decorator to the handler.",
            "handler",
        ),
    ],
)
async def test_common_public_patterns_require_matching_verdict_and_local_code(
    path, local, support, reason, expected
):
    from unittest.mock import AsyncMock, Mock

    from mira.core.public_finding_brief import generate_brief
    from mira.core.related_review_context import RelatedContext

    finding = replace(DRAFT, path=path, line=1, title="Confidential contract")
    refs = [
        RelatedContext(
            "org/project",
            HEAD,
            name,
            "\n".join(f"{n}: {line}" for n, line in enumerate(lines, 1)),
            line=1,
        )
        for name, lines in [(path, local), ("service.ts", support)]
    ]
    verdict = {
        **VERIFIED,
        "sources": [{**LOCAL, "path": ref.path, "line": 1} for ref in refs],
        "reason": reason,
    }
    llm = Mock(complete=AsyncMock(return_value='{"options":[]}'))
    brief = await generate_brief(llm, PR, finding, verdict, refs)
    assert brief and expected in brief["text"]["title"] and "Confidential" not in str(brief)
    assert len(brief["text"]["reason"]) <= 180  # Compact audit report text budget.
    llm.complete.assert_not_awaited()
    for changed, evidence in [
        ({**verdict, "reason": "A separate failure in a private client."}, refs),
        (verdict, [replace(refs[0], excerpt="1: unrelated()"), refs[1]]),
        (verdict, [replace(refs[0], repository="org/private"), refs[1]]),
    ]:
        assert not await generate_brief(llm, PR, finding, changed, evidence)
