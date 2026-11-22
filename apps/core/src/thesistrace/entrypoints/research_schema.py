"""Describe REST transport shapes using the same definitions offered to MCP clients."""

from fastapi import FastAPI

from thesistrace.research_contract import owner_rest_contracts, standalone_schema, tool_schema


def _component_refs(value):
    if isinstance(value, list):
        return [_component_refs(item) for item in value]
    if isinstance(value, dict):
        return {
            key: (item.replace("#/$defs/", "#/components/schemas/ResearchAPI_")
                  if key == "$ref" else _component_refs(item))
            for key, item in value.items() if key != "$defs"
        }
    return value


def install_public_research_schemas(app: FastAPI) -> None:
    original = app.openapi

    def openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        document = original()
        components = document["components"]["schemas"]
        for tool, path, method, status in (
            ("submit_research_batch", "/api/research-batches", "post", "202"),
            ("get_research_batch", "/api/research-batches/{id}", "get", "200"),
            ("list_research_batches", "/api/research-batches", "get", "200"),
            ("cancel_research_batch", "/api/research-batches/{id}/cancel", "post", "200"),
            ("refresh_forward_test", "/api/forward-tests/{id}/refresh", "post", "200"),
            ("start_forward_test", "/api/forward-tests", "post", "201"),
            ("get_forward_test", "/api/forward-tests/{id}", "get", "200"),
            ("list_forward_tests", "/api/forward-tests", "get", "200"),
            ("list_research_folders", "/api/research-folders", "get", "200"),
            ("list_experiments", "/api/experiments", "get", "200"),
            ("run_experiment", "/api/experiments", "post", "202"),
            ("read_evidence", "/api/evidence/{ref}", "get", "200"),
            ("read_result", "/api/results/{ref}", "get", "200"),
            ("read_result", "/api/results/{ref}/tables/{table}", "get", "200"),
            ("get_experiment", "/api/experiments/{id}", "get", "200"),
            ("validate_plan", "/api/research-plans/validate", "post", "200"),
            ("lookup_catalog", "/api/catalog/entries", "get", "200"),
            ("cancel_experiment", "/api/experiments/{id}/cancel", "post", "200"),
        ):
            operation = document["paths"][path][method]
            result = tool_schema(tool, "outputSchema")
            arguments = tool_schema(tool, "inputSchema")
            for source in (result, arguments):
                for name, definition in source["$defs"].items():
                    components[f"ResearchAPI_{name}"] = _component_refs(definition)
            *successes, failure = result["oneOf"]
            success = successes[0] if len(successes) == 1 else {"oneOf": successes}
            for code, response in operation["responses"].items():
                if code == status or int(code) >= 400:
                    response["content"]["application/json"]["schema"] = _component_refs(
                        success if code == status else failure
                    )
            if tool in {
                "validate_plan",
                "run_experiment",
                "submit_research_batch",
                "start_forward_test",
            }:
                operation["requestBody"]["content"]["application/json"]["schema"] = _component_refs(
                    arguments
                )
            if tool in {"list_experiments", "list_research_batches", "list_forward_tests"}:
                key = arguments["$ref"].rsplit("/", 1)[-1]
                fields = arguments["$defs"][key]["properties"]
                for param in operation["parameters"]:
                    field = param["name"]
                    schema = _component_refs(fields[field])
                    if field in {"filters", "metric", "order_by"}:
                        param.pop("schema", None)
                        param["content"] = {"application/json": {"schema": schema}}
                    else:
                        param["schema"] = schema
            if tool == "refresh_forward_test":
                body = _component_refs(arguments["$defs"][arguments["$ref"].rsplit("/", 1)[-1]])
                body["properties"].pop("id")
                body["required"].remove("id")
                operation["requestBody"]["content"]["application/json"]["schema"] = body
            if tool == "lookup_catalog":
                fields = arguments["$defs"]["LookupCatalogInput"]["properties"]
                for parameter in operation["parameters"]:
                    parameter["schema"] = _component_refs(fields[parameter["name"]])
                operation["description"] = (
                    "Search by q or expand exact ids. Supply at most one of q and ids. "
                    "Repeat query parameters for multiple ids or kinds."
                )
        for declaration in owner_rest_contracts().values():
            method, path = declaration["rest"].split()
            if path not in document["paths"] or method.lower() not in document["paths"][path]:
                continue
            operation = document["paths"][path][method.lower()]
            success = str(declaration["rest_success"])
            for key in ("inputSchema", "outputSchema", "errorSchema"):
                if key not in declaration:
                    continue
                schema = standalone_schema(declaration[key])
                for name, definition in schema.pop("$defs").items():
                    components[f"ResearchAPI_{name}"] = _component_refs(definition)
                if key == "inputSchema" and method != "DELETE":
                    for parameter in declaration.get("path_args", {}):
                        schema["properties"].pop(parameter)
                        schema["required"].remove(parameter)
                    operation["requestBody"]["content"]["application/json"]["schema"] = (
                        _component_refs(schema)
                    )
                if key == "outputSchema":
                    operation["responses"][success]["content"]["application/json"]["schema"] = (
                        _component_refs(schema)
                    )
                if key == "errorSchema":
                    for code in ("403", "404", "409", "422", "503"):
                        operation["responses"][code] = {
                            "description": "Research operation refused",
                            "content": {"application/json": {"schema": _component_refs(schema)}},
                        }
        return document

    app.openapi = openapi
