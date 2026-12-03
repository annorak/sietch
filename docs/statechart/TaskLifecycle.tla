---- MODULE TaskLifecycle ----
EXTENDS Integers

Workers == {"A", "B"}
Final == {"done", "dead", "blocked", "split"}
Paused == {"broken", "blocked", "gone"}
Outcomes == {"done", "split", "blocked", "gone", "broken", "retry"}
MaxAttempts == 2
ClaimLimit == 3
LeaseFor(t) == IF t < 2 THEN t ELSE 2

VARIABLES task, source, finishes, badExit, badClaim
vars == <<task, source, finishes, badExit, badClaim>>

Released(s, n, wait) == [status |-> s, attempts |-> n, owner |-> "-",
                         lease |-> 0, cap |-> 0, delayed |-> wait]
Init == /\ task = Released("ready", 0, FALSE)
        /\ source = "active"
        /\ finishes = [w \in Workers |-> -1]
        /\ badExit = FALSE
        /\ badClaim = FALSE

Write(t, reopen) ==
    /\ task' = t
    /\ badExit' = (~reopen /\ task.status \in Final /\ t.status = "ready")
    /\ badClaim' = (task.status = "ready" /\ t.status = "running" /\ source # "active")

Owns(w) == task.status = "running" /\ task.owner = w
Claim(w) ==
    /\ task.status = "ready" /\ ~task.delayed /\ source = "active"
    /\ task.attempts < MaxAttempts
    /\ Write([task EXCEPT !.status = "running", !.attempts = @ + 1,
              !.owner = w, !.lease = LeaseFor(ClaimLimit), !.cap = ClaimLimit], FALSE)
    /\ finishes' = [finishes EXCEPT ![w] = 0]
    /\ UNCHANGED source

Heartbeat(w) ==
    /\ Owns(w) /\ task.cap > 0
    /\ Write([task EXCEPT !.lease = LeaseFor(task.cap)], FALSE)
    /\ UNCHANGED <<source, finishes>>

OnFailure == IF task.attempts < MaxAttempts THEN "ready" ELSE "dead"
After(o) == CASE o = "retry" -> OnFailure
              [] o \in {"broken", "gone"} -> "dead"
              [] OTHER -> o

Finish(w, o) ==
    /\ finishes[w] >= 0
    /\ IF Owns(w)
          THEN /\ Write(Released(After(o), task.attempts, After(o) = "ready"), FALSE)
               /\ source' = IF o \in Paused THEN o ELSE source
               /\ finishes' = [finishes EXCEPT ![w] = @ + 1]
          ELSE UNCHANGED vars

Postpone(w) ==
    /\ Owns(w)
    /\ Write(Released("ready", task.attempts - 1, TRUE), FALSE)
    /\ UNCHANGED <<source, finishes>>

Tick ==
    /\ task.delayed \/ (task.status = "running" /\ (task.lease >= 0 \/ task.cap > 0))
    /\ Write([task EXCEPT !.delayed = FALSE,
              !.lease = IF task.status = "running" /\ @ >= 0 THEN @ - 1 ELSE @,
              !.cap = IF @ > 0 THEN @ - 1 ELSE @], FALSE)
    /\ UNCHANGED <<source, finishes>>

Reap ==
    /\ task.status = "running" /\ task.lease < 0
    /\ Write(Released(OnFailure, task.attempts, FALSE), FALSE)
    /\ UNCHANGED <<source, finishes>>

Reopen ==
    /\ task.status \in {"done", "dead", "blocked"}
    /\ source \notin {"blocked", "gone"}
    /\ Write(Released("ready", 0, FALSE), TRUE)
    /\ source' = IF source = "done" THEN "active" ELSE source
    /\ UNCHANGED finishes

SourceChange(s) ==
    /\ s # source /\ source' = s
    /\ UNCHANGED <<task, finishes, badExit, badClaim>>

Next == \/ \E w \in Workers : Claim(w)
        \/ \E w \in Workers : Heartbeat(w)
        \/ \E w \in Workers, o \in Outcomes : Finish(w, o)
        \/ \E w \in Workers : Postpone(w)
        \/ Tick \/ Reap \/ Reopen
        \/ \E s \in Paused \cup {"active", "paused", "done"} : SourceChange(s)

Spec == Init /\ [][Next]_vars /\ WF_vars(Tick) /\ WF_vars(Reap)
TerminalOnlyByReopen == ~badExit
AttemptsBound == task.attempts \in 0..MaxAttempts
OneFinishPerClaim == \A w \in Workers : finishes[w] <= 1
ActiveSourceAtClaim == ~badClaim
RecoveryScope == [][(task.status \in Final /\ task'.status = "ready") =>
    (task.status # "split" /\ source \notin {"blocked", "gone"})]_vars
OwnedFinish == [][\A w \in Workers :
    (finishes[w] >= 0 /\ finishes'[w] > finishes[w]) => Owns(w)]_vars
RunningEventuallyEnds == (task.status = "running") ~> (task.status # "running")
====
