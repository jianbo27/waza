"""Two related tasks, two sessions, one toolbox: the second session reuses the tool the first one made.

    python examples/orders.py            # a real model (WAZA_MODEL, default anthropic/claude-opus-5-5)
    python examples/orders.py --mock     # offline, with scripted replies
"""

import argparse
import tempfile

from waza import Agent
from waza.models import Mock

ORDERS = [
    {"id": 1, "customer": "c1", "region": "NA", "status": "paid", "amount": 120, "refund": 0},
    {"id": 2, "customer": "c2", "region": "NA", "status": "paid", "amount": 80, "refund": 20},
    {"id": 3, "customer": "c3", "region": "EU", "status": "paid", "amount": 200, "refund": 0},
    {"id": 4, "customer": "c1", "region": "NA", "status": "void", "amount": 50, "refund": 0},
    {"id": 5, "customer": "c4", "region": "EU", "status": "paid", "amount": 90, "refund": 10},
    {"id": 6, "customer": "c3", "region": "EU", "status": "paid", "amount": 40, "refund": 0},
]

CUSTOMERS = [
    {"id": "c1", "name": "Ada", "tier": "gold"},
    {"id": "c2", "name": "Ben", "tier": "silver"},
    {"id": "c3", "name": "Chen", "tier": "gold"},
    {"id": "c4", "name": "Dee", "tier": "silver"},
]


def get_orders():
    """All orders: dicts with id, customer, region, status, amount, refund."""
    return [dict(o) for o in ORDERS]


def get_customers():
    """All customers: dicts with id, name, tier."""
    return [dict(c) for c in CUSTOMERS]


TOOLS = {"get_orders": get_orders, "get_customers": get_customers}

TASKS = [
    "What is the net revenue (amount minus refund) of paid orders in NA?",
    "What is the net revenue of paid EU orders from gold-tier customers?",
]

# Scripted replies for --mock: what a model might write in each session.
FIRST = [
    "```python\n"
    "def net_revenue(orders, region):\n"
    '    """Net revenue (amount minus refund) of paid orders in a region."""\n'
    "    return sum(o['amount'] - o['refund'] for o in orders if o['status'] == 'paid' and o['region'] == region)\n"
    "net_revenue(get_orders(), 'NA')\n"
    "```",
    "Net revenue by region will come up again, so I'll keep it.\n"
    "```python\n"
    'make_tool(net_revenue, """\n'
    "assert net_revenue([{'region': 'NA', 'status': 'paid', 'amount': 10, 'refund': 3}], 'NA') == 7\n"
    "assert net_revenue([{'region': 'EU', 'status': 'paid', 'amount': 10, 'refund': 0}], 'NA') == 0\n"
    "assert net_revenue([{'region': 'NA', 'status': 'void', 'amount': 10, 'refund': 0}], 'NA') == 0\n"
    '""")\n'
    "```",
    "Net revenue of paid NA orders: 180.",
]
SECOND = [
    "```python\n"
    "gold = {c['id'] for c in get_customers() if c['tier'] == 'gold'}\n"
    "net_revenue([o for o in get_orders() if o['customer'] in gold], 'EU')\n"
    "```",
    "Net revenue of paid EU orders from gold-tier customers: 240.",
]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mock", action="store_true", help="run offline with scripted replies")
    p.add_argument("-m", "--model", help="provider/model")
    a = p.parse_args()

    home = tempfile.mkdtemp(prefix="waza-example-")
    scripts = [FIRST, SECOND]
    for i, task in enumerate(TASKS):
        model = Mock(scripts[i]) if a.mock else a.model
        agent = Agent(model=model, tools=TOOLS, home=home)  # a new session each time; only the toolbox carries over
        r = agent.run(task)
        print(f"task {i + 1}: {task}")
        print(f"  answer:  {r.answer}")
        print(f"  turns:   {r.turns}, code blocks: {r.actions}")
        print(f"  made:    {', '.join(r.made) or '-'}")
        print(f"  used:    {', '.join(r.used) or '-'}")
    print(f"toolbox: {home}/tools")


if __name__ == "__main__":
    main()
