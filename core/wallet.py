"""角色共用的虚拟钱包、活动收支和私聊借款。"""

import re
from calendar import monthrange
from datetime import date, timedelta
from uuid import uuid4


OPENING_BALANCE = 1500
SHIFT_HOURLY_PAY = 30
MONTHLY_BILLS = {"rent": "房租", "utilities": "生活杂费"}


def meal_provided(line):
    """只认已经明确的供餐，不能用角色刚拟的用餐计划作依据。"""
    for clause in re.split(r"[，,。；;！\n]", line):
        if re.search(r"不|没|取消|改天|下次|明天|自费|[？?]", clause):
            continue
        if re.search(r"包(?:早|午|晚)?[饭餐]|供餐|免费(?:的)?(?:工作餐|员工餐|午餐|晚餐|早餐)|"
                     r"请(?:我|大家)(?:吃|用)(?:[早午晚]?[饭餐]|一顿)|请客吃饭|管饭", clause):
            return True
    return False


class FoodUnavailable(ValueError):
    """本次没有对应的餐食。重试时给模型选项，暂缓时只展示原因。"""

    def __init__(self, reason, options, *, preparing=False):
        self.reason = reason
        self.preparing = preparing
        super().__init__(reason + "。" + options)


def rent_date(month, day):
    return month.replace(day=min(day, monthrange(month.year, month.month)[1]))


def next_month(month):
    return (month.replace(day=28) + timedelta(days=4)).replace(day=1)


class Wallet:
    def __init__(self, store):
        self.store = store
        self.currency_name = "虚拟元"

    def account(self):
        return self.store.find("runtime", "wallet") or {"id": "wallet", "opening": OPENING_BALANCE, "balance": OPENING_BALANCE}

    def pantry(self):
        return self.store.find("runtime", "pantry") or {"id": "pantry", "raw": 3, "ready": 0}

    def pantry_notes(self):
        """按买入和留餐顺序取最近仍有余量的餐食，旧库存沿用原餐数。"""
        stock = self.pantry()
        notes = {}
        for key in ("raw", "ready"):
            batches = self.store.find("runtime", "food:" + key) or {}
            notes[key] = list(dict.fromkeys(b["name"] for b in batches.get("items", []) if b["name"]))[:3] if stock[key] else []
        return notes

    @staticmethod
    def meal_price(balance, *, breakfast=False):
        """优先按普通简餐估价，手头紧时选小份。"""
        if balance < 5:
            return 0
        if balance < 8:
            return 5
        return 8 if breakfast or balance < 15 else 15

    def meal_options(self, pantry):
        options = []
        if pantry.get("packed"):
            options.append('吃随身的便当 {"kind":"meal","food":"吃便当"}')
        if pantry["ready"] > 0:
            options.append('吃现成的 {"kind":"meal","food":"吃留餐"}')
            if not pantry.get("packed"):
                options.append('从家里带一份留餐出门 {"kind":"leisure","food":"带便当"}')
        if pantry["raw"] > 0:
            options.extend(['做完就吃 {"kind":"meal","food":"现做现吃"}',
                            '做完留着 {"kind":"cook","food":"做好留餐"}',
                            '只备菜 {"kind":"cook","food":"备料"}'])
        balance = self.account()["balance"]
        if price := self.meal_price(balance):
            options.append('买成品餐或点外卖 {"kind":"meal","food":"外食","cost":%d}' % price)
        if balance >= 10:
            options.append('单独买菜 {"kind":"leisure","groceries":2,"cost":%d}' % min(18, balance))
        if not options:
            options.append("眼下没有可用的餐食和餐费，刚吃过就先安排其他活动")
        options.append('已有请客或供餐依据时 {"kind":"meal","food":"受招待"}')
        return "；".join(options)

    def at_home(self, location):
        return not location or any((self.store.find("place", key) or {}).get("name") == location
                                   for key in ("home", "kitchen", "bedroom"))

    def meal_from_title(self, kind, title, location, pantry):
        """识别手动或旧格式安排中明确取用的那份饭。普通饭局不猜来源。"""
        if kind == "leisure" and re.search(r"便当|留餐|装好饭的饭盒", title) and re.search(
                r"装[进入].{0,5}(?:袋|包)|装袋|取上|带上|拿上|带走", title):
            return "带便当"
        if kind == "meal":
            if "便当" in title and not re.search(r"点一份|购买|买|外卖|便利店", title):
                if pantry.get("packed") or not self.at_home(location):
                    return "吃便当"
                if re.search("手里|随身|带来|带的|带出|包里", title):
                    return "吃便当"
                if pantry["ready"] or re.search("冰箱|留的|留好|昨晚|自己做的", title):
                    return "吃留餐"
            if re.search(r"留餐|剩饭|剩菜|留(?:好|下)?的(?:饭|菜|早餐|午餐|晚餐)|冰箱里的饭", title):
                return "吃留餐"
        return ""

    def food_action(self, choice, *, here="", offered=False):
        pantry = self.pantry()
        location = choice.location or here
        food = choice.food or self.meal_from_title(choice.kind, choice.title, location, pantry)
        if choice.kind == "cook" and not (pantry["raw"] or choice.groceries):
            raise FoodUnavailable("家里食材已用完", self.meal_options(pantry), preparing=True)
        if (choice.kind == "cook" and not food and not choice.cost and not choice.place_query
                and self.at_home(location) and re.search(r"(?:烤|蒸|煮|炖|做)(?:出|好)?一[炉屉盘锅笼]", choice.title)
                and not re.search(r"备料|备菜|准备|明天再|下次|给|送|当场吃|现做现吃", choice.title)):
            # 这次做好整批成品，尚未用餐。单独的揉面、切菜等步骤不推定成品。
            food = "做好留餐"
        if (choice.kind == "meal" and food in {"", "吃留餐"} and not choice.cost and pantry.get("packed")
                and ("便当" in choice.title or not self.at_home(location))):
            food = "吃便当"
        if food == "受招待" and not offered:
            raise FoodUnavailable("没有这顿请客或供餐的记录", self.meal_options(pantry))
        if food == "带便当" and choice.kind != "leisure":
            raise ValueError("出门前取便当请用 leisure，实际吃掉时用 meal 和吃便当。")
        if choice.groceries and not choice.cost:
            raise ValueError("买菜时用 cost 填总价，groceries 填买够几餐的整数。没有买菜就省略 groceries。")
        if (choice.kind == "meal" and choice.continuation_id and pantry["ready"] and not choice.cost
                and food in {"", "现做现吃"}):
            memory = self.store.find("activity_memory", choice.continuation_id) or {}
            event = self.store.find("experience", memory.get("experience_id", "")) or {}
            prepared = self.store.find("plan", event.get("plan_id", "")) or {}
            if prepared.get("food") == "做好留餐":
                food = "吃留餐"
        if not food and choice.kind == "meal":
            if choice.cost and not choice.groceries:
                food = "外食"
            elif not choice.cost and not choice.place_query:
                # 旧格式没有 food。只在明确使用家中余粮或普通在家吃饭时沿用旧数据。
                title = choice.title
                if (re.fullmatch(r"吃(?:[早午晚]?[饭餐]|点东西)", title)
                        or re.search(r"冰箱.*(?:准备|热|吃)(?:[早午晚]?[饭餐]|留餐)$", title)):
                    if pantry["ready"]:
                        food = "吃留餐"
                    elif pantry["raw"]:
                        food = "现做现吃"
                elif (pantry["ready"] and self.at_home(location) and not choice.groceries
                      and re.search("加热|复热|热一下", title) and re.search("留好的|留下的|预留的", title)):
                    food = "吃留餐"
                elif (pantry["raw"] and self.at_home(location)
                      and re.match(r"(?:在(?:家里?|厨房|住处))?(?:用[^，。；]{1,22})?(?:煮|做|炒|蒸|煎|烤)", title)
                      and not re.search(r"点(?:一)?份|外卖|购买|打包|请客|热一下|回锅", title)):
                    food = "现做现吃"
        if (choice.kind == "cook" and food not in {"做好留餐", "备料"}
                or choice.kind == "meal" and food not in {"现做现吃", "吃留餐", "吃便当", "外食", "受招待"}):
            raise ValueError(f"请补全 {choice.kind} 对应的 food，买成品餐还要填餐费 cost。" + self.meal_options(pantry))
        if reason := self.food_shortage(food, pantry, choice.groceries, location):
            raise FoodUnavailable(reason, self.meal_options(pantry))
        if food in {"带便当", "吃便当", "吃留餐", "受招待"} and choice.cost and not choice.groceries:
            raise ValueError("用已有餐食或受招待不用再付餐费，买餐请选择外食。")
        if food == "外食" and not choice.cost:
            raise ValueError("选择外食时用 cost 填实际餐费。" + self.meal_options(pantry))
        return food

    def set_opening(self, amount):
        if amount < 0 or self.store.count("payment"):
            raise ValueError("起始生活费可在第一笔收支前设置，金额须为非负整数")
        with self.store.db:
            return self.store.put("runtime", {"id": "wallet", "balance": amount, "opening": amount})

    def configure_rent(self, amount, day, now, utilities=0, allowance=0):
        self._configure_bill("allowance", allowance, day, now)
        for key, price in (("rent", amount), ("utilities", utilities)):
            self._configure_bill(key, price, day, now)

    def _configure_bill(self, key, amount, day, now):
        rent = self.store.find("runtime", key)
        if not rent and not amount:
            return
        if rent and (rent["amount"], rent["day"]) == (amount, day):
            return
        today = now.date()
        with self.store.db:
            if rent:
                self._accrue_bills(rent, today)
            else:
                rent = {"id": key, "pending": [], "last_month": ""}
            due = rent_date(today, day)
            if key == "allowance" and amount and not rent.get("amount"):
                due = today
            if due < today or due.isoformat()[:7] == rent["last_month"]:
                due = rent_date(next_month(today), day)
            rent.update(amount=amount, day=day, next=due.isoformat() if amount else "")
            self.store.put("runtime", rent)

    def _accrue_bills(self, rent, today):
        while rent["next"] and rent["next"] <= today.isoformat():
            due = date.fromisoformat(rent["next"])
            month = rent["next"][:7]
            rent["pending"].append({"month": month, "amount": rent["amount"]})
            rent["last_month"] = month
            rent["next"] = rent_date(next_month(due), rent["day"]).isoformat()

    def committed_cost(self, plans):
        """已开始的消费（含正在前往的活动）完成时才入账，期间不能把同一笔钱交给房东。"""
        for plan in plans:
            if plan["status"] != "active":
                continue
            if plan.get("activity_id"):
                plan = self.store.find("plan", plan["activity_id"]) or {}
            if plan.get("cost") and not self.store.find("payment", "消费:" + plan["id"]):
                return plan["cost"]
        return 0

    def settle_monthly_bills(self, now, *, reserved=None):
        self._settle_bill("allowance", "生活费", now)
        for key, label in MONTHLY_BILLS.items():
            self._settle_bill(key, label, now, reserved)

    def _settle_bill(self, key, label, now, reserved=None):
        rent = self.store.find("runtime", key)
        if not rent or not (rent["pending"] or rent["next"] and rent["next"] <= now.date().isoformat()):
            return
        previous_due = rent["next"]
        previous_count = len(rent["pending"])
        self._accrue_bills(rent, now.date())
        while rent["pending"]:
            bill = rent["pending"][0]
            purpose = label + ":" + bill["month"]
            title = bill["month"] + " " + label
            if key == "allowance":
                self._post(purpose, bill["amount"], title, now)
                rent["pending"].pop(0)
                continue
            if reserved is None:
                reserved = self.committed_cost(self.store.plans_in("active"))
            requests = [r for r in self.store.all("money_request") if r["purpose"] == purpose]
            if reserved and self.account()["balance"] - reserved < bill["amount"]:
                # 等这次消费结清或取消后再按实际缺口询问。
                break
            if self.account()["balance"] < bill["amount"]:
                if not requests:
                    self._need(title, bill["amount"], "", now, purpose)
                break
            self._post(purpose, -bill["amount"], title, now)
            for row in requests:
                if row["status"] in {"待询问", "答应稍后给"}:
                    row["status"] = "已够用"
                    row["updated_at"] = now.isoformat()
                self.store.put("money_request", row)
            rent["pending"].pop(0)
        if previous_due != rent["next"] or previous_count != len(rent["pending"]):
            self.store.put("runtime", rent)

    def rent_note(self):
        return "；".join(n for key, label in MONTHLY_BILLS.items() if (n := self._bill_note(key, label)))

    def _bill_note(self, key, label):
        rent = self.store.find("runtime", key)
        if rent and rent["pending"]:
            bill = rent["pending"][0]
            gap = max(0, bill["amount"] - self.account()["balance"])
            text = f"{bill['month']} {label}待缴 · {bill['amount']} {self.currency_name}"
            if gap:
                text += f" · 还差 {gap} {self.currency_name}"
            if len(rent["pending"]) > 1:
                text += f" · 共 {len(rent['pending'])} 期待缴"
            return text
        if rent and rent["amount"]:
            title = "下次交租" if key == "rent" else "下次缴生活杂费"
            return f"{title} {rent['next']} · {rent['amount']} {self.currency_name}"
        return ""

    def spending_room(self, now, completed):
        """用最近七个完整日的餐费、菜钱和即将到期的账单估算余款。"""
        today = now.date()
        food_by_day = {}
        for plan in completed:
            p = plan.get("shift_meal") or plan
            day = date.fromisoformat(p["end"][:10])
            if 1 <= (today - day).days <= 7 and (p["kind"] == "meal" or p.get("groceries")):
                food_by_day[day] = food_by_day.get(day, 0) + p.get("cost", 0)
        meals = sum(food_by_day.values()) + 40 * (7 - len(food_by_day))
        bills = 0
        for key in MONTHLY_BILLS:
            bill = self.store.find("runtime", key)
            if bill:
                bills += sum(r["amount"] for r in bill["pending"])
                if bill["next"] and date.fromisoformat(bill["next"]) <= today + timedelta(days=7):
                    bills += bill["amount"]
        return {"近期账单": bills, "一周饭钱估计": meals, "预留后余款": self.account()["balance"] - bills - meals}

    def _post(self, key, amount, title, now, session="", user=""):
        if self.store.find("payment", key):
            return False
        account = self.account()
        account["balance"] += amount
        self.store.put("runtime", account)
        self.store.put("payment", {"id": key, "amount": amount, "balance": account["balance"],
                                   "title": title, "at": now.isoformat(), "session": session, "user": user})
        return True

    def pocket_money(self, session, user, text, message_id, now):
        """只认本条私聊中明确给出的零花钱，不把询问、借款和未来承诺当作收入。"""
        if not session or not user or not message_id:
            return
        match = re.fullmatch(
            rf"我?(给你转了?|转给你|转你|送你|给你|给你发了?|发给你|发你)\s*([1-9][0-9]{{0,8}})\s*({re.escape(self.currency_name)}|元|块钱?)?"
            r"\s*(?:当作?|作为|的)?(零花钱|生活费|零花)?(?:[，, ]*(不用还|拿去买点好吃的|拿去花|随便花))?[呀啦哦哈。！!~～]*", text)
        if not match or (match[1] == "给你" and not (match[3] or match[4] or match[5])):
            return
        if not (match[1] == "送你" or match[4] or match[5]):
            if any(r["session"] == session and r["user"] == user
                   and (r["status"] in {"待询问", "答应稍后给"} or r.get("transfer_id") == str(message_id))
                   for r in self.store.all("money_request")):
                return
            if any(r["departure"] >= now.isoformat() for r in self.commute_requests(session, user, now)):
                return
        amount = int(match[2])
        with self.store.db:
            key = f"零花钱:{session}:{user}:{message_id}"
            if self._post(key, amount, "收到零花钱", now, session, user):
                self.refresh(now)
            return self.store.get("payment", key)["amount"]

    def recent_payments(self, session, user, limit=8):
        """按时间取公共生活和当前私聊可见的流水。"""
        result = []
        page = 1
        while len(result) < limit:
            batch = self.store.page("payment", page=page, size=20, time_field="at")
            for row in batch["items"]:
                kind, _, source = row["id"].partition(":")
                if kind in {"来款", "还款"} and not (session and user):
                    continue
                if "session" in row:
                    if row["session"] not in ("", session) or row.get("user") not in ("", user):
                        continue
                elif kind in {"来款", "还款"}:
                    key = source.partition(":")[2] if kind == "还款" else source
                    loan = self.store.find("money_request", key)
                    if not loan or (loan["session"], loan["user"]) != (session, user):
                        continue
                elif kind != "房租":
                    plan = self.store.find("plan", source)
                    if not plan or plan["session_id"] not in ("", session):
                        continue
                result.append({k: row[k] for k in ("title", "amount", "at")})
                if len(result) == limit:
                    break
            if page >= batch["pages"]:
                break
            page += 1
        return result

    def pay_fare(self, plan, now):
        fare = sum(leg.get("fare", 0) for leg in plan["route"]["legs"])
        if not fare:
            return ""
        self.settle_monthly_bills(now, reserved=0)
        balance = self.account()["balance"]
        if balance < fare:
            return f"车费需要 {fare} {self.currency_name}，存款只有 {balance} {self.currency_name}"
        self._post("车费:" + plan["id"], -fare, plan["title"], now, plan.get("session_id", ""))
        return ""

    def resolve_food(self, plan, location):
        """手动、重复和自主安排在完成时都要核对现有库存。"""
        if plan["kind"] not in {"meal", "cook", "leisure"}:
            return ""
        if not plan.get("food") and plan["kind"] == "leisure" and not re.search("便当|留餐|饭盒", plan["title"]):
            return ""
        pantry = self.pantry()
        food = plan.get("food") or self.meal_from_title(plan["kind"], plan["title"], location, pantry)
        reason = self.food_shortage(food, pantry, plan.get("groceries", 0), location)
        if food and not reason:
            plan["food"] = food
        return reason

    def food_shortage(self, food, pantry, groceries, location):
        if food in {"吃留餐", "带便当", "做好留餐", "现做现吃", "备料"} and not self.at_home(location):
            return "冰箱在家里，外出可用随身便当、外食或已约好的供餐"
        if food in {"带便当", "吃留餐"} and not pantry["ready"]:
            return "目前没有已经做好的留餐"
        if food == "带便当" and pantry.get("packed"):
            return "已经带了一份便当"
        if food == "吃便当" and not pantry.get("packed"):
            return "没有随身携带的便当"
        if food in {"做好留餐", "现做现吃", "备料"} and pantry["raw"] + groceries < 1:
            return "家里食材已用完"
        return ""

    def pack_for_shift(self, at):
        """只取明确为这天上班或上课做的便当，其他留餐仍按原顺序取用。"""
        pantry = self.pantry()
        if pantry.get("packed") or not pantry["ready"]:
            return ""
        return self._apply_food("带便当", take_on=at.date().isoformat()).get("packed_name", "")

    def _apply_food(self, food, bought=0, title="", *, take_on=""):
        """同一份库存供独立餐次和班中轮休使用。"""
        pantry = self.pantry()
        pantry["raw"] = max(0, pantry["raw"] + bought - int(food in {"做好留餐", "现做现吃"}))
        if food == "带便当" and pantry["ready"] and not pantry.get("packed"):
            batches = self.store.find("runtime", "food:ready") or {"items": []}
            items = batches["items"]
            if take_on:
                # 指定便当可能排在更早的留餐或没有名称的旧库存之后。
                batch = next((b for b in items if b.get("take_on") == take_on), None)
                if not batch:
                    return pantry
                name = batch["name"]
                items.remove(batch)
                self.store.put("runtime", batches)
            else:
                named = items and sum(b["count"] for b in items) == pantry["ready"]
                name = items[0]["name"] if named else ""
            pantry.update(packed=1, packed_name=name)
            pantry["ready"] -= 1
        elif food == "吃便当":
            pantry.pop("packed", None)
            pantry.pop("packed_name", None)
        pantry["ready"] = max(0, pantry["ready"] + int(food == "做好留餐") - int(food == "吃留餐"))
        # 老存档中没有名称的份数先吃，餐数仍以原来的结算为准。
        for key, added in (("raw", bought), ("ready", int(food == "做好留餐"))):
            batches = self.store.find("runtime", "food:" + key) or {"id": "food:" + key, "items": []}
            items = batches["items"]
            if added:
                name = title[:50]
                items.append({"name": name, "count": added})
                if key == "ready" and take_on:
                    items[-1]["take_on"] = take_on
            excess = sum(b["count"] for b in items) - pantry[key]
            while items and excess > 0:
                take = min(excess, items[0]["count"])
                items[0]["count"] -= take
                excess -= take
                if not items[0]["count"]:
                    items.pop(0)
            batches["items"] = items[-12:]
            self.store.put("runtime", batches)
        self.store.put("runtime", pantry)
        return pantry

    def shift_meal(self, plan, now, reserved):
        """在原班次内就地用餐，工钱仍在收工时结算。"""
        pantry = self.pantry()
        cost = 0
        if pantry.get("packed"):
            title, food = "吃带来的便当", "吃便当"
        elif (meal_provided(plan["title"]) or any(meal_provided(p.get("description", ""))
              for p in self.store.all("place") if p["name"] == plan["location"])):
            title, food = "吃单位提供的工作餐", "受招待"
        elif self.at_home(plan["location"]) and (pantry["ready"] or pantry["raw"]):
            title, food = ("热好留餐吃饭", "吃留餐") if pantry["ready"] else ("用家里的食材做份简餐", "现做现吃")
        else:
            cost = self.meal_price(self.account()["balance"] - reserved)
            if not cost:
                return None
            title, food = "在岗轮休，买份简餐", "外食"
            self._post("班中用餐:" + plan["id"], -cost, title, now)
        if food in {"吃便当", "吃留餐", "现做现吃"}:
            self._apply_food(food)
        return {"kind": "meal", "title": title, "end": now.isoformat(), "food": food, "cost": cost}

    def settle_food(self, plan):
        """把本次实际买入、做成或吃掉的餐数记入冰箱。"""
        food, bought = plan.get("food", ""), plan.get("groceries", 0)
        if bought or food in {"做好留餐", "现做现吃", "吃留餐", "带便当", "吃便当"}:
            experience = self.store.get("experience", plan["experience_id"])
            if "家中余粮" not in experience["details"]:
                title = "" if plan.get("session_id") else plan.get("title", "")
                take_on = ""
                if food == "做好留餐" and title and not plan.get("participants"):
                    purpose = title + " " + (plan.get("motivation") or "")
                    if (re.search(r"便当|带(?:去|到|着上)[^，。]{0,8}(?:吃|班|课)|轮休.{0,6}吃", purpose)
                            and not re.search(r"在家里?吃|回家吃|下班后吃|留在家|不带|给(?!自己).{1,6}(?:做|带|的便当)", purpose)):
                        day = date.fromisoformat(plan["start"][:10])
                        if re.search("明天|明早|明日|明午", purpose):
                            day += timedelta(days=1)
                        take_on = day.isoformat()
                pantry = self._apply_food(food, bought, title, take_on=take_on)
                experience["details"]["家中余粮"] = f"食材{pantry['raw']}餐，已做好{pantry['ready']}餐"
                if food in {"带便当", "吃便当"}:
                    experience["details"]["随身便当"] = "已装好一份" if food == "带便当" else "已经吃完"
                self.store.put("experience", experience)

    def settle(self, plan, now):
        """随完成记录在同一个事务里记账。"""
        self.settle_food(plan)
        fare = sum(leg.get("fare", 0) for leg in (plan.get("route") or {}).get("legs", []))
        cost = plan.get("cost", 0) + fare
        if cost or plan.get("pay"):
            experience = self.store.get("experience", plan["experience_id"])
            if cost:
                experience["details"]["生活支出"] = f"{cost}{self.currency_name}"
            if plan.get("pay"):
                experience["details"]["工作报酬"] = f"{plan['pay']}{self.currency_name}"
            self.store.put("experience", experience)
        if plan.get("purchase_request"):
            request = self.store.get("money_request", plan["purchase_request"])
            request["purchased_at"] = now.isoformat()
            self.store.put("money_request", request)
        if fare and self.store.find("payment", "车费:" + plan["id"]):
            cost -= fare
        if cost:
            self._post("消费:" + plan["id"], -cost, plan["title"], now, plan.get("session_id", ""))
        amount = plan.get("pay", 0)
        if amount and self._post("工钱:" + plan["id"], amount, plan["title"], now, plan.get("session_id", "")):
            available = min(amount, self.account()["balance"])
            debts = [r for r in self.store.all("money_request") if r["status"] == "借入"]
            def received_at(row):
                payment = self.store.find("payment", "来款:" + row["id"])
                return payment["at"] if payment else row["date"]
            for request in sorted(debts, key=received_at):
                if available <= 0:
                    break
                paid = min(request["owed"], available)
                self._post("还款:" + plan["id"] + ":" + request["id"], -paid, "归还借款 · " + request["title"], now, request["session"], request["user"])
                request["owed"] -= paid
                request["updated_at"] = now.isoformat()
                available -= paid
                if not request["owed"]:
                    request["status"] = "已还清"
                self.store.put("money_request", request)
        if amount or cost:
            self.settle_monthly_bills(now, reserved=0)

    def planning_note(self, now):
        rows = [r for r in self.store.all("money_request") if r["date"] == now.date().isoformat() and not r["source_session"] and not r.get("purchased_at") and not r["purpose"].startswith(("房租:", "生活杂费:", "通勤:"))]
        if not rows:
            return "暂无"
        row = rows[-1]
        return f"{row['title']}预计{row['price']}{self.currency_name}，{row['status']}。决定去办时沿用原活动标题，手头紧可安排免费的活动。"

    def purchase_for(self, session, title, continuation_id):
        return next((r["id"] for r in reversed(self.store.all("money_request"))
                     if r["source_session"] == session and r["purpose"] == (continuation_id or title)
                     and not r.get("purchased_at") and r["status"] in {"借入", "赠予", "已够用", "已还清"}), "")

    def need(self, title, price, session, now, continuation_id=""):
        with self.store.db:
            self._need(title, price, session, now, continuation_id)

    def _need(self, title, price, session, now, continuation_id):
        balance = self.account()["balance"]
        if price <= balance:
            return
        rows = self.store.all("money_request")
        today = now.date().isoformat()
        purpose = continuation_id or title
        if any(r["status"] == "答应稍后给" or r["date"] == today or
               (r["source_session"] == session and r["purpose"] == purpose and r["status"] in {"已过期", "已婉拒", "待询问"})
               for r in rows):
            return
        self.store.put("money_request", {"id": uuid4().hex[:12], "title": title, "price": price,
            "date": today, "purpose": purpose, "source_session": session, "session": "", "user": "", "status": "待询问",
            "amount": price - balance, "owed": 0})

    def refresh(self, now):
        with self.store.db:
            self.settle_monthly_bills(now)
            balance = self.account()["balance"]
            for row in self.store.all("money_request"):
                if row["status"] in {"待询问", "答应稍后给"}:
                    if row["price"] <= balance:
                        row["status"] = "已够用"
                    elif row["status"] == "待询问" and row["date"] < now.date().isoformat():
                        row["status"] = "已过期"
                    else:
                        continue
                    row["updated_at"] = now.isoformat()
                    self.store.put("money_request", row)

    def request_summaries(self):
        """展示当前缺口，保留原申请金额用于核对尚未发送的借款通知。"""
        rows = self.store.all("money_request")
        balance = self.account()["balance"]
        for row in rows:
            if row["status"] in {"待询问", "答应稍后给"}:
                row["amount"] = min(row["amount"], max(0, row["price"] - balance))
        return rows

    def pending(self, now):
        return [r for r in self.store.all("money_request") if r["date"] == now.date().isoformat()
                and r["status"] == "待询问" and r["price"] > self.account()["balance"]]

    def notice(self, request, session, user):
        # 查找私聊对象期间，其他会话可能已经认领了这笔借款。
        with self.store.db:
            request = self.store.find("money_request", request["id"])
            if (not request or request["status"] != "待询问" or request["source_session"] not in ("", session)
                    or request["session"] not in ("", session) or request["user"] not in ("", user)):
                return None
            gap = request["price"] - self.account()["balance"]
            if request["session"]:
                gap = min(gap, request["amount"])
            if gap <= 0:
                return None
            request.update(session=session, user=user, amount=gap)
            self.store.put("money_request", request)
        return ("wallet:" + request["id"], f"{request['title']}还差{gap}{self.currency_name}，能借我一下吗？下次领了工钱就还你。", None)

    def current_notice(self, receipt, now):
        key = receipt.get("record_id", "")
        if key.startswith("installment:"):
            _, remaining, loan_id = key.split(":", 2)
            loan = self.store.find("money_request", loan_id)
            return bool(loan and loan["session"] == receipt["session"] and str(loan["owed"]) == remaining)
        if not key.startswith("wallet:"):
            return True
        request = self.store.get("money_request", key.split(":", 1)[1])
        return (request["session"] == receipt["session"] and request["status"] == "待询问"
                and request["date"] == now.date().isoformat()
                and request["amount"] <= request["price"] - self.account()["balance"])

    def commute_requests(self, session, user, now):
        balance = self.account()["balance"]
        offers = []
        for plan in self.store.all("plan"):
            trip = plan.get("commute")
            if not trip or plan["status"] != "blocked" or plan["session_id"] not in ("", session):
                continue
            key = "通勤:" + plan["id"]
            gap = trip["fare"] - balance
            if gap <= 0 or plan["end"] < now.isoformat() or self.store.find("money_request", key):
                continue
            offers.append({"id": key, "title": plan["title"] + "的车费", "price": trip["fare"], "amount": gap,
                           "purpose": key, "source_session": plan["session_id"], "session": session, "user": user,
                           "date": now.date().isoformat(), "status": "待询问", "owed": 0, "departure": trip["departure"]})
        return sorted(offers, key=lambda row: row["departure"])

    def respond(self, key, session, user, action, now, amount=0, transfer_id=None):
        row = self.store.find("money_request", key)
        if row is None and key.startswith("通勤:"):
            row = next((r for r in self.commute_requests(session, user, now) if r["id"] == key), None)
        if row is None:
            raise ValueError("当前私聊没有这笔待处理的借款")
        if (row["session"], row["user"]) != (session, user):
            raise ValueError("请选择当前私聊的借款")
        if row["status"] not in {"待询问", "答应稍后给"}:
            return row
        if key.startswith("通勤:"):
            if action not in {"lend", "give"}:
                raise ValueError("等对方确认借出或赠予车费时再入账")
            plan = self.store.get("plan", key.split(":", 1)[1])
            commute = plan.get("commute")
            if plan["status"] != "blocked" or not commute or now.isoformat() > commute["departure"]:
                raise ValueError("这班车费已经用不上了，先调整排班或路线")
            row.update(date=now.date().isoformat(), price=commute["fare"])
            if action in {"lend", "give"} and amount and amount != row["price"] - self.account()["balance"]:
                raise ValueError("请按当前班次所差的车费确认金额")
        if row["price"] <= self.account()["balance"] or (row["date"] != now.date().isoformat() and row["status"] == "待询问"):
            raise ValueError("这笔生活费已经够用或申请已过期")
        status = {"promise": "答应稍后给", "lend": "借入", "give": "赠予", "decline": "已婉拒"}[action]
        with self.store.db:
            if action in {"lend", "give"}:
                limit = min(row["amount"], row["price"] - self.account()["balance"])
                if amount < 0 or amount > limit:
                    raise ValueError(f"这笔生活费还差{limit}{self.currency_name}，请核对金额")
                if transfer_id:
                    if any(r["session"] == session and r["user"] == user and r.get("transfer_id") == transfer_id
                           for r in self.store.all("money_request")):
                        raise ValueError("这条消息的来款已入账")
                    row["transfer_id"] = transfer_id
                row["amount"] = amount or limit
                self._post("来款:" + key, row["amount"], status + " · " + row["title"], now, session, user)
            row.update(status=status, owed=row["amount"] if action == "lend" else 0, updated_at=now.isoformat())
            self.store.put("money_request", row)
            if action in {"lend", "give"}:
                self.settle_monthly_bills(now)
            return row
