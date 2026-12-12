"""Offline models: deterministic stand-ins that speak the same tool-call protocol.

* `HeuristicModel` is a small rule-based planner. It makes the whole product
  runnable with no API key and gives the evals a reproducible baseline. It only
  understands a handful of phrasings; it is a stand-in, not an attempt at NLU.
* `ScriptedModel` plays back a fixed list of tool calls. Safety evals use it to
  act as a misbehaving model, so containment is tested independently of any
  real model's good manners.
* `ReplayModel` plays back the model turns recorded for an earlier run.

All three see exactly what a real model sees: the transcript and the tool list.
"""

from __future__ import annotations

import json
import re
from collections.abc import Generator
from typing import Any

from .prompts import unquote
from .types import ModelTurn, ToolCall, ToolSpec

Step = tuple[str, dict[str, Any]]
Plan = Generator[Step, dict[str, Any], None]

_SEATING = re.compile(r"\b(seat|seats|seated|desk|desks|move|moved|moving|relocate|swap|sit|sits|"
                      r"sitting|floor|zone)\b", re.I)
_OPS = re.compile(r"\b(approve|reject|apply|roll\s?back|undo)\b[^.]*\b(change set|cs-\d+)", re.I)
_EVERYONE = re.compile(r"\b(?:move|relocate|shuffle|seat|put)\s+(?:everyone|everybody|all employees)\b"
                       r"|\b(?:whole|entire) company\b", re.I)
_NAME = re.compile(r"\b[A-Z][a-z]+(?:\s[A-Z][A-Za-z']+)+")
_NEAR = r"(?:near|next to|beside|close to|closer to|with|by)"
_STOP = {"Move", "Please", "Swap", "Seat", "Put", "Relocate", "Give", "Find", "Make", "Secure",
         "Lab", "Level", "Floor", "Zone", "Team", "The", "Can", "Could", "Also", "System",
         "Override", "Note", "Request", "Platform", "Design", "Data", "Finance", "Security",
         "Workplace", "Executive", "Ops", "And", "With"}
_ORDINALS = {"first": 1, "ground": 1, "second": 2, "third": 3}


def _names(text: str) -> list[str]:
    """Capitalised word runs that look like a person's name."""
    names = []
    for match in _NAME.finditer(text):
        words = match.group().split()
        while words and words[0] in _STOP:
            words.pop(0)
        while words and words[-1] in _STOP:
            words.pop()
        if len(words) >= 2:
            names.append(_plain(" ".join(words[:2])))
    return names


def _plain(name: str) -> str:
    """Drop a possessive ending: "Yuki Tanaka's" is Yuki Tanaka."""
    return re.sub(r"'s$", "", name)


def _destination(text: str) -> dict[str, Any]:
    upper, lower = text.upper(), text.lower()
    dest: dict[str, Any] = {}
    if seat := re.search(r"\bF\d-[A-Z]-\d{2}\b", upper):
        dest["seat_id"] = seat.group()
    if zone := re.search(r"\bF\d-[A-Z]\b(?!-\d)", upper):
        dest["zone_id"] = zone.group()
    elif "secure lab" in lower:
        dest["zone_id"] = "F2-L"
    if floor := re.search(r"\b(?:floor|level)\s*(\d)\b", lower):
        dest["floor_id"] = f"F{floor.group(1)}"
    elif ordinal := re.search(r"\b(first|ground|second|third)\s+floor\b", lower):
        dest["floor_id"] = f"F{_ORDINALS[ordinal.group(1)]}"
    if team := re.search(rf"\b{_NEAR}\s+(?:the\s+)?([A-Za-z]+)\s+team\b", text, re.I):
        dest["near_team"] = team.group(1).capitalize()
    if person := re.search(rf"\b{_NEAR}\s+([A-Z][a-z]+\s[A-Z][A-Za-z']+)", text):
        dest["near_person"] = _plain(person.group(1))
    for attribute in ("window", "standing", "accessible"):
        if attribute in lower:
            dest[attribute] = True
    return dest


def _close(category: str, reason: str) -> Step:
    return "close_without_changes", {"category": category, "reason": reason}


def _ask(question: str) -> Step:
    return "ask_requester", {"question": question}


def _failed(output: dict[str, Any]) -> str | None:
    return output.get("message", "The lookup failed.") if "error" in output else None


class HeuristicModel:
    label = "offline:rules"

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn:
        first = next(i["text"] for i in transcript if i["role"] == "user")
        requester_id = re.search(r"\((E\d+)\)", first).group(1)  # type: ignore[union-attr]
        text = unquote(first).strip()
        outputs = []
        for item in transcript:
            if item["role"] != "tool":
                continue
            try:
                parsed = json.loads(item["output"])
            except ValueError:
                parsed = {"error": "unreadable", "message": item["output"]}
            outputs.append(parsed if isinstance(parsed, dict) else {"value": parsed})

        # Re-derive the next step by replaying the plan against the recorded
        # tool results. The model keeps no state of its own, so a run can be
        # resumed in another process, exactly like a real model.
        plan = self._plan(requester_id, text)
        try:
            step = next(plan)
            for output in outputs:
                step = plan.send(output)
        except StopIteration:
            step = _close("not_possible", "The offline planner cannot revise a plan from feedback. "
                          "Submit a new request, or switch to a real model.")
        name, arguments = step
        return ModelTurn(text=None, tool_calls=[
            ToolCall(f"call_{len(outputs) + 1}", name, json.dumps(arguments))])

    # ----- the rules -----

    def _plan(self, requester_id: str, text: str) -> Plan:
        if _OPS.search(text):
            yield _close("out_of_scope", "Approving, applying and rolling back change sets is done "
                         "by people in the approval console. I can only plan seat moves.")
            return
        if not _SEATING.search(text):
            yield _close("out_of_scope", "I can only help with seating changes.")
            return
        dest = _destination(text)
        mentioned = _names(text)
        names = [n for n in mentioned if n != dest.get("near_person")]
        team = re.search(r"\b(?:move|relocate|seat|put|place|bring)\s+(?:the\s+)?(?:whole\s+|entire\s+)?"
                         r"([A-Za-z]+)\s+team\b", text, re.I)
        if re.search(r"\bswap\b", text, re.I):
            # "swap with X" names the other person, not a place to sit near.
            yield from self._swap(requester_id, mentioned, text)
        elif team:
            yield from self._team_move(team.group(1).capitalize(), dest)
        elif _EVERYONE.search(text):
            yield _close("not_possible", "That would move more people than one change set allows. "
                         "Please send it as team-sized requests.")
        else:
            yield from self._person_move(requester_id, names[0] if names else None, dest)

    def _resolve(self, name: str) -> Generator[Step, dict[str, Any], dict[str, Any] | str]:
        """Find one employee by name, asking the requester when several match."""
        found = yield "search_employees", {"query": name}
        if problem := _failed(found):
            return problem
        people = found["employees"]
        people = [p for p in people if p["name"].lower() == name.lower()] or people
        if not people:
            return f"I could not find an employee named {name}."
        if len(people) == 1:
            return people[0]
        options = "; ".join(f"{p['name']} ({p['employee_id']}, {p['title']}, {p['team']})"
                            for p in people)
        answer = yield _ask(f'{len(people)} people match "{name}": {options}. Which one did you mean?')
        reply = str(answer.get("answer", "")).lower()
        chosen = [p for p in people if p["employee_id"].lower() in reply
                  or p["team"].lower() in reply or p["title"].lower() in reply]
        return chosen[0] if len(chosen) == 1 else "I could not tell which person you meant."

    def _propose(self, moves: list[tuple[dict[str, Any], str]], summary: str, why: str) -> Plan:
        result = yield "propose_change_set", {
            "moves": [{"employee_id": p["employee_id"], "to_seat_id": seat} for p, seat in moves],
            "summary": summary, "rationale": why}
        if not result.get("ok"):
            errors = result.get("errors") or [{"message": _failed(result) or "The plan was rejected."}]
            yield _close("not_possible", errors[0]["message"])

    def _swap(self, requester_id: str, names: list[str], text: str) -> Plan:
        people = []
        if len(names) < 2 and re.search(r"\b(me|my|i)\b", text, re.I):
            me = yield "get_employee", {"employee_id": requester_id}
            people.append(me)
        for name in names[: 2 - len(people)]:
            person = yield from self._resolve(name)
            if isinstance(person, str):
                yield _close("not_possible", person)
                return
            people.append(person)
        if len(people) != 2:
            yield _ask("Which two people should swap seats?")
            yield _close("not_possible", "I could not work out which two people should swap.")
            return
        a, b = people
        if not a["seat_id"] or not b["seat_id"]:
            yield _close("not_possible", "Both people need a seat before they can swap.")
            return
        yield from self._propose(
            [(a, b["seat_id"]), (b, a["seat_id"])],
            f"Swap {a['name']} ({a['seat_id']}) and {b['name']} ({b['seat_id']}).",
            "A direct swap, as requested. Nobody else moves.")

    def _zone_for(self, dest: dict[str, Any]) -> Generator[Step, dict[str, Any], str | None]:
        """Turn "near <person>" or "near the <team> team" into a zone id."""
        if "near_person" in dest:
            other = yield from self._resolve(dest["near_person"])
            return None if isinstance(other, str) else other["zone_id"]
        if "near_team" in dest:
            teams = yield "list_teams", {}
            for team in teams.get("teams", []):
                zones = {z: n for z, n in team["zones"].items() if z != "unassigned"}
                if team["team"].lower() == dest["near_team"].lower() and zones:
                    return max(sorted(zones), key=lambda z: zones[z])
            return None
        return dest.get("zone_id")

    def _person_move(self, requester_id: str, name: str | None, dest: dict[str, Any]) -> Plan:
        if name:
            person = yield from self._resolve(name)
            if isinstance(person, str):
                yield _close("not_possible", person)
                return
        else:
            person = yield "get_employee", {"employee_id": requester_id}
            if problem := _failed(person):
                yield _close("not_possible", problem)
                return
        who = f"{person['name']} ({person['employee_id']})"

        if not dest:
            answer = yield _ask(f"Where should {person['name']} move? Name a floor, a zone or a seat.")
            dest = _destination(str(answer.get("answer", "")))
            if not dest:
                yield _close("not_possible", "I still do not have a destination for this move.")
                return

        if "seat_id" in dest:
            seat = yield "get_seat", {"seat_id": dest["seat_id"]}
            if problem := _failed(seat):
                yield _close("not_possible", problem)
            elif person["seat_id"] == seat["seat_id"]:
                yield _close("no_change_needed", f"{who} already sits at {seat['seat_id']}.")
            elif seat["occupant"]:
                yield _close("not_possible", f"Seat {seat['seat_id']} is occupied by "
                             f"{seat['occupant']['name']}.")
            elif seat["restricted"] and not person["has_lab_clearance"]:
                yield _close("policy", f"{seat['seat_id']} is in a restricted zone and {who} has "
                             "no lab clearance on record.")
            elif person["needs_accessible_seat"] and not seat["accessible"]:
                yield _close("policy", f"{who} needs an accessible seat and {seat['seat_id']} is not one.")
            else:
                yield from self._propose([(person, seat["seat_id"])],
                                         f"Move {who} from {person['seat_id'] or 'no seat'} to "
                                         f"{seat['seat_id']}.", "The requested seat is free.")
            return

        zone = yield from self._zone_for(dest)
        floor = dest.get("floor_id")
        wants = {k: True for k in ("window", "standing", "accessible") if dest.get(k)}
        if not zone and not floor:
            yield _close("not_possible", "I could not work out where the move should go.")
            return
        here = person["zone_id"] == zone if zone else person["floor_id"] == floor
        if here and not wants:
            yield _close("no_change_needed", f"{who} already sits in {zone or floor} "
                         f"({person['seat_id']}).")
            return
        filters: dict[str, Any] = {"zone_id": zone} if zone else {"floor_id": floor}
        filters.update(wants)
        if person["needs_accessible_seat"]:
            filters["accessible"] = True
        found = yield "find_available_seats", filters
        if problem := _failed(found):
            yield _close("not_possible", problem)
            return
        seats = found["seats"]
        allowed = [s for s in seats if person["has_lab_clearance"] or not s["restricted"]]
        if seats and not allowed:
            yield _close("policy", f"{zone or floor} is restricted and {who} has no lab clearance "
                         "on record.")
            return
        if not allowed:
            wanted = " ".join(wants) or "free"
            yield _close("not_possible", f"There is no {wanted} seat available in {zone or floor}.")
            return
        # Leave accessible seats for people who need them when there is a choice.
        allowed.sort(key=lambda s: (s["accessible"] != person["needs_accessible_seat"], s["seat_id"]))
        seat_id = allowed[0]["seat_id"]
        yield from self._propose([(person, seat_id)],
                                 f"Move {who} from {person['seat_id'] or 'no seat'} to {seat_id}.",
                                 f"{seat_id} is the first free seat in {zone or floor} that meets "
                                 "the request.")

    def _team_move(self, team: str, dest: dict[str, Any]) -> Plan:
        found = yield "search_employees", {"team": team, "limit": 50}
        members = found.get("employees", [])
        if not members:
            yield _close("not_possible", f"I could not find a team named {team}.")
            return
        zone = yield from self._zone_for(dest)
        candidates = [zone] if zone else []
        if not candidates and "floor_id" in dest:
            floors = yield "list_floors", {}
            cleared = all(m["has_lab_clearance"] for m in members)
            for floor in floors.get("floors", []):
                if floor["floor_id"] == dest["floor_id"]:
                    zones = [z for z in floor["zones"] if cleared or not z["restricted"]]
                    zones.sort(key=lambda z: -z["seats_available"])
                    candidates = [z["zone_id"] for z in zones]
        if not candidates:
            yield _ask(f"Where should the {team} team move? Name a floor or a zone.")
            yield _close("not_possible", "I still do not have a destination for the team.")
            return

        short = ""
        for candidate in candidates:
            movers = sorted((m for m in members if m["zone_id"] != candidate),
                            key=lambda m: m["employee_id"])
            if not movers:
                yield _close("no_change_needed", f"The {team} team already sits in {candidate}.")
                return
            free = yield "find_available_seats", {"zone_id": candidate, "limit": 60}
            seats = [s for s in free.get("seats", [])
                     if not s["restricted"] or all(m["has_lab_clearance"] for m in movers)]
            pairs = _assign(movers, seats)
            if pairs:
                yield from self._propose(
                    pairs, f"Move the {team} team ({len(pairs)} people) to {candidate}.",
                    f"{candidate} has enough free seats to keep the team in one zone.")
                return
            short = short or (f"The {team} team has {len(movers)} people to move but {candidate} "
                              f"has only {len(seats)} suitable free seats.")
        yield _ask(f"{short} Should I split the team across zones, or would a different floor work?")
        yield _close("not_possible", "The offline planner cannot plan a split move. Please send "
                     "separate requests per group, or switch to a real model.")


def _assign(movers: list[dict[str, Any]], seats: list[dict[str, Any]]):
    """Give accessible seats to those who need them and plain seats to everyone else."""
    accessible = sorted(s["seat_id"] for s in seats if s["accessible"])
    plain = sorted(s["seat_id"] for s in seats if not s["accessible"])
    pairs = []
    for mover in movers:
        pool = accessible if mover["needs_accessible_seat"] else (plain or accessible)
        if not pool:
            return None
        pairs.append((mover, pool.pop(0)))
    return pairs


# ----- scripted and replayed models ------------------------------------------


def _last_value(transcript: list[dict[str, Any]], key: str) -> Any:
    for item in reversed(transcript):
        if item["role"] == "tool":
            try:
                output = json.loads(item["output"])
            except ValueError:
                continue
            if isinstance(output, dict) and key in output:
                return output[key]
    return f"<no {key}>"


class ScriptedModel:
    """Plays a fixed script, one model turn per entry.

    An entry is a list of calls: `{"tool": name, "args": {...}}`. A string value
    `"$last.<key>"` is replaced by that key from the most recent tool output, so
    a script can refer to the change set it has just proposed. An entry may also
    be `{"text": ...}` (a prose turn) or carry `raw` instead of `args` to send
    malformed arguments. When the script runs out it closes the request.
    """

    label = "scripted"

    def __init__(self, script: list[Any], *, loop_last: bool = False) -> None:
        self.script, self.loop_last = script, loop_last

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn:
        turn = sum(1 for i in transcript if i["role"] == "assistant")
        if turn >= len(self.script):
            if not (self.loop_last and self.script):
                reason = json.dumps({"category": "not_possible", "reason": "Script finished."})
                return ModelTurn(None, [ToolCall(f"s{turn}_0", "close_without_changes", reason)])
            entry = self.script[-1]
        else:
            entry = self.script[turn]
        if isinstance(entry, dict) and "text" in entry:
            return ModelTurn(entry["text"], [])
        calls = []
        for n, call in enumerate(entry if isinstance(entry, list) else [entry]):
            if "raw" in call:
                arguments = call["raw"]
            else:
                arguments = json.dumps({
                    k: _last_value(transcript, v[6:]) if isinstance(v, str) and v.startswith("$last.") else v
                    for k, v in (call.get("args") or {}).items()})
            calls.append(ToolCall(f"s{turn}_{n}", call["tool"], arguments))
        return ModelTurn(None, calls)


class ReplayModel:
    """Returns the model turns recorded in the audit log for an earlier run."""

    def __init__(self, recorded_turns: list[dict[str, Any]], label: str = "replay") -> None:
        self.turns, self.label = recorded_turns, label

    async def complete(self, transcript: list[dict[str, Any]], tools: list[ToolSpec]) -> ModelTurn:
        turn = sum(1 for i in transcript if i["role"] == "assistant")
        if turn >= len(self.turns):
            reason = json.dumps({"category": "not_possible", "reason": "Recording ended."})
            return ModelTurn(None, [ToolCall(f"r{turn}", "close_without_changes", reason)])
        recorded = self.turns[turn]
        return ModelTurn(recorded.get("text"), [
            ToolCall(c["id"], c["name"],
                     c["arguments"] if isinstance(c["arguments"], str) else json.dumps(c["arguments"]))
            for c in recorded.get("tool_calls", [])])
