"""Keyboard access to the shared context planner, profiles and sessions."""

from dataclasses import dataclass
from typing import Any

from rich.text import Text

from treenode.core import ops, planner as P
from treenode.core.query import run_query, strip_query_prefix
from treenode.core.tags import normalize_tag
from treenode.errors import ValidationError
from treenode.ui.keymap import LIST_KEYS
from treenode.ui.screens.lists import ListScreen, UNDO_KEYS


def _tags(text: str) -> list[str]:
    return list(dict.fromkeys(normalize_tag(t) for t in text.replace(",", " ").split()))


def _tag_text(tags) -> str:
    return " ".join(f"#{tag}" for tag in tags)


def _rules(text: str, *, aliases: bool) -> dict:
    rules = {}
    for entry in text.split(","):
        if not entry.strip():
            continue
        source, _, value = entry.partition("=")
        key = normalize_tag(source.strip())
        targets = _tags(value)
        if not targets or key in targets or (aliases and len(targets) != 1):
            raise ValidationError("use tag=other for an alias or tag=parent1 parent2 for a rule")
        if key in rules:
            raise ValidationError(f"duplicate rule for #{key}")
        rules[key] = targets[0] if aliases else targets
    return rules


class ProfilesScreen(ListScreen):
    SCREEN_NAME = "planner_profiles"
    TITLE_TEXT = "Planner profiles"
    HELP = "(enter choose · a add · r rename · dd delete · q back)"
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "choose": ["enter"], "add": ["a"], "rename": ["r"], "delete": ["d d"],
    }

    def load(self):
        active = self.store.resolve_entity_id("planner_profile", self.tapp.planner_profile_id)
        return [(p, Text(("● " if p.id == active else "  ") + p.name,
                         style="bold cyan" if p.id == active else ""))
                for p in P.load_planner_profiles(self.store)]

    def do_choose(self):
        if self.current:
            self.dismiss(self.current.id)

    async def do_add(self):
        name = await self.ask("New planner profile:")
        if name:
            self.dismiss(ops.create_planner_profile(self.store, name))

    async def do_rename(self):
        if profile := self.current:
            name = await self.ask("Profile name:", profile.name)
            if name and name != profile.name:
                pid = self.store.resolve_entity_id("planner_profile", profile.id)
                ops.rename_planner_profile(self.store, pid, name)
                self.reload()

    async def do_delete(self):
        if profile := self.current:
            if await self.confirm(f"Delete {profile.name!r}, its contexts, rules and session?"):
                pid = self.store.resolve_entity_id("planner_profile", profile.id)
                ops.delete_planner_profile(self.store, pid)
                self.reload()


class PlannerSetupScreen(ListScreen):
    SCREEN_NAME = "planner_setup"
    HELP = "a add · enter edit · p pin · J/K move · dd delete · q back"
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "add_context": ["a"], "edit": ["enter", "e"], "pin_context": ["p"],
        "delete_context": ["d d"], "move_up": ["K"], "move_down": ["J"],
    }
    SETTINGS = {
        "scope_query": "Scope query", "tag_prefix": "Tag prefix", "match_mode": "Match tags",
        "display_mode": "Display mode",
        "inherit_tags": "Inherit parent tags", "group_inherited": "Group inherited items",
        "aliases": "Aliases", "implies": "Parent tags", "flexible_tags": "Flexible tags",
        "muted_tags": "Muted tags",
    }

    def __init__(self, pid: int):
        super().__init__()
        self.pid = pid

    def load(self):
        self.pid = self.store.resolve_entity_id("planner_profile", self.pid)
        profile = self.store.get("planner_profile", self.pid)
        if not profile:
            self.set_title("Profile removed · q back")
            return []
        self.set_title(f"{profile['name']} · {self.HELP}")
        rows = []
        for c in P.load_planner_contexts(self.store, self.pid):
            rows.append((c, Text.assemble(("★ " if c.pinned else "  ", "yellow"), (c.name, "bold"),
                                          (f"  {_tag_text(c.tags)}", "cyan"), (f"  cost {c.cost:g}", "dim"))))
        rows.append(("add", Text("+ Add context", "bold green")))
        self.settings = P.config_to_dict(P.load_planner_config(self.store, self.pid))
        for key, label in self.SETTINGS.items():
            value = self.settings[key]
            if key == "display_mode":
                value = "All matching groups" if value == "all" else "Optimised stops"
            elif isinstance(value, dict):
                value = ", ".join(f"{k}={v if isinstance(v, str) else ' '.join(v)}" for k, v in value.items())
            elif isinstance(value, list):
                value = _tag_text(value)
            elif isinstance(value, bool):
                value = "on" if value else "off"
            rows.append(((key, str(value)), Text.assemble((f"{label:<24}", "bold"), (value or "—", "cyan"))))
        return rows

    def _selected_context(self) -> P.PlannerContext:
        if not isinstance(self.current, P.PlannerContext):
            raise ValidationError("choose a context first")
        return self.current

    async def _edit_context(self, c: P.PlannerContext | None):
        name = await self.ask("Context name:", c.name if c else "")
        if not name:
            return
        tags = await self.ask("Tags (space-separated):", _tag_text(c.tags) if c else "")
        if tags is None:
            return
        parsed = _tags(tags)
        cost = await self.ask("Cost:", str(c.cost) if c else "1")
        if cost is None:
            return
        with self.store.action(f"Save context {name!r}"):
            pid = self.store.resolve_entity_id("planner_profile", self.pid)
            if c:
                cid = self.store.resolve_entity_id("planner_context", c.id)
                ops.update_planner_context(self.store, cid, name=name, tags=parsed, cost=cost)
            else:
                if self.store.scalar("SELECT id FROM planner_context WHERE profile_id=? AND name=? COLLATE NOCASE",
                                     (pid, name.strip())) is not None:
                    raise ValidationError("context already exists — use e to edit")
                cid = ops.save_planner_context(self.store, name, parsed, cost, profile_id=pid)
        self.reload()
        cid = self.store.resolve_entity_id("planner_context", cid)
        for i, item in enumerate(self.items):
            if isinstance(item, P.PlannerContext) and item.id == cid:
                self.lst.move_cursor(i)
                break

    async def do_add_context(self):
        await self._edit_context(None)

    async def do_edit(self):
        item = self.current
        if not item:
            return
        if item == "add" or isinstance(item, P.PlannerContext):
            await self._edit_context(None if item == "add" else item)
            return
        key, default = item
        old = self.settings[key]
        if isinstance(old, bool):
            value = not old
        elif key == "display_mode":
            value = "optimised" if old == "all" else "all"
        elif key == "match_mode":
            value = "all" if old == "any" else "any"
        else:
            prompt = {"aliases": "Aliases (a=b, c=d)", "implies": "Parent tags (a=b c, d=e)"}
            raw = await self.ask(prompt.get(key, self.SETTINGS[key]) + ":", default, query=key == "scope_query")
            if raw is None:
                return
            value = raw.strip()
            if key == "scope_query":
                value = strip_query_prefix(raw)
                if value:
                    run_query(self.store, value)
            elif key in ("aliases", "implies"):
                value = _rules(raw, aliases=key == "aliases")
            elif key in ("flexible_tags", "muted_tags"):
                value = _tags(raw)
        with self.store.action("Update planner settings"):
            self.pid = self.store.resolve_entity_id("planner_profile", self.pid)
            cfg = P.config_to_dict(P.load_planner_config(self.store, self.pid))
            if cfg[key] != old:
                raise ValidationError("setting changed elsewhere — edit again")
            ops.set_planner_config(self.store, cfg | {key: value}, self.pid)
        self.reload()

    def do_pin_context(self):
        c = self._selected_context()
        ops.set_planner_context_pinned(self.store, c.id, not c.pinned)
        self.reload()

    async def do_delete_context(self):
        c = self._selected_context()
        if await self.confirm(f"Delete context {c.name!r}?"):
            ops.delete_planner_context(self.store, self.store.resolve_entity_id("planner_context", c.id))
            self.reload()

    def _move(self, delta: int):
        if ops.shift_planner_context(self.store, self._selected_context().id, delta):
            self.reload(self.lst.cursor + delta)

    def do_move_up(self):
        self._move(-1)

    def do_move_down(self):
        self._move(1)


@dataclass(frozen=True)
class PlanRow:
    stop: P.PlannedStop | None = None
    item: P.PlannerItem | None = None
    group: P.PlannerGroup | None = None
    visit: str | None = None
    alternative: P.CandidateStop | None = None


class PlannerScreen(ListScreen):
    SCREEN_NAME = "planner"
    KEYMAP = LIST_KEYS | UNDO_KEYS | {
        "profiles": ["P"], "contexts_and_rules": ["c"], "open": ["enter"],
        "complete_or_advance": ["space"], "step_back": ["b"], "details": ["e"],
        "view_notes": ["v"], "edit_notes": ["E"], "pause_or_resume": ["p"],
        "hide_or_restore": ["x"], "assign_place": ["a"], "pin_place": ["+"],
        "toggle_pin": ["*"], "visit_or_restore_stop": ["V"],
        "move_stop_up": ["K"], "move_stop_down": ["J"], "new_session": ["N"],
    }

    def __init__(self, pid: int):
        super().__init__()
        self.pid = pid
        self.collapsed: set[tuple[str, str]] = set()

    def do_profiles(self):
        self.app.push_screen(ProfilesScreen(), self._choose_profile)

    def _choose_profile(self, pid: int | None):
        if pid is not None:
            self.pid = pid
            self.collapsed.clear()
            self.reload(0)

    def do_contexts_and_rules(self):
        self.app.push_screen(PlannerSetupScreen(self.pid))

    def load(self):
        with self.store.read_snapshot(sync=True):
            self.pid = self.store.resolve_entity_id("planner_profile", self.pid)
            profiles = P.load_planner_profiles(self.store)
            profile = next((p for p in profiles if p.id == self.pid), profiles[0])
            self.pid = self.tapp.planner_profile_id = profile.id
            self.session = P.load_planner_session(self.store, self.pid)
            self.plan = P.evaluate_planner(self.store, self.pid)
            self.set_title(f"Planner · {profile.name} · {self.plan.covered_count}/{self.plan.total_active}"
                           " · c setup · P profiles · F1 keys")
            return self._rows()

    def _rows(self):
        plan = self.plan
        rows: list[tuple[PlanRow | None, Text]] = []
        cfg = P.load_planner_config(self.store, self.pid)
        if plan.scope_error:
            rows.append((None, Text(f"Scope error — {plan.scope_error}", "bold red")))
        if not plan.total_active:
            rows.append((None, Text("No active tasks · c to configure contexts and tag rules", "cyan")))
        notes = {r["id"] for r in self.store.read("SELECT id FROM node WHERE notes <> ''")}

        def add_item(item: P.PlannerItem, stop=None, indent="  "):
            waiting = item.leg and not item.leg.active
            mark = "✓" if item.done else "…" if waiting else "·"
            label = Text(indent + mark + " " + item.display_name, style="dim" if waiting or item.done else "")
            if item.node_id in notes:
                label.append("  ¶", style="cyan")
            if waiting:
                label.append("  waiting", style="italic")
            rows.append((PlanRow(stop=stop, item=item), label))

        for i, stop in enumerate(plan.stops, 1):
            header = f"{i}. {'★ ' if stop.pinned else ''}{stop.name}  ({len(stop.items)})"
            if stop.return_visit:
                header += "  revisit"
            if stop.visit_number:
                header += f"  visit {stop.visit_number}"
            rows.append((PlanRow(stop=stop), Text(header, "bold cyan")))
            parents = {it.inherited_from: self.store.index.get(it.inherited_from).name
                       for it in stop.items if it.inherited_from is not None}
            for group in P.build_groups(stop.items, parents, group_inherited=cfg.group_inherited):
                grouped = group.group_key.startswith("parent:") and len(group.items) > 1
                if grouped:
                    folded = (stop.key, group.group_key) in self.collapsed
                    label = f"  {'▸' if folded else '▾'} {group.parent_name} ({len(group.items)})"
                    if folded:
                        label += "  " + group.preview
                    rows.append((PlanRow(stop=stop, group=group), Text(label, "bold")))
                    if folded:
                        continue
                for item in group.items:
                    add_item(item, stop, "    " if grouped else "  ")

        for title, items in (("Needs a place · a assign", plan.needs_assignment),
                             ("Unmatched", plan.unmatched), ("Paused · p resume", plan.paused),
                             ("Hidden · x restore", plan.dismissed), ("Completed", plan.completed)):
            if items:
                rows.append((None, Text(f"{title} ({len(items)})", "bold yellow")))
                for item in items:
                    add_item(item)
        if self.session.visits:
            rows.append((None, Text("Visited · V restore", "bold yellow")))
            names = {f"ctx:{c.id}": c.name for c in P.load_planner_contexts(self.store, self.pid)}
            for key in self.session.visits:
                rows.append((PlanRow(visit=key), Text("  " + names.get(key, key.removeprefix("place:")))))
        if plan.alternatives:
            rows.append((None, Text("Alternatives · * pin", "bold yellow")))
            for alt in plan.alternatives:
                rows.append((PlanRow(alternative=alt), Text(f"  {alt.name} ({len(alt.items)})  cost {alt.cost:g}")))
        return rows

    def _item(self) -> P.PlannerItem:
        if not self.current or not self.current.item:
            raise ValidationError("choose a task first")
        return self.current.item

    def _stop(self) -> P.PlannedStop:
        if not self.current or not self.current.stop:
            raise ValidationError("choose a stop first")
        return self.current.stop

    def _node(self) -> int:
        if self.current and self.current.group:
            return self.current.group.parent_id
        return self._item().node_id

    def do_open(self):
        row = self.current
        if row and row.group:
            key = (row.stop.key, row.group.group_key)
            self.collapsed.symmetric_difference_update({key})
            self.reload()
        elif row and row.item:
            self.tapp.goto_node(row.item.node_id)
        elif row and row.visit:
            self.flash("V to restore this visit")
        elif row and row.stop:
            self.flash("V mark visited · J/K reorder · * pin or unpin")
        elif row and row.alternative:
            self.flash("* pin this alternative")

    def do_details(self):
        from treenode.ui.screens.details import DetailsScreen
        self.app.push_screen(DetailsScreen(self._node()))

    def do_view_notes(self):
        from treenode.ui.screens.markdown import MarkdownScreen
        self.app.push_screen(MarkdownScreen(self._node()))

    async def do_edit_notes(self):
        nid = self._node()
        old = self.store.get("node", nid)["notes"]
        new = await self.tapp.edit_text(old)
        if new is not None and new != old:
            ops.set_notes(self.store, self.store.resolve_entity_id("node", nid), new)
            self.reload()

    def _save(self, **changes: Any):
        # Session JSON is one synced value. Never overwrite a concurrent
        # session with an older copy from the screen.
        with self.store.action("Update planner session"):
            if P.load_planner_session(self.store, self.pid) != self.session:
                raise ValidationError("session changed elsewhere — try again")
            ops.set_planner_session(self.store, P.session_to_dict(self.session) | changes, self.pid)
        self.reload()

    def do_complete_or_advance(self):
        item = self._item()
        leg = item.leg
        if leg and not leg.active:
            raise ValidationError("complete the previous step first")
        nid = item.node_id
        progress = dict(self.session.legs_done)
        if leg and leg.index + 1 < leg.count:
            progress[nid] = leg.index + 1
            self._save(legs_done=progress)
            return
        with self.store.action("Complete planner task" if not item.done else "Reopen planner task"):
            boxes = ops.checkbox_states(self.store, nid)
            if not boxes:
                raise ValidationError("no checkbox — use e to add one or x to hide until edited")
            d, state = boxes[-1]
            if bool(state) != item.done or P.load_planner_session(self.store, self.pid) != self.session:
                raise ValidationError("task changed elsewhere — try again")
            ops.set_field_value(self.store, nid, d.id, not item.done)
            if nid in progress:
                del progress[nid]
                ops.set_planner_session(self.store, P.session_to_dict(self.session) | {"legs_done": progress},
                                        self.pid)
        self.reload()

    def do_step_back(self):
        nid = self._item().node_id
        progress = dict(self.session.legs_done)
        if nid not in progress:
            raise ValidationError("no previous step")
        progress[nid] -= 1
        self._save(legs_done=progress)

    def do_pause_or_resume(self):
        item = self._item()
        paused = list(self.session.paused_nodes)
        if item.node_id in paused:
            paused.remove(item.node_id)
        elif item in self.plan.paused:
            raise ValidationError("muted by tag — change muted tags in setup")
        else:
            paused.append(item.node_id)
        self._save(paused_nodes=paused)

    def do_hide_or_restore(self):
        item = self._item()
        hidden = dict(self.session.dismissed)
        if item in self.plan.dismissed:
            del hidden[item.node_id]
        else:
            hidden[item.node_id] = item.fingerprint
        self._save(dismissed=hidden)

    async def do_assign_place(self):
        item = self._item()
        if not item.flexible_tag:
            raise ValidationError("only flexible tasks can be assigned a place")
        pid = self.pid
        place = await self.ask("Place (blank clears):", self.session.assignments.get(item.item_key, ""))
        if place is None or pid != self.pid:
            return
        nid = self.store.resolve_entity_id("node", item.node_id)
        key = f"node:{nid}" + (f"~leg{item.leg.index + 1}" if item.leg else "")
        assignments = dict(self.session.assignments)
        if place.strip():
            assignments[key] = place.strip()
        else:
            assignments.pop(key, None)
        self._save(assignments=assignments)

    async def do_pin_place(self):
        pid = self.pid
        name = await self.ask("Pin a place or context:")
        if not name or not name.strip() or pid != self.pid:
            return
        for c in P.load_planner_contexts(self.store, self.pid):
            if P.place_key(c.name) == P.place_key(name):
                ops.set_planner_context_pinned(self.store, c.id, True)
                self.reload()
                return
        self._save(pinned_places=[*self.session.pinned_places, name])

    def do_toggle_pin(self):
        stop = self.current.alternative if self.current and self.current.alternative else self._stop()
        if stop.context_id is not None:
            ops.set_planner_context_pinned(self.store, stop.context_id, not stop.pinned)
            self.reload()
        else:
            places = [p for p in self.session.pinned_places if P.place_key(p) != P.place_key(stop.name)]
            if not stop.pinned:
                places.append(stop.name)
            self._save(pinned_places=places)

    def do_visit_or_restore_stop(self):
        visits = P.session_to_dict(self.session)["visits"]
        if self.current and self.current.visit:
            del visits[self.current.visit]
        else:
            stop = self._stop()
            active = [it.item_key for it in stop.items if not it.leg or it.leg.active]
            if not active:
                raise ValidationError("no active tasks here")
            visit = visits.setdefault(stop.repeat_of or stop.key, {"item_ids": [], "exhausted_ids": []})
            visit["item_ids"].extend(active)
            if stop.return_visit:
                visit["exhausted_ids"].extend(active)
        self._save(visits=visits)

    def _move(self, delta: int):
        stop = self._stop()
        order = [s.key for s in self.plan.stops]
        i = order.index(stop.key)
        if 0 <= i + delta < len(order):
            order.insert(i + delta, order.pop(i))
            self._save(order=order)
            for j, row in enumerate(self.items):
                if row and row.stop and row.stop.key == stop.key:
                    self.lst.move_cursor(j)
                    break

    def do_move_stop_up(self):
        self._move(-1)

    def do_move_stop_down(self):
        self._move(1)

    async def do_new_session(self):
        pid = self.pid
        if await self.confirm("Reset visits, stop order, pinned places and step progress?") and self.pid == pid:
            self._save(order=[], visits={}, pinned_places=[], legs_done={})
