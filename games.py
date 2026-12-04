"""Вся игровая математика — только на сервере. RTP читается из БД и нигде не отдаётся клиенту.

Принцип: игроку показываются «честные» множители/шансы, а реальная вероятность
выигрыша умножается на RTP, поэтому матожидание любой стратегии = RTP.
"""
import math
import random
import time

import config
import db
from db import GameError

rng = random.SystemRandom()


def _bet(bet):
    if isinstance(bet, bool) or not isinstance(bet, int) or not config.MIN_BET <= bet <= config.MAX_BET:
        raise GameError(f"Ставка: от {config.MIN_BET} до {config.MAX_BET}")


# ---------------- Коинфлип ----------------
def coinflip(uid, bet, side):
    _bet(bet)
    if side not in ("heads", "tails"):
        raise GameError("Выберите сторону")
    rtp = db.get_rtp()
    with db.tx() as c:
        db.take_bet(c, uid, "coinflip", bet)
        win = rng.random() < rtp / 2  # выплата x2 -> EV = rtp
        result = side if win else ("tails" if side == "heads" else "heads")
        payout = bet * 2 if win else 0
        db.pay(c, uid, "coinflip", bet, payout, {"side": side, "result": result})
        return {"win": win, "result": result, "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Апгрейдер ----------------
def upgrader(uid, bet, chance):
    _bet(bet)
    if isinstance(chance, bool) or not isinstance(chance, (int, float)) or not 1 <= chance <= 90:
        raise GameError("Шанс: от 1% до 90%")
    chance = round(float(chance), 1)
    mult = round(100 / chance, 2)
    rtp = db.get_rtp()
    with db.tx() as c:
        db.take_bet(c, uid, "upgrader", bet)
        win = rng.random() < rtp / mult  # EV = rtp
        payout = int(bet * mult) if win else 0
        pos = rng.uniform(0, chance) if win else rng.uniform(chance, 100)
        db.pay(c, uid, "upgrader", bet, payout, {"chance": chance, "mult": mult})
        return {"win": win, "mult": mult, "pos": round(pos, 2), "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Плинко ----------------
PLINKO_ROWS = (8, 10, 12)
_RISK = {"low": (0.4, 2.0), "medium": (0.3, 3.0), "high": (0.2, 4.5)}  # (минимум в центре, крутизна)


def _plinko_table(n, risk):
    floor_, k = _RISK[risk]
    probs = [math.comb(n, i) / 2 ** n for i in range(n + 1)]
    shape = [(abs(i - n / 2) / (n / 2)) ** k for i in range(n + 1)]
    a = (0.99 - floor_) / sum(p * s for p, s in zip(probs, shape))  # базовый EV таблицы = 0.99
    return [round(floor_ + a * s, 2) for s in shape], probs


PLINKO = {(n, r): _plinko_table(n, r) for n in PLINKO_ROWS for r in _RISK}


def plinko_config():
    return {f"{n}:{r}": t[0] for (n, r), t in PLINKO.items()}


def plinko(uid, bet, rows, risk):
    _bet(bet)
    if rows not in PLINKO_ROWS or risk not in _RISK:
        raise GameError("Неверные параметры")
    table, probs = PLINKO[(rows, risk)]
    r0 = sum(p * m for p, m in zip(probs, table))
    m_min = min(table)
    idx_min = table.index(m_min)
    rtp = db.get_rtp()
    # смесь: с вероятностью q — настоящий плинко, иначе — в «худшую» лунку. EV = rtp
    q = 1.0 if r0 <= m_min else min(1.0, max(0.0, (rtp - m_min) / (r0 - m_min)))
    with db.tx() as c:
        db.take_bet(c, uid, "plinko", bet)
        if rng.random() < q:
            path = [rng.randint(0, 1) for _ in range(rows)]
        else:
            path = [1] * idx_min + [0] * (rows - idx_min)
            rng.shuffle(path)
        slot = sum(path)
        mult = table[slot]
        payout = int(bet * mult)
        db.pay(c, uid, "plinko", bet, payout, {"rows": rows, "risk": risk, "slot": slot, "mult": mult})
        return {"path": path, "slot": slot, "mult": mult, "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Мины ----------------
N = 25


def mines_mult(k, m):
    x = 1.0
    for i in range(k):
        x *= (N - i) / (N - m - i)
    return min(1000.0, math.floor(x * 100) / 100)


def mines_start(uid, bet, m):
    _bet(bet)
    if isinstance(m, bool) or not isinstance(m, int) or not 1 <= m <= 24:
        raise GameError("Мин: от 1 до 24")
    with db.tx() as c:
        if db.get_active(c, uid, "mines"):
            raise GameError("Игра уже идёт")
        db.take_bet(c, uid, "mines", bet)
        db.set_active(c, uid, "mines", bet, {"mines": rng.sample(range(N), m), "opened": [], "m": m})
        return {"balance": db.bal(c, uid), "next_mult": mines_mult(1, m)}


def mines_state(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "mines")
        if not a:
            return {"active": False}
        d = a["data"]
        k = len(d["opened"])
        return {"active": True, "bet": a["bet"], "m": d["m"], "opened": d["opened"],
                "mult": mines_mult(k, d["m"]) if k else 1.0, "next_mult": mines_mult(k + 1, d["m"])}


def mines_open(uid, cell):
    if isinstance(cell, bool) or not isinstance(cell, int) or not 0 <= cell < N:
        raise GameError("Неверная ячейка")
    rtp = db.get_rtp()
    with db.tx() as c:
        a = db.get_active(c, uid, "mines")
        if not a:
            raise GameError("Нет активной игры")
        d, bet = a["data"], a["bet"]
        if cell in d["opened"]:
            raise GameError("Ячейка уже открыта")
        mines = set(d["mines"])
        hit = cell in mines
        if not hit and not d["opened"] and rng.random() >= rtp:
            # «скрытый» эдж на первом шаге: безопасная клетка превращается в мину
            mines.discard(rng.choice(sorted(mines)))
            mines.add(cell)
            hit = True
        if hit:
            db.del_active(c, uid, "mines")
            db.pay(c, uid, "mines", bet, 0, {"m": d["m"], "opened": len(d["opened"])})
            return {"safe": False, "finished": True, "mines": sorted(mines), "payout": 0, "balance": db.bal(c, uid)}
        d["opened"].append(cell)
        k = len(d["opened"])
        mult = mines_mult(k, d["m"])
        if k == N - d["m"]:  # открыты все безопасные — автозабор
            payout = int(bet * mult)
            db.del_active(c, uid, "mines")
            db.pay(c, uid, "mines", bet, payout, {"m": d["m"], "opened": k, "mult": mult})
            return {"safe": True, "finished": True, "mult": mult, "mines": sorted(mines),
                    "payout": payout, "balance": db.bal(c, uid)}
        db.set_active(c, uid, "mines", bet, d, a["started"])
        return {"safe": True, "finished": False, "mult": mult, "next_mult": mines_mult(k + 1, d["m"]),
                "balance": db.bal(c, uid)}


def mines_cashout(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "mines")
        if not a:
            raise GameError("Нет активной игры")
        d, bet = a["data"], a["bet"]
        k = len(d["opened"])
        if k == 0:
            raise GameError("Откройте хотя бы одну ячейку")
        mult = mines_mult(k, d["m"])
        payout = int(bet * mult)
        db.del_active(c, uid, "mines")
        db.pay(c, uid, "mines", bet, payout, {"m": d["m"], "opened": k, "mult": mult})
        return {"mines": sorted(d["mines"]), "mult": mult, "payout": payout, "balance": db.bal(c, uid)}


# ---------------- Краш ----------------
GROWTH = 0.12  # множитель(t) = e^(GROWTH * t)


def crash_mult(t):
    return math.floor(100 * math.exp(GROWTH * max(0.0, t))) / 100


def _crash_view(a):
    t = time.time() - a["started"]
    return t, crash_mult(t), a["data"]["cp"]


def crash_start(uid, bet):
    _bet(bet)
    crash_status(uid)  # закрыть «зависший» проигранный раунд
    rtp = db.get_rtp()
    u = rng.random()
    cp = min(1000.0, max(1.0, math.floor(100 * rtp / (1 - u)) / 100))  # P(cp>=x)=rtp/x -> EV = rtp
    with db.tx() as c:
        if db.get_active(c, uid, "crash"):
            raise GameError("Раунд уже идёт")
        db.take_bet(c, uid, "crash", bet)
        db.set_active(c, uid, "crash", bet, {"cp": cp})
        return {"status": "running", "elapsed": 0.0, "balance": db.bal(c, uid)}


def crash_status(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "crash")
        if not a:
            return {"status": "idle", "balance": db.bal(c, uid)}
        t, m, cp = _crash_view(a)
        if cp <= m:
            db.del_active(c, uid, "crash")
            db.pay(c, uid, "crash", a["bet"], 0, {"crash_point": cp})
            return {"status": "crashed", "crash_point": cp, "balance": db.bal(c, uid)}
        return {"status": "running", "elapsed": t, "bet": a["bet"], "balance": db.bal(c, uid)}


def crash_cashout(uid):
    with db.tx() as c:
        a = db.get_active(c, uid, "crash")
        if not a:
            raise GameError("Нет активного раунда")
        t, m, cp = _crash_view(a)
        db.del_active(c, uid, "crash")
        if cp <= m:
            db.pay(c, uid, "crash", a["bet"], 0, {"crash_point": cp})
            return {"status": "crashed", "crash_point": cp, "balance": db.bal(c, uid)}
        payout = int(a["bet"] * m)
        db.pay(c, uid, "crash", a["bet"], payout, {"mult": m, "crash_point": cp})
        return {"status": "cashed", "mult": m, "payout": payout, "crash_point": cp, "balance": db.bal(c, uid)}
