"""Bridge between semantic browser elements and the assistant's teaching tools."""
import time
from threading import Condition
from uuid import uuid4

VIEW_TTL = 180


def point(value):
    return (isinstance(value, dict) and set(value) == {"x", "y"}
            and all(type(n) in (int, float) and 0 <= n <= 100 for n in value.values()))


def annotations(value):
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("Invalid interface annotation.")
    for item in value:
        if not isinstance(item, dict) or not {"element", "label", "comment"} <= item.keys() <= {
            "element", "label", "comment", "reference", "point",
        } or any(not isinstance(item[key], str) for key in ("element", "label", "comment")):
            raise ValueError("Invalid interface annotation.")
        if "point" in item and not point(item["point"]):
            raise ValueError("Use 0–100% relative coordinates for the annotation.")
    return value


class Browser:
    def __init__(self):
        self.condition = Condition()
        self.views = {}
        self.commands = {}
        self.replies = {}

    def update(self, tab, workspace, view, elements, surface="live"):
        if surface not in {"live","preview"}:
            raise ValueError("Choose live or preview.")
        if not isinstance(view, str) or not isinstance(elements, list) or len(elements) > 3000:
            raise ValueError("Invalid page snapshot.")
        if any(not isinstance(item, dict) or any(not isinstance(item.get(key), str)
               for key in ("id", "label", "role")) for item in elements):
            raise ValueError("Invalid page element.")
        with self.condition:
            cutoff = time.monotonic() - VIEW_TTL
            if len(self.views) > 8:
                self.views = {key: item for key, item in self.views.items() if item["seen"] > cutoff}
            self.views[tab] = {"workspace": workspace, "view": view, "elements": elements,
                               "surface":surface, "seen": time.monotonic()}
            return {}

    def connected_view(self, tab, workspace):
        with self.condition:
            current = self.views.get(tab)
            if current and current["workspace"] == workspace and current["seen"] > time.monotonic() - VIEW_TTL:
                return current
        return None

    def observe(self, tab, workspace, region="", offset=0, limit=40, surface="live"):
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Use a non-negative offset and a limit from 1 to 100.")
        current = self.connected_view(tab, workspace)
        if not current or current["surface"] != surface:
            raise ValueError(f"Open the {surface} workspace page in the connected browser first.")
        elements = current["elements"]
        if region:
            elements = [item for item in elements if region.casefold() in
                        (item["id"] + " " + item["label"] + " " + item.get("region", "")).casefold()]
        else:
            elements = sorted(elements, key=lambda item: not item.get("visible", True))
        result = elements[offset:offset + limit]
        return {"view": current["view"], "elements": result, "total": len(elements),
                "next_offset": offset + len(result) if offset + len(result) < len(elements) else None}

    def perform(self, tab, workspace, view, element, operation, text=None):
        with self.condition:
            current = self.connected_view(tab, workspace)
            if not current or current["view"] != view:
                raise ValueError("The page changed. Observe it again.")
            target = next((item for item in current["elements"] if item["id"] == element), None)
            if not target:
                raise ValueError("The element is no longer available. Observe the page again.")
            if operation == "click" and not target.get("teach"):
                raise ValueError("This element can be pointed out. Submit the change yourself or ask me to perform the operation.")
            if operation == "fill" and target.get("teach") != "input":
                raise ValueError("This element cannot be filled.")
            identifier = uuid4().hex
            self.commands[identifier] = (tab, {"id": identifier, "view": view, "element": element,
                                               "operation": operation, "text": text})
            delivered = self.condition.wait_for(lambda: identifier in self.replies, timeout=14)
            self.commands.pop(identifier, None)
            if not delivered:
                raise ValueError("The browser did not confirm the demonstration. Check the page and observe it again.")
            return self.replies.pop(identifier)

    def poll(self, tab):
        with self.condition:
            if tab in self.views:
                self.views[tab]["seen"] = time.monotonic()
            return [item for key, item in self.commands.values() if key == tab]

    def reply(self, tab, identifier, result):
        with self.condition:
            if identifier in self.commands and self.commands[identifier][0] == tab:
                self.replies[identifier] = result
                self.condition.notify_all()
        return {}
