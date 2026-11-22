
from fastapi import FastAPI

from thesistrace.alpha_language import (
    FormulaDiagnostics,
    FormulaSource,
    alpha_language,
)


def install_alpha_http(app: FastAPI) -> None:
    @app.post("/api/alpha/diagnostics", response_model=FormulaDiagnostics)
    def diagnose_alpha_formula(formula: FormulaSource) -> FormulaDiagnostics:
        return alpha_language.diagnose(formula.source, context=formula.context)
