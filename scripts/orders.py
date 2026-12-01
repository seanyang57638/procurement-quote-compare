"""Price confirmed purchase orders and compare complete SKU allocations."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from heapq import heappop, heappush
from itertools import combinations
from typing import Optional

from pricing import OK, ZERO, add_issue, assess, by_id, canonical, classify_rows, money, number

DEFAULT_LIMIT = 150_000
STRATEGIES = ("可合可拆", "逐项分别下单", "一家一单", "至少两家分单")


def amount(raw, field):
    value = number(raw)
    if value is None or value < 0:
        raise ValueError(f"{field}需要明确的非负金额")
    return value


@dataclass
class Policy:
    record: dict
    problem: str = ""
    minimum: Decimal = ZERO
    bands: tuple = ()
    freight: Decimal = ZERO
    free_at: Optional[Decimal] = None
    basis: str = ""
    fee: Decimal = ZERO

    @property
    def id(self):
        return self.record["id"]

    @property
    def once(self):
        return self.record.get("usage") == "每批限一单"

    def read_prices(self):
        r = self.record
        if r.get("pending"):
            raise ValueError(str(r["pending"]))
        known = {"id","supplier","quotes","scope","usage","min_goods","discounts","freight",
                 "fee","source","raw","pending"}
        unknown = set(r) - known
        if unknown:
            raise ValueError("有尚未核算的订单字段：" + "、".join(sorted(unknown)))
        if not all(isinstance(r.get(k),str) and r[k].strip() for k in ("source","raw")):
            raise ValueError("缺少供应商条款来源或原文")
        if r.get("usage") not in ("每单可用","每批限一单"):
            raise ValueError("订单条款适用次数待确认")
        self.minimum = amount(r.get("min_goods"), "折前货款起订额")
        self.fee = amount(r.get("fee"), "每单含税附加费")
        freight = r.get("freight")
        if not isinstance(freight, dict) or "free_at" not in freight:
            raise ValueError("请明确基础运费及免邮门槛，无免邮时 free_at 填 null")
        if set(freight) - {"flat","free_at","basis"}:
            raise ValueError("运费含其他计费条件，请核实该篮商品的完整运费规则")
        self.freight = amount(freight.get("flat"), "每单含税运费")
        if freight["free_at"] is not None:
            self.free_at = amount(freight["free_at"], "免邮门槛")
            self.basis = freight.get("basis")
            if self.basis not in ("折前货款","折后货款"):
                raise ValueError("免邮门槛按折前还是折后货款判定待确认")
        tiers = r.get("discounts")
        if not isinstance(tiers, list):
            raise ValueError("请明确整单优惠，无整单优惠时 discounts 填 []")
        bands = {}
        for tier in tiers:
            if not isinstance(tier, dict):
                raise ValueError("整单优惠档须为对象")
            if set(tier) - {"at","rate_off","amount_off"}:
                raise ValueError("优惠档含其他适用条件，请核实是否可计入")
            threshold = amount(tier.get("at"), "优惠起点")
            forms = [key for key in ("rate_off","amount_off") if key in tier]
            if len(forms) != 1 or threshold in bands:
                raise ValueError("同一门槛只能有一档满减或折扣")
            form = forms[0]
            value = amount(tier[form], "优惠金额或减免比例")
            if form == "rate_off" and value > 1:
                raise ValueError("减免比例须在 0 和 1 之间")
            if form == "amount_off" and value > threshold:
                raise ValueError("满减金额超过该档货款门槛，请确认规则")
            bands[threshold] = (form, value)
        self.bands = tuple((at, *bands[at]) for at in sorted(bands, reverse=True))


def read_terms(result, terms):
    if not isinstance(terms,dict):
        raise ValueError("合单条款文件须为对象")
    for field, label in (("currency","币种"),("destination","收货地")):
        if canonical(terms.get(field)) != canonical(result[field]):
            raise ValueError(f"合单条款的{label}与采购需求不一致")
    items = {s["item"]["sku"]:s["item"] for s in result["summary"]}
    scope = terms.get("skus", list(items))
    if (not isinstance(scope,list) or not scope or not all(isinstance(x,str) and x in items for x in scope)
            or len(set(scope)) != len(scope)):
        raise ValueError("skus 需要不重复且存在于需求单的 SKU")
    quotes = {r["q"]["id"]:r for r in result["rows"]}
    policies = []
    owners = {}
    for record in by_id(terms.get("policies"),"id","订单条款").values():
        ids = record.get("quotes")
        if not isinstance(ids,list) or not ids or not all(isinstance(x,str) for x in ids):
            raise ValueError(f"{record['id']} 需要列出适用的报价号")
        if record.get("scope") not in ("全部订单","仅合单"):
            raise ValueError(f"{record['id']} 须区分全部订单与仅合单")
        if not canonical(record.get("supplier")):
            raise ValueError(f"{record['id']} 缺供应商")
        policy = Policy(record)
        for ref in ids:
            if ref not in quotes or canonical(quotes[ref]["q"].get("supplier")) != canonical(record["supplier"]):
                raise ValueError(f"{policy.id} 的报价 {ref} 不存在或供应商不一致")
            if ref in owners:
                raise ValueError(f"{ref} 被重复分入履约组，需核实适用条款")
            owners[ref] = policy
        try:
            policy.read_prices()
        except ValueError as exc:
            policy.problem = str(exc)
        policies.append(policy)
    return {k:items[k] for k in scope}, policies, owners


@dataclass
class Order:
    supplier: str
    rule: str
    once: bool
    rows: tuple
    goods: Decimal
    discount: Decimal
    freight: Decimal
    fee: Decimal
    note: str

    @property
    def total(self):
        return self.goods - self.discount + self.freight + self.fee

    @cached_property
    def key(self):
        return canonical(self.supplier), self.rule, tuple(r["q"]["id"] for r in self.rows)


def price_group(policy, rows):
    if not rows or policy.problem or (len(rows) == 1 and policy.record["scope"] == "仅合单"):
        return None
    goods = sum((r["goods"] for r in rows), ZERO)
    if goods < policy.minimum:
        return None
    discount = ZERO
    notes = []
    for threshold, mode, value in policy.bands:
        if goods >= threshold:
            discount = money(goods * value if mode == "rate_off" else value)
            notes.append(f"满 {threshold:f} 减 {discount:.2f}")
            break
    basis = goods - discount if policy.basis == "折后货款" else goods
    shipping = money(policy.freight)
    if policy.free_at is not None:
        free = basis >= policy.free_at
        if free:
            shipping = ZERO
        notes.append(f"{policy.basis} {basis:.2f}，免邮门槛 {policy.free_at:f}，" + ("已免邮" if free else "未达门槛"))
    else:
        notes.append("运费按每单核收")
    return Order(policy.record["supplier"], policy.id, policy.once, tuple(rows), goods, discount,
                 shipping, money(policy.fee), "。".join(notes))


def options(result, items, policies, owners):
    """Revalidate product eligibility using confirmed order charges, retaining original price holds."""
    source = [r for r in result["rows"] if r["q"].get("sku") in items]
    assessed = []
    for raw in source:
        q = raw["q"]
        policy = owners.get(q["id"])
        proposed = q
        if policy and not policy.problem:
            proposed = dict(q,freight={"mode":"整单","amount":policy.freight},
                            extra_fee={"name":"订单附加费","amount":policy.fee})
        checked = assess(proposed,items[q["sku"]],result)
        if policy and policy.problem and policy.record["scope"] == "全部订单":
            add_issue(checked,"order_terms","订单条款待核",policy.problem)
        assessed.append(checked)
    classify_rows(assessed,result["threshold"])
    singles = []
    group_rows = defaultdict(list)
    changes = []
    for original, managed in zip(source, assessed):
        q = original["q"]
        policy = owners.get(q["id"])
        old_price_hold = any(issue["field"] == "price" for issue in original["issues"])
        new_price_hold = any(issue["field"] == "price" for issue in managed["issues"])
        if original["status"] == OK and not new_price_hold and (not policy or policy.record["scope"] == "仅合单"):
            singles.append(Order(q["supplier"], "", False, (original,), original["goods"], ZERO,
                                 original["ship"], original["fee"], "按单项报价独立下单"))
        if policy and not policy.problem:
            if managed["status"] == OK and not old_price_hold:
                # Keep the original quote and evidence on the allocation line.
                managed["q"] = q
                group_rows[policy.id].append(managed)
                if original["status"] != OK:
                    changes.append((policy.id,q["id"],"订单费用已核", "运费及附加费使用已确认的订单条款"))
            else:
                reasons = [i["reason"] for i in managed["issues"]]
                if old_price_hold and not new_price_hold:
                    reasons.append("原报价有待核异常单价")
                changes.append((policy.id,q["id"],"报价未入选","、".join(reasons)))
    for p in policies:
        rows = group_rows[p.id]
        if p.problem or not rows:
            continue
        rows.sort(key=lambda r:r["q"]["id"])
        available = sum((r["goods"] for r in rows),ZERO)
        if available < p.minimum:
            changes.append((p.id,"","未达起订额",f"本次符合规格的货款至多 {available:.2f}，整单起订额 {p.minimum:f}"))
        for row in rows:
            order = price_group(p, (row,))
            if order:
                singles.append(order)
            elif p.record["scope"] == "全部订单" and available >= p.minimum and row["goods"] < p.minimum:
                changes.append((p.id,row["q"]["id"],"单购未达起订额",
                                f"单买货款 {row['goods']:.2f}，须与同组其他商品凑足 {p.minimum:f} 才能下单"))
    return singles, group_rows, changes


@dataclass
class Plan:
    orders: tuple
    cost: Decimal
    vendor: str
    separate: bool
    keys: tuple

    @property
    def preference(self):
        return self.cost, len(self.orders), self.keys


EMPTY = Plan((), ZERO, "", True, ())


def one_order(order):
    return Plan((order,), order.total, canonical(order.supplier), len(order.rows) == 1, (order.key,))


def join(a, b):
    if not a.orders:
        return b
    if not b.orders:
        return a
    orders = tuple(sorted(a.orders + b.orders, key=lambda o:o.key))
    return Plan(orders, a.cost + b.cost, a.vendor if a.vendor == b.vendor else "",
                a.separate and b.separate, tuple(o.key for o in orders))


def retain(frontier, plan):
    # More expensive plans of the same supplier class cannot improve a later component.
    signature = plan.separate, plan.vendor
    current = frontier.get(signature)
    if current is None or plan.preference < current.preference:
        frontier[signature] = plan


class LimitReached(Exception):
    pass


class Budget:
    def __init__(self, limit):
        self.left = limit

    def spend(self, n=1):
        self.left -= n
        if self.left < 0:
            raise LimitReached


def components(items, group_rows):
    # Only SKUs sharing a confirmed fulfillment group can affect each other's charge.
    parent = {sku:sku for sku in items}

    def root(sku):
        while sku != parent[sku]:
            parent[sku] = parent[parent[sku]]
            sku = parent[sku]
        return sku

    for rows in group_rows.values():
        if rows:
            first = root(rows[0]["q"]["sku"])
            for row in rows[1:]:
                parent[root(row["q"]["sku"])] = first
    groups = defaultdict(list)
    for sku in items:
        groups[root(sku)].append(sku)
    return list(groups.values())


def cheapest(plans):
    return min(plans, key=lambda p:p.preference, default=None)


def seed_plans(skus, singles, groups):
    choices = defaultdict(list)
    for order in singles:
        choices[order.rows[0]["q"]["sku"]].append(order)
    for options_ in choices.values():
        options_.sort(key=lambda o:(o.total,o.key))

    def complete(first=None):
        picked = [first] if first else []
        used = {first.rule} if first and first.once else set()
        covered = {r["q"]["sku"] for r in first.rows} if first else set()
        for sku in skus:
            if sku in covered:
                continue
            order = next((o for o in choices[sku] if not o.once or o.rule not in used), None)
            if not order:
                return None
            picked.append(order)
            if order.once:
                used.add(order.rule)
        orders = tuple(sorted(picked,key=lambda o:o.key))
        vendors = {canonical(o.supplier) for o in orders}
        vendor = next(iter(vendors)) if len(vendors) == 1 else ""
        return Plan(orders,sum((o.total for o in orders),ZERO),vendor,
                    all(len(o.rows) == 1 for o in orders),tuple(o.key for o in orders))

    frontier = {}
    baseline = complete()
    if baseline:
        retain(frontier,baseline)
    # Distinguish a proven singleton minimum from a feasible greedy completion when a use limit binds.
    missing = any(not choices[sku] for sku in skus)
    lower = None if missing else sum((choices[sku][0].total for sku in skus),ZERO)
    baseline_proved = missing or (baseline is not None and baseline.cost == lower)
    for order in groups:
        candidate = complete(order)
        if candidate:
            retain(frontier,candidate)
    # Try a different supplier even if the unconstrained seed picked the same one for every SKU.
    if baseline and baseline.vendor and len(skus) > 1:
        alternatives = sorted(((o.total-options_[0].total,o.key,o) for options_ in choices.values()
                               for o in options_ if canonical(o.supplier) != baseline.vendor),
                              key=lambda entry:entry[:2])
        # Seeds are only a fallback. The exact search examines all alternatives within its budget.
        for _,_,order in alternatives[:8]:
            candidate = complete(order)
            if candidate and not candidate.vendor:
                retain(frontier,candidate)
                break
    return frontier, baseline_proved


def solve_component(skus, singles, rules, group_rows, budget):
    if len(skus) == 1:
        frontier = {}
        for order in singles:
            retain(frontier,one_order(order))
        return frontier, True, True, cheapest(frontier.values())
    bits = {sku:1 << i for i,sku in enumerate(skus)}
    full = (1 << len(skus)) - 1
    groups = []
    for rule in rules:
        rows = group_rows[rule.id]
        order = price_group(rule,rows) if len(rows) > 1 else None
        if order:
            groups.append(order)
    seeds, baseline_proved = seed_plans(skus,singles,groups)
    one = cheapest(one_order(o) for o in singles + groups if len(o.rows) == len(skus))
    try:
        choices = [[] for _ in skus]
        limited = {p.id:1 << i for i,p in enumerate(p for p in rules if p.once)}

        def register(order):
            if order is None:
                return
            mask = sum(bits[r["q"]["sku"]] for r in order.rows)
            option = mask, limited.get(order.rule,0), one_order(order)
            for row in order.rows:
                i = bits[row["q"]["sku"]].bit_length() - 1
                choices[i].append(option)

        for order in singles + groups:
            register(order)
        for rule in rules:
            rows = group_rows[rule.id]
            # Full groups and singletons were already priced, even when search must be bounded.
            if len(rows) > 2 and (1 << len(rows)) - len(rows) - 2 > budget.left:
                raise LimitReached
            for n in range(2,len(rows)):
                for subset in combinations(rows,n):
                    budget.spend()
                    register(price_group(rule,subset))

        # Masks increase at each transition. Anchor each step on the first uncovered SKU
        # so that order permutations do not duplicate a plan. A once-only policy is a resource.
        states = {0:{0:{(True,""):EMPTY}}}
        queue = [0]
        while queue:
            covered = heappop(queue)
            active = states.pop(covered)
            if covered == full:
                accepted = {}
                for candidates in active.values():
                    for plan in candidates.values():
                        retain(accepted,plan)
                return accepted, True, True, one
            missing = full ^ covered
            anchor = (missing & -missing).bit_length() - 1
            for mask, token, order_plan in choices[anchor]:
                budget.spend()
                if mask & covered:
                    continue
                nxt = covered | mask
                for used, previous in active.items():
                    if token & used:
                        continue
                    if nxt not in states:
                        states[nxt] = {}
                        heappush(queue,nxt)
                    frontier = states[nxt].setdefault(used | token,{})
                    for plan in previous.values():
                        budget.spend()
                        retain(frontier,join(plan,order_plan))
        return {}, True, True, one
    except LimitReached:
        return seeds, False, baseline_proved, one


def plan_orders(result, terms, search_limit=DEFAULT_LIMIT):
    if type(search_limit) is not int or search_limit < 1:
        raise ValueError("组合搜索预算须为正整数")
    items, policies, owners = read_terms(result,terms)
    singles, grouped, changes = options(result,items,policies,owners)
    parts = components(items,grouped)
    budget = Budget(search_limit)
    frontier = {(True,""):EMPTY}
    exact = separate_exact = True
    single_plan = None
    for skus in parts:
        selected = set(skus)
        local_singles = [o for o in singles if o.rows[0]["q"]["sku"] in selected]
        local_rules = [p for p in policies if grouped[p.id] and grouped[p.id][0]["q"]["sku"] in selected]
        local, solved, singleton_solved, single = solve_component(skus,local_singles,local_rules,grouped,budget)
        if len(parts) == 1:
            single_plan = single
        exact = exact and solved
        separate_exact = separate_exact and singleton_solved
        combined = {}
        for a in frontier.values():
            for b in local.values():
                retain(combined,join(a,b))
        frontier = combined
    separate = cheapest(p for p in frontier.values() if p.separate)
    mixed = cheapest(p for p in frontier.values() if not p.vendor)
    best = cheapest(frontier.values())
    cases = dict(zip(STRATEGIES,[(best,exact),(separate,separate_exact),(single_plan,True),(mixed,exact)]))
    return dict(cases=cases, policies=policies, changes=changes, skus=list(items),
                exact=exact, limit=search_limit, currency=result["currency"], destination=result["destination"])
