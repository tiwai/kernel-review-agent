#!/usr/bin/env python3
"""Tests for convert-review-db and list-open-reviews on a distro-keyed DB."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from importlib.machinery import SourceFileLoader
from importlib.util import spec_from_loader, module_from_spec
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load_script(name):
    path = os.path.join(ROOT, name)
    loader = SourceFileLoader(name.replace('-', '_'), path)
    mod = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


convert = load_script('convert-review-db')
lor = load_script('list-open-reviews')

E1, E2, E3, E4 = ('1' * 40, '2' * 40, '3' * 40, '4' * 40)
S1, S2, S3 = ('a1' * 20, 'a2' * 20, 'a3' * 20)
UP = 'c' * 40


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text if isinstance(text, str) else json.dumps(text, indent=2))


class DBTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.tmp.name
        self.src = os.path.join(r, 'src')
        self.dst = os.path.join(r, 'dst')
        self.ks = os.path.join(r, 'ksexp.db')
        db = sqlite3.connect(self.ks)
        db.execute("CREATE TABLE commits (exp_id TEXT PRIMARY KEY, src_id TEXT, branch TEXT)")
        db.executemany("INSERT INTO commits VALUES (?,?,?)",
                       [(E1, S1, 'b'), (E2, S2, 'b'), (E3, S3, 'b')])
        db.commit()
        db.close()

        # E1: new style json review with a future-fix on E2 and an upstream fix
        d = self.rd(E1)
        write(d + '/review-inline.json', {
            'commit': E1, 'subject': 's', 'distro-commit': S1, 'upstream-commit': UP,
            'summary': f'broken by {E2[:12]}',
            'findings': [{'message': f'see {E1[:12]}', 'evidence': 'e', 'fix-status': 'fixed',
                          'future-fix': f'{E2[:12]} (origin/SL-1); {UP[:12]} (upstream)'}],
            'issues-fixed': 1, 'future-fix': f'{E2[:12]} (origin/SL-1); {UP[:12]} (upstream)'})
        write(d + '/review-metadata.json', {'sha': E1, 'distro-commit': S1, 'issues-found': 1})
        write(d + '/review-pre-verification.json', {'sha': E1, 'message': f'x {E1}'})
        write(d + '/review-fix-check.json', {'branch': 'origin/SL-1', 'downstream-head': E3})
        write(d + '/review-inline.txt',
              f"commit {E1}\nAuthor: A\n\nsubj\n\ndistro-commit: {S1}\nGit-commit: {UP}\n\n"
              f"sum\n\n> diff {E1}\n\n[Finding 1 — type: x, fix-status: fixed, "
              f"future-fix: {E2[:12]} (origin/SL-1); {UP[:12]} (upstream)]\nmsg {E1[:12]}\n")
        # E2: old style, txt only, suse-commit key
        d = self.rd(E2)
        write(d + '/review-metadata.json', {'sha': E2, 'suse-commit': S2})
        write(d + '/review-inline.txt', f"commit {E2}\nAuthor: A\n\nsubj\n\nsuse-commit: {S2}\n\nok\n")
        # E3: no trace of the distro commit in the review (ksexp lookup)
        write(self.rd(E3) + '/review-metadata.json', {'sha': E3})
        # E4: unknown everywhere
        write(self.rd(E4) + '/review-metadata.json', {'sha': E4})

    def tearDown(self):
        self.tmp.cleanup()

    def rd(self, sha):
        return os.path.join(self.src, sha[:2], sha)

    def run_convert(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        argv = ['convert-review-db', '--ksexp-db', self.ks, '--tree-repo', '/nonexistent',
                *extra, self.src, self.dst]
        with mock.patch.object(sys, 'argv', argv), redirect_stdout(out), redirect_stderr(err):
            rc = convert.main()
        return rc, out.getvalue(), err.getvalue()

    def load(self, sha, name):
        with open(os.path.join(self.dst, sha[:2], sha, name)) as f:
            return json.load(f) if name.endswith('.json') else f.read()

    def test_convert(self):
        rc, out, err = self.run_convert()
        self.assertEqual(rc, 1)                      # E4 is unmapped
        self.assertIn(f'unmapped: {E4}', err)
        self.assertIn('3 converted', out)
        self.assertFalse(os.path.exists(os.path.join(self.dst, E4[:2])))

        inl = self.load(S1, 'review-inline.json')
        self.assertEqual((inl['commit'], inl['tree-commit']), (S1, E1))
        self.assertNotIn('distro-commit', inl)
        self.assertEqual(inl['upstream-commit'], UP)
        self.assertEqual(inl['summary'], f'broken by {S2[:12]}')
        self.assertEqual(inl['findings'][0]['message'], f'see {S1[:12]}')
        ff = f'{S2[:12]} (origin/SL-1); {UP[:12]} (upstream)'
        self.assertEqual(inl['findings'][0]['future-fix'], ff)
        self.assertEqual(inl['future-fix'], ff)
        meta = self.load(S1, 'review-metadata.json')
        self.assertEqual((meta['sha'], meta['tree-commit']), (S1, E1))
        self.assertNotIn('distro-commit', meta)
        pre = self.load(S1, 'review-pre-verification.json')
        self.assertEqual((pre['sha'], pre['tree-commit'], pre['message']), (S1, E1, f'x {E1}'))
        self.assertEqual(self.load(S1, 'review-fix-check.json')['downstream-head'], E3)

        txt = self.load(S1, 'review-inline.txt')
        self.assertTrue(txt.startswith(f'commit {S1}\n'))
        self.assertIn(f'Tree-commit: {E1}', txt)
        self.assertNotIn('distro-commit', txt)
        self.assertIn(f'future-fix: {S2[:12]} (origin/SL-1); {UP[:12]} (upstream)]', txt)
        self.assertIn(f'msg {S1[:12]}', txt)
        self.assertIn(f'> diff {E1}', txt)           # the quoted diff is left alone

        txt2 = self.load(S2, 'review-inline.txt')
        self.assertIn(f'commit {S2}', txt2)
        self.assertIn(f'Tree-commit: {E2}', txt2)
        self.assertEqual(self.load(S3, 'review-metadata.json')['tree-commit'], E3)

    def test_idempotent_and_collision(self):
        self.run_convert()
        shutil_dst2 = self.dst + '2'
        argv = ['convert-review-db', '--ksexp-db', self.ks, '--tree-repo', '/nonexistent',
                self.dst, shutil_dst2]
        with mock.patch.object(sys, 'argv', argv), redirect_stdout(io.StringIO()):
            self.assertEqual(convert.main(), 0)
        self.assertEqual(self.load(S1, 'review-inline.json'),
                         json.load(open(os.path.join(shutil_dst2, S1[:2], S1, 'review-inline.json'))))
        # non-empty destination is refused
        with mock.patch.object(sys, 'argv', argv), self.assertRaises(SystemExit):
            convert.main()

    def test_dry_run_writes_nothing(self):
        self.run_convert('--dry-run')
        self.assertFalse(os.path.exists(self.dst))

    # --- list-open-reviews ----------------------------------------------
    def run_list(self, *args):
        out = io.StringIO()
        with mock.patch.object(sys, 'argv', ['list-open-reviews', *args]), redirect_stdout(out):
            lor.main()
        return out.getvalue().split('\n')[:-1]

    def test_list_open_reviews(self):
        self.run_convert()
        lst = os.path.join(self.tmp.name, 'list')
        write(lst, f'{E1} subject\n{S1}\n{E2}\n{E4}\n')     # E1 and S1 are the same review
        # E1 has a fixed finding -> no open one; give it an open one
        p = os.path.join(self.dst, S1[:2], S1, 'review-inline.json')
        data = json.load(open(p))
        data['findings'].append({'message': 'm'})
        write(p, data)
        for extra in ([], ['--ksexp-db', self.ks]):
            self.assertEqual(self.run_list('--list', lst, *extra, self.dst), [f'{S1} 1/2'])
            self.assertEqual(self.run_list('--list', lst, '--tree-ids', '--sha-only', *extra, self.dst),
                             [E1])
        self.assertEqual(self.run_list('--sha-only', self.dst), [S1])
        self.assertEqual(self.run_list('--tree-ids', '--sha-only', self.dst), [E1])
        # a commit-keyed dir behaves as before
        self.assertEqual(self.run_list('--tree-ids', '--sha-only', self.src), [])


if __name__ == '__main__':
    unittest.main()
