"""RFC-0033: ordinary offline text archives only, never extract or execute."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import io
import os
import stat
import zipfile

import pytest

from vade.errors import VadeError
from vade.skill import local_zip
from vade.skill.contract import load_contract
from vade.skill.loader import InstallSource
from vade.skill.proposal import ProposalService

from .helpers import make_loader, skill_text, write_skill, zip_bytes, zip_with_skill


def _source(doc=None, **files):
    return InstallSource("local_zip", data=zip_bytes({"SKILL.md": doc or skill_text(), **files}))


def _propose(loader, source):
    result = loader.preview(source)
    assert result.valid and not result.conflict
    row = loader.install(source, result.preview_token, before_zip_commit=lambda: None)
    return row, result.zip_review


def test_stored_wrapped_and_streamed_records():
    class Stream(io.BytesIO):
        def seek(self, *args):
            raise io.UnsupportedOperation

    for file, method in [(io.BytesIO(), zipfile.ZIP_STORED), (Stream(), zipfile.ZIP_DEFLATED)]:
        with zipfile.ZipFile(file, "w", method) as z:
            z.writestr("guide/", "")
            z.writestr("guide/SKILL.md", skill_text())
        archive = local_zip.decode(file.getvalue(), load_contract())
        assert archive.document == skill_text()
        assert archive.references == {}


def test_max_text_count_and_expansion_checked(tmp_path):
    payload = {"SKILL.md": skill_text()}
    payload.update({f"references/n{i}.txt": "x" * 65536 for i in range(31)})
    raw = zip_bytes(payload)
    archive = local_zip.decode(raw, load_contract())
    assert len(archive.references) == 31
    total = sum(len(v.encode()) for v in payload.values())
    lower = replace(load_contract(), max_uncompressed_bytes=total - 1)
    with pytest.raises(VadeError):
        local_zip.decode(raw, lower)
    with pytest.raises(VadeError):
        local_zip.decode(zip_bytes({**payload, "references/extra.txt": "extra"}), load_contract())
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("extra", [
    {"notes.md": "unsupported loose file"}, {"references/old/notes.md": "deep"},
    {"references/a.md": "one", "references/A.md": "two"},
    {"references/requirements.txt": "not a reference"}, {"other/SKILL.md": skill_text()},
    {"references/SKILL.md": "second document"}, {"references/n.txt": "x" * 65537},
    {"references/notes.txt": b"\xff"}, {"references/notes.txt": "note\x00"},
    {"references/": ""}, {"_metadata/": ""}, {"resources/photo.png": "not an image"},
    {"references/example.py": "plain note"}, {"notes/guide.txt": "loose"},
    {"references/./guide.txt": "not normalized"},
])
def test_refuse_unsupported_entries_without_writes(tmp_path, extra):
    with pytest.raises(VadeError) as err:
        make_loader(tmp_path).preview(_source(**extra))
    assert err.value.code == "INVALID_ARGUMENT"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("mode", [stat.S_IFLNK | 0o600, stat.S_IFREG | 0o700, stat.S_IFIFO | 0o600])
def test_reject_non_regular_and_executable_entries(mode):
    info = zipfile.ZipInfo("SKILL.md")
    info.create_system = 3
    info.external_attr = mode << 16
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(info, skill_text())
    with pytest.raises(VadeError):
        local_zip.decode(out.getvalue(), load_contract())


@pytest.mark.parametrize("document", [
    "not a skill", skill_text("pending"), skill_text("invalid name"),
    skill_text(extra_frontmatter="name: duplicate"), skill_text(extra_frontmatter="triggers: [1]"),
    skill_text(extra_frontmatter="triggers: [[nested]]"), skill_text(extra_frontmatter="requires_tools: 1"),
    skill_text(description="x" * 8200), skill_text(description="2026-02-31"),
    skill_text(extra_frontmatter="triggers: &words [example]"), skill_text(body_suffix="x" * 65536),
])
def test_document_boundaries(tmp_path, document):
    with pytest.raises(VadeError) as err:
        make_loader(tmp_path).preview(_source(document))
    assert err.value.code == "INVALID_ARGUMENT"
    assert not list(tmp_path.iterdir())


def test_truncated_or_oversized_archive():
    raw = _source().data
    for invalid in (b"", raw[:30], raw[:-8], raw + b"extra", b"x" * (local_zip.MAX_ZIP + 1)):
        with pytest.raises(VadeError):
            local_zip.decode(invalid, load_contract())


def test_unchanged_bytes_wrapper_changed_or_reference_changed_are_not_interchangeable(tmp_path):
    loader = make_loader(tmp_path)
    original = _source()
    source = _source(**{"references/q.md": "note"})
    for before, after in [
        (original, InstallSource("local_zip", data=zip_with_skill(skill_text()))),
        (original, _source(skill_text(description="updated description"))),
        (source, _source(**{"references/q.md": "other note"})),
    ]:
        token = loader.preview(before).preview_token
        with pytest.raises(VadeError, match="does not match"):
            loader.install(after, token, before_zip_commit=lambda: None)
        assert loader.pending("kb-guide") is None
    assert not list(tmp_path.iterdir())


def test_no_overwrite_competing_preview_or_active(tmp_path):
    loader = make_loader(tmp_path)
    source = _source()
    first = loader.preview(source)
    state, review = _propose(loader, source)
    assert loader.preview(source).conflict == "pending"
    assert not loader.preview(source).preview_token
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.install(source, first.preview_token, before_zip_commit=lambda: None)
    assert loader.pending_zip_review(state.name, state.revision) == review
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.approve(state.name, expect_revision=state.revision)
    loader.approve(state.name, expect_revision=state.revision, zip_etag=review["etag"],
                           before_zip_verdict=lambda: None)
    again = loader.preview(source)
    assert again.conflict == "active" and not again.preview_token
    assert (tmp_path / state.name / "SKILL.md").read_text() == skill_text()


@pytest.mark.parametrize("filename", ["SKILL.md", "references/a.txt", "references/new.txt", local_zip.STAMP])
def test_changed_review_not_promoted_after_reload(tmp_path, filename):
    loader = make_loader(tmp_path)
    state, review = _propose(loader, _source(**{"references/a.txt": "one"}))
    folder = tmp_path / "pending" / local_zip.NAMESPACE / state.name
    (folder / filename).write_text(skill_text(description="another") if filename == "SKILL.md" else "changed")
    loader = make_loader(tmp_path)
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.pending_zip_review(state.name, state.revision)
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.approve(state.name, expect_revision=state.revision, zip_etag=review["etag"],
                           before_zip_verdict=lambda: None)
    assert not (tmp_path / state.name).exists()


def test_late_confirm_and_revoked_authority_leave_no_proposal(tmp_path):
    clock = [0.0]
    loader = make_loader(tmp_path, clock=lambda: clock[0])
    source = _source()

    def expire():
        clock[0] += 60

    def revoked():
        raise VadeError("AUTH_FAILED", "not signed in")

    for check in [expire, revoked]:
        token = loader.preview(source).preview_token
        with pytest.raises(VadeError):
            loader.install(source, token, before_zip_commit=check)
        assert not list((tmp_path / "pending" / local_zip.NAMESPACE).iterdir())
        assert not loader.list_all(include_pending=True)


def test_pending_expiry_does_not_require_restart(tmp_path):
    state, review = _propose(loader := make_loader(tmp_path), _source())
    directory = tmp_path / "pending" / local_zip.NAMESPACE / state.name
    os.utime(directory, (1, 1))
    with pytest.raises(VadeError, match="expired"):
        loader.approve(state.name, expect_revision=state.revision, zip_etag=review["etag"],
                           before_zip_verdict=lambda: None)
    assert loader.pending(state.name) and not loader.catalog()
    loader.reload()
    assert not loader.list_all(include_pending=True)
    assert len(list((tmp_path / ".trash").iterdir())) == 1


def test_text_and_hash_roundtrip_even_after_reload(tmp_path):
    text = "待审核测试。🧭\n" * 1250
    source = _source(**{"references/": "", "references/notes.md": text})
    state, review = _propose(make_loader(tmp_path), source)
    assert "zip_stamp" not in state.meta_json()
    assert review["sha256"] == hashlib.sha256(source.data).hexdigest()
    assert review["entries"][1] == {
        "path": "references/notes.md", "bytes": len(text.encode()),
        "sha256": hashlib.sha256(text.encode()).hexdigest(), "text": text,
    }
    loader = make_loader(tmp_path)
    assert loader.pending_zip_review(state.name, state.revision) == review
    approved = loader.approve(state.name, expect_revision=state.revision, zip_etag=review["etag"],
                           before_zip_verdict=lambda: None)
    assert approved.status == "active"
    assert (tmp_path / state.name / "references/notes.md").read_bytes() == text.encode()


@pytest.mark.parametrize("absent", ["meta.json", local_zip.STAMP, local_zip.REVIEW_ID])
def test_missing_receipt_after_restart_never_silently_becomes_legacy(tmp_path, absent):
    state, review = _propose(make_loader(tmp_path), _source())
    directory = tmp_path / "pending" / local_zip.NAMESPACE / state.name
    # Keep the original test fixture outside pending to model an incomplete recovery.
    (directory / absent).rename(tmp_path / ".saved")
    loader = make_loader(tmp_path)
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.pending_zip_review(state.name, state.revision)
    for received in [None, review["etag"]]:
        with pytest.raises(VadeError, match="TOOL_CONFLICT"):
            loader.approve(state.name, expect_revision=state.revision, zip_etag=received,
                           before_zip_verdict=lambda: None)
    assert not loader.catalog()


def test_stored_archive_at_exact_request_ceiling():
    def make(last):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
            z.writestr("SKILL.md", skill_text())
            for i in range(15):
                z.writestr(f"references/file{i}.md", "a" * local_zip.MAX_FILE)
            z.writestr("references/last.md", "b" * last)
        return out.getvalue()

    fill = local_zip.MAX_ZIP - len(make(0))
    assert 0 < fill < local_zip.MAX_FILE
    exact = make(fill)
    assert len(exact) == local_zip.MAX_ZIP
    assert len(local_zip.decode(exact, load_contract()).references) == 16
    with pytest.raises(VadeError):
        local_zip.decode(make(fill + 1), load_contract())


def test_no_mixed_name_overwrite_across_namespace_legacy_install_and_proposal(tmp_path):
    loader = make_loader(tmp_path)
    source = _source()
    legacy = InstallSource("text", text=skill_text(description="Legacy proposal fixture"))
    prior_zip = loader.preview(source)
    legacy_state = loader.install(legacy, loader.preview(legacy).preview_token)
    assert legacy_state.path == tmp_path / "pending/kb-guide/SKILL.md"
    assert loader.preview(source).conflict == "pending"
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.install(source, prior_zip.preview_token, before_zip_commit=lambda: None)
    assert legacy_state.path.read_text() == legacy.text

    loader.reject("kb-guide", expect_revision=legacy_state.revision)
    legacy_staged = loader.preview(legacy)
    zip_state, review = _propose(loader, source)
    assert zip_state.path == tmp_path / "pending" / local_zip.NAMESPACE / "kb-guide/SKILL.md"
    assert not legacy_state.path.exists()
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.install(legacy, legacy_staged.preview_token)
    proposal = ProposalService(loader=loader)
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        proposal.submit({"name": "kb-guide", "action": "create", "content": legacy.text})
    assert not legacy_state.path.exists()
    assert not loader.catalog()

    # An older/external writer cannot overwrite the ZIP subtree. If a legacy
    # name nevertheless appears out of band, ZIP promotion fails unchanged.
    write_skill(tmp_path / "pending", text=legacy.text)
    loader.reload()
    assert loader.pending_zip_review(zip_state.name, zip_state.revision) == review
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        loader.approve(zip_state.name, expect_revision=zip_state.revision, zip_etag=review["etag"],
                       before_zip_verdict=lambda: None)
    assert legacy_state.path.read_text() == legacy.text
    assert zip_state.path.read_text() == skill_text()
    loader.reject(zip_state.name, expect_revision=zip_state.revision, zip_etag=review["etag"],
                  before_zip_verdict=lambda: None)
    loader.reload()
    assert loader.pending("kb-guide").path == legacy_state.path
    loader.approve("kb-guide", expect_revision=0)
    assert loader.get("kb-guide").description == "Legacy proposal fixture"
    assert loader.preview(source).conflict == "active"
    loader.uninstall("kb-guide")
    assert loader.preview(source).conflict == "history"


@pytest.mark.parametrize("name", ["SKILL.md", "references/one.md", "meta.json", local_zip.REVIEW_ID])
@pytest.mark.parametrize("method", ["approve", "reject"])
def test_actual_verdict_refuses_any_changed_archive_input(tmp_path, name, method):
    loader = make_loader(tmp_path)
    state, review = _propose(loader, _source(**{"references/one.md": "before"}))
    target = state.path.parent / name
    target.write_text("after")
    action = getattr(loader, method)
    with pytest.raises(VadeError, match="TOOL_CONFLICT"):
        action(state.name, expect_revision=state.revision, zip_etag=review["etag"],
               before_zip_verdict=lambda: None)
    assert state.path.exists()
    assert target.read_text() == "after"
    assert not loader.catalog()
    assert not (tmp_path / ".rejected").is_dir()
