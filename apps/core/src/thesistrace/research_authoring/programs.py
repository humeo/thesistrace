"""Public authoring names and the existing daily strategy implementations they select."""

from collections.abc import Mapping

from jsonschema import Draft202012Validator
from pydantic import ValidationError

from thesistrace.research_kernel.direct_strategy import PythonProgram
from thesistrace.research_kernel.strategy_program_runtime import (
    StrategyProgramError,
    get_strategy_runtime,
    strategy_validation_scope,
)

RUNTIME_REF = "python.daily.v5"
POLICY_PATH = "/plan/task/strategy/policy"
MODULES = {
    "universe.all.v1": (
        "universe_selection",
        "dataset_universe/v1",
        "Use the published members of the selected universe.",
        {},
    ),
    "alpha.named.v1": (
        "alpha",
        "alpha_formula/v1",
        "Use the declared signal by name.",
        {
            "signal": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$", "maxLength": 64},
        },
    ),
    "portfolio.top_k.v1": (
        "portfolio_construction",
        "periodic_top_n/v1",
        "Select the highest k scores and assign equal target weights.",
        {
            "k": {"type": "integer", "minimum": 1, "maximum": 100},
        },
    ),
    "risk.pass.v1": ("risk_management", "no_risk/v1", "Pass through the proposed targets.", {}),
}


def parameter_schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


class ProgramInputError(ValueError):
    def __init__(self, code, path, message):
        self.code = code
        self.path = path
        super().__init__(message)


def _program(value, path, module):
    if "runtime_ref" in value and value["runtime_ref"] != RUNTIME_REF:
        raise ProgramInputError("UNKNOWN_RUNTIME", path + "/runtime_ref", "Unknown Python runtime")
    if "source" not in value:
        return None
    try:
        program = PythonProgram(source=value["source"])
        entries = get_strategy_runtime().validate(program.source)
        if module and not entries["decide"]:
            raise ProgramInputError(
                "INVALID_PROGRAM",
                path + "/source",
                "Framework modules require a decide entry point.",
            )
    except (StrategyProgramError, ValidationError) as error:
        raise ProgramInputError("INVALID_PROGRAM", path + "/source", str(error)[:1900]) from error
    return program.model_dump(mode="json")


def compile_program_policy(policy, resolved, *, draft=False, frozen_rules=None):
    kind = policy.get("kind")
    if draft and kind is None:
        if "program" in policy:
            kind = "direct_python"
        elif "modules" in policy or "signals" in policy:
            kind = "framework"
    if kind not in {"direct_python", "framework"}:
        return None
    result = {"universe": policy.get("universe_ref")}
    if kind == "direct_python":
        with strategy_validation_scope():
            result.update(
                strategy_mode="direct",
                program=_program(policy.get("program", {}), POLICY_PATH + "/program", False),
            )
        return result
    result.update(strategy_mode="framework", modules={})
    modules = policy.get("modules", {})
    with strategy_validation_scope(
        enabled=any("program" in m for m in modules.values())
    ):
        for slot, module in modules.items():
            path = POLICY_PATH + "/modules/" + slot
            if module.get("kind") == "python" or "program" in module:
                result["modules"][slot] = {
                    "kind": "python",
                    "program": _program(module.get("program", {}), path + "/program", True),
                }
                continue
            if "module_ref" not in module:
                continue
            identity = module["module_ref"]
            binding = (frozen_rules or {}).get(identity)
            if binding is not None:
                if binding["slot"] != slot or module.get("params"):
                    raise ProgramInputError("INVALID_MODULE", path, "Frozen module terms differ")
                result["modules"][slot] = binding["implementation"]
                result.update(binding["settings"])
                continue
            recipe = MODULES.get(identity)
            if recipe is None or recipe[0] != slot:
                raise ProgramInputError(
                    "INVALID_MODULE",
                    path + "/module_ref",
                    "Module is unavailable for this framework step.",
                )
            _, implementation, _, properties = recipe
            params = module.get("params", {})
            schema = parameter_schema(properties)
            if draft:
                schema.pop("required")
            error = next(
                Draft202012Validator(schema).iter_errors(params), None
            )
            if error is not None:
                field = "".join("/" + str(part) for part in error.absolute_path)
                raise ProgramInputError(
                    "INVALID_PARAMETERS", path + "/params" + field, error.message[:1900]
                )
            result["modules"][slot] = implementation
            if slot == "alpha" and "signal" in params:
                if draft and "signals" not in policy:
                    continue
                signal = resolved.get(params["signal"])
                if not isinstance(signal, Mapping):
                    raise ProgramInputError(
                        "UNKNOWN_SIGNAL",
                        path + "/params/signal",
                        "This signal name is not declared.",
                    )
                definition = signal["definition"]
                if (definition.get("universe_ref") and result["universe"]
                        and definition["universe_ref"] != result["universe"]):
                    raise ProgramInputError(
                        "INVALID_PLAN",
                        path + "/params/signal",
                        "The named score requires its declared universe.",
                    )
                if not draft:
                    result.update(formula=definition["expression"],
                                  neutralization=definition["neutralization"])
            if slot == "portfolio_construction" and "k" in params:
                result.update(holdings_count=params["k"], selection_every_sessions=1)
    return result
