import unittest

from benchmark.scheduling.check_plan import check


class ScheduleCheckTest(unittest.TestCase):
    def test_resource_availability_is_checked_at_the_assigned_time(self):
        equipment = {"M1": {"kind": "铣削", "status": "可用"}}
        routes = {identifier: {"id": identifier, "job": identifier, "capability": "铣削", "machine": "",
                               "duration_minutes": "60", "after": "", "due_minutes": "2520"}
                  for identifier in ("today", "before", "during", "after")}
        plan = {identifier: {"id": identifier, "machine": "M1", "start_minutes": str(start),
                             "end_minutes": str(start + 60)}
                for identifier, start in (("today", 540), ("before", 1970), ("during", 2030), ("after", 2210))}
        outage = {"M1-off": {"id": "M1-off", "machine": "M1", "start_minutes": "2030", "end_minutes": "2210"}}
        self.assertEqual(check(equipment, routes, plan, blackouts=outage)["errors"],
                         ["during overlaps an unavailable interval on M1"])

    def test_explicit_pending_operations_do_not_hide_missing_or_invalid_assignments(self):
        equipment = {"C1": {"kind": "车削", "status": "可用"}}
        routes = {
            key: {"id": key, "job": "J", "capability": "车削", "machine": "", "duration_minutes": "60",
                  "after": predecessor, "due_minutes": "1020"}
            for key, predecessor in (("A", ""), ("B", "A"), ("C", "B"))
        }
        routes["A"].update(machine="C1", start_minutes="480")
        plan = {"A": {"id": "A", "machine": "C1", "start_minutes": "480", "end_minutes": "540"}}
        pending = {"B": {"reason": "Waiting for a fixture"}, "C": {"reason": "Predecessor B is pending"}}
        result = check(equipment, routes, plan, pending=pending)
        self.assertEqual(result["pending"], 2)
        self.assertEqual(result["pending_orders"], ["J"])
        self.assertEqual(result["errors"], [])
        self.assertIn("Missing C", check(equipment, routes, plan, pending={"B": pending["B"]})["errors"])
        self.assertIn("Pending without a reason: B",
                      check(equipment, routes, plan, pending={**pending, "B": {}})["errors"])
        self.assertIn("Changed a committed assignment: A",
                      check(equipment, routes, {}, pending={**pending, "A": pending["B"]})["errors"])
        later = {"id": "C", "machine": "C1", "start_minutes": "600", "end_minutes": "660"}
        invalid = check(equipment, routes, {**plan, "C": later}, pending=pending)["errors"]
        self.assertIn("Assigned and pending: C", invalid)
        self.assertIn("C starts before B is complete", invalid)
