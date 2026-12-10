"""Tests for OKF schema models."""

from kyo_mcp.okf_schema import (
    GeneratedInfo,
    OKFConcept,
    ProvenanceSource,
    VerificationEntry,
)


class TestGeneratedInfo:
    def test_create(self):
        info = GeneratedInfo(by="test:process", at="2024-01-01T00:00:00Z")
        assert info.by == "test:process"
        assert info.at == "2024-01-01T00:00:00Z"

    def test_model_dump(self):
        info = GeneratedInfo(by="process:kyo", at="2024-01-01T00:00:00Z")
        dumped = info.model_dump(mode="python")
        assert dumped["by"] == "process:kyo"


class TestVerificationEntry:
    def test_create(self):
        entry = VerificationEntry(by="human:alice", at="2024-01-01T00:00:00Z")
        assert entry.by == "human:alice"


class TestProvenanceSource:
    def test_create_source(self):
        source = ProvenanceSource(
            id="source-1",
            resource="https://example.com/doc",
            title="Test Document",
            author="Alice",
        )
        assert source.id == "source-1"
        assert source.resource == "https://example.com/doc"

    def test_optional_fields(self):
        source = ProvenanceSource(resource="https://example.com/doc")
        assert source.id is None
        assert source.title is None


class TestOKFConcept:
    def test_create_concept(self):
        concept = OKFConcept(
            id="test-001",
            type="concept",
            title="Test Concept",
            description="A test concept",
            generated=GeneratedInfo(by="process:test", at="2024-01-01T00:00:00Z"),
        )
        assert concept.id == "test-001"
        assert concept.type == "concept"

    def test_default_values(self):
        concept = OKFConcept(type="concept")
        assert concept.status == "stable"
        assert concept.tags == []
        assert concept.sources == []

    def test_to_markdown(self):
        concept = OKFConcept(
            type="concept",
            title="Test Concept",
            generated=GeneratedInfo(by="process:test", at="2024-01-01T00:00:00Z"),
        )
        md = concept.to_markdown()
        assert "Test Concept" in md
        assert "process:test" in md

    def test_model_dump(self):
        concept = OKFConcept(
            id="test-001",
            type="concept",
            title="Test",
            generated=GeneratedInfo(by="process:test", at="2024-01-01T00:00:00Z"),
        )
        dumped = concept.model_dump(mode="python")
        assert dumped["id"] == "test-001"
        assert dumped["type"] == "concept"


class TestToMarkdown:
    def test_includes_trust_and_freshness(self):
        concept = OKFConcept(
            type="concept",
            title="T",
            status="draft",
            stale_after="2030-01-01",
            verified=[VerificationEntry(by="human:alice", at="2024-01-01T00:00:00Z")],
            sources=[ProvenanceSource(resource="https://example.com")],
            metadata={"owner": "team-a", "type": "ignored"},
        )
        md = concept.to_markdown("# Body\n")
        import yaml

        frontmatter = yaml.safe_load(md.split("---\n")[1])
        assert frontmatter["type"] == "concept"
        assert frontmatter["status"] == "draft"
        assert frontmatter["stale_after"] == "2030-01-01"  # a date is valid (§5)
        assert frontmatter["verified"][0]["by"] == "human:alice"
        assert frontmatter["sources"] == [{"resource": "https://example.com"}]
        assert frontmatter["owner"] == "team-a"
        assert md.endswith("---\n# Body\n")

    def test_keeps_unknown_status(self):
        # §5.4 / §11.2: a value outside the vocabulary is kept as written,
        # and is not current knowledge; it never rejects the concept.
        concept = OKFConcept(type="concept", status="archived")
        assert concept.to_frontmatter()["status"] == "archived"

    def test_malformed_ontology_and_resource_do_not_reject_concept(self):
        concept, _ = OKFConcept.from_markdown(
            "---\n"
            "type: concept\n"
            "title: Tolerant\n"
            "resource: [not, a, uri]\n"
            "x-kyo-ontology:\n"
            "  scheme: SKOS\n"
            "---\n"
            "# Tolerant\n"
        )
        assert concept.title == "Tolerant"
        assert concept.resource is None
        assert concept.ontology is None
        assert concept.metadata["x-kyo-ontology"] == {"scheme": "SKOS"}
        assert concept.to_frontmatter()["x-kyo-ontology"] == {"scheme": "SKOS"}

        numeric_resource, _ = OKFConcept.from_markdown(
            "---\ntype: concept\nresource: 42\n---\nBody\n"
        )
        assert numeric_resource.resource == {"uri": "42"}
