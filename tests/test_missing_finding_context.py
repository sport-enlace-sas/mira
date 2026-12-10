from textwrap import dedent

import pytest

from mira.core import finding_context
from mira.core.related_review_context import RelatedContext
from mira.models import PRInfo, ReviewComment, Severity

BASE = "be85a3d3d9fc1fa2898a9dca873b05a5f326ca82"
HEAD = "0035a9251644c6c0e8f13efb9a705362fb62ea59"
PR = PRInfo("", "", "dev", "feature", "", 1383, "org", "app", head_sha=HEAD, base_sha=BASE)
SPEC = "packages/trpc/src/routers/provider-error-catalog.spec.ts"
ROUTER = "packages/trpc/src/routers/payments.ts"
SCHEMA = "packages/trpc/src/schemas/provider-error-catalog.schemas.ts"
SCHEMA_TEST = "packages/trpc/src/schemas/provider-error-catalog.schemas.spec.ts"
REASON = (
    "The fixture ending with `openOperations: 0` omits `sample`, but the schema and "
    "validation code needed to establish that omission as invalid are not supplied."
)
TEST_GAP = (
    "The fixture’s earlier fields, providerErrorView schema, omission test, and "
    "providerErrorList/providerErrorClassify response setup are missing from the supplied evidence."
)


def candidate(path=SPEC, line=24):
    return ReviewComment(
        path,
        line,
        None,
        Severity.WARNING,
        "testing",
        "Include the required sample field in the shared router fixture",
        "The fixture can fail output validation when listing errors.",
        0.9,
    )


class FrozenFiles:
    def __init__(self, files):
        self.files = {("org/app", HEAD): files}
        self.tree_reads = []
        self.file_reads = []

    async def get_repo_tree(self, pr, sha):
        key = (f"{pr.owner}/{pr.repo}", sha)
        self.tree_reads.append(key)
        return list(self.files[key])

    async def get_file_content(self, pr, path, sha):
        key = (f"{pr.owner}/{pr.repo}", sha)
        self.file_reads.append((*key, path))
        return self.files[key][path]


def source(text):
    return dedent(text).strip("\n")


@pytest.mark.parametrize(
    "reason", [REASON, TEST_GAP], ids=["missing-field", "missing-omission-test"]
)
async def test_reads_router_output_nested_schema_and_numbered_fixture_at_reviewed_head(reason):
    files = {
        SPEC: "\n" * 19
        + source("""
            import { paymentsRouter } from './payments.js';
            const error = {
              id: 'test',
              code: 'INVALID',
              openOperations: 0,
            };
            const list = { errors: [error] };
            const routes = router({ payments: paymentsRouter });
            async function context() {
              return {
                payments: { providerErrorList: vi.fn().mockResolvedValue(list) },
              };
            }
            it('rejects callers without permission', async () => {
              await expect(routes.createCaller(denied).payments.providerErrorList({})).rejects.toThrow();
            });
            it('returns the records', async () => {
              const allowed = await context();
              await expect(routes.createCaller(allowed).payments.providerErrorList({})).resolves.toEqual(list);
            });
        """),
        ROUTER: source("""
            import {
              providerErrorListInput,
              providerErrorListView,
            } from '../schemas/provider-error-catalog.schemas.js';
            export const paymentsRouter = router({
              providerErrorList: permissionProcedure(Permission.READ)
                .input(providerErrorListInput)
                .output(providerErrorListView)
                .query(({ ctx, input }) => ctx.payments.providerErrorList(input)),
            });
        """),
        SCHEMA: source("""
            const label = 'no connection to other schemas';
            export const providerErrorView = z.object({
              openOperations: z.number().int().nonnegative(),
              id: z.string(),
              kind: z.string(),
              code: z.string(),
              detail: z.string(),
              revision: z.number(),
              firstSeenAt: z.string(),
              lastSeenAt: z.string(),
              seenCount: z.number(),
              sample: z
                .object({ currency: z.string(), method: z.string().nullable() })
                .strict()
                .nullable(),
            });
            export const providerErrorListView = z.object({
              errors: z.array(providerErrorView),
            }).strict();
        """),
        SCHEMA_TEST: source("""
            import { providerErrorListView as result } from './provider-error-catalog.schemas.js';
            const { sample: _ignored, ...withoutSample } = row;
            expect(result.safeParse({ errors: [withoutSample] }).success).toBe(false);
        """),
        "unused/provider-error-catalog.schemas.ts": "export const sample = z.string().optional();",
    }
    provider = FrozenFiles(files)

    refs, status = await finding_context.missing_finding_context(
        provider, PR, HEAD, candidate(), reason
    )

    assert status == "searched"
    assert {(ref.repository, ref.sha) for ref in refs} == {("org/app", HEAD)}
    snippets = {path: "\n".join(ref.excerpt for ref in refs if ref.path == path) for path in files}
    assert "24:   openOperations: 0," in snippets[SPEC]
    assert "providerErrorList: vi.fn().mockResolvedValue(list)" in snippets[SPEC]
    assert (
        "createCaller(allowed).payments.providerErrorList({})).resolves.toEqual(list)"
        in snippets[SPEC]
    )
    assert "6:   providerErrorList:" in snippets[ROUTER]
    assert "8:     .output(providerErrorListView)" in snippets[ROUTER]
    assert "18:   errors: z.array(providerErrorView)" in snippets[SCHEMA]
    assert "12:   sample: z" in snippets[SCHEMA] and "15:     .nullable()," in snippets[SCHEMA]
    assert all(ref.line > 0 for ref in refs)
    assert sum(len(r.excerpt) + len(r.path) + len(r.repository) + 60 for r in refs) <= 4000
    expected_reads = {SPEC, ROUTER, SCHEMA}
    if reason == TEST_GAP:
        assert "2: const { sample: _ignored, ...withoutSample } = row;" in snippets[SCHEMA_TEST]
        assert (
            "3: expect(result.safeParse({ errors: [withoutSample] }).success).toBe(false);"
            in snippets[SCHEMA_TEST]
        )
        expected_reads.add(SCHEMA_TEST)
    assert {read[2] for read in provider.file_reads} == expected_reads


async def test_missing_dependency_or_unreadable_commit_does_not_confirm_targeted_evidence():
    provider = FrozenFiles({SPEC: "const fixture = { openOperations: 0 };"})
    for sha in (HEAD, BASE, "main"):
        refs, status = await finding_context.missing_finding_context(
            provider, PR, sha, candidate(line=1), REASON
        )
        assert status in {"no_matches", "partial", "unavailable"}
        assert not refs
    assert all(sha == HEAD for _, sha in provider.tree_reads)


async def test_reader_reuses_source_but_never_reads_ignored_paths_or_verdict_urls():
    anchor = "src/fixture.ts"
    contract = "src/contract.ts"
    blocked = ["src/private.ts", "vendor/a.ts", "src/ignored.ts", ".keys/config.ts", "src/url.ts"]
    provider = FrozenFiles(
        {
            anchor: "const record = {};",
            contract: "export const sample = true;\nconst secret = 'do-not-copy-this-literal';",
            **dict.fromkeys(blocked, "export const sample = false;"),
        }
    )
    reader = finding_context.FindingEvidenceReader(
        provider,
        exclude_patterns=["private.ts"],
        ignored_path=lambda path: path == "src/ignored.ts",
    )
    reason = (
        "Verify `sample` against src/contract.ts:1, src/private.ts:1, vendor/a.ts:1, "
        "src/ignored.ts:1, .keys/config.ts:1 and https://example.test/src/url.ts:1."
    )
    for _ in range(2):
        refs, status = await finding_context.missing_finding_context(
            reader, PR, HEAD, candidate(anchor, 1), reason
        )
        assert status == "searched" and any(ref.path == contract for ref in refs)
        assert all("do-not-copy-this-literal" not in ref.excerpt for ref in refs)
    assert provider.tree_reads == [("org/app", HEAD)]
    assert provider.file_reads.count(("org/app", HEAD, contract)) == 1
    assert all(path not in blocked for _, _, path in provider.file_reads)


async def test_reads_only_related_source_previously_pinned_by_repository_policy():
    anchor, other, sha = "src/writer.ts", "src/reader.ts", "b" * 40
    provider = FrozenFiles({anchor: "export const saveLedger = () => true;"})
    provider.files["org/consumer", sha] = {
        other: "const writer = createWriter();\nawait writer.saveLedger(record);"
    }
    known = [
        RelatedContext("org/consumer", sha, other, "previous excerpt", "consumer", "saveLedger", 2),
        RelatedContext("other/consumer", sha, other, "untrusted", "consumer", "saveLedger", 2),
        RelatedContext("org/app", BASE, other, "stale", "consumer", "saveLedger", 2),
        RelatedContext("org/other", "main", other, "moving", "consumer", "saveLedger", 2),
    ]
    refs, status = await finding_context.missing_finding_context(
        provider, PR, HEAD, candidate(anchor, 1), "Need the `saveLedger` consumer.", known=known
    )
    assert status == "searched"
    assert any(
        ref.repository == "org/consumer"
        and ref.sha == sha
        and ref.line == 2
        and "2: await writer.saveLedger(record);" in ref.excerpt
        for ref in refs
    )
    assert {(repo, pin) for repo, pin, _ in provider.file_reads} <= {
        ("org/app", HEAD),
        ("org/consumer", sha),
    }


async def test_follows_aliased_contract_with_inline_field_before_reading_unrelated_files():
    anchor = "src/routes.spec.ts"
    provider = FrozenFiles(
        {
            anchor: source("""
            import { gateway as routes } from './gateway.js';
            import { unrelated } from './unrelated.js';
            const record = {};
            routes.listInvoices();
        """),
            "src/gateway.ts": source("""
            import { entrySchema as response } from './dto.js';
            export const gateway = router({
              listInvoices: procedure.output(response).query(list),
            });
        """),
            "src/dto.ts": "export const entrySchema = z.object({ id: z.string(), total: z.number() });",
            "src/unrelated.ts": None,
        }
    )
    refs, status = await finding_context.missing_finding_context(
        provider, PR, HEAD, candidate(anchor, 3), "Check the contract declaration for `total`."
    )
    assert status == "searched"
    assert any(r.path == "src/gateway.ts" and ".output(response)" in r.excerpt for r in refs)
    assert any(r.path == "src/dto.ts" and "total: z.number()" in r.excerpt for r in refs)
    assert not any(path == "src/unrelated.ts" for _, _, path in provider.file_reads)


async def test_existing_hunk_and_comment_do_not_supply_a_missing_declaration():
    anchor = "src/fixture.ts"
    provider = FrozenFiles(
        {
            anchor: "import { contract } from './contract.js';\nconst fixture = {};",
            "src/contract.ts": "// const invoiceTotal = hypothetical;\nexport const contract = {};",
        }
    )
    refs, status = await finding_context.missing_finding_context(
        provider,
        PR,
        HEAD,
        candidate(anchor, 2),
        "The fixture at src/fixture.ts:1 lacks proof that `invoiceTotal` is required.",
    )
    assert status == "no_matches" and not refs


async def test_finds_named_sql_reference_and_omits_multiline_private_key_material():
    anchor = "src/fixture.ts"
    provider = FrozenFiles(
        {
            anchor: "const value = {};",
            "db/view.sql": "CREATE VIEW invoices AS\nSELECT total FROM invoice;",
            "src/keys.ts": (
                "const privateKey = `-----BEGIN PRIVATE KEY-----\n"
                + "not-real-key-material\n" * 12
                + "-----END PRIVATE KEY-----`;"
            ),
        }
    )
    refs, _ = await finding_context.missing_finding_context(
        provider, PR, HEAD, candidate(anchor, 1), "Verify db/view.sql:2 and src/keys.ts:7."
    )
    assert any(
        r.path == "db/view.sql" and "2: SELECT total FROM invoice;" in r.excerpt for r in refs
    )
    assert all("not-real-key-material" not in r.excerpt for r in refs)
