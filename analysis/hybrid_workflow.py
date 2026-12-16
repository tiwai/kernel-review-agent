"""Hybrid workflow: Pre-loaded context + tool calling for deep-dive."""

import json
import re
import time
from contextlib import nullcontext
from typing import List, Dict, Optional

from .workflow import ReviewWorkflow, ReviewResult, verification_phase
from .backport_verifier import BackportVerifier, BackportComparison
from .fix_checker import FixChecker, apply_default_fix_status
from git_integration import Commit, git_ref_for_commit
from llm_integration import ToolEnabledClient
import config


class HybridReviewWorkflow(ReviewWorkflow):
    """
    Hybrid approach: Pre-loaded context + tool calling.

    Uses the standard workflow with pre-loaded context for baseline analysis,
    then adds tool calling for specific deep-dive verification tasks.
    """

    def __init__(
        self,
        llm_client: ToolEnabledClient,
        *args,
        enable_tools: bool = True,
        upstream_repo=None,
        kernel_source_repo=None,
        fix_checker: Optional[FixChecker] = None,
        **kwargs
    ):
        """
        Initialize hybrid workflow.

        Args:
            llm_client: ToolEnabledClient instance
            enable_tools: Enable tool calling for deep-dive checks
            upstream_repo: MultiRepoExtractor for upstream Linux kernel (for backport verification)
            kernel_source_repo: MultiRepoExtractor for intermediate patch repository (to resolve
                upstream references from distro-commit tags when the downstream commit
                carries only a distro-commit tag)
            fix_checker: FixChecker to look for later fixes of the findings (None = skip)
            *args, **kwargs: Passed to ReviewWorkflow
        """
        super().__init__(llm_client, *args, **kwargs)
        self.enable_tools = enable_tools
        self.fix_checker = fix_checker
        self.backport_verifier = BackportVerifier(
            upstream_repo=upstream_repo,
            kernel_source_repo=kernel_source_repo,
            verbose=kwargs.get('verbose', False),
            debug=kwargs.get('debug', False)
        )

        # Check if client is ToolEnabledClient or wraps one (e.g., ResilientLLMClient)
        # First check if it's already a ToolEnabledClient
        if isinstance(llm_client, ToolEnabledClient):
            actual_client = llm_client
        # Otherwise, try to unwrap it (e.g., ResilientLLMClient wrapping ToolEnabledClient)
        elif hasattr(llm_client, 'client'):
            actual_client = llm_client.client
        else:
            actual_client = llm_client

        if not isinstance(actual_client, ToolEnabledClient):
            raise TypeError("HybridReviewWorkflow requires ToolEnabledClient")

    # Fix patches are proposed last, once the findings are final
    defer_fix_proposal = True

    def execute_review(self, commit: Commit, commit_output_dir: Optional[str] = None) -> ReviewResult:
        result = self._execute_review_phases(commit, commit_output_dir)
        # No point in patching what a later commit already fixed on the target branch
        to_fix = [f for f in result.findings if f.get('fix-status') != 'fixed']
        with self._timed('fix-proposal') if self.propose_fixes and to_fix else nullcontext():
            result.fix_patches = self._propose_fixes_for_findings(
                commit, to_fix,
                {'code_context_formatted': result.code_context_formatted},
                result.categories or [],
            )
        return result

    def _execute_review_phases(self, commit: Commit, commit_output_dir: Optional[str] = None) -> ReviewResult:
        """
        Execute review with hybrid approach.

        Args:
            commit: Commit to review
            commit_output_dir: Output directory for this commit (for prompt dumping)

        Returns:
            ReviewResult with findings and metadata

        Workflow:
        0. Check backport quality (compare with upstream if available)
        1. Run standard workflow (pre-loaded context)
        2. If findings detected, use tool calling for deep-dive verification
        """
        # Phase 0: Backport verification
        backport_comparison = None
        backport_info_for_llm = None
        backport_start = time.monotonic()

        if commit.upstream_commit:
            if self.verbose:
                print(f"\n=== Phase 0: Backport Verification ===")
                print(f"  Upstream commit: {commit.upstream_commit[:12]}")

            backport_comparison = self.backport_verifier.verify_backport(commit)

            if backport_comparison and backport_comparison.has_upstream:
                if self.verbose:
                    print(f"  {backport_comparison.summary}")

                # Prepare backport info for LLM if differences found
                if backport_comparison.differences_found:
                    backport_info_for_llm = self._format_backport_info_for_llm(backport_comparison)

                    if backport_comparison.needs_deep_review and self.verbose:
                        print(f"  → Deep review required - backport differences detected")

        # Phase 1: Run standard workflow (with backport info if available)
        if self.verbose:
            phase_num = "1" if commit.upstream_commit else ""
            print(f"\n=== Phase {phase_num}: Standard Review (Pre-loaded Context) ===")

        # Temporarily store backport info for use in the review
        original_commit_message = commit.message
        if backport_info_for_llm:
            # Append backport analysis to commit message for LLM context
            commit.message = commit.message + "\n\n" + backport_info_for_llm

        backport_time = time.monotonic() - backport_start

        result = super().execute_review(commit, commit_output_dir)
        if commit.upstream_commit:
            # super() reset the timings at its start
            self.phase_times['backport'] = round(backport_time, 2)

        # Restore original commit message
        commit.message = original_commit_message

        # Add backport comparison to result metadata
        if backport_comparison and backport_comparison.has_upstream:
            result.backport_comparison = backport_comparison

        # If tool calling disabled or no findings, return as-is
        if not self.enable_tools or not result.findings:
            return result

        # Phase 2: Tool-based deep-dive verification
        verified_findings = result.findings
        if 'tools' in self.skip_steps:
            if self.verbose:
                print("\n=== Phase 2: Skipped (--skip-verify-step tools) ===")
        else:
            if self.verbose:
                print(f"\n=== Phase 2: Deep-dive Verification ({len(result.findings)} findings) ===")

            pre_phase2_count = len(result.findings)
            with self._timed('tools'):
                verified_findings = self._verify_findings_with_tools(commit, result.findings)
            kept = {id(f) for f in verified_findings}
            self.pruned.extend({**f, 'pruned_reason': 'phase2-specialized'}
                               for f in result.findings if id(f) not in kept)

            # Update result with verified findings
            result.findings = verified_findings

            # Keep summary consistent if Phase 2 changed the finding set
            if len(verified_findings) != pre_phase2_count:
                result.summary = self._generate_summary(
                    commit, verified_findings, result.upstream_verification
                )

        # Phase 3: Free-form skeptic pass
        if verified_findings and 'skeptic' in self.skip_steps:
            if self.verbose:
                print("\n=== Phase 3: Skipped (--skip-verify-step skeptic) ===")
        elif verified_findings:
            if self.verbose:
                print(f"\n=== Phase 3: Free-form Skeptic Pass ({len(verified_findings)} findings) ===")

            pre_phase3_count = len(verified_findings)
            with self._timed('skeptic'):
                verified_findings = self._free_form_skeptic_pass(
                    commit, verified_findings, result.code_context_formatted
                )
            self.pruned.extend(self.skeptic_discards)
            result.findings = verified_findings

            if len(verified_findings) != pre_phase3_count:
                result.summary = self._generate_summary(
                    commit, verified_findings, result.upstream_verification
                )

                if self.verbose:
                    discarded = pre_phase3_count - len(verified_findings)
                    print(f"      Discarded {discarded} as false positive(s); "
                          f"{len(verified_findings)} remaining")

        self._check_later_fixes(commit, result)
        return result

    def _resolve_upstream_sha(self, commit: Commit) -> Optional[str]:
        """Upstream commit ID of the commit, following the distro-commit tag if needed."""
        if commit.upstream_commit:
            return commit.upstream_commit
        repo = self.backport_verifier.kernel_source_repo
        if commit.distro_commit and repo and repo.is_available():
            distro = repo.get_commit(commit.distro_commit)
            if distro:
                return distro.upstream_commit
        return None

    @verification_phase
    def _check_later_fixes(self, commit: Commit, result) -> None:
        """Phase 4: check whether the findings are already fixed by a later commit."""
        findings = result.findings
        if not findings:
            return
        if not self.fix_checker or 'fixcheck' in self.skip_steps:
            if self.verbose and 'fixcheck' in self.skip_steps:
                print("\n=== Phase 4: Skipped (--skip-verify-step fixcheck) ===")
            apply_default_fix_status(findings)
            return
        if self.verbose:
            print(f"\n=== Phase 4: Later-fix Check ({len(findings)} findings) ===")
        try:
            with self._timed('fixcheck'):
                self.fix_checker.check(
                    self.llm, commit, findings, self._resolve_upstream_sha(commit),
                    max_iterations=self.max_tool_iterations
                )
        except Exception as e:
            # Never lose a review because of this optional step
            if self.verbose or self.debug:
                print(f"      [FIXCHECK] Skipped: {e}")
            apply_default_fix_status(findings)
        if self.verbose:
            fixed = [f for f in findings if f.get('fix-status') != 'not-fixed']
            print(f"      {len(fixed)} finding(s) already fixed later")

    def _post_verify_hook(self, commit: Commit, result) -> object:
        """Apply Phase 3 free-form skeptic pass after re-verification."""
        if not result.findings:
            return result

        if 'skeptic' in self.skip_steps:
            if self.verbose:
                print("\n=== Phase 3: Skipped (--skip-verify-step skeptic) ===")
            self._check_later_fixes(commit, result)
            return result

        if self.verbose:
            print(f"\n=== Phase 3: Free-form Skeptic Pass ({len(result.findings)} findings) ===")

        pre_phase3_count = len(result.findings)
        result.findings = self._free_form_skeptic_pass(
            commit, result.findings, getattr(result, 'code_context_formatted', None)
        )

        if len(result.findings) != pre_phase3_count:
            result.summary = self._generate_summary(
                commit, result.findings, result.upstream_verification
            )
            if self.verbose:
                discarded = pre_phase3_count - len(result.findings)
                print(f"      Discarded {discarded} as false positive(s); "
                      f"{len(result.findings)} remaining")

        self._check_later_fixes(commit, result)

        return result

    @verification_phase
    def _verify_findings_with_tools(self, commit: Commit, findings: List[Dict]) -> List[Dict]:
        """
        Use tool calling to verify and enhance findings.

        Args:
            commit: Commit being reviewed
            findings: Initial findings from standard workflow

        Returns:
            Verified/enhanced findings
        """
        verified = []
        specialized_verified_ids = set()

        # 1. Specialized: Check for timer API issues specifically
        timer_findings = self._verify_timer_api_issues(commit, findings)
        verified.extend(timer_findings)
        
        # Track which findings were handled by specialized verifiers
        for f in findings:
            if f.get('type') in ['timer-api-conversion', 'timer-callback-signature'] or 'timer' in f.get('message', '').lower():
                specialized_verified_ids.add(id(f))

        # 2. Specialized: Check for locking issues
        lock_findings = self._verify_lock_issues(commit, findings)
        verified.extend(lock_findings)
        
        for f in findings:
            if any(word in f.get('type', '').lower() for word in ['lock', 'deadlock']) or \
               any(word in f.get('message', '').lower() for word in ['deadlock', 'double-lock', 'recursive lock']):
                specialized_verified_ids.add(id(f))

        # 3. Specialized: Check for use-after-free issues
        uaf_findings = self._verify_uaf_issues(commit, findings)
        verified.extend(uaf_findings)
        
        for f in findings:
            if self._is_uaf_related(f):
                specialized_verified_ids.add(id(f))

        # 4. Pass through all other findings not handled by specialized verifiers.
        # Phase 1 adversarial verification already confirmed these — re-checking with
        # a coarser "REAL_BUG or HALLUCINATION" text-match introduces false negatives.
        other_findings = [f for f in findings if id(f) not in specialized_verified_ids]
        verified.extend(other_findings)

        # A finding matched by several verifiers (e.g. lock and UAF) must not be duplicated
        seen = set()
        verified = [f for f in verified if not (id(f) in seen or seen.add(id(f)))]

        if self.verbose and other_findings:
            if not specialized_verified_ids:
                print(f"  No specialized verifier applies; "
                      f"{len(other_findings)} finding(s) passed through unchanged")
            else:
                print(f"  {len(other_findings)} finding(s) passed through "
                      f"without specialized verification")

        return verified

    def _verify_finding_generic(self, commit: Commit, finding: Dict) -> bool:
        """
        Generic tool-based verification for any finding.
        Uses git_show and git_grep to confirm evidence.
        """
        system_prompt = """You are verifying a potential bug in Linux kernel code.
Your goal is to use git tools to verify if the C code logic described in the finding
is actually present and logically sound.

CRITICAL: If you cannot find the variables, functions, or logic described in the
evidence using git tools, it is a hallucination. Discard it."""

        # Format file list for the prompt
        files_str = "\n".join(f"  - {f}" for f in commit.files)

        # Normalize evidence to handle both string and list types
        evidence = finding.get('evidence', '')
        if isinstance(evidence, list):
            evidence = '\n'.join(str(item) for item in evidence)

        user_prompt = f"""FINDING TO VERIFY:
Type: {finding.get('type')}
Message: {finding.get('message')}
Evidence: {evidence}

COMMIT INFO:
Commit SHA: {commit.sha}
Modified files:
{files_str}

COMMIT DIFF:
{commit.diff[:2000]}

Task: Use git tools to verify if this is a real bug or a hallucination.
1. Read the function(s) involved using get_function.
   Example: get_function(name="function_name", path="path/to/file.c")
2. Verify the existence of the variables and logic mentioned in the evidence.
   Example: git_grep(pattern="variable_name", file_pattern="path/to/file.c")
3. Determine if the reported issue is logically possible.

Answer: REAL_BUG or HALLUCINATION.
If REAL_BUG, provide a one-sentence justification based on the source code you read."""

        try:
            response = self.llm.analyze_with_tools(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_iterations=self.max_tool_iterations,
                commit_ref=git_ref_for_commit(commit.sha),
                max_tokens=config.VERIFY_MAX_TOKENS
            )
            
            response_lower = response.lower()
            if 'real_bug' in response_lower and 'hallucination' not in response_lower:
                return True
            return False
        except Exception as e:
            if self.debug:
                print(f"Generic tool verification failed: {e}")
            return True # Keep on error to avoid false negatives from tool failures

    def _verify_timer_api_issues(self, commit: Commit, findings: List[Dict]) -> List[Dict]:
        """
        Use tool calling to verify timer API signature mismatches.

        This is more reliable than static analysis because it actually reads
        the callback function definition.
        """
        timer_related = [
            f for f in findings
            if f.get('type') in ['timer-api-conversion', 'timer-callback-signature']
            or 'timer' in f.get('message', '').lower()
        ]

        if not timer_related:
            return []

        if self.verbose:
            print(f"  Verifying {len(timer_related)} timer-related finding(s) with tools...")

        verified = []

        # Extract timer callbacks from diff
        callbacks = self._extract_timer_callbacks(commit.diff)

        if not callbacks:
            # No callbacks found, keep original findings
            return timer_related

        # Verify each callback signature
        for callback_name in set(callbacks):
            if self.verbose:
                print(f"    Checking callback: {callback_name}")

            system_prompt = """You are verifying timer API callback signatures in Linux kernel code.

Timer APIs have INCOMPATIBLE callback signatures:
- timer_setup() requires: void callback(struct timer_list *t)
- setup_timer() requires: void callback(unsigned long data)

You have git tools to read code. Use them to verify the callback signature."""

            files_str = "\n".join(f"  - {f}" for f in commit.files)

            user_prompt = f"""COMMIT INFO:
Commit SHA: {commit.sha}
Modified files:
{files_str}

COMMIT DIFF:
{commit.diff[:2000]}

Task: Verify if callback function `{callback_name}` has the correct signature.

Steps:
1. Use get_function to read the definition of `{callback_name}`
   Example: get_function(name="{callback_name}")
2. If needed, use git_grep to locate where it is registered
3. Check its parameter type
4. Check which timer API is being used (look for timer_setup or setup_timer in the diff)
5. Answer: Does the signature match the API? (YES = correct, NO = bug)

Be concise."""

            try:
                response = self.llm.analyze_with_tools(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_iterations=self.max_tool_iterations,
                    commit_ref=git_ref_for_commit(commit.sha),
                    max_tokens=config.VERIFY_MAX_TOKENS
                )

                # Check if verification confirms a bug
                response_lower = response.lower()
                if any(word in response_lower for word in ['no', 'bug', 'mismatch', 'incorrect', 'wrong']):
                    # Bug confirmed
                    verified.append({
                        'category': 'TIMER-API',
                        'type': 'timer-callback-signature',
                        'severity': 'high',
                        'message': f"Timer callback {callback_name} signature mismatch (verified with code inspection)",
                        'evidence': response,
                        'tool_verified': True
                    })

                    if self.verbose:
                        print(f"      → BUG CONFIRMED: {callback_name}")
                elif 'yes' in response_lower or 'correct' in response_lower:
                    if self.verbose:
                        print(f"      → False positive: {callback_name} signature is correct")
                else:
                    # Uncertain - keep original finding
                    for f in timer_related:
                        if callback_name in f.get('evidence', '') or callback_name in f.get('message', ''):
                            verified.append(f)
                            break

            except Exception as e:
                if self.debug:
                    print(f"Tool verification failed for {callback_name}: {e}")
                # On error, keep original findings
                for f in timer_related:
                    if callback_name in f.get('evidence', '') or callback_name in f.get('message', ''):
                        verified.append(f)
                        break

        return verified

    def _verify_lock_issues(self, commit: Commit, findings: List[Dict]) -> List[Dict]:
        """
        Use tool calling to verify locking issues (deadlocks, missing locks).

        Common false positive: Missing an unlock (up_write/mutex_unlock) that
        happens between lock acquire and the supposed deadlock point.
        """
        # Find lock-related findings
        lock_related = [
            f for f in findings
            if any(word in f.get('type', '').lower() for word in ['lock', 'deadlock']) or
               any(word in f.get('message', '').lower() for word in ['deadlock', 'double-lock', 'recursive lock'])
        ]

        if not lock_related:
            return []

        if self.verbose:
            print(f"  Verifying {len(lock_related)} lock-related finding(s) with tools...")

        verified = []

        for finding in lock_related:
            # Extract function name from finding
            func_match = re.search(r'(?:in function|function) [`\']?(\w+)[`\']?', finding.get('message', ''))
            if not func_match:
                # Try to extract from evidence
                evidence = finding.get('evidence', '')
                # Handle both string and list types for evidence (LLM might return either)
                if isinstance(evidence, list):
                    evidence = '\n'.join(str(item) for item in evidence)
                func_match = re.search(r'(\w+)\s*\(', evidence)

            if not func_match:
                # Can't verify without function name - keep original finding
                verified.append(finding)
                continue

            func_name = func_match.group(1)

            if self.verbose:
                print(f"    Checking locking in: {func_name}")

            system_prompt = """You are verifying a potential locking issue in Linux kernel code.

CRITICAL REQUIREMENTS:
1. You MUST trace lock state through ALL code paths
2. You MUST show lock acquisitions (down_write/mutex_lock/spin_lock)
3. You MUST show lock releases (up_write/mutex_unlock/spin_unlock)
4. You MUST verify the lock is ACTUALLY HELD at the problematic point

DO NOT report a deadlock unless you can prove the lock is held at both acquisition points."""

            files_str = "\n".join(f"  - {f}" for f in commit.files)

            user_prompt = f"""A potential locking issue was reported:

ISSUE: {finding.get('message', '')}

COMMIT INFO:
Commit SHA: {commit.sha}
Modified files:
{files_str}

COMMIT DIFF:
{commit.diff[:2000]}

Task: Verify if this is a real bug or false positive.

1. Use get_function to read the COMPLETE function `{func_name}`
   Example: get_function(name="{func_name}")
2. Find ALL lock operations:
   - Acquisitions: down_write, down_read, mutex_lock, spin_lock
   - Releases: up_write, up_read, mutex_unlock, spin_unlock
3. Trace lock state through the code path to the problematic point
4. Show a lock trace like:
   Line X: down_write(&lock)    [LOCKED]
   Line Y: if (condition)        [LOCKED]
   Line Z:   up_write(&lock)     [UNLOCKED] ← Release
   Line A:   function()          [UNLOCKED]
   Line B:   goto label          [UNLOCKED]
   Line C: label: down_write()   [LOCKED] ← Reacquire OK

Answer: REAL_BUG or FALSE_POSITIVE (with lock trace)

Be concise but include the lock trace."""

            try:
                response = self.llm.analyze_with_tools(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_iterations=self.max_tool_iterations,
                    commit_ref=git_ref_for_commit(commit.sha),
                    max_tokens=config.VERIFY_MAX_TOKENS
                )

                # Check response
                response_lower = response.lower()

                if 'real_bug' in response_lower and 'false' not in response_lower:
                    # Bug confirmed - keep finding
                    verified.append(finding)
                    if self.verbose:
                        print(f"      → BUG CONFIRMED: {func_name}")
                elif 'false_positive' in response_lower or 'false positive' in response_lower:
                    # False positive - discard
                    if self.verbose:
                        print(f"      → False positive: {func_name} - lock is released")
                elif 'unlock' in response_lower or 'up_write' in response_lower or 'released' in response_lower:
                    # Response mentions unlock - likely false positive
                    if self.verbose:
                        print(f"      → False positive: {func_name} - lock release detected")
                else:
                    # Uncertain - keep finding but mark as unverified
                    if self.verbose:
                        print(f"      → Could not verify: {func_name}")
                    verified.append(finding)

            except Exception as e:
                if self.debug:
                    print(f"Lock verification failed for {func_name}: {e}")
                # On error, keep original finding
                verified.append(finding)

        return verified

    @staticmethod
    def _is_uaf_related(f: Dict) -> bool:
        """Selection of the UAF verifier, shared with the pass-through filter."""
        ftype = f.get('type', '').lower()
        msg = f.get('message', '').lower()
        return ('use-after-free' in ftype or 'uaf' in ftype or 'use-after-free' in msg or
                ('free' in msg and 'race' in msg))

    def _verify_uaf_issues(self, commit: Commit, findings: List[Dict]) -> List[Dict]:
        """
        Use tool calling to verify use-after-free issues.

        Common false positive: Not checking the initial value of reference counters.
        Many objects start with refcount > 1, so first decrement doesn't free.
        """
        # Find UAF-related findings
        uaf_related = [f for f in findings if self._is_uaf_related(f)]

        if not uaf_related:
            return []

        if self.verbose:
            print(f"  Verifying {len(uaf_related)} use-after-free finding(s) with tools...")

        verified = []

        for finding in uaf_related:
            # Extract relevant variable/struct name
            # Look for patterns like "wq", "obj", "ptr", etc.
            evidence = finding.get('evidence', '')
            # Handle both string and list types for evidence (LLM might return either)
            if isinstance(evidence, list):
                evidence = '\n'.join(str(item) for item in evidence)

            var_match = re.search(r'\b([a-z_]+)(?:->|\.|\.)', evidence)
            if not var_match:
                var_match = re.search(r'(?:free|kfree|put_)\(([a-z_][a-z0-9_]*)\)', evidence)

            if not var_match:
                # Can't extract variable - keep finding
                verified.append(finding)
                continue

            var_name = var_match.group(1)

            # Look for reference counter patterns
            ref_patterns = ['wait_ctr', 'refcnt', 'ref_count', 'kref', 'count', 'users']
            ref_counter = None
            for pattern in ref_patterns:
                if pattern in commit.diff or pattern in evidence:
                    ref_counter = pattern
                    break

            if not ref_counter:
                # No obvious reference counter - keep finding
                verified.append(finding)
                continue

            if self.verbose:
                print(f"    Checking UAF: {var_name} (refcount: {ref_counter})")

            system_prompt = """You are verifying a potential use-after-free issue in Linux kernel code.

CRITICAL: Many objects use reference counting starting at 2 or higher.

Before reporting UAF, you MUST:
1. Find the INITIAL value of the reference counter
2. Find ALL increment operations
3. Find ALL decrement/free operations
4. Trace the reference count to verify it can actually reach 0 before the access

DO NOT assume refcount starts at 1 or 0 - verify the initialization!"""

            files_str = "\n".join(f"  - {f}" for f in commit.files)

            user_prompt = f"""A potential use-after-free was reported:

ISSUE: {finding.get('message', '')}

EVIDENCE: {evidence}

COMMIT INFO:
Commit SHA: {commit.sha}
Modified files:
{files_str}

COMMIT DIFF:
{commit.diff[:2000]}

Task: Verify if this is a real UAF or false positive.

1. Use get_function to read the functions handling `{var_name}`, or git_grep
   to locate it, e.g. git_grep(pattern="{ref_counter}", file_pattern="path/to/file.c")
2. Find the initialization of reference counter `{ref_counter}`
   - What is the INITIAL value? (often 2, not 1!)
3. Find ALL places that increment `{ref_counter}`
4. Trace reference count through the code path:
   - Initial: {ref_counter} = ?
   - After increments: {ref_counter} = ?
   - After first decrement: {ref_counter} = ?
   - Can it actually reach 0 at the free point?

Answer: REAL_UAF or FALSE_POSITIVE (with reference count trace)

Include the reference count trace showing initial value and all changes.
Be concise but show the trace."""

            try:
                response = self.llm.analyze_with_tools(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    max_iterations=self.max_tool_iterations,
                    commit_ref=git_ref_for_commit(commit.sha),
                    max_tokens=config.VERIFY_MAX_TOKENS
                )

                response_lower = response.lower()

                # Look for reference count analysis
                if 'false_positive' in response_lower or 'false positive' in response_lower:
                    if self.verbose:
                        print(f"      → False positive: {var_name} - refcount prevents UAF")
                elif ('initial' in response_lower and
                      any(str(n) in response for n in [' = 2', '= 3', 'starts at 2', 'starts at 3'])):
                    # Response mentions initial value > 1 - likely false positive
                    if self.verbose:
                        print(f"      → False positive: {var_name} - refcount starts > 1")
                elif 'real_uaf' in response_lower and 'false' not in response_lower:
                    verified.append(finding)
                    if self.verbose:
                        print(f"      → BUG CONFIRMED: {var_name}")
                else:
                    # Uncertain - keep finding
                    if self.verbose:
                        print(f"      → Could not verify: {var_name}")
                    verified.append(finding)

            except Exception as e:
                if self.debug:
                    print(f"UAF verification failed for {var_name}: {e}")
                verified.append(finding)

        return verified

    def _extract_timer_callbacks(self, diff: str) -> List[str]:
        """Extract timer callback function names from diff."""
        callbacks = []
        timer_patterns = [
            (r'timer_setup\s*\(\s*[^,]+,\s*(\w+)', 'timer_setup'),
            (r'setup_timer\s*\(\s*[^,]+,\s*(\w+)', 'setup_timer'),
            (r'hrtimer_setup\s*\(\s*[^,]+,\s*(\w+)', 'hrtimer_setup'),
        ]

        for line in diff.split('\n'):
            if line.startswith('+') or line.startswith(' '):
                for pattern, _ in timer_patterns:
                    match = re.search(pattern, line)
                    if match:
                        callback = match.group(1)
                        if callback not in ['NULL', '0']:
                            callbacks.append(callback)

        return callbacks

    @verification_phase
    def _free_form_skeptic_pass(
        self,
        commit: Commit,
        findings: List[Dict],
        code_context: Optional[str] = None
    ) -> List[Dict]:
        """
        Phase 3: Free-form expert skeptic re-verification.

        Uses a minimal prompt so the model can apply genuine kernel expertise
        without procedural overhead. Empirically catches false positives that
        the structured Phase 1/2 checklist misses, because it avoids anchoring
        bias and checklist-theater that cause the model to rationalize findings
        rather than genuinely re-evaluate them.
        """
        if not findings:
            return []

        system_prompt = (
            "You're a Linux kernel expert, and you've received review results from "
            "another AI agent for a downstream kernel commit. Your task is to "
            "re-verify whether the reported issues are really valid or not.\n\n"
            "Use the git tools available to read source code, check function "
            "implementations, trace call paths, verify lock state — whatever is "
            "needed to make an informed judgment. Default to skepticism: only "
            "keep a finding if you can confirm it with actual code evidence.\n\n"
            "The goal is to find regressions INTRODUCED by this commit. Discard "
            "findings about pre-existing issues: compare with the parent version "
            "(get_function with version=\"before\") and drop the finding if the same "
            "flaw is already there and the commit doesn't change its behavior. "
            "Exceptions, which are genuine issues of the commit and must be kept: "
            "(a) a part of the upstream fix that this backport omitted (see the "
            "upstream diff, if given); (b) when the commit is itself a fix, the bug "
            "it claims to fix (see the commit message) still being reachable after "
            "the commit, e.g. because the fix is misplaced or ineffective in this "
            "tree. In case (b), the flaw being 'already there in the parent' is "
            "exactly what makes the commit a failure, not a reason to discard.\n\n"
            "For a backport, an identical hunk is not enough: the same lines can be "
            "misplaced in the downstream function. When a finding is about statement "
            "order or placement, call get_function on the downstream function (and, "
            "if needed, the upstream one) and quote the real order of the statements "
            "before deciding. Never state facts about upstream from memory, and do "
            "not cite a commit hash you have not seen in this conversation or "
            "verified with a tool.\n\n"
            "After your investigation, output one line per discarded finding, then "
            "the verdict line, in exactly this format:\n"
            "DISCARDED: <finding number> - <reason that quotes the relevant source "
            "lines with line numbers>\n"
            "VALID_FINDINGS: [<comma-separated 1-based finding numbers>]\n"
            "Examples:\n"
            "  VALID_FINDINGS: [1, 3]   <- findings 1 and 3 are real; 2 is a false positive\n"
            "  VALID_FINDINGS: []        <- all are false positives"
        )

        findings_lines = []
        for i, f in enumerate(findings, 1):
            ftype = f.get('type', 'unknown')
            msg = f.get('message', '')
            evidence = f.get('evidence', '')
            if isinstance(evidence, list):
                evidence = '\n'.join(str(x) for x in evidence)
            findings_lines.append(
                f"Finding {i} [{ftype}]: {msg}\n"
                f"  Evidence: {evidence[:1500]}"
            )

        commit_context = f"Commit: {commit.sha}\nSubject: {commit.subject}"
        if commit.message and commit.message.strip() and commit.message != commit.subject:
            commit_context += f"\nCommit message:\n{commit.message}"

        code_context_section = ""
        if code_context:
            code_context_section = (
                "FULL SOURCE CODE CONTEXT (changed functions before/after the commit; "
                "already provided, do not fetch these again):\n"
                f"{code_context}\n\n"
            )

        upstream_section = ""
        try:
            if self.upstream_verifier:
                _, upstream_commit = self.upstream_verifier.resolve_upstream_commit(commit)
                if upstream_commit and upstream_commit.diff:
                    upstream_section = (
                        f"Upstream commit {upstream_commit.sha[:12]} diff "
                        f"(the original this commit backports, truncated):\n"
                        f"{upstream_commit.diff[:8000]}\n\n"
                    )
        except Exception as e:
            if self.debug:
                print(f"      [PHASE 3] Could not load upstream diff: {e}")

        user_prompt = (
            f"{commit_context}\n\n"
            f"Diff:\n{commit.diff}\n\n"
            f"{upstream_section}"
            f"{code_context_section}"
            f"Reported findings to re-verify:\n\n"
            + "\n\n".join(findings_lines)
            + "\n\nInvestigate each finding using git tools as needed, then output:\n"
              "DISCARDED: <number> - <reason> (one line per discarded finding), then "
              "VALID_FINDINGS: [<numbers>]"
        )

        self.skeptic_discards = []

        try:
            response = self.llm.analyze_with_tools(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_iterations=self.max_tool_iterations,
                commit_ref=git_ref_for_commit(commit.sha),
                max_tokens=config.VERIFY_MAX_TOKENS
            )

            match = re.search(
                r'VALID_FINDINGS:\s*(\[\s*(?:\d+(?:\s*,\s*\d+)*)?\s*\])', response
            )
            if match:
                valid_indices = json.loads(match.group(1))
                survived = [
                    findings[idx - 1]
                    for idx in valid_indices
                    if isinstance(idx, int) and 1 <= idx <= len(findings)
                ]
                reasons = {
                    int(m.group(1)): m.group(2).strip()
                    for m in re.finditer(r'^\s*DISCARDED:\s*(\d+)\s*[-:–]\s*(.+)$',
                                         response, re.MULTILINE)
                }
                # A discard without a stated reason is unverifiable; keep the finding
                valid = set(valid_indices)
                survived = [
                    f for i, f in enumerate(findings, 1)
                    if i in valid or i not in reasons
                ]
                for i, f in enumerate(findings, 1):
                    if i in valid:
                        continue
                    if i not in reasons:
                        if self.verbose or self.debug:
                            print(f"      [PHASE 3] Finding {i} dropped without a "
                                  f"reason; keeping it")
                        continue
                    reason = reasons[i]
                    self.skeptic_discards.append(
                        {**f, 'pruned_reason': 'phase3-skeptic-pass',
                         'skeptic_reason': reason})
                    if self.verbose or self.debug:
                        print(f"      [PHASE 3] Discarded finding {i}: {reason}")
                return survived

            # No verdict marker found — be conservative and keep everything
            if self.verbose or self.debug:
                print("      [PHASE 3] No VALID_FINDINGS marker in response; keeping all findings")
            return findings

        except Exception as e:
            if self.debug:
                print(f"      [PHASE 3] Error: {e}; keeping all findings")
            return findings

    def _format_backport_info_for_llm(self, comparison: BackportComparison) -> str:
        """
        Format backport comparison for LLM context.

        Returns a clear description of the backport differences that the LLM
        should pay attention to during review.
        """
        parts = []

        parts.append("=== BACKPORT ANALYSIS ===")
        parts.append(f"Upstream commit: {comparison.upstream_commit[:12]}")
        parts.append("")

        parts.append("**IMPORTANT**: This is a backport from upstream.")
        parts.append("The downstream patch differs from upstream - verify the backport is correct!")
        parts.append("")

        if comparison.file_path_changes:
            parts.append("File Path Differences:")
            for upstream_path, downstream_path in comparison.file_path_changes:
                parts.append(f"  - Upstream:   {upstream_path}")
                parts.append(f"    Downstream: {downstream_path}")
            parts.append("")

        if comparison.line_number_shifts:
            parts.append("Line Number Shifts:")
            for shift in comparison.line_number_shifts[:5]:  # Limit to top 5
                parts.append(
                    f"  - {shift['file']}: "
                    f"upstream line {shift['upstream_line']} → "
                    f"downstream line {shift['downstream_line']} "
                    f"(shift: {shift['shift']} lines {shift['direction']})"
                )
            if len(comparison.line_number_shifts) > 5:
                parts.append(f"  ... and {len(comparison.line_number_shifts) - 5} more shifts")
            parts.append("")

        if comparison.function_name_mismatches:
            parts.append("⚠️  CRITICAL: WRONG-FUNCTION MISMATCHES DETECTED  ⚠️")
            parts.append("The patch was applied to DIFFERENT functions than in upstream.")
            parts.append("This is the most dangerous backport error — it may silently")
            parts.append("leave the original bug unfixed or introduce a new regression.")
            parts.append("")
            for m in comparison.function_name_mismatches:
                parts.append(f"  File: {m['file']}")
                parts.append(f"    Upstream function:   {m['upstream_function']}()  (line {m['upstream_line']})")
                parts.append(f"    Downstream function: {m['downstream_function']}()  (line {m['downstream_line']})")
            parts.append("")
            parts.append("For EACH mismatch above you MUST verify:")
            parts.append("  1. Is this a simple rename (same body, different name)?")
            parts.append("  2. Do both functions have equivalent callers, locking context,")
            parts.append("     and execution context (interrupt vs. process, atomic vs. sleepable)?")
            parts.append("  3. Does the fix achieve the same semantic goal in the downstream function?")
            parts.append("  4. If in ANY doubt: report as 'backport-error: patch applied to wrong function'.")
            parts.append("")

        if comparison.context_mismatches:
            parts.append("Context Mismatches (surrounding code differs):")
            for mismatch in comparison.context_mismatches[:3]:  # Limit to top 3
                parts.append(
                    f"  - {mismatch['file']}: "
                    f"line {mismatch['downstream_line']} "
                    f"(match score: {mismatch['match_score']:.1%})"
                )
            if len(comparison.context_mismatches) > 3:
                parts.append(f"  ... and {len(comparison.context_mismatches) - 3} more mismatches")
            parts.append("")

        if comparison.missing_hunks:
            parts.append("Missing Hunks (in upstream but not downstream):")
            for hunk in comparison.missing_hunks[:5]:
                parts.append(f"  - {hunk}")
            if len(comparison.missing_hunks) > 5:
                parts.append(f"  ... and {len(comparison.missing_hunks) - 5} more")
            parts.append("")

        if comparison.extra_hunks:
            parts.append("Extra Hunks (in downstream but not upstream):")
            for hunk in comparison.extra_hunks[:5]:
                parts.append(f"  - {hunk}")
            if len(comparison.extra_hunks) > 5:
                parts.append(f"  ... and {len(comparison.extra_hunks) - 5} more")
            parts.append("")

        if comparison.needs_deep_review:
            parts.append("**ACTION REQUIRED**: Deep verification needed!")
            parts.append("Verify that:")
            parts.append("  1. Check the hunk headers (@@ ... @@ func_name) in both upstream and")
            parts.append("     downstream diffs — confirm the change lands in the SAME function.")
            parts.append("     If function names differ, treat it as a critical red flag.")
            parts.append("  2. Patch applied to functionally equivalent code location")
            parts.append("  3. All critical parts of upstream patch are present")
            parts.append("  4. Logic/semantics match upstream intent")
            parts.append("  5. No missing error handling or cleanup code")
            parts.append("  6. Both functions have the same callers, locking requirements,")
            parts.append("     and execution context (interrupt/atomic/process/sleepable)")
            parts.append("")

        parts.append("=== END BACKPORT ANALYSIS ===")

        return "\n".join(parts)
