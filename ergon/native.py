"""The workspace-owned web application and named operation contract."""
import re

from jsonschema.validators import validator_for
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable


WEB_ENTRY = "site/index.html"
TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
HOST_TOOLS = frozenset("""
search fetch present workspace_create workspace_open workspace_exit workspace_rename
workspace_delete workspace_versions workspace_preview call_preview browser_preview workspace_publish workspace_rollback
read write edit shell list_inputs read_skill edit_skill observe_ui screenshot move_pointer
highlight_element click_element fill_element compact agent
""".split())


def operation_prefix(name):
    return f"tools/{name}/"


def portable_operations(files):
    return sorted(parts[1] for path in files if len(parts := path.split("/")) == 3
                  and parts[0] == "tools" and parts[2] == "app.py")


def operation_source(files, name):
    prefix = operation_prefix(name)
    if prefix + "app.py" not in files:
        return "", files
    return prefix, {path[len(prefix):]: value for path, value in files.items() if path.startswith(prefix)}


def registry(value):
    if not isinstance(value, dict):
        raise ValueError("TOOLS must declare an object of named operations.")
    for name, operation in value.items():
        if not isinstance(name, str) or not TOOL_NAME.fullmatch(name) or name in HOST_TOOLS:
            raise ValueError(f"Invalid or reserved operation name: {name}")
        if not isinstance(operation, dict) or operation.keys() != {"description", "input_schema", "effect"}:
            raise ValueError(f"{name} needs a description, input_schema, effect, and a callable handler.")
        if not isinstance(operation["description"], str) or not operation["description"].strip():
            raise ValueError(f"Missing description for {name}.")
        if operation["effect"] not in ("read", "write"):
            raise ValueError(f"{name} must declare a read or write effect.")
        schema = operation["input_schema"]
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError(f"{name} needs an object input schema.")
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list) or any(
                not isinstance(key, str) or key not in properties for key in required):
            raise ValueError(f"Invalid input schema for {name}.")
        try:
            validator_for(schema).check_schema(schema)
        except SchemaError as exc:
            raise ValueError(f"Invalid input schema for {name}: {exc.message}") from exc
    return value


def validate_input(name, schema, arguments):
    try:
        validator_for(schema)(schema, registry=Registry()).validate(arguments)
    except ValidationError as exc:
        field = ".".join(map(str, exc.absolute_path))
        raise ValueError(f"{name}{'.' + field if field else ''}: {exc.message}") from exc
    except Unresolvable as exc:
        raise ValueError(f"{name} has an unresolved input schema reference.") from exc


def result(value, effect):
    if not isinstance(value, dict) or "result" not in value or value.keys() - {"result", "state"}:
        raise ValueError("Return result and optional state from the handler. Write downloadable files to /out so Ergon can return their references.")
    if effect == "read" and "state" in value:
        raise ValueError("A read operation cannot submit a state change.")
    return value
