#!/usr/bin/env python3
"""Tests for --key-by distro (output/review_key.py and the formatters)."""

import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from git_integration import Commit
from output import ReportFormatter, JSONReportFormatter, MetadataGenerator
from output.review_key import (MissingDistroCommit, remap_ids, resolve_review_id,
                               review_dir, stored_ids, tree_sha)
from test_fix_checker import FakeLLM, commit_file, git, make_repo
from analysis.fix_checker import FixChecker

EXP = 'a' * 40
SRC = 'b' * 40
UP = 'c' * 40


def make_commit(distro=SRC):
    return Commit(sha=EXP, author='A <a@x>', date='', subject='subj', message='subj',
                  diff='diff --git a/f b/f\n+x', files=['f'], distro_commit=distro,
                  upstream_commit=UP)


class RemapTest(unittest.TestCase):
    def test_full_and_abbrev(self):
        out = remap_ids(f"see {EXP} and {EXP[:12]} and {EXP[:8]}.", {EXP: SRC})
        self.assertEqual(out, f"see {SRC} and {SRC[:12]} and {SRC[:12]}.")

    def test_no_false_hits(self):
        text = f"{UP} {EXP[:6]} x{EXP[:10]}"
        self.assertEqual(remap_ids(text, {EXP: SRC}), text)

    def test_callable(self):
        self.assertEqual(remap_ids('fe' * 6, lambda t: SRC if t == 'fe' * 6 else None), SRC[:12])


class KeyTest(unittest.TestCase):
    def test_resolve(self):
        c = make_commit()
        self.assertIsNone(resolve_review_id(c, 'commit'))
        self.assertEqual(review_dir('/o', c), f'/o/{EXP[:2]}/{EXP}')
        self.assertEqual(resolve_review_id(c, 'distro'), SRC)
        self.assertEqual(review_dir('/o', c), f'/o/{SRC[:2]}/{SRC}')

    def test_missing_distro(self):
        with self.assertRaises(MissingDistroCommit):
            resolve_review_id(make_commit(distro=None), 'distro')

    def test_stored_ids(self):
        self.assertEqual(stored_ids({'commit': EXP}, {'sha': EXP}), (EXP, None))
        self.assertEqual(stored_ids({'commit': SRC, 'tree-commit': EXP}, {'sha': SRC}), (EXP, SRC))
        self.assertEqual(stored_ids(None, {'sha': SRC, 'tree-commit': EXP}), (EXP, SRC))
        self.assertEqual(tree_sha({'sha': SRC, 'tree-commit': EXP}), EXP)


class FormatterTest(unittest.TestCase):
    findings = [{'type': 't', 'message': f'broken by {EXP[:12]}', 'evidence': f'commit {EXP}'}]

    def test_commit_mode_unchanged(self):
        c = make_commit()
        txt = ReportFormatter().format_report(c, self.findings, summary=f'about {EXP}')
        self.assertIn(f'commit {EXP}', txt)
        self.assertIn(f'distro-commit: {SRC}', txt)
        self.assertNotIn('Tree-commit', txt)
        js = JSONReportFormatter().format_report(c, self.findings)
        self.assertEqual(js['commit'], EXP)
        self.assertEqual(js['distro-commit'], SRC)
        self.assertNotIn('tree-commit', js)
        self.assertEqual(MetadataGenerator().generate(c, [])['sha'], EXP)

    def test_distro_mode(self):
        c = make_commit()
        resolve_review_id(c, 'distro')
        txt = ReportFormatter().format_report(c, self.findings, summary=f'about {EXP}')
        self.assertTrue(txt.startswith(f'commit {SRC}\n'))
        self.assertIn(f'Tree-commit: {EXP}', txt)
        self.assertNotIn('distro-commit', txt)
        self.assertEqual(txt.count(EXP), 1)             # only the Tree-commit line
        self.assertNotIn(EXP[:12], txt.replace(EXP, ''))
        js = JSONReportFormatter().format_report(c, self.findings, summary=f'about {EXP}')
        self.assertEqual((js['commit'], js['tree-commit']), (SRC, EXP))
        self.assertNotIn('distro-commit', js)
        self.assertNotIn(EXP[:12], js['findings'][0]['message'] + js['summary'])
        meta = MetadataGenerator().generate(c, [])
        self.assertEqual((meta['sha'], meta['tree-commit']), (SRC, EXP))
        self.assertNotIn('distro-commit', meta)
        pre = MetadataGenerator().generate_pre_verification_metadata(c, self.findings)
        self.assertEqual((pre['sha'], pre['tree-commit']), (SRC, EXP))
        self.assertEqual(c.sha, EXP)        # the tree commit itself is untouched


class FixCheckerDistroTest(unittest.TestCase):
    def test_future_fix_uses_distro_id(self):
        with tempfile.TemporaryDirectory() as root:
            down = make_repo(os.path.join(root, 'down'))
            bug = commit_file(down, 'a.c', 'bug\n', 'backport')
            fix = commit_file(down, 'a.c', 'fixed\n',
                              f'fix\n\nFixes: {bug[:12]}\n\nsuse-commit: {SRC}')
            git(down, 'update-ref', 'refs/remotes/origin/SL-1', 'HEAD')
            commit = SimpleNamespace(sha=bug, subject='s', diff='+bug', files=['a.c'],
                                     upstream_commit=None, distro_commit=SRC)
            for key_by, expect in (('commit', fix[:12]), ('distro', SRC[:12])):
                findings = [{'type': 'x', 'message': 'm', 'evidence': 'e'}]
                FixChecker(down, 'SL-1', None, key_by=key_by).check(
                    FakeLLM(f'FIXES: {{"1": ["{fix[:12]}"]}}'), commit, findings, None)
                self.assertEqual(findings[0]['future-fix'], f'{expect} (origin/SL-1)')


if __name__ == '__main__':
    unittest.main()
