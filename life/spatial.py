"""可编辑的角色地点图、最短路线和逐段移动。"""

import heapq
from itertools import count
from datetime import timedelta

from ..core.engine import ACTIVE, uid
from ..core.models import PlanInput, tool_plan


class FareShortfall(ValueError):
    def __init__(self, message, route):
        super().__init__(message)
        self.route = route


def trip_input(route, departure, arrival, title="", previous=None):
    """路上的描述跟随实际路线。仅调整时长或票价时仍走原路。"""
    def path(r):
        return [(leg["origin"], leg["destination"], leg["mode"]) for leg in r["legs"]]

    if previous and previous["status"] == "scheduled" and previous.get("route") and path(previous["route"]) == path(route):
        title = previous["title"]
    destination = route["destination"]
    modes = "、".join(dict.fromkeys(leg["mode"] for leg in route["legs"]))
    # 预算不足时，实际采用的路线可能与规划时看到的最快路线不同。
    if (any(mode in title and mode not in modes for mode in ("公交", "地铁", "步行", "骑车"))
            or "步行" not in modes and any(word in title for word in ("走去", "走回", "走到"))):
        title = ""
    return PlanInput(title=title.strip() or f"前往{destination}", kind="travel", location=destination,
                     start=departure.isoformat(), end=arrival.isoformat(),
                     motivation=f"从{route['origin']}出发，{modes}共 {route['minutes']} 分钟")


class Spatial:
    def __init__(self, engine):
        self.engine = engine
        self.check_influence = None
        store = engine.store
        if not store.all("place"):
            with store.db:
                for key, name, outdoor in [("home", "住处", False), ("bedroom", "卧室", False), ("kitchen", "厨房", False),
                                           ("street", "楼下街道", True), ("park", "公园", True), ("library", "图书馆", False)]:
                    store.put("place", {"id": key, "name": name, "outdoor": outdoor, "description": "角色世界中的虚拟地点"})
                for origin, destination, minutes in [("home", "bedroom", 1), ("home", "kitchen", 1), ("home", "street", 3),
                                                     ("street", "park", 12), ("street", "library", 18), ("park", "library", 10)]:
                    store.put("route", {"id": f"{origin}:{destination}", "origin": origin, "destination": destination, "minutes": minutes, "mode": "步行"})
                state = engine.state()
                if not state["location"]:
                    state["location"] = "住处"
                    store.put("state", state)
                elif state["location"] not in {p["name"] for p in store.all("place")}:
                    store.put("place", {"id": uid(), "name": state["location"], "outdoor": False, "description": "从已有生活状态保留的地点，请补充环境与路线"})

        # 地点用途每次规划都会读到，列出商品类别即可，避免把固定例菜当成采购单。
        basic_supplies = "住宅街口的小店，能买到日常食材、速冻食品、早餐和日用品，也可以取快递。"
        shop_record = store.find("runtime", "neighborhood_shop")
        if shop_record:
            shop = store.find("place", shop_record["place_id"])
            if shop and shop["name"] == "楼下便利店" and shop.get("description") in {
                "住宅街口的小店，可以买早餐、补日用品，也可以顺路取快递。",
                "住宅街口的小店，卖鸡蛋、挂面、速冻食品、早餐和日用品，也可以取快递。",
            }:
                with store.db:
                    store.put("place", {**shop, "description": basic_supplies})
        else:
            with store.db:
                places = store.all("place")
                shop = next((p for p in places if "便利店" in p["name"] or "便利商店" in p["name"]), None)
                if not shop:
                    shop = store.put("place", {"id": uid(), "name": "楼下便利店", "outdoor": False,
                                               "description": basic_supplies})
                if any(p["id"] == "street" for p in places) and not any(
                    shop["id"] in (r["origin"], r["destination"]) for r in store.all("route")
                ):
                    store.put("route", {"id": "street:" + shop["id"], "origin": "street", "destination": shop["id"],
                                        "minutes": 2, "mode": "步行", "fare": 0})
                store.put("runtime", {"id": "neighborhood_shop", "place_id": shop["id"]})

        if not store.find("runtime", "neighborhood_dining") and store.find("place", "street"):
            with store.db:
                places = store.all("place")
                for name, kinds, description, minutes in [
                    ("街口早餐铺", ("早餐", "早点"), "早上卖包子、粥和豆浆，适合坐下吃或顺路带走。", 3),
                    ("街坊小饭馆", ("饭馆", "餐馆", "家常菜", "面馆", "餐厅"), "午晚餐有面条、盖饭和家常小炒，可以堂食。", 6),
                ]:
                    if any(p["name"] == name or (not p.get("city_key") and
                           any(k in p["name"] or k in p.get("category", "") for k in kinds)) for p in places):
                        continue
                    place = self.save_place(name, False, description)
                    self.save_route("street", place["id"], minutes, "步行")
                store.put("runtime", {"id": "neighborhood_dining"})

    def place(self, name: str) -> dict:
        place = next((p for p in self.engine.store.all("place") if name in {p["id"], p["name"]}), None)
        if place is None:
            raise ValueError(f"地点尚未登记：{name}，请先添加地点及连接路线")
        return place

    def save_place(self, name: str, outdoor: bool, description: str, place_id: str = "") -> dict:
        if not name.strip():
            raise ValueError("请填写地点名称")
        existing = next((p for p in self.engine.store.all("place") if p["name"] == name and p["id"] != place_id), None)
        if existing:
            raise ValueError("已有同名地点")
        old = self.engine.store.get("place", place_id) if place_id else None
        record = {**(old or {}), "id": place_id or uid(), "name": name, "outdoor": outdoor, "description": description}
        with self.engine.store.db:
            self.engine.store.put("place", record)
            if old:
                state = self.engine.state()
                if state["location"] == old["name"]:
                    state["location"] = name
                    self.engine.store.put("state", state)
                for category in ("plan", "routine", "habit"):
                    for item in self.engine.store.all(category):
                        if category == "plan" and item["status"] not in ACTIVE | {"paused", "blocked"}:
                            continue
                        if item.get("location") == old["name"]:
                            item["location"] = name
                        if item.get("route"):
                            for segment in [item["route"], *item["route"]["legs"]]:
                                for key in ("origin", "destination"):
                                    if segment[key] == old["name"]:
                                        segment[key] = name
                        self.engine.store.put(category, item)
        return record

    def delete_place(self, place_id: str) -> dict:
        store = self.engine.store
        place = store.get("place", place_id)
        name = place["name"]
        if place_id in {"home", "street"}:
            raise ValueError(f"「{name}」用于回家或连接新地点，可以在这里改名。")
        current = self.engine.state()["location"]
        if current == name:
            raise ValueError(f"麦麦现在在「{name}」，等她离开后再删除。")
        rules = [r for r in store.all("routine") if r["status"] == "active" and r["location"]]
        reachable = {r["destination"] for r in self.routes_from("home")}
        disconnected = reachable.difference(r["destination"] for r in self.routes_from("home", exclude=place_id))
        if current in disconnected:
            raise ValueError(f"删掉「{name}」后，麦麦从「{current}」就回不了家了，请先添加另一条路线。")
        for rule in rules:
            if rule["location"] == name or rule["location"] in disconnected:
                raise ValueError(f"请先修改或取消使用这个地点的重复日程「{rule['title']}」。")
        for plan in store.all("plan"):
            if plan["status"] in ACTIVE | {"paused", "blocked"}:
                legs = (plan.get("route") or {}).get("legs", [])
                if plan["location"] == name or any(name in (leg["origin"], leg["destination"]) for leg in legs):
                    raise ValueError(f"请先修改或取消经过这个地点的日程「{plan['title']}」。")
        with store.db:
            for route in store.all("route"):
                if place_id in (route["origin"], route["destination"]):
                    store.delete("route", route["id"])
            for search in store.all("place_search"):
                if place_id in search["place_ids"]:
                    search["place_ids"].remove(place_id)
                    if search["place_ids"]:
                        store.put("place_search", search)
                    else:
                        store.delete("place_search", search["id"])
            store.delete("place", place_id)
        return {"id": place_id, "name": name}

    def save_route(self, origin: str, destination: str, minutes: int, mode: str, fare: int | None = None) -> dict:
        if fare is not None and fare < 0:
            raise ValueError("车费须为非负整数")
        a, b = self.place(origin), self.place(destination)
        if a["id"] == b["id"] or minutes < 1:
            raise ValueError("路线需连接两个不同地点，耗时至少一分钟")
        key = ":".join(sorted([a["id"], b["id"]]))
        with self.engine.store.db:
            for old in self.engine.store.all("route"):
                if {old["origin"], old["destination"]} == {a["id"], b["id"]}:
                    if fare is None and old["mode"] == mode:
                        fare = old.get("fare", 0)
                    self.engine.store.delete("route", old["id"])
            if fare is None:
                fare = {"公交": 2, "地铁": 3}.get(mode, 0)
            record = {"id": key, "origin": a["id"], "destination": b["id"], "minutes": minutes, "mode": mode, "fare": fare}
            self.engine.store.put("route", record)
        return record

    def routes_from(self, origin: str, *, budget: int | None = None, exclude=None):
        """按用时从短到长列出可达路线，地图规划和单次寻路共用。"""
        start = self.place(origin)
        names = {p["id"]: p["name"] for p in self.engine.store.all("place")}
        graph = {}
        for edge in self.engine.store.all("route"):
            if exclude in (edge["origin"], edge["destination"]):
                continue
            for a, b in [(edge["origin"], edge["destination"]), (edge["destination"], edge["origin"])]:
                graph.setdefault(a, []).append((b, edge["minutes"], edge["mode"], edge.get("fare", 0)))
        serial = count()
        queue, cheapest = [(0, next(serial), start["id"], 0, [])], {}
        while queue:
            minutes, _, node, spent, legs = heapq.heappop(queue)
            if node in cheapest and (budget is None or cheapest[node] <= spent):
                continue
            first = node not in cheapest
            cheapest[node] = spent
            if first:
                yield {"origin": start["name"], "destination": names[node], "minutes": minutes, "legs": legs}
            for target, duration, mode, fare in graph.get(node, []):
                if budget is None or spent + fare <= budget:
                    leg = {"origin": names[node], "destination": names[target], "minutes": duration, "mode": mode}
                    if fare:
                        leg["fare"] = fare
                    heapq.heappush(queue, (minutes + duration, next(serial), target, spent + fare, legs + [leg]))

    def route(self, origin: str, destination: str, *, budget: int | None = None) -> dict:
        end = self.place(destination)["name"]
        for route in self.routes_from(origin, budget=budget):
            if route["destination"] == end:
                return route
        if budget is not None:
            raise ValueError(f"存款 {budget} {self.engine.wallet.currency_name}，不够支付从{self.place(origin)['name']}到{end}的车费")
        raise ValueError("地点之间没有连通路线，请先补充路线")

    def travel_route(self, origin, destination, *, reserve=0, quote=False):
        """预估和实际出行都先找能负担的路线。询价时保留缺钱的路线以计算差额。"""
        route = self.route(origin, destination)
        balance = self.engine.wallet.account()["balance"] - reserve
        if sum(leg.get("fare", 0) for leg in route["legs"]) > max(0, balance):
            try:
                return self.route(origin, destination, budget=max(0, balance))
            except ValueError as error:
                if quote:
                    return route
                raise FareShortfall(str(error), route) from error
        return route

    def projected_location(self, at, now, excluded=()) -> str:
        previous = [p for p in self.engine.store.all("plan") if p["id"] not in excluded and p["status"] in ACTIVE and not tool_plan(p) and self.engine.time(p["end"]) <= at and self.engine.time(p["end"]) >= now and p["location"]]
        if previous:
            return max(previous, key=lambda p: self.engine.time(p["end"]))["location"]
        return self.engine.state()["location"]

    def check_after_reading(self, location, end, excluded=""):
        fixed = min((p for p in self.engine.store.all("plan") if p["id"] != excluded
                     and p["status"] == "scheduled" and not tool_plan(p) and not p.get("activity_id") and not p.get("flexible")
                     and self.engine.time(p["start"]) >= end), key=lambda p: self.engine.time(p["start"]), default=None)
        if fixed and fixed["location"] and fixed["kind"] != "travel":
            minutes = self.travel_route(location, fixed["location"])["minutes"]
            if end + timedelta(minutes=minutes) > self.engine.time(fixed["start"]):
                raise ValueError(f"阅读结束后赶不上下一项固定安排，请预留 {minutes} 分钟出行时间")

    def reconcile(self, now):
        """沿整条未完成时间线重算后续路线，固定安排冲突进入待调整。"""
        engine, store = self.engine, self.engine.store
        plans = store.plans_in(*ACTIVE, "blocked")
        origin, available = engine.state()["location"], now
        used = set()
        pending = [p for p in plans if not tool_plan(p) and not p.get("activity_id") and p["status"] in ACTIVE | {"blocked"}]
        moving = next((p for p in plans if p.get("activity_id") and p["status"] == "active"), None)
        if moving:
            origin, available = moving["location"], engine.time(moving["end"])
            used.add(moving["id"])
        while pending:
            pending.sort(key=lambda p: engine.time(p["start"]))
            plan = pending.pop(0)
            if plan["status"] == "active":
                origin = plan["location"] or origin
                available = max(available, engine.time(plan["end"]))
                if plan.get("travel_id"):
                    used.add(plan["travel_id"])
                continue
            start, end = engine.time(plan["start"]), engine.time(plan["end"])
            duration = end - start
            plan.pop("commute", None)
            try:
                if plan.get("cost") and plan["cost"] > engine.wallet.account()["balance"]:
                    raise ValueError("存款不足，暂缓本次消费")
                route = (self.travel_route(origin, plan["location"], reserve=plan.get("cost", 0))
                         if plan["location"] else {"minutes": 0, "legs": [], "origin": origin, "destination": origin})
                minutes = route["minutes"] if plan["kind"] != "travel" else 0
                earliest = available + timedelta(minutes=minutes)
                proposed = max(start, earliest)
                if plan["kind"] == "travel" and plan["autonomous"]:
                    # 只有路程的自主出行没有后续活动代它重排。出发后沿用在途路线。
                    if not route["minutes"]:
                        engine.transition(plan["id"], "cancel", plan["session_id"], now)
                        continue
                    duration = timedelta(minutes=route["minutes"])
                    end = start + duration
                deadline = engine.time(plan["sleep_deadline"]) if plan.get("sleep_deadline") else None
                if deadline:
                    duration = min(duration, deadline - proposed)
                    if duration.total_seconds() <= 0:
                        engine.transition(plan["id"], "cancel", plan["session_id"], now)
                        continue
                if plan.get("flexible", plan["autonomous"]):
                    fixed = next((p for p in pending if not p.get("flexible", p["autonomous"])), None)
                    if fixed:
                        onward = self.route(plan["location"] or origin, fixed["location"])["minutes"] if fixed["location"] else 0
                        if proposed + duration + timedelta(minutes=onward) > engine.time(fixed["start"]):
                            if deadline:
                                duration = engine.time(fixed["start"]) - timedelta(minutes=onward) - proposed
                                if duration.total_seconds() <= 0:
                                    engine.transition(plan["id"], "cancel", plan["session_id"], now)
                                    continue
                            else:
                                plan.update(start=engine.time(fixed["end"]).isoformat(), end=(engine.time(fixed["end"]) + duration).isoformat())
                                pending.append(plan)
                                continue
                    if proposed != start:
                        plan["changes"].append({"at": now.isoformat(), "action": "自动顺延", "before": plan["start"], "reason": "前序活动与出行耗时变化"})
                        start, end = proposed, proposed + duration
                elif start < earliest and not (not minutes and start <= now < end and available == now):
                    raise ValueError(f"前序安排后最早 {earliest.isoformat()} 才能到达，需调整固定安排")
                if plan["kind"] == "travel":
                    if duration.total_seconds() < route["minutes"] * 60:
                        raise ValueError(f"路线改变后需要 {route['minutes']} 分钟，请调整出行结束时间")
                    if plan["autonomous"]:
                        trip = trip_input(route, start, end, previous=plan)
                        plan.update(title=trip.title, motivation=trip.motivation)
                    plan["route"] = route
                if deadline:
                    end = start + duration
                plan.update(start=start.isoformat(), end=end.isoformat(), status="scheduled")
                plan.pop("blocking_reason", None)
                if minutes:
                    departure = start - timedelta(minutes=minutes)
                    old_trip = store.find("plan", plan.get("travel_id", ""))
                    if old_trip and old_trip["status"] == "active":
                        used.add(old_trip["id"])
                    else:
                        trip = {**trip_input(route, departure, start, previous=old_trip).model_dump(),
                                "id": old_trip["id"] if old_trip and old_trip["status"] == "scheduled" else uid(),
                                "session_id": plan["session_id"], "status": "scheduled", "autonomous": plan["autonomous"],
                                "elapsed_seconds": 0, "created_at": now.isoformat(), "changes": [], "route": route, "activity_id": plan["id"]}
                        plan["travel_id"] = trip["id"]
                        used.add(trip["id"])
                        with store.db:
                            store.put("plan", trip)
                elif plan.get("travel_id") not in used:
                    plan.pop("travel_id", None)
                origin, available = plan["location"] or origin, max(available, end)
                with store.db:
                    store.delete("schedule_issue", plan["id"])
            except ValueError as error:
                plan["status"] = "blocked"
                plan["blocking_reason"] = str(error)
                if isinstance(error, FareShortfall) and plan["kind"] == "work":
                    route = error.route
                    deadline = start - timedelta(minutes=route["minutes"])
                    if available <= deadline or available == now:
                        plan["commute"] = {"fare": sum(leg.get("fare", 0) for leg in route["legs"]),
                                           "departure": deadline.isoformat()}
                with store.db:
                    store.put("schedule_issue", {"id": plan["id"], "session_id": plan["session_id"], "title": plan["title"],
                                                 "reason": str(error), "at": now.isoformat()})
            with store.db:
                store.put("plan", plan)
        with store.db:
            for trip in store.plans_in("scheduled"):
                if trip.get("activity_id") and trip["status"] == "scheduled" and trip["id"] not in used:
                    trip["status"] = "cancelled"
                    store.put("plan", trip)
            for issue in store.all("schedule_issue"):
                if store.get("plan", issue["id"])["status"] != "blocked":
                    store.delete("schedule_issue", issue["id"])

    def transition(self, plan_id, action, session, now):
        plan = self.engine.owned("plan", plan_id, session)
        if action == "resume" and plan["status"] == "paused" and plan["kind"] != "travel" and plan["location"]:
            route = self.route(self.engine.state()["location"], plan["location"])
            arrival = now + timedelta(minutes=route["minutes"])
            end = arrival + timedelta(seconds=plan["remaining_seconds"])
            if plan.get("book_id"):
                self.check_after_reading(plan["location"], end, plan_id)
            self.engine._check_interval(now, end, {plan_id, plan.get("travel_id", "")})
            plan.update(start=arrival.isoformat(), end=end.isoformat(), status="scheduled")
            plan["changes"].append({"at": now.isoformat(), "action": "恢复活动并重新安排出行"})
            with self.engine.store.db:
                self.engine.store.put("plan", plan)
            result = plan
        else:
            if action == "resume" and plan["status"] == "paused" and plan.get("book_id"):
                self.check_after_reading(self.engine.state()["location"], now + timedelta(seconds=plan["remaining_seconds"]), plan_id)
            result = self.engine.transition(plan_id, action, session, now)
        if action == "cancel" and plan.get("sleep_deadline"):
            with self.engine.store.db:
                self.engine.store.put("runtime", {"id": "sleep_skip", "until": plan["sleep_deadline"]})
        if action == "cancel" and plan["kind"] == "sleep" and self.engine.time(plan["start"]) <= now:
            # 手动结束当前睡眠时，同时结束这次唤醒留下的续睡安排。
            with self.engine.store.db:
                self.engine.store.delete("runtime", "awakening")
        self.reconcile(now)
        return self.engine.store.get("plan", result["id"])

    def make_room(self, start, end, now):
        """明确的新安排占用时间时，让自主活动让出该时间段。"""
        conflicts = [p for p in self.engine.store.all("plan") if p["status"] in ACTIVE and not tool_plan(p) and not p.get("activity_id")
                     and self.engine.time(p["start"]) < end and self.engine.time(p["end"]) > start]
        if any(not p["autonomous"] or p["participants"] for p in conflicts):
            raise ValueError("这段时间已有固定安排，请先调整原安排")
        with self.engine.store.db:
            for plan in conflicts:
                duration = self.engine.time(plan["end"]) - max(now, self.engine.time(plan["start"]))
                plan["changes"].append({"at": now.isoformat(), "action": "为新安排让出时间", "before": plan["start"]})
                plan.update(start=end.isoformat(), end=(end + duration).isoformat(), status="scheduled")
                self.engine.store.put("plan", plan)
                if plan.get("travel_id"):
                    trip = self.engine.store.get("plan", plan["travel_id"])
                    if trip["status"] == "scheduled":
                        trip["status"] = "cancelled"
                        self.engine.store.put("plan", trip)

    def move(self, destination: str, session: str, now, *, autonomous=False, travel_title="") -> dict:
        self.engine.advance(now)
        route = self.travel_route(self.engine.state()["location"], destination)
        if route["minutes"] == 0:
            raise ValueError("已经在这个地点")
        arrival = now + timedelta(minutes=route["minutes"])
        plan = self.engine.create_plan(trip_input(route, now, arrival, travel_title), session, now, autonomous)
        plan["route"] = route
        with self.engine.store.db:
            self.engine.store.put("plan", plan)
        self.reconcile(now)
        return self.engine.store.get("plan", plan["id"])

    def change(self, plan_id, patch, session, now):
        old = self.engine.owned("plan", plan_id, session)
        changes = patch.model_dump(exclude_unset=True)
        if tool_plan({**old, **changes}):
            updated = self.engine.change_plan(plan_id, patch, session, now)
            if travel_id := updated.pop("travel_id", None):
                if self.engine.store.get("plan", travel_id)["status"] in ACTIVE:
                    self.engine.transition(travel_id, "cancel", session, now)
                with self.engine.store.db:
                    self.engine.store.put("plan", updated)
            return updated
        if old.get("book_id") and changes.get("kind", old["kind"]) in {"study", "leisure"} and {"start", "end", "location"} & changes.keys():
            self.check_after_reading(changes.get("location", old["location"]) or self.engine.state()["location"],
                                     self.engine.time(changes.get("end", old["end"])), plan_id)
        if not {"start", "location"} & changes.keys() or old["kind"] == "travel":
            self.engine.change_plan(plan_id, patch, session, now)
            self.reconcile(now)
            return self.engine.store.get("plan", plan_id)
        target = changes.get("location", old["location"])
        if not target:
            target = self.engine.state()["location"]
        start = self.engine.time(changes.get("start", old["start"]))
        excluded = {plan_id, old.get("travel_id", "")}
        origin = self.projected_location(start, now, excluded)
        route = self.route(origin, target)
        departure = start - timedelta(minutes=route["minutes"])
        if route["minutes"] and departure < now:
            raise ValueError(f"改期后没有足够出行时间，需要提前 {route['minutes']} 分钟出发")
        if route["minutes"]:
            self.engine._check_interval(departure, start, excluded)
        updated = self.engine.change_plan(plan_id, patch, session, now)
        previous = None
        if old.get("travel_id"):
            previous = self.engine.store.get("plan", old["travel_id"])
            if previous["status"] in ACTIVE:
                self.engine.transition(previous["id"], "cancel", session, now)
        updated.pop("travel_id", None)
        if route["minutes"]:
            travel = self.engine.create_plan(trip_input(route, departure, start, previous=previous), session, now)
            travel.update(route=route, activity_id=plan_id)
            updated["travel_id"] = travel["id"]
            with self.engine.store.db:
                self.engine.store.put("plan", travel)
        with self.engine.store.db:
            self.engine.store.put("plan", updated)
        self.reconcile(now)
        return self.engine.store.get("plan", plan_id)

    def schedule(self, value: PlanInput, session: str, now, autonomous: bool = False, user_id=None,
                 sleep_deadline: str = "", cost: int = 0, travel_title: str = "") -> dict:
        """地点变化时，在活动前显式安排出行时间。"""
        self.engine.validate_plan(value, session, now)
        if tool_plan({**value.model_dump(), "session_id": session}):
            return self.engine.create_plan(value, session, now, autonomous)
        if value.book_id:
            self.check_after_reading(value.location or self.projected_location(self.engine.time(value.start), now),
                                     self.engine.time(value.end))
        if user_id is not None:
            start, end = self.engine.time(value.start), self.engine.time(value.end)
            if value.location and value.kind != "travel":
                origin = self.projected_location(start, now)
                start -= timedelta(minutes=self.route(origin, value.location)["minutes"])
            overlaps = [p for p in self.engine.store.all("plan") if p["status"] in ACTIVE
                        and self.engine.time(p["start"]) < end and self.engine.time(p["end"]) > start]
            self.check_influence(session, user_id, overlaps)
        if value.kind == "travel":
            route = self.route(self.projected_location(self.engine.time(value.start), now), value.location)
            if (self.engine.time(value.end) - self.engine.time(value.start)).total_seconds() < route["minutes"] * 60:
                raise ValueError(f"出行时间不足，这条路线需要 {route['minutes']} 分钟")
            if not autonomous:
                self.make_room(self.engine.time(value.start), self.engine.time(value.end), now)
            plan = self.engine.create_plan(value.model_copy(update={"location": route["destination"]}), session, now, autonomous)
            plan["route"] = route
            with self.engine.store.db:
                self.engine.store.put("plan", plan)
            self.reconcile(now)
            return self.engine.store.get("plan", plan["id"])
        if not value.location:
            if not autonomous:
                self.make_room(self.engine.time(value.start), self.engine.time(value.end), now)
            plan = self.engine.create_plan(value, session, now, autonomous)
            self.reconcile(now)
            return self.engine.store.get("plan", plan["id"])
        target = self.place(value.location)
        start = self.engine.time(value.start)
        origin = self.projected_location(start, now)
        route = self.travel_route(origin, target["id"], reserve=cost, quote=True) if autonomous else self.route(origin, target["id"])
        travel_start = start - timedelta(minutes=route["minutes"])
        if route["minutes"]:
            if travel_start < now:
                earliest = now + timedelta(minutes=route["minutes"])
                raise ValueError(f"从{origin}到{target['name']}需要{route['minutes']}分钟，最早{earliest.isoformat()}开始")
        if not autonomous:
            self.make_room(travel_start, self.engine.time(value.end), now)
        if route["minutes"]:
            self.engine._check_interval(travel_start, start)
        value = value.model_copy(update={"location": target["name"]})
        plan = self.engine.create_plan(value, session, now, autonomous)
        if sleep_deadline or cost:
            if sleep_deadline:
                plan["sleep_deadline"] = sleep_deadline
            if cost:
                plan["cost"] = cost
            with self.engine.store.db:
                self.engine.store.put("plan", plan)
        if route["minutes"]:
            travel = self.engine.create_plan(trip_input(route, travel_start, start, travel_title), session, now, autonomous)
            travel.update(route=route, activity_id=plan["id"])
            plan["travel_id"] = travel["id"]
            with self.engine.store.db:
                self.engine.store.put("plan", travel)
                self.engine.store.put("plan", plan)
        self.reconcile(now)
        return self.engine.store.get("plan", plan["id"])
