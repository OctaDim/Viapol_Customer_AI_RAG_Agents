"""Structural integrity only: native behavior is checked in fresh CLI sessions."""
import json
import os
from pathlib import Path
import re
import sys

import pytest

from harness.common.scripts import publish_startup_set as publication

ROOT = Path(__file__).resolve().parents[4]


def test_active_skill_resources_and_native_copies_are_complete():
    common = ROOT / 'harness/common'
    sources = sorted((common / 'skills').glob('comm-*/SKILL.md'))
    assert sources, 'An empty selection proves nothing'
    for entry in sources:
        files = {p.relative_to(entry.parent): p.read_bytes()
                 for p in entry.parent.rglob('*') if p.is_file()}
        for native in ['.agents/skills', '.claude/skills']:
            folder = ROOT / native / entry.parent.name
            assert all(not p.is_symlink() for p in [folder, *folder.rglob('*')])
            copies = {p.relative_to(folder): p.read_bytes()
                      for p in folder.rglob('*') if p.is_file()}
            assert copies == files, (entry.parent.name, native)
        for relative, data in files.items():
            if relative.suffix != '.md' or relative.name == 'README.human.md':
                continue
            text = data.decode('utf-8')
            assert not re.search(r'(?:harness/(?:common|project)/|\.\./)lessons/', text)


def test_internal_paths_from_actual_installation_copies():
    def kind_at(target):
        path = ROOT / target
        if any(part.is_symlink() for part in (path, *path.parents)):
            raise ValueError('symlink in target path')
        if path.is_dir():
            return 'directory'
        if path.is_file():
            return 'file'
        return None

    sources = [ROOT / path for path in publication.TEMPLATES]
    for package in ('common', 'project'):
        for category in ('rules', 'skills'):
            sources.extend((ROOT / 'harness' / package / category).rglob('*.md'))
    errors = []
    for file in sources:
        path = file.relative_to(ROOT).as_posix()
        if publication.is_link_document(path):
            assert kind_at(path) == 'file', path
            source = file.read_bytes()
            for native in publication.working_paths(path):
                assert kind_at(native) == 'file', native
                assert (ROOT / native).read_bytes() == source, native
            errors.extend(publication.link_errors(path, source, True, kind_at))
    assert not errors, '\n'.join(errors)
    assert '`.claude/rules`' in (ROOT / 'AGENTS.md').read_text()


def test_active_maps_and_approved_template_have_no_lessons():
    common = ROOT / 'harness/common'
    categories = json.loads((common / 'base/project-skeleton.json').read_text())['categories']
    assert 'lessons' not in categories
    assert 'plans' not in categories
    assert 'docs/plans' in categories
    for package in ['common', 'project']:
        folder = ROOT / 'harness' / package
        assert not (folder / 'lessons').exists()
        text = (folder / 'INDEX.md').read_text()
        assert '(lessons)' not in text
        assert (folder / 'docs/plans').is_dir()
        for file in (folder / 'rules').glob('*.md'):
            if file.name != 'README.human.md':
                assert not re.search(r'harness/(?:common|project)/lessons/', file.read_text())


REQUEST = 'harness/common/inbox/2026-12-13-fixture'
SKILL = 'harness/common/skills/comm-example/SKILL.md'
RESOURCE = 'harness/common/skills/comm-example/references/Guide (v1).md'
INDEX = 'harness/common/INDEX.md'
POSIX_PUBLICATION = pytest.mark.skipif(
    publication.fcntl is None or not hasattr(os, 'O_NOFOLLOW'),
    reason='the publisher requires POSIX flock and no-follow descriptors',
)


def write_fixture(root, path, data):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(data)


def prepare_publication(root, after, monkeypatch):
    def current_hash(path):
        file = root / path
        return publication.sha(file.read_bytes()) if file.is_file() else None

    report = b'# Fixture report\n'
    manifest = {'schema': 1, 'request': REQUEST, 'canonical': [], 'working': [], 'retire': [],
                'report_sha256': publication.sha(report)}
    for path, data in after.items():
        digest = publication.sha(data)
        manifest['canonical'].append({'path': path, 'before': current_hash(path), 'after': digest})
        if data is not None:
            write_fixture(root, f'{REQUEST}/candidate/{path}', data)
        for native in publication.working_paths(path):
            manifest['working'].append({'path': native, 'source': path,
                                        'before': current_hash(native), 'after': digest})
    manifest_bytes = json.dumps(manifest).encode()
    manifest_hash = publication.sha(manifest_bytes)
    receipt = {'request': REQUEST, 'decision': 'publish',
               'manifest_sha256': manifest_hash, 'reference': 'test-approval'}
    write_fixture(root, f'{REQUEST}/publication.json', manifest_bytes)
    write_fixture(root, f'{REQUEST}/publication-report.md', report)
    write_fixture(root, f'{REQUEST}/publication-approval.json', json.dumps(receipt).encode())
    monkeypatch.setattr(sys, 'argv', ['publish_startup_set.py', '--root', str(root),
                                    '--request', REQUEST, '--approve-sha256', manifest_hash,
                                    '--approval-id', 'test-approval'])


@POSIX_PUBLICATION
def test_link_preflight_reports_all_errors_before_attempting_a_write(tmp_path, monkeypatch, capsys):
    existing = f'`{RESOURCE}`\n'.encode()
    write_fixture(tmp_path, SKILL, existing)
    write_fixture(tmp_path, RESOURCE, b'# Existing\n')
    write_fixture(tmp_path, 'harness/common/skills/comm-other/SKILL.md',
                  b'[missing.md](missing.md)\n')
    prepare_publication(tmp_path, {
        SKILL: f'[Guide (v1).md](<references/Guide (v1).md>)\n`/{RESOURCE}`\n'.encode(),
        INDEX: (b'[Skills](skills)\n[skills](skills "extra")\n'
                b'[skills](/harness/common/skills)\n[missing.md](missing.md)\n'),
    }, monkeypatch)

    def unexpected_write(*args):
        pytest.fail(f'preflight attempted to write {args[1]}')

    monkeypatch.setattr(publication, 'write_checked', unexpected_write)
    assert publication.main() == 2
    message = capsys.readouterr().err
    for path in (SKILL, INDEX, 'harness/common/skills/comm-other/SKILL.md'):
        assert path in message
    assert message.count('single backticks') == 2
    assert message.count("exact label 'skills'") == 2
    assert 'relative to the document' in message
    assert 'missing from the future tree' in message
    assert (tmp_path / SKILL).read_bytes() == existing
    assert not (tmp_path / publication.JOURNAL).exists()


@pytest.mark.parametrize('create_resource', (False, True))
@POSIX_PUBLICATION
def test_link_preflight_rejects_missing_and_deleted_targets(tmp_path, monkeypatch, capsys, create_resource):
    changes = {SKILL: f'`{RESOURCE}`\n'.encode()}
    if create_resource:
        write_fixture(tmp_path, RESOURCE, b'# Previous resource\n')
        changes[RESOURCE] = None
    prepare_publication(tmp_path, changes, monkeypatch)
    monkeypatch.setattr(publication, 'write_checked', lambda *_: pytest.fail('unexpected write'))
    assert publication.main() == 2
    assert f'local target {RESOURCE!r} is missing' in capsys.readouterr().err
    assert not (tmp_path / publication.JOURNAL).exists()


@POSIX_PUBLICATION
def test_link_preflight_accepts_forward_links_and_resumes_the_original_set(tmp_path, monkeypatch):
    human = str(Path(SKILL).with_name('README.human.md'))
    changes = {
        SKILL: (f'`{RESOURCE}`\n`{Path(RESOURCE).parent}/`\n'
                '[web](https://example.org/a(b)) [mail](mailto:help@example.org) [section](#section)\n'
                '````md\n[example](missing.md)\n```\n[also literal](missing.md)\n````\n').encode(),
        INDEX: (b'[Guide (v1).md][guide]\n[skills](skills/)\n[section](#section)\n'
                b'[guide]: <skills/comm-example/references/Guide (v1).md#section>\n'),
        RESOURCE: b'# Section\n',
        human: b'[ignored](missing.md)\n',
    }
    prepare_publication(tmp_path, changes, monkeypatch)
    write = publication.write_checked

    def interrupt_before_native(root, path, before, data):
        if path.startswith('.agents/'):
            raise OSError('simulated interruption before native copies')
        write(root, path, before, data)

    monkeypatch.setattr(publication, 'write_checked', interrupt_before_native)
    assert publication.main() == 2
    assert (tmp_path / publication.JOURNAL).is_file()
    assert (tmp_path / RESOURCE).read_bytes() == changes[RESOURCE]

    monkeypatch.setattr(publication, 'write_checked', write)
    assert publication.main() == 0
    assert not (tmp_path / publication.JOURNAL).exists()
    for path, data in changes.items():
        for installed in (path, *publication.working_paths(path)):
            assert (tmp_path / installed).read_bytes() == data

    monkeypatch.setattr(publication, 'write_checked', lambda *_: pytest.fail('unexpected repeat write'))
    assert publication.main() == 0
