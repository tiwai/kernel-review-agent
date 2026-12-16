import argparse
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from analysis.workflow import ReviewWorkflow
from analysis.hybrid_workflow import HybridReviewWorkflow
from output import MetadataGenerator
import kernel_review_agent as kra


class SkipStepsTest(unittest.TestCase):
    def _bare(self, cls, skip_steps=None, skip_verification=False):
        # Bypass __init__ side effects; only exercise the skip-set logic
        with mock.patch.object(cls, '__init__', lambda self, *a, **k: None):
            wf = cls()
        ReviewWorkflow.__init__(
            wf, mock.Mock(), mock.Mock(), mock.Mock(),
            skip_verification=skip_verification, skip_steps=skip_steps)
        return wf

    def test_skip_verification_implies_verify(self):
        wf = self._bare(ReviewWorkflow, skip_verification=True)
        self.assertIn('verify', wf.skip_steps)
        self.assertTrue(wf.skip_verification)

    def test_verify_step_sets_skip_verification(self):
        wf = self._bare(ReviewWorkflow, skip_steps={'verify'})
        self.assertTrue(wf.skip_verification)

    def test_other_steps_keep_verification(self):
        wf = self._bare(ReviewWorkflow, skip_steps={'skeptic'})
        self.assertFalse(wf.skip_verification)

    def test_skeptic_skipped_in_reverify_hook(self):
        wf = self._bare(HybridReviewWorkflow, skip_steps={'skeptic'})
        wf.verbose = False
        wf._free_form_skeptic_pass = mock.Mock()
        wf._check_later_fixes = mock.Mock()
        result = mock.Mock(findings=[{'type': 'x'}])
        wf._post_verify_hook(mock.Mock(), result)
        wf._free_form_skeptic_pass.assert_not_called()
        wf._check_later_fixes.assert_called_once()


class _ParserError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _ParserError(message)


class ResolveSkipStepsTest(unittest.TestCase):
    def test_tools_skipped_by_default(self):
        self.assertEqual(kra.resolve_skip_steps(_Parser(), [], []), {'tools'})

    def test_enable_tools(self):
        self.assertEqual(kra.resolve_skip_steps(_Parser(), ['skeptic'], ['tools']), {'skeptic'})

    def test_categorize_is_valid(self):
        self.assertIn('categorize',
                      kra.resolve_skip_steps(_Parser(), ['categorize,verify'], []))

    def test_unknown_step(self):
        with self.assertRaises(_ParserError):
            kra.resolve_skip_steps(_Parser(), ['bogus'], [])

    def test_skip_and_enable_conflict(self):
        with self.assertRaises(_ParserError):
            kra.resolve_skip_steps(_Parser(), ['tools'], ['tools'])


def _hybrid(skip_steps=()):
    with mock.patch.object(HybridReviewWorkflow, '__init__', lambda self, *a, **k: None):
        wf = HybridReviewWorkflow()
    ReviewWorkflow.__init__(wf, mock.MagicMock(), mock.Mock(), mock.Mock(), skip_steps=skip_steps)
    wf.enable_tools = True
    wf.fix_checker = None
    wf.backport_verifier = mock.Mock()
    wf.matcher.match_diff.return_value = []
    wf.llm.get_token_usage.return_value = {'prompt_tokens': 0, 'completion_tokens': 0,
                                           'total_tokens': 0}
    wf.verbose = wf.debug = False
    return wf


def _commit():
    return mock.Mock(sha='a' * 40, subject='subj', message='subj', files=['x.c'], diff='',
                     upstream_commit=None, distro_commit=None)


class PhaseTimesAndPrunedTest(unittest.TestCase):
    F1 = {'type': 'null-deref', 'message': 'one', 'evidence': ''}
    F2 = {'type': 'leak', 'message': 'two', 'evidence': ''}
    F3 = {'type': 'race', 'message': 'three', 'evidence': ''}

    def _run(self, wf):
        wf._gather_context = mock.Mock(return_value={'code_context_formatted': 'ctx'})
        wf._categorize_changes = mock.Mock(return_value=[{'id': 'CHANGE-1'}])
        wf._analyze_regressions = mock.Mock(return_value=[self.F1, self.F2, self.F3])

        def verify(findings, context, commit, out_dir=None, pruned_out=None):
            pruned_out.append({**self.F3, 'pruned_reason': 'adversarial-verification'})
            return [self.F1, self.F2]
        wf._verify_findings = mock.Mock(side_effect=verify)

        def skeptic(commit, findings, ctx):
            wf.skeptic_discards = [{**self.F2, 'pruned_reason': 'phase3-skeptic-pass',
                                    'skeptic_reason': 'r'}]
            return [self.F1]
        wf._free_form_skeptic_pass = mock.Mock(side_effect=skeptic)
        wf._generate_summary = mock.Mock(return_value='s')
        return wf._execute_review_phases(_commit())

    def test_pruned_and_times(self):
        wf = _hybrid(skip_steps={'tools'})
        result = self._run(wf)
        self.assertEqual(result.findings, [self.F1])
        self.assertEqual([p['pruned_reason'] for p in result.pruned_findings],
                         ['adversarial-verification', 'phase3-skeptic-pass'])
        for step in ('context', 'categorize', 'analyze', 'verify', 'skeptic'):
            self.assertIn(step, result.phase_times)
        self.assertNotIn('tools', result.phase_times)

    def test_skip_categorize(self):
        wf = _hybrid(skip_steps={'tools', 'categorize'})
        result = self._run(wf)
        wf._categorize_changes.assert_not_called()
        self.assertEqual(result.categories, [])
        self.assertNotIn('categorize', result.phase_times)


class Phase2DedupTest(unittest.TestCase):
    def test_lock_and_uaf_finding_not_duplicated(self):
        wf = _hybrid()
        f = {'type': 'deadlock', 'message': 'use-after-free after unlock', 'evidence': ''}
        wf._verify_timer_api_issues = mock.Mock(return_value=[])
        wf._verify_lock_issues = mock.Mock(return_value=[f])
        wf._verify_uaf_issues = mock.Mock(return_value=[f])
        wf.verbose = False
        self.assertEqual(wf._verify_findings_with_tools(_commit(), [f]), [f])

    def test_uaf_in_message_not_passed_through_twice(self):
        wf = _hybrid()
        f = {'type': 'race', 'message': 'possible use-after-free', 'evidence': ''}
        wf._verify_timer_api_issues = mock.Mock(return_value=[])
        wf._verify_lock_issues = mock.Mock(return_value=[])
        wf._verify_uaf_issues = mock.Mock(return_value=[f])
        wf.verbose = False
        self.assertEqual(wf._verify_findings_with_tools(_commit(), [f]), [f])


class SavePrunedTest(unittest.TestCase):
    def test_written_and_removed(self):
        commit = mock.Mock(sha='b' * 40, subject='subj', review_id='c' * 40)
        result = mock.Mock(findings=[{}], pre_verification_findings=[{}, {}],
                           pruned_findings=[{'type': 'x', 'pruned_reason': 'phase3-skeptic-pass'}])
        with tempfile.TemporaryDirectory() as d:
            kra.save_pruned_findings(MetadataGenerator(), commit, result, d)
            path = os.path.join(d, 'review-pruned.json')
            with open(path) as fp:
                data = json.load(fp)
            self.assertEqual(data['commit'], 'c' * 40)
            self.assertEqual(data['tree-commit'], 'b' * 40)
            self.assertEqual(data['pruned-count'], 1)
            result.pruned_findings = []
            kra.save_pruned_findings(MetadataGenerator(), commit, result, d)
            self.assertFalse(os.path.exists(path))

    def test_phase_times_in_metadata(self):
        commit = mock.Mock(sha='b' * 40, subject='s', author='a', review_id=None,
                           distro_commit=None)
        md = MetadataGenerator().generate(commit, [], elapsed_time=3.0,
                                          phase_times={'analyze': 2.5})
        self.assertEqual(md['phase-times'], {'analyze': 2.5})


if __name__ == '__main__':
    unittest.main()
