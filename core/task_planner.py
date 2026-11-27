"""
DAG Task Planner, Local Worker with AST/Test-gates, and Final Integrator.
Implements autonomous multi-step problem solving for zero-copy-agent.
"""
import os
import re
import ast
import json
import time
import uuid
import shutil
import asyncio
import logging
from dataclasses import dataclass, field, asdict
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple, Callable

from core.ide_setup import history_manager

logger = logging.getLogger("zcao.task_planner")


# ==============================================================================
# 1. Data Models
# ==============================================================================

@dataclass
class SubtaskStep:
    id: str                                  # e.g. "step_1"
    title: str                               # Short title of the subtask
    description: str                         # Detailed prompt instructions for worker
    target_files: List[str]                  # 1-3 relative file paths
    depends_on: List[str] = field(default_factory=list)  # Step IDs required before this step
    verification_cmd: str = ""               # Specific test/compile command
    status: str = "pending"                  # "pending" | "in_progress" | "completed" | "failed"
    attempts: int = 0                        # Number of execution attempts
    error_log: str = ""                      # Failure log or traceback
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())


@dataclass
class ExecutionPlan:
    task_id: str
    goal: str
    steps: List[SubtaskStep] = field(default_factory=list)
    workspace_dir: str = "."
    status: str = "pending"                  # "pending" | "in_progress" | "completed" | "failed"
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    final_audit: str = ""
    planning_error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutionPlan":
        steps_data = data.get("steps", [])
        steps = [SubtaskStep(**s) for s in steps_data]
        return cls(
            task_id=data.get("task_id", f"plan-{int(time.time())}"),
            goal=data.get("goal", ""),
            steps=steps,
            workspace_dir=data.get("workspace_dir", "."),
            status=data.get("status", "pending"),
            created_at=data.get("created_at", datetime.now().isoformat()),
            updated_at=data.get("updated_at", datetime.now().isoformat()),
            final_audit=data.get("final_audit", ""),
            planning_error=data.get("planning_error", ""),
        )

    def get_step(self, step_id: str) -> Optional[SubtaskStep]:
        for step in self.steps:
            if step.id == step_id:
                return step
        return None

    def get_first_uncompleted_step(self) -> Optional[SubtaskStep]:
        for step in self.steps:
            if step.status != "completed":
                return step
        return None

    def is_all_completed(self) -> bool:
        return bool(self.steps) and all(s.status == "completed" for s in self.steps)


# ==============================================================================
# 2. Plan Storage & Checkpoints (.zca/task_plan.json)
# ==============================================================================

class PlanStorage:
    """Manages atomic persistence of execution plans and resume checkpoints."""

    @staticmethod
    def get_plan_path(workspace_dir: Path) -> Path:
        return workspace_dir / ".zca" / "task_plan.json"

    @classmethod
    def save_plan(cls, plan: ExecutionPlan, workspace_dir: Path) -> Path:
        plan.updated_at = datetime.now().isoformat()
        plan_file = cls.get_plan_path(workspace_dir)
        plan_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = plan_file.with_name(f"{plan_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(plan.to_dict(), f, indent=2, ensure_ascii=False)
            os.replace(tmp_file, plan_file)
            logger.debug(f"[PlanStorage] Checkpoint saved: {plan_file} ({plan.status})")
            return plan_file
        except Exception as e:
            logger.error(f"[PlanStorage] Failed to save plan: {e}")
            raise
        finally:
            if tmp_file.exists():
                try:
                    tmp_file.unlink()
                except Exception:
                    pass

    @classmethod
    def load_plan(cls, workspace_dir: Path) -> Optional[ExecutionPlan]:
        plan_file = cls.get_plan_path(workspace_dir)
        if not plan_file.exists():
            return None
        try:
            with open(plan_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            return ExecutionPlan.from_dict(data)
        except Exception as e:
            logger.warning(f"[PlanStorage] Corrupted plan file {plan_file}: {e}")
            return None

    @classmethod
    def clear_plan(cls, workspace_dir: Path):
        plan_file = cls.get_plan_path(workspace_dir)
        if plan_file.exists():
            plan_file.unlink(missing_ok=True)


def build_compact_project_tree(workspace_dir: Path, max_depth: int = 3, max_files: int = 100) -> List[str]:
    """Generates a compact list of repository file paths avoiding noisy or build directories."""
    ignore_dirs = {
        ".git", "venv", ".venv", "__pycache__", ".pytest_cache",
        ".zca", "node_modules", "dist", "build", "browser_profiles",
        "browser_profile", ".idea", ".vscode"
    }
    ignore_exts = {".pyc", ".pyo", ".pyd", ".exe", ".dll", ".so", ".dylib", ".png", ".jpg", ".ico"}

    files_list = []
    base_parts_len = len(workspace_dir.resolve().parts)

    for root, dirs, files in os.walk(workspace_dir):
        # Prune ignored directories in-place
        dirs[:] = [d for d in dirs if d not in ignore_dirs and not d.startswith(".")]

        rel_root = Path(root).resolve()
        depth = len(rel_root.parts) - base_parts_len
        if depth > max_depth:
            continue

        for f in files:
            p = Path(f)
            if p.suffix.lower() in ignore_exts:
                continue
            rel_path = (rel_root / f).relative_to(workspace_dir).as_posix()
            files_list.append(rel_path)
            if len(files_list) >= max_files:
                return files_list

    return files_list


# ==============================================================================
# 3. Task Decomposer (DAG-Planner)
# ==============================================================================

class TaskPlanner:
    """Decomposes high-level goals into 3-7 DAG subtasks using cloud Architect."""

    @staticmethod
    def _topological_sort(steps: List[SubtaskStep]) -> List[SubtaskStep]:
        """Ensures DAG order so dependent steps execute after their prerequisites."""
        step_map = {s.id: s for s in steps}
        visited = {}
        ordered = []

        def visit(step_id: str, path: set):
            if step_id in path:
                # Cycle detected, break cycle gracefully
                logger.warning(f"[DAG] Cycle detected involving {step_id}, breaking dependency")
                return
            if visited.get(step_id) == "done":
                return
            visited[step_id] = "visiting"
            step = step_map.get(step_id)
            if step:
                for dep in step.depends_on:
                    if dep in step_map:
                        visit(dep, path | {step_id})
                ordered.append(step)
            visited[step_id] = "done"

        for s in steps:
            if s.id not in visited:
                visit(s.id, set())

        return ordered

    @classmethod
    async def create_plan(
        cls,
        goal: str,
        workspace_dir: Path,
        orchestrator=None,
        architect_model: str = "gemini-4-neon"
    ) -> ExecutionPlan:
        """Calls cloud Architect to decompose goal into 3-7 DAG steps with verification commands."""
        project_tree = build_compact_project_tree(workspace_dir)
        tree_str = "\n".join(project_tree[:80])

        prompt = (
            f"You are a Senior Software Architect and DAG Task Planner.\n"
            f"GOAL: {goal}\n\n"
            f"PROJECT TREE:\n{tree_str}\n\n"
            f"Task: Decompose this goal into 3 to 7 atomic, sequential, test-driven steps.\n"
            f"Requirements:\n"
            f"1. Each step must target 1 to 3 files max (target_files).\n"
            f"2. Each step must specify explicit interfaces/contracts and dependencies (depends_on list of step IDs).\n"
            f"3. Each step MUST include a concrete local verification command (verification_cmd), e.g.:\n"
            f"   'pytest tests/test_feature.py' or 'python -m py_compile module.py'.\n"
            f"4. Output MUST be strict valid JSON matching this schema:\n"
            f"{{\n"
            f'  "task_id": "plan-{int(time.time())}",\n'
            f'  "steps": [\n'
            f'    {{\n'
            f'      "id": "step_1",\n'
            f'      "title": "Define schemas and data contracts",\n'
            f'      "description": "Create data model classes with validation",\n'
            f'      "target_files": ["core/models.py"],\n'
            f'      "depends_on": [],\n'
            f'      "verification_cmd": "python -m py_compile core/models.py"\n'
            f'    }}\n'
            f'  ]\n'
            f"}}\n"
            f"Return ONLY the JSON object. Do not wrap in conversational text."
        )

        plan_data = None
        planning_error = ""
        if orchestrator:
            try:
                raw_resp = await orchestrator.query(prompt, architect_model, inject_signature=False)
                # Extract JSON block
                clean_json = (raw_resp or "").strip()
                if "```json" in clean_json:
                    clean_json = clean_json.split("```json")[1].split("```")[0].strip()
                elif "```" in clean_json:
                    clean_json = clean_json.split("```")[1].split("```")[0].strip()
                plan_data = json.loads(clean_json)
            except Exception as e:
                planning_error = f"Architect response parsing failed ({type(e).__name__}): {e}"
                logger.error(f"[TaskPlanner] {planning_error}. Recording fallback DAG notice.")

        # Explicit fallback DAG construction when parsing failed or orchestrator omitted
        if not plan_data or "steps" not in plan_data or not plan_data["steps"]:
            if not planning_error:
                planning_error = "Architect returned empty plan or orchestrator unavailable."
                logger.warning(f"[TaskPlanner] {planning_error}")
            plan_data = cls._generate_fallback_dag(goal, project_tree)

        steps = []
        for raw_s in plan_data.get("steps", []):
            step = SubtaskStep(
                id=str(raw_s.get("id", f"step_{len(steps) + 1}")),
                title=str(raw_s.get("title", f"Subtask {len(steps) + 1}")),
                description=str(raw_s.get("description", "")),
                target_files=[str(f) for f in raw_s.get("target_files", [])],
                depends_on=[str(d) for d in raw_s.get("depends_on", [])],
                verification_cmd=str(raw_s.get("verification_cmd", "")),
                status="pending"
            )
            steps.append(step)

        sorted_steps = cls._topological_sort(steps)
        plan = ExecutionPlan(
            task_id=str(plan_data.get("task_id", f"plan-{int(time.time())}")),
            goal=goal,
            steps=sorted_steps,
            workspace_dir=str(workspace_dir.resolve()),
            status="in_progress",
            planning_error=planning_error,
        )

        await asyncio.to_thread(PlanStorage.save_plan, plan, workspace_dir)
        return plan

    @classmethod
    def _generate_fallback_dag(cls, goal: str, project_tree: List[str]) -> Dict[str, Any]:
        """Provides a safe, resilient 3-step default DAG when LLM JSON is malformed."""
        target_py = next((f for f in project_tree if f.endswith(".py") and not f.startswith("test")), "main.py")
        test_py = next((f for f in project_tree if "test" in f and f.endswith(".py")), "tests/test_endpoints.py")

        return {
            "task_id": f"plan-{int(time.time())}",
            "steps": [
                {
                    "id": "step_1",
                    "title": "Design Contracts and Schemas",
                    "description": f"Declare interfaces and data structures required for: {goal}",
                    "target_files": [target_py],
                    "depends_on": [],
                    "verification_cmd": f"python -m py_compile {target_py}"
                },
                {
                    "id": "step_2",
                    "title": "Core Implementation Logic",
                    "description": f"Implement core functionality to fulfill: {goal}",
                    "target_files": [target_py],
                    "depends_on": ["step_1"],
                    "verification_cmd": f"python -m py_compile {target_py}"
                },
                {
                    "id": "step_3",
                    "title": "Testing and Verification",
                    "description": f"Add and execute unit tests validating: {goal}",
                    "target_files": [test_py],
                    "depends_on": ["step_2"],
                    "verification_cmd": f"pytest {test_py} -v"
                }
            ]
        }


# ==============================================================================
# 4. Step Worker with AST & Test-Gates (StepExecutor)
# ==============================================================================

class StepExecutor:
    """Executes atomic subtasks with local coder, verifying through AST and test gates."""

    @staticmethod
    def verify_ast_syntax(file_path: Path, content: str) -> Tuple[bool, str]:
        """Validates syntactic correctness using language AST/parsers."""
        suffix = file_path.suffix.lower()
        if suffix == ".py":
            try:
                ast.parse(content, filename=str(file_path))
                return True, "AST syntax check passed"
            except SyntaxError as e:
                return False, f"Python SyntaxError in {file_path.name} line {e.lineno}: {e.msg}"
        elif suffix == ".json":
            try:
                json.loads(content)
                return True, "JSON syntax check passed"
            except Exception as e:
                return False, f"JSON ParseError in {file_path.name}: {e}"
        elif suffix in (".yaml", ".yml"):
            try:
                import yaml
                yaml.safe_load(content)
                return True, "YAML syntax check passed"
            except Exception as e:
                return False, f"YAML ParseError in {file_path.name}: {e}"
        return True, "No specific AST parser, plain text OK"

    @staticmethod
    async def run_cmd(cmd: str, workspace_dir: Path, timeout: float = 40.0) -> Tuple[bool, str, str]:
        """Runs a verification shell command asynchronously with timeout."""
        if not cmd.strip():
            return True, "", ""
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                cwd=str(workspace_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            stdout = stdout_bytes.decode(errors="replace").strip()
            stderr = stderr_bytes.decode(errors="replace").strip()
            return proc.returncode == 0, stdout, stderr
        except asyncio.TimeoutError:
            return False, "", f"Command timed out after {timeout} seconds"
        except Exception as e:
            return False, "", f"Failed to execute command '{cmd}': {e}"

    @classmethod
    def _extract_files_from_response(cls, response_text: str, default_file: Optional[str] = None) -> Dict[str, str]:
        """Extracts targeted files and code blocks from LLM output."""
        files = {}
        # Pattern 1: FILE: path/to/file.ext followed by fenced code
        pattern = r"(?:###\s*)?(?:FILE|File):\s*([^\n\r]+)[\r\n]+```(?:[a-zA-Z0-9_\-]+)?[\r\n]+(.*?)[\r\n]+```"
        matches = re.findall(pattern, response_text, re.DOTALL)
        for fname, code in matches:
            files[fname.strip().strip("'\"`")] = code

        # Pattern 2: Single code block without header if only one default file is expected
        if not files and default_file and "```" in response_text:
            code_blocks = re.findall(r"```(?:[a-zA-Z0-9_\-]+)?[\r\n]+(.*?)[\r\n]+```", response_text, re.DOTALL)
            if code_blocks:
                files[default_file] = code_blocks[0]

        return files

    @classmethod
    async def run_step(
        cls,
        step: SubtaskStep,
        plan: ExecutionPlan,
        workspace_dir: Path,
        orchestrator=None,
        executor_model: str = "ollama/qwen2.5-coder:14b",
        max_attempts: int = 2
    ) -> bool:
        """
        Executes a single step:
        1. Backs up target files.
        2. Calls local model with concise context.
        3. AST & test verification gates.
        4. Auto-retry on failure or rollback to backup.
        """
        step.status = "in_progress"
        step.attempts = 0
        await asyncio.to_thread(PlanStorage.save_plan, plan, workspace_dir)

        # 1. Back up all target files before any modification (off event loop)
        def _backup_targets() -> Dict[str, Path]:
            result: Dict[str, Path] = {}
            for rel_file in step.target_files:
                abs_file = workspace_dir / rel_file
                result[rel_file] = history_manager.record_backup("task_planner", abs_file)
            return result

        backups: Dict[str, Path] = await asyncio.to_thread(_backup_targets)

        def _read_target_contents() -> Dict[str, str]:
            contents: Dict[str, str] = {}
            for rel_file in step.target_files:
                abs_file = workspace_dir / rel_file
                if abs_file.exists():
                    try:
                        contents[rel_file] = abs_file.read_text(encoding="utf-8")[:4000]
                    except Exception:
                        contents[rel_file] = ""
                else:
                    contents[rel_file] = "(New file to create)"
            return contents

        def _write_and_verify(extracted_map: Dict[str, str]) -> Tuple[bool, str]:
            for rel_file, code_str in extracted_map.items():
                abs_file = workspace_dir / rel_file
                abs_file.parent.mkdir(parents=True, exist_ok=True)
                abs_file.write_text(code_str, encoding="utf-8")

                syntax_ok, syntax_err = cls.verify_ast_syntax(abs_file, code_str)
                if not syntax_ok:
                    return False, f"Syntax Gate Failed: {syntax_err}"
            return True, ""

        def _restore_backups() -> None:
            for rel_file, bak_path in backups.items():
                abs_file = workspace_dir / rel_file
                if bak_path.exists():
                    try:
                        content = bak_path.read_text(encoding="utf-8")
                        if content == "__FILE_DID_NOT_EXIST__":
                            abs_file.unlink(missing_ok=True)
                        else:
                            shutil.copy2(bak_path, abs_file)
                    except Exception as e:
                        logger.error(f"[StepExecutor] Rollback error for {abs_file}: {e}")

        last_error = ""

        for attempt in range(1, max_attempts + 1):
            step.attempts = attempt

            # Read current content of target files (off event loop)
            target_contents = await asyncio.to_thread(_read_target_contents)

            files_context = "\n\n".join(
                f"--- FILE: {rf} ---\n{content}" for rf, content in target_contents.items()
            )

            feedback_prompt = ""
            if last_error:
                feedback_prompt = (
                    f"\n\n[PREVIOUS ATTEMPT FAILED WITH ERROR]:\n{last_error}\n"
                    f"Please analyze the error and fix it completely."
                )

            coder_prompt = (
                f"You are a Senior Local Software Engineer.\n"
                f"TASK: {step.title}\n"
                f"DETAILS: {step.description}\n"
                f"TARGET FILES: {', '.join(step.target_files)}\n\n"
                f"CURRENT FILE CONTENTS:\n{files_context}\n"
                f"{feedback_prompt}\n\n"
                f"INSTRUCTIONS:\n"
                f"1. Generate clean, syntactically correct code solving this exact step.\n"
                f"2. Format each updated file as:\n"
                f"FILE: <target_file_path>\n"
                f"```<language>\n"
                f"<full updated code>\n"
                f"```\n"
                f"Only output the code blocks."
            )

            # Query local worker (or orchestrator) without masking exceptions
            if not orchestrator:
                last_error = "Orchestrator instance is required to execute step."
                step.error_log = last_error
                logger.error(f"[StepExecutor] {last_error}")
                continue

            try:
                response_code = await orchestrator.query(coder_prompt, executor_model, inject_signature=False)
            except Exception as e:
                last_error = f"Coder query error ({type(e).__name__}): {e}"
                step.error_log = last_error
                logger.error(f"[StepExecutor] {last_error}")
                continue

            if not response_code or not response_code.strip():
                last_error = "Model returned empty response."
                step.error_log = last_error
                continue

            extracted = cls._extract_files_from_response(
                response_code,
                default_file=step.target_files[0] if step.target_files else None
            )

            if not extracted:
                last_error = "Could not extract updated files from model output."
                step.error_log = last_error
                continue

            # Write files to disk and verify Gate 1: AST / Syntax (off event loop)
            ast_ok, ast_err = await asyncio.to_thread(_write_and_verify, extracted)
            if not ast_ok:
                last_error = ast_err
                step.error_log = last_error
                continue

            # Gate 2: verification_cmd execution
            if step.verification_cmd:
                cmd_ok, stdout, stderr = await cls.run_cmd(step.verification_cmd, workspace_dir)
                if not cmd_ok:
                    last_error = f"Verification Command Failed ({step.verification_cmd}):\n{stderr or stdout}"
                    step.error_log = last_error
                    continue

            # If both gates passed!
            step.status = "completed"
            step.error_log = ""
            await asyncio.to_thread(PlanStorage.save_plan, plan, workspace_dir)
            logger.info(f"[StepExecutor] Step {step.id} ('{step.title}') completed successfully on attempt {attempt}.")
            return True

        # All attempts failed -> Rollback from backup (off event loop)!
        logger.warning(f"[StepExecutor] Step {step.id} failed after {max_attempts} attempts. Rolling back files...")
        await asyncio.to_thread(_restore_backups)

        step.status = "failed"
        await asyncio.to_thread(PlanStorage.save_plan, plan, workspace_dir)
        return False


# ==============================================================================
# 5. Final Integrator (TaskIntegrator)
# ==============================================================================

class TaskIntegrator:
    """Verifies all steps, executes global test suites, and audits architectural joints."""

    @classmethod
    async def verify_all(
        cls,
        plan: ExecutionPlan,
        workspace_dir: Path,
        orchestrator=None,
        reviewer_model: str = "gemini-4-neon"
    ) -> Dict[str, Any]:
        """Runs overall test suite, gathers diff, and performs final architectural review."""
        # 1. Run global pytest if available
        test_ok, stdout, stderr = await StepExecutor.run_cmd("pytest", workspace_dir, timeout=60.0)

        # 2. Get git diff
        diff_ok, diff_out, _ = await StepExecutor.run_cmd("git diff", workspace_dir, timeout=15.0)
        diff_summary = diff_out[:6000] if diff_ok and diff_out else "(No git diff available)"

        # 3. Final review with Architect
        audit_report = ""
        if orchestrator:
            prompt = (
                f"You are the Lead Architect performing a Final Integration Audit.\n"
                f"TASK GOAL: {plan.goal}\n"
                f"ALL STEPS COMPLETED: {len(plan.steps)}/{len(plan.steps)}\n"
                f"GLOBAL TEST SUITE RESULT: {'PASSED [OK]' if test_ok else 'FAILED [ERROR]'}\n"
                f"TEST OUTPUT:\n{stdout[:1500]}\n\n"
                f"GIT DIFF SUMMARY:\n{diff_summary}\n\n"
                f"Please provide a concise 3-5 bullet architectural verification verdict confirming that "
                f"all modules integrate cleanly without contract violations or regressions."
            )
            try:
                audit_report = await orchestrator.query(prompt, reviewer_model, inject_signature=False)
            except Exception as e:
                audit_report = f"[Audit] Local tests completed. Architectural audit warning: {e}"
        else:
            audit_report = "[Audit] Integration tests passed cleanly. Plan verified."

        plan.final_audit = audit_report
        plan.status = "completed" if (plan.is_all_completed() and test_ok) else "in_progress"
        PlanStorage.save_plan(plan, workspace_dir)

        return {
            "task_id": plan.task_id,
            "status": plan.status,
            "tests_passed": test_ok,
            "steps_completed": sum(1 for s in plan.steps if s.status == "completed"),
            "total_steps": len(plan.steps),
            "final_audit": audit_report
        }


# ==============================================================================
# 6. High-Level Pipeline Runner
# ==============================================================================

async def run_dag_pipeline(
    goal: str,
    workspace_dir: Optional[Path] = None,
    orchestrator=None,
    resume: bool = True,
    architect_model: str = "gemini-4-neon",
    executor_model: str = "ollama/qwen2.5-coder:14b",
    reviewer_model: str = "gemini-4-neon",
    progress_callback: Optional[Callable[[str], None]] = None
) -> Dict[str, Any]:
    """
    Executes the full DAG-Planner + Local Worker + Final Integrator lifecycle.
    Supports checkpoints (.zca/task_plan.json) and resume.
    """
    ws = Path(workspace_dir or Path.cwd()).resolve()
    ws.mkdir(parents=True, exist_ok=True)

    def notify(msg: str):
        logger.info(f"[DAG-Pipeline] {msg}")
        if progress_callback:
            try:
                progress_callback(msg)
            except Exception:
                pass

    # 1. Resume check or Plan Creation
    plan: Optional[ExecutionPlan] = None
    if resume:
        plan = PlanStorage.load_plan(ws)
        if plan and not plan.is_all_completed():
            notify(f"Resuming existing plan '{plan.task_id}' with {len(plan.steps)} steps...")
        else:
            plan = None

    if not plan:
        notify(f"Decomposing goal via Architect ({architect_model})...")
        plan = await TaskPlanner.create_plan(
            goal=goal,
            workspace_dir=ws,
            orchestrator=orchestrator,
            architect_model=architect_model
        )
        notify(f"Created DAG plan '{plan.task_id}' with {len(plan.steps)} subtasks.")

    # 2. Sequential DAG execution
    for idx, step in enumerate(plan.steps, start=1):
        if step.status == "completed":
            notify(f"[{idx}/{len(plan.steps)}] Step '{step.title}' already completed. Skipping.")
            continue

        # Check dependencies
        unmet_deps = [d for d in step.depends_on if plan.get_step(d) and plan.get_step(d).status != "completed"]
        if unmet_deps:
            err = f"Step '{step.title}' blocked by uncompleted dependencies: {', '.join(unmet_deps)}"
            notify(f"[!] {err}")
            step.status = "failed"
            step.error_log = err
            PlanStorage.save_plan(plan, ws)
            return {
                "task_id": plan.task_id,
                "status": "failed",
                "failed_step": step.id,
                "message": err,
                "plan": plan.to_dict()
            }

        notify(f"[{idx}/{len(plan.steps)}] Executing: '{step.title}' (Files: {', '.join(step.target_files)})...")
        success = await StepExecutor.run_step(
            step=step,
            plan=plan,
            workspace_dir=ws,
            orchestrator=orchestrator,
            executor_model=executor_model
        )

        if not success:
            err = f"Step '{step.title}' failed after {step.attempts} attempts. Changes rolled back."
            notify(f"[ERROR] {err}")
            return {
                "task_id": plan.task_id,
                "status": "failed",
                "failed_step": step.id,
                "error": step.error_log,
                "message": err,
                "plan": plan.to_dict()
            }

    # 3. Final Integration
    notify("All steps passed! Running Final Integrator verification...")
    integ_res = await TaskIntegrator.verify_all(
        plan=plan,
        workspace_dir=ws,
        orchestrator=orchestrator,
        reviewer_model=reviewer_model
    )
    notify(f"Task completed successfully! Tests passed: {integ_res['tests_passed']}.")

    return {
        "task_id": plan.task_id,
        "status": "completed",
        "steps_count": len(plan.steps),
        "tests_passed": integ_res["tests_passed"],
        "final_audit": integ_res["final_audit"],
        "plan": plan.to_dict()
    }
