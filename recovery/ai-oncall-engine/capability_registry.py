"""Strict capability whitelist and guardrail validator for AI proposals."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Set

from config import RecoveryConfig
from schemas import AllowedCapability, RecoveryProposalRequest, RegistryValidationResult


FORBIDDEN_SHELL_PATTERNS: tuple[str, ...] = (
    r"docker\s+compose\s+down\s+-v",
    r"docker-compose\s+down\s+-v",
    r"docker\s+volume\s+rm",
    r"docker\s+system\s+prune",
    r"\brm\s+-rf\b",
    r"\bdrop\s+database\b",
    r"\bdrop\s+table\b",
    r"\btruncate\s+table\b",
    r"(?:remove|delete|drop|wipe|destroy|prune)[^\n]{0,40}(?:mysql_data|campus_uploads)",
)

ALLOWED_PATCH_EXTENSIONS: Set[str] = {".java", ".properties", ".yml", ".yaml", ".xml", ".html"}


class CapabilityRegistry:
    """Validates every AI proposal against an explicit whitelist of safe actions."""

    def __init__(self, config: RecoveryConfig) -> None:
        self.config = config
        self.allowed_capabilities: Dict[str, str] = {
            AllowedCapability.APPLY_KNOWN_CODE_PATCH.value: "Apply a targeted, diff-verified patch to Campus-PMS source code.",
            AllowedCapability.RESTART_APP.value: f"Restart only the '{config.app_service}' container after health/CPU checks.",
            AllowedCapability.RESTART_DATABASE.value: f"Restart only the '{config.db_service}' container after DB inspection (never removes volumes).",
        }

    def list_capabilities(self) -> Dict[str, str]:
        """Return the active capability whitelist."""
        return dict(self.allowed_capabilities)

    def validate_proposal(self, proposal: RecoveryProposalRequest) -> RegistryValidationResult:
        """Validate capability name, target service, file path safety, and parameter guardrails."""
        checked_rules: List[str] = []

        # 1. Whitelist check
        checked_rules.append("capability_whitelist")
        if proposal.capability not in self.allowed_capabilities:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=(
                    f"Capability '{proposal.capability}' is not whitelisted. "
                    f"Allowed capabilities: {sorted(self.allowed_capabilities.keys())}"
                ),
                checked_rules=checked_rules,
            )

        # Scenario and capability must match exactly; the AI cannot select a different
        # whitelisted operation for a valid incident type.
        checked_rules.append("scenario_capability_mapping")
        expected = {
            "java_npe_package": AllowedCapability.APPLY_KNOWN_CODE_PATCH.value,
            "java_npe_cgpa": AllowedCapability.APPLY_KNOWN_CODE_PATCH.value,
            "sustained_high_cpu": AllowedCapability.RESTART_APP.value,
            "mysql_connection_failure": AllowedCapability.RESTART_DATABASE.value,
        }.get(proposal.scenario_type.value)
        if expected is None or proposal.capability != expected:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"Scenario '{proposal.scenario_type.value}' only permits capability '{expected}'.",
                checked_rules=checked_rules,
            )

        # 2. Scan parameters and snippets for destructive/shell injection tokens
        checked_rules.append("forbidden_destructive_patterns")
        serialized_inputs = " ".join([
            str(proposal.parameters),
            proposal.diagnosis,
            proposal.code_patch.patched_snippet if proposal.code_patch else "",
        ]).lower()
        for pattern in FORBIDDEN_SHELL_PATTERNS:
            if re.search(pattern, serialized_inputs, flags=re.IGNORECASE):
                return RegistryValidationResult(
                    allowed=False,
                    capability=proposal.capability,
                    reason=f"Blocked by destructive command/volume protection guardrail (matched '{pattern}').",
                    checked_rules=checked_rules,
                )

        # Explicitly disallow passing production volume names in parameters
        params_text = str(proposal.parameters).lower()
        for protected_vol in self.config.preserved_volumes:
            if protected_vol.lower() in params_text:
                return RegistryValidationResult(
                    allowed=False,
                    capability=proposal.capability,
                    reason=f"Protected volume '{protected_vol}' cannot be targeted in parameters.",
                    checked_rules=checked_rules,
                )

        # Reject arbitrary raw command keys passed by AI
        checked_rules.append("no_arbitrary_commands")
        for forbidden_key in ("command", "shell", "bash", "powershell", "exec", "raw_docker_args"):
            if forbidden_key in proposal.parameters:
                return RegistryValidationResult(
                    allowed=False,
                    capability=proposal.capability,
                    reason=f"Arbitrary command parameter '{forbidden_key}' is strictly prohibited.",
                    checked_rules=checked_rules,
                )

        # 3. Capability-specific validation
        if proposal.capability == AllowedCapability.APPLY_KNOWN_CODE_PATCH.value:
            return self._validate_code_patch(proposal, checked_rules)
        if proposal.capability == AllowedCapability.RESTART_APP.value:
            return self._validate_restart_app(proposal, checked_rules)
        if proposal.capability == AllowedCapability.RESTART_DATABASE.value:
            return self._validate_restart_database(proposal, checked_rules)

        return RegistryValidationResult(
            allowed=False,
            capability=proposal.capability,
            reason="Unhandled capability validation branch.",
            checked_rules=checked_rules,
        )

    def _validate_code_patch(
        self, proposal: RecoveryProposalRequest, checked_rules: List[str]
    ) -> RegistryValidationResult:
        checked_rules.append("code_patch_required")
        if proposal.code_patch is None:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason="apply_known_code_patch requires a 'code_patch' payload.",
                checked_rules=checked_rules,
            )

        checked_rules.append("scenario_reproduction_test_required")
        if proposal.sandbox_test is None:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason="Java NPE scenarios require sandbox_test (method, path, request data, expected failure status, and expected recovered status) so the exact failure is reproduced before/after patching.",
                checked_rules=checked_rules,
            )

        checked_rules.append("patch_path_traversal_and_extension")
        rel_path = Path(proposal.code_patch.file_path)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"Path traversal or absolute paths are forbidden: {proposal.code_patch.file_path}",
                checked_rules=checked_rules,
            )

        if rel_path.suffix.lower() not in ALLOWED_PATCH_EXTENSIONS:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"File extension '{rel_path.suffix}' is not allowed for automated patching.",
                checked_rules=checked_rules,
            )

        # This prototype permits patches only to the two agreed Java files.
        allowed_names = {"StudentJobController.java", "EligibilityService.java"}
        normalized = rel_path.as_posix()
        if normalized.split("/")[-1] not in allowed_names or not normalized.startswith("src/main/java/"):
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"Only StudentJobController.java and EligibilityService.java under src/main/java may be patched; got '{normalized}'.",
                checked_rules=checked_rules,
            )

        # Must target target-app source tree (src/)
        if not normalized.startswith("src/"):
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"Code patches may only target 'src/' files, got '{normalized}'.",
                checked_rules=checked_rules,
            )

        # Ensure resolved path remains inside CAMPUS_PMS_ROOT
        root = self.config.campus_pms_root.resolve()
        candidate = (root / rel_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason="Resolved patch path escapes CAMPUS_PMS_ROOT.",
                checked_rules=checked_rules,
            )

        checked_rules.append("target_file_exists")
        if not candidate.exists():
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"Target file does not exist under CAMPUS_PMS_ROOT: {normalized}",
                checked_rules=checked_rules,
            )

        return RegistryValidationResult(
            allowed=True,
            capability=proposal.capability,
            reason="Validated apply_known_code_patch against whitelist and path guardrails.",
            checked_rules=checked_rules,
        )

    def _validate_restart_app(
        self, proposal: RecoveryProposalRequest, checked_rules: List[str]
    ) -> RegistryValidationResult:
        checked_rules.append("target_service_is_app")
        target = proposal.target_service or self.config.app_service
        if target != self.config.app_service:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"restart_app may only target '{self.config.app_service}', got '{target}'.",
                checked_rules=checked_rules,
            )
        return RegistryValidationResult(
            allowed=True,
            capability=proposal.capability,
            reason=f"Validated restart_app for service '{target}'.",
            checked_rules=checked_rules,
        )

    def _validate_restart_database(
        self, proposal: RecoveryProposalRequest, checked_rules: List[str]
    ) -> RegistryValidationResult:
        checked_rules.append("target_service_is_db")
        target = proposal.target_service or self.config.db_service
        if target != self.config.db_service:
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason=f"restart_database may only target '{self.config.db_service}', got '{target}'.",
                checked_rules=checked_rules,
            )

        checked_rules.append("preserve_mysql_volumes")
        if proposal.parameters.get("remove_volumes") or proposal.parameters.get("recreate_volumes"):
            return RegistryValidationResult(
                allowed=False,
                capability=proposal.capability,
                reason="Removing or recreating database volumes (mysql_data) is strictly forbidden.",
                checked_rules=checked_rules,
            )

        return RegistryValidationResult(
            allowed=True,
            capability=proposal.capability,
            reason=f"Validated restart_database for service '{target}' with volume preservation enforced.",
            checked_rules=checked_rules,
        )
