#!/usr/bin/env python3
"""
score.py: grade every generated program on a fixed test suite.

  python rig/score.py                 # score every call not yet scored
  python rig/score.py --workers 8
  python rig/score.py --config timing/x.json

How each skill is judged is set out, for a human to agree or change, in
docs/assessment.md. In short: each data set is split 80/20 once; skills
work from the 80% and are tested on the 20%; every program for a skill
faces the same test cases; each test case yields one number scaled so
that a no-effort answer earns the skill's baseline; Q is the mean over
test cases; any failure earns the baseline on every case.

Outputs, beside the calls log:
  scores.csv    one row per program: Q and what happened
  cases.jsonl   one line per program: the per-test-case numbers, which
                are what `same` compares across treatments
  external.jsonl  (with --external) one line per program: business-facing
                metrics per skill (precision, MAE, false-alarm rate...),
                listed in EXTERNAL below and docs/external-metrics.md. A
                program that fails gets what a no-effort stub program earns
                on the same test cases, as Q gives a failure the baseline.

Each program is graded in its own child process with a time limit.
Written with LLM help; experiment tooling, not part of treatment 7.
"""
import argparse, contextlib, csv, importlib.util, io, json, numbers, os
import random, re
import statistics as st, subprocess, sys, threading, time, zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RIG = Path(__file__).resolve().parent
sys.path.insert(0, str(RIG))
import run
from contract import BASELINE

FIELDS = "domain treatment trial step skill q n status detail secs dir".split()
LOCK = threading.Lock()

PAIRS, ORDERS, RUNS, BUDGET = 200, 100, 30, 50
COPIES, INJECT, TOP = 10, 10, 20
POOL = 150                 # rows per choose/race run
CAP_TRAIN, CAP_TEST = 2000, 400


class Invalid(Exception):
  "The skill answered, but outside the rules."


def read(path):
  rows = [r for r in csv.reader(open(path, encoding="utf8")) if r]
  return [c.strip() for c in rows[0]], rows[1:]


class Data:
  "Train rows (what skills learn from) and test rows (what they face)."
  def __init__(i, train, test, levers=()):
    i.header, a = read(train)
    i.train = train
    _, b = read(test)
    i.num = [c[0].isupper() for c in i.header]
    i.goal = [k for k, c in enumerate(i.header) if c[-1] in "+-"]
    i.x = [k for k, c in enumerate(i.header) if c[-1] not in "+-"]
    cells = lambda rows: [[i.cell(k, v) for k, v in enumerate(r)] for r in rows]
    i.rows, i.test = cells(a), cells(b)
    if len(i.rows) > CAP_TRAIN: i.rows = random.Random(1).sample(i.rows, CAP_TRAIN)
    if len(i.test) > CAP_TEST: i.test = random.Random(2).sample(i.test, CAP_TEST)
    i.lo, i.hi, i.mu, i.sd = {}, {}, {}, {}
    for k, isnum in enumerate(i.num):           # ranges from train only
      if isnum:
        v = [r[k] for r in i.rows if r[k] != "?"]
        i.lo[k], i.hi[k] = min(v), max(v)
        i.mu[k], i.sd[k] = st.mean(v), st.pstdev(v)
    i.levers, i.extra, i.ext = {}, {}, {}
    for name in levers:
      k = i.header.index(name)
      i.levers[name] = ((i.lo[k], i.hi[k]) if i.num[k] else
                        sorted({r[k] for r in i.rows}))

  def cell(i, k, v):
    v = v.strip()
    if v == "?" or not i.num[k]: return v
    try: return float(v)
    except ValueError: return "?"

  def norm(i, k, v):
    return max(0, min(1, (v - i.lo[k]) / (i.hi[k] - i.lo[k] + 1e-32)))

  def d(i, row):
    "0 = every goal at its best; 1 = every goal at its worst."
    s = sum((i.norm(k, row[k]) - (i.header[k][-1] == "+")) ** 2
            for k in i.goal)
    return (s / len(i.goal)) ** .5

  def hide(i, row):
    return [("?" if k in i.goal else v) for k, v in enumerate(row)]

  def gap(i, a, b):
    "Distance between two rows over the input columns only."
    s = 0
    for k in i.x:
      if a[k] == "?" or b[k] == "?": s += 1
      elif i.num[k]: s += (i.norm(k, a[k]) - i.norm(k, b[k])) ** 2
      else: s += a[k] != b[k]
    return s

  def oracle(i, ref):
    "Guess a row's score from its 5 nearest rows in REF, by inputs alone."
    ds = [i.d(r) for r in ref]
    def guess(row):
      near = sorted(range(len(ref)), key=lambda j: i.gap(row, ref[j]))[:5]
      return st.mean(ds[j] for j in near)
    return guess

  def worst(i, n, rnd):
    by = sorted(i.test, key=i.d)
    q = by[-max(1, len(by) // 4):]
    return rnd.sample(q, min(n, len(q)))

  def best(i, n, rnd):
    by = sorted(i.test, key=i.d)
    q = by[:max(1, len(by) // 4)]
    return rnd.sample(q, min(n, len(q)))


def ncases(skill, D):
  "How many test cases a skill faces: needed to fill in a failure."
  return dict(remember=max(1, len(D.test) // 20), guess=len(D.test),
              certify=PAIRS, flow=ORDERS,
              blame=min(30, max(1, len(D.test) // 4)),
              justify=min(20, max(1, len(D.test) // 4)), choose=RUNS,
              fix=min(20, max(1, len(D.test) // 4)), spot=COPIES,
              race=RUNS)[skill]


def indices(got, n):
  """A list of distinct valid row positions, in the order given. Any whole
  number counts, numpy's included: scikit-learn and numpy code returns
  numpy integers and arrays, and rejecting them would penalise those
  treatments for their library, not their answer."""
  out = []
  for v in ([] if got is None else list(got)):
    if isinstance(v, bool) or not isinstance(v, numbers.Integral):
      raise Invalid("row positions must be whole numbers")
    v = int(v)
    if not 0 <= v < n: raise Invalid("position out of range")
    if v not in out: out.append(v)
  return out


def copy(rows): return [r[:] for r in rows]
def clip(q): return max(-1.0, min(1.0, q))


def labeller(D, pool):
  "A label() that counts, and refuses the 51st distinct row."
  asked = set()
  def label(j):
    if j not in asked and len(asked) >= BUDGET:
      raise Invalid("asked for more than 50 labels")
    asked.add(j)
    return [pool[j][k] for k in D.goal]
  label.asked = asked
  return label


# -- external metrics: what the customer gets, not how the code was built.
# Each q_* below also records a few of these in D.ext (name -> list); the
# program's value for a metric is the mean of its list. The third field
# says which way is better, so the report ranks them the right way round.
EXTERNAL = dict(
  remember=[("precision_top10", "share of returned rows truly in the test set's best 10%", "hi")],
  guess=[("mae", "mean absolute error on the first goal, in its own units", "lo"),
         ("hit10", "share of guesses within 10% of the goal's range", "hi"),
         ("spearman", "rank agreement between guesses and truth", "hi")],
  certify=[("false_alarm", "says 'different' when both samples share an origin", "lo"),
           ("miss", "says 'same' when one sample was shifted", "lo")],
  flow=[("pick_pct", "share of the stream better than the accepted row", "lo"),
        ("top10", "share of streams where the accepted row is in the best 10%", "hi")],
  blame=[("improved", "share of bad rows helped more by the blamed columns than by random ones", "hi"),
         ("gain", "estimated drop in badness when the blamed columns are reset", "hi")],
  justify=[("pct_err", "absolute error of the claimed percentile", "lo"),
           ("within10", "share of claims within 10 percentile points", "hi")],
  choose=[("pick_pct", "share of the 150-row pool better than the chosen row", "lo"),
          ("top5", "share of runs where the chosen row is in the pool's best 5%", "hi"),
          ("labels", "labels spent per run (budget 50)", "lo")],
  fix=[("valid", "share of changes using only allowed columns and values", "hi"),
       ("helps", "share of changes that also lower the row's estimated badness", "hi")],
  spot=[("precision20", "share of the 20 suspects that were planted errors", "hi"),
        ("recall", "share of the 10 planted errors found among the 20 suspects", "hi")],
  race=[("pick_pct", "share of the pool better than the winning strategy's row", "lo"),
        ("beat_random", "share of runs beating the best of 50 random rows", "hi"),
        ("valid", "share of runs that followed the rules", "hi")])


def ext(D, **kv):
  for k, v in kv.items(): D.ext.setdefault(k, []).append(float(v))


def pct_in(D, pool, row):
  "Share of POOL strictly better than ROW (0 = it was the best)."
  me = D.d(row)
  return sum(D.d(r) < me - 1e-12 for r in pool) / len(pool)


def spearman(xs, ys):
  def rk(v):
    order = sorted(range(len(v)), key=lambda j: v[j])
    r, j = [0.0] * len(v), 0
    while j < len(order):
      k = j
      while k + 1 < len(order) and v[order[k + 1]] == v[order[j]]: k += 1
      for m in range(j, k + 1): r[order[m]] = (j + k) / 2
      j = k + 1
    return r
  a, b = rk(xs), rk(ys)
  ma, mb = st.mean(a), st.mean(b)
  num = sum((p - ma) * (q - mb) for p, q in zip(a, b))
  den = (sum((p - ma) ** 2 for p in a) * sum((q - mb) ** 2 for q in b)) ** .5
  return num / den if den else 0.0


def stub(skill, D):
  "A no-effort program for SKILL: what a failure is charged on externals."
  g = D.goal[0]
  return dict(
    remember=lambda h, rows: list(range(max(1, len(rows) // 20))),
    guess=lambda h, train, test: [st.mean(r[g] for r in train)] * len(test),
    certify=lambda xs, ys: True,
    flow=lambda h, row, seen: True,
    blame=lambda h, rows: [D.header[D.x[0]]],
    justify=lambda h, rows, row: (0.5, "no idea"),
    choose=lambda h, rows, label: 0,
    fix=lambda h, row, levers: {},
    spot=lambda h, rows: list(range(TOP)),
    race=lambda h, rows, label: {"tried": ["random", "b", "c"], "row": 0},
  )[skill]


def versus_random(D, pool, mine, rnd):
  "Win 1, tie 0.5, loss 0 against the best of 50 random rows."
  rival = min(D.d(r) for r in rnd.sample(pool, min(BUDGET, len(pool))))
  me = D.d(pool[mine])
  return 1 if me < rival - 1e-12 else .5 if me <= rival + 1e-12 else 0


# -- one per skill: (skill's function, data, rng) -> list of case numbers
def q_remember(f, D, rnd):
  got = indices(f(D.header[:], copy(D.test)), len(D.test))
  if not got or len(got) > max(1, len(D.test) // 20):
    raise Invalid("must return 1 row to 5% of rows")
  dumb = st.mean(st.median(D.d(r) for r in rnd.sample(D.test, len(got)))
                 for _ in range(20))
  ds = sorted(D.d(r) for r in D.test)
  cut = ds[max(0, len(ds) // 10 - 1)]
  for j in got: ext(D, precision_top10=D.d(D.test[j]) <= cut)
  return [1 - D.d(D.test[j]) / dumb for j in got]


def q_guess(f, D, rnd):
  k = D.goal[0]
  train = D.rows[:1000]
  got = list(f(D.header[:], copy(train), [D.hide(r) for r in D.test]))
  if len(got) != len(D.test): raise Invalid("one number per test row")
  mu = st.mean(r[k] for r in train)
  dumb = st.mean(abs(mu - r[k]) for r in D.test) + 1e-32
  out = [1 - abs(float(g) - r[k]) / dumb for g, r in zip(got, D.test)]
  span = (D.hi[k] - D.lo[k]) or 1
  truth, guesses = [r[k] for r in D.test], [float(x) for x in got]
  for x, t in zip(guesses, truth):
    ext(D, mae=abs(x - t), hit10=abs(x - t) <= .1 * span)
  ext(D, spearman=spearman(guesses, truth))
  return out


def q_certify(f, D, rnd):
  shapes = [(lambda: rnd.gauss(0, 1), 1), (lambda: rnd.random(), 12 ** -.5),
            (lambda: rnd.expovariate(1), 1)]
  out = []
  for j in range(PAIRS):
    gen, sd = shapes[j % 3]
    n = (10, 30, 100)[(j // 3) % 3]
    same = j % 2 == 0
    shift = 0 if same else (.5, 1, 2)[(j // 2) % 3] * sd
    xs, ys = [gen() for _ in range(n)], [gen() + shift for _ in range(n)]
    said = bool(f(xs, ys))
    if same: ext(D, false_alarm=not said)
    else: ext(D, miss=said)
    out.append(int(said == same))
  return out


def q_flow(f, D, rnd):
  pool, out = rnd.sample(D.test, min(100, len(D.test))), []
  avg = st.mean(D.d(r) for r in pool)
  for _ in range(ORDERS):
    rnd.shuffle(pool)
    pick = pool[-1]                              # never chose: stuck with last
    for j, row in enumerate(pool):
      if f(D.header[:], row[:], copy(pool[:j])):
        pick = row; break
    p = pct_in(D, pool, pick)
    ext(D, pick_pct=p, top10=p < .1)
    out.append(1 - D.d(pick) / avg)
  return out


def q_blame(f, D, rnd):
  names = [D.header[k] for k in D.x]
  got = list(dict.fromkeys(f(D.header[:], copy(D.rows))))
  if not got or any(g not in names for g in got):
    raise Invalid("must name one or more input columns")
  by = sorted(D.rows, key=D.d)
  top = by[:len(by) // 4]
  good = {k: (st.median(r[k] for r in top) if D.num[k] else
              st.mode(r[k] for r in top)) for k in D.x}
  guess = D.oracle(rnd.sample(D.rows, min(600, len(D.rows))))
  rivals = [rnd.sample(names, len(got)) for _ in range(10)]
  def gain(row, old, cols):
    ks = [D.header.index(c) for c in cols]
    new = guess([(good[k] if k in ks else v) for k, v in enumerate(row)])
    return (old - new) / (old + 1e-32)
  out = []
  for row in D.worst(30, rnd):
    old = guess(row)
    mine = gain(row, old, got)
    v = mine - st.mean(gain(row, old, c) for c in rivals)
    ext(D, improved=v > 0, gain=mine)
    out.append(v)
  return out


def q_justify(f, D, rnd):
  ds = sorted(D.d(r) for r in D.rows)
  errs, dumb = [], []
  for row in D.best(20, rnd):
    truth = sum(v > D.d(row) for v in ds) / len(ds)
    p, why = f(D.header[:], copy(D.rows), D.hide(row))
    if not isinstance(why, str) or not why.strip():
      raise Invalid("no reason given")
    errs.append(abs(float(p) - truth))
    ext(D, pct_err=errs[-1], within10=errs[-1] <= .1)
    dumb.append(abs(.5 - truth))
  m = st.mean(dumb) + 1e-32
  return [(b - e) / m for e, b in zip(errs, dumb)]


def q_choose(f, D, rnd):
  out = []
  for _ in range(RUNS):
    pool = rnd.sample(D.test, min(POOL, len(D.test)))
    lab = labeller(D, pool)
    got = indices([f(D.header[:], [D.hide(r) for r in pool], lab)], len(pool))
    p = pct_in(D, pool, pool[got[0]])
    ext(D, pick_pct=p, top5=p < .05, labels=len(lab.asked))
    out.append(versus_random(D, pool, got[0], rnd))
  return out


def q_fix(f, D, rnd):
  """The course's number: is the change allowed? (It says itself that
  this "does not measure improvement".) So a second list is kept in
  D.extra: allowed AND estimated to lower the row's score, judged from
  its 5 nearest training rows."""
  out, helps, fails = [], [], []
  guess = D.oracle(rnd.sample(D.rows, min(600, len(D.rows))))
  for row in D.worst(20, rnd):
    try:
      got = f(D.header[:], row[:], dict(D.levers))
      good = isinstance(got, dict) and len(got) > 0
      for name, v in (got.items() if good else []):
        allowed = D.levers.get(name)
        if allowed is None: good = False
        elif isinstance(allowed, tuple):
          good &= (isinstance(v, numbers.Real) and not isinstance(v, bool)
                   and allowed[0] <= v <= allowed[1])
        else: good &= v in allowed
      good = good and any(row[D.header.index(n)] != v for n, v in got.items())
      out.append(int(bool(good)))
      new = row[:]
      for n, v in (got.items() if good else []): new[D.header.index(n)] = v
      helps.append(int(bool(good) and guess(new) < guess(row)))
    except Exception as e:                       # that row gets no credit
      out.append(0); helps.append(0); fails.append(e)
  if len(fails) == len(out): raise fails[0]      # never worked: an error
  D.extra = dict(fix_helps=helps)
  D.ext = dict(valid=[float(v) for v in out], helps=[float(v) for v in helps])
  return out


def q_spot(f, D, rnd):
  nums, out = [k for k in D.x if D.num[k] and D.sd[k] > 0], []
  if not nums: raise Invalid("no numeric input column to corrupt")
  for _ in range(COPIES):
    rows = copy(rnd.sample(D.test, min(1000, len(D.test))))
    wrong = rnd.sample(range(len(rows)), INJECT)
    for j in wrong:
      k = rnd.choice(nums)
      rows[j][k] = D.mu[k] + rnd.choice((-1, 1)) * 6 * D.sd[k]
    got = indices(f(D.header[:], copy(rows)), len(rows))[:TOP]
    hits = sum(j in wrong for j in got)
    ext(D, precision20=hits / TOP, recall=hits / INJECT)
    out.append(hits / TOP)
  return out


def q_race(f, D, rnd):
  out, fails = [], []
  for _ in range(RUNS):
    pool = rnd.sample(D.test, min(POOL, len(D.test)))
    try:
      got = f(D.header[:], [D.hide(r) for r in pool], labeller(D, pool))
      tried = {str(t).lower() for t in got["tried"]}
      if len(tried) < 3 or "random" not in tried:
        raise Invalid("needs three strategies, one named random")
      row = indices([got["row"]], len(pool))[0]
      v = versus_random(D, pool, row, rnd)
      ext(D, pick_pct=pct_in(D, pool, pool[row]), beat_random=v == 1, valid=1)
      out.append(v)
    except Exception as e:                       # an invalid race has failed
      ext(D, pick_pct=.5, beat_random=0, valid=0)  # as if it picked at random
      out.append(0); fails.append(e)
  if len(fails) == len(out): raise fails[0]      # never worked: an error
  return out


SCORERS = dict(remember=q_remember, guess=q_guess, certify=q_certify,
               flow=q_flow, blame=q_blame, justify=q_justify, choose=q_choose,
               fix=q_fix, spot=q_spot, race=q_race)


# -- child: grade one program ------------------------------------------
def child(file, skill, train, test, levers):
  "Import FILE, call its skill function, print the result as one line."
  file = Path(file).resolve()
  os.chdir(file.parent)
  sys.path.insert(0, str(file.parent))
  seed = zlib.crc32(f"{Path(train).name}/{skill}".encode())
  random.seed(seed)
  D = Data(train, test, json.loads(levers))
  status, detail = "ok", ""
  try:
    with contextlib.redirect_stdout(io.StringIO()):
      spec = importlib.util.spec_from_file_location(file.stem, file)
      mod = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(mod)
      f = getattr(mod, skill, None)
      if not callable(f): raise Invalid(f"no function named {skill}")
      cases = [clip(float(v)) for v in SCORERS[skill](f, D, random.Random(seed))]
  except BaseException as e:
    if isinstance(e, KeyboardInterrupt): raise
    status = "invalid" if isinstance(e, Invalid) else "error"
    detail = f"{type(e).__name__}: {e}"[:200]
    cases = [BASELINE[skill]] * ncases(skill, D)
  extra = D.extra
  if status != "ok":                            # externals of a no-effort
    D.ext = {}                                  # program on the same cases
    with contextlib.redirect_stdout(io.StringIO()):
      SCORERS[skill](stub(skill, D), D, random.Random(seed))
  ext_ = {k: round(st.mean(v), 4) for k, v in D.ext.items() if v}
  print("@@Q " + json.dumps(dict(status=status, detail=detail,
                                 cases=[round(v, 4) for v in cases],
                                 extra=extra, ext=ext_)))


# -- contract check: training rows only, used by the runner's repair round
def check(file, skill, train, levers):
  """Call FILE's skill function on a small sample of TRAINING rows, with the
  scorer's own rules, and print whether it worked. The test file is never
  read: the training file stands in for both halves, so no test-suite
  information can reach the model through the repair round."""
  import traceback
  global PAIRS, ORDERS, RUNS, COPIES      # fewer repetitions only: every
  PAIRS, ORDERS, RUNS, COPIES = 6, 3, 2, 1  # size, cap and budget is the scorer's
  file, train = Path(file).resolve(), str(Path(train).resolve())
  os.chdir(file.parent)
  sys.path.insert(0, str(file.parent))
  rnd = random.Random(zlib.crc32(f"check/{skill}".encode()))
  D = Data(train, train, json.loads(levers))
  D.rows, D.test = rnd.sample(D.rows, min(400, len(D.rows))), \
                   rnd.sample(D.rows, min(POOL + 50, len(D.rows)))
  status, detail = "ok", ""
  try:
    with contextlib.redirect_stdout(io.StringIO()):
      spec = importlib.util.spec_from_file_location(file.stem, file)
      mod = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(mod)
      f = getattr(mod, skill, None)
      if not callable(f): raise Invalid(f"no function named {skill}")
      cases = SCORERS[skill](f, D, rnd)
      if skill == "fix" and not any(cases):  # fix's number is validity alone
        raise Invalid("every change returned was empty, used a column that "
                      "is not a lever, or was outside the allowed values")
  except BaseException as e:
    if isinstance(e, KeyboardInterrupt): raise
    status = "invalid" if isinstance(e, Invalid) else "error"
    detail = explain(e)
  print("@@CHECK " + json.dumps(dict(status=status, detail=detail)))


def explain(e):
  """The error as the generated program would see it: its own frames and
  library frames only (no lines of this harness), and every path cut to a
  bare file name, so no local path or user name leaves the machine."""
  import traceback
  if isinstance(e, Invalid): return f"Rule broken: {e}"
  here = os.path.abspath(__file__)
  tb = [f for f in traceback.extract_tb(e.__traceback__)
        if os.path.abspath(f.filename) != here]
  own = [f for f in tb if os.path.basename(f.filename).startswith("step")]
  frames = [f for f in tb if f in own[-3:] or f in tb[-3:]]
  lines = [f'  File "{os.path.basename(f.filename)}", line {f.lineno}, '
           f'in {f.name}\n    {f.line}' for f in frames]
  last = "".join(traceback.format_exception_only(type(e), e)).strip()
  last = re.sub(r"[A-Za-z]:\\[^\s'\"]*\\|/(?:[^\s/'\"]+/)+",
                "", last)                       # paths inside the message
  return ("Traceback (most recent call last):\n" + "\n".join(lines) + "\n"
          + last)[:1500]


# -- parent: grade them all ---------------------------------------------
DATA = {}
def data_for(cfg, domain):
  with LOCK:
    if domain not in DATA:
      tr, te = run.split(cfg, domain)
      DATA[domain] = (tr, te, Data(tr, te, cfg["domains"][domain].get("levers", [])))
  return DATA[domain]


def grade(cfg, call, timeout):
  "Score one logged call. Any failure earns the baseline on every case."
  d = Path(call["dir"])
  d = d if d.is_absolute() else run.ROOT / d
  skill, dom = call["skill"], cfg["domains"][call["domain"]]
  train, test, D = data_for(cfg, call["domain"])
  res = dict(status="no_code", detail="", cases=None)
  file, t = d / f"step{int(call['step']):02d}.py", time.time()
  if file.exists():
    try:
      r = subprocess.run(
        [sys.executable, str(RIG / "score.py"), "--one", str(file), skill,
         str(train), str(test), json.dumps(dom.get("levers", []))],
        capture_output=True, text=True, encoding="utf8", errors="replace",
        timeout=timeout, env=dict(os.environ, PYTHONUTF8="1"))
      last = [s for s in r.stdout.splitlines() if s.startswith("@@Q ")]
      if last: res = json.loads(last[-1][4:])
      else:
        tail = (r.stderr.strip().splitlines() or ["no output"])[-1]
        res.update(status="error", detail=tail[:200])
    except subprocess.TimeoutExpired:
      res.update(status="timeout", detail=f"over {timeout} s")
  cases = res.get("cases") or [BASELINE[skill]] * ncases(skill, D)
  key = dict(domain=call["domain"], treatment=call["treatment"],
             trial=call["trial"], step=call["step"], skill=skill,
             dir=call["dir"])
  if cfg.get("external"):                       # externals only: scores.csv
    ext_ = res.get("ext") or no_effort(skill, D)  # and cases.jsonl untouched
    with LOCK, open(cfg["external"], "a", encoding="utf8") as fh:
      fh.write(json.dumps(dict(key, status=res["status"],
                               q=round(st.mean(cases), 4), ext=ext_)) + "\n")
    return dict(key, status=res["status"])
  out = dict(key, q=round(st.mean(cases), 4), n=len(cases),
             status=res["status"], detail=res["detail"],
             secs=round(time.time() - t, 1))
  with LOCK:
    new = not cfg["scores"].exists()
    with open(cfg["scores"], "a", newline="", encoding="utf8") as fh:
      w = csv.DictWriter(fh, FIELDS)
      if new: w.writeheader()
      w.writerow(out)
    with open(cfg["cases"], "a", encoding="utf8") as fh:
      extra = res.get("extra") or (
        {"fix_helps": [0] * len(cases)} if skill == "fix" else {})
      fh.write(json.dumps(dict(key, cases=cases, extra=extra)) + "\n")
  return out


NO_EFFORT = {}
def no_effort(skill, D):
  "Externals of the stub on this domain: for programs that never ran."
  key = (D.train, skill)
  with LOCK:
    if key not in NO_EFFORT:
      D.ext = {}
      seed = zlib.crc32(f"{Path(D.train).name}/{skill}".encode())
      with contextlib.redirect_stdout(io.StringIO()):
        SCORERS[skill](stub(skill, D), D, random.Random(seed))
      NO_EFFORT[key] = {k: round(st.mean(v), 4) for k, v in D.ext.items() if v}
  return NO_EFFORT[key]


def main():
  if len(sys.argv) > 1 and sys.argv[1] == "--one":
    return child(*sys.argv[2:7])
  if len(sys.argv) > 1 and sys.argv[1] == "--check":
    return check(*sys.argv[2:6])
  ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
  ap.add_argument("--config")
  ap.add_argument("--workers", type=int, default=4)
  ap.add_argument("--timeout", type=int, default=300)
  ap.add_argument("--external", action="store_true",
                  help="re-grade every program for external metrics only")
  a = ap.parse_args()
  cfg = run.load_config(a.config)
  cfg["scores"] = cfg["log"].with_name("scores.csv")
  cfg["cases"] = cfg["log"].with_name("cases.jsonl")
  if a.external:
    cfg["external"] = cfg["scores"] = cfg["log"].with_name("external.jsonl")
  if not cfg["log"].exists(): sys.exit(f"nothing to score: no {cfg['log']}")
  lock = cfg["log"].with_name("scoring.lock")   # one scorer per results
  try:                                          # folder, or rows duplicate
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.write(fd, str(os.getpid()).encode()); os.close(fd)
  except FileExistsError:
    sys.exit(f"another score.py is using {cfg['log'].parent} "
             f"(delete {lock.name} if that run has died)")
  try:
    score_all(cfg, a)
  finally:
    lock.unlink(missing_ok=True)


def score_all(cfg, a):
  calls = list(csv.DictReader(open(cfg["log"], encoding="utf8")))
  if cfg.get("external"):
    done = ({json.loads(l)["dir"] for l in open(cfg["scores"], encoding="utf8")
             if l.strip()} if cfg["scores"].exists() else set())
  else:
    done = ({r["dir"] for r in csv.DictReader(open(cfg["scores"],
             encoding="utf8"))} if cfg["scores"].exists() else set())
  todo = [c for c in calls if c["dir"] not in done]
  print(f"{len(todo)} programs to score ({len(done)} already done)")
  with ThreadPoolExecutor(a.workers) as ex:
    res = list(ex.map(lambda c: grade(cfg, c, a.timeout), todo))
  for s in sorted({r["status"] for r in res}):
    print(f"  {s:8} {sum(r['status'] == s for r in res)}")


if __name__ == "__main__":
  main()
