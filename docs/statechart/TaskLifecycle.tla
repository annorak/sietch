---- MODULE TaskLifecycle ----
EXTENDS Integers

Workers == {"A", "B"}
Scopes == {"source", "item"}
Open == {"ready", "running"}
Final == {"done", "dead", "blocked", "split"}
Stops == {"broken", "blocked", "gone"}
Sources == Stops \cup {"active", "paused", "done"}
Outcomes == Stops \cup {"done", "split", "retry", "plain403"}
MaxAttempts == 4
ClaimLimit == 3
LeaseFor(t) == IF t < 2 THEN t ELSE 2

VARIABLES task, source, declaredScope, finishes, badExit, badClaim, audit
vars == <<task, source, declaredScope, finishes, badExit, badClaim, audit>>

Released(scope, status, attempts, wait, forbidden, reason) ==
    [scope |-> scope, status |-> status, attempts |-> attempts, delayed |-> wait,
     forbidden |-> forbidden, reason |-> reason, owner |-> "-", lease |-> 0, cap |-> 0]

Init == /\ declaredScope \in Scopes
        /\ task = Released(declaredScope, "absent", 0, FALSE, 0, "")
        /\ source \in Sources
        /\ finishes = [w \in Workers |-> -1]
        /\ badExit = FALSE /\ badClaim = FALSE
        /\ audit = [localFailure |-> TRUE, forbidden |-> TRUE, sourceEffect |-> TRUE,
                    siblings |-> TRUE]

Write(t, reopen) ==
    /\ task' = t /\ UNCHANGED declaredScope
    /\ badExit' = (~reopen /\ task.status \in Final /\ t.status = "ready")
    /\ badClaim' = (task.status = "ready" /\ t.status = "running" /\ source # "active")

Create ==
    /\ task.status = "absent" /\ source = "active"
    /\ Write([task EXCEPT !.status = "ready"], FALSE)
    /\ UNCHANGED <<source, finishes, audit>>

Owns(w) == task.status = "running" /\ task.owner = w
Claim(w) ==
    /\ task.status = "ready" /\ ~task.delayed /\ source = "active"
    /\ task.attempts < MaxAttempts
    /\ Write([task EXCEPT !.status = "running", !.attempts = @ + 1,
              !.owner = w, !.lease = LeaseFor(ClaimLimit), !.cap = ClaimLimit], FALSE)
    /\ finishes' = [finishes EXCEPT ![w] = 0]
    /\ UNCHANGED <<source, audit>>

Heartbeat(w) ==
    /\ Owns(w) /\ task.cap > 0
    /\ Write([task EXCEPT !.lease = LeaseFor(task.cap)], FALSE)
    /\ UNCHANGED <<source, finishes, audit>>

\* "blocked" is a confirmed block, including a recognized login or challenge.
\* "expired" is injected by the reaper; it carries no HTTP observation.
Disposition(o) ==
    CASE o = "plain403" -> IF task.forbidden = 2 THEN "blocked" ELSE "retry"
      [] o = "expired" -> "retry"
      [] OTHER -> o
After(d) ==
    CASE d = "retry" -> IF task.attempts < MaxAttempts THEN "ready" ELSE "dead"
      [] d = "blocked" /\ task.scope = "source" -> "blocked"
      [] d \in Stops -> "dead"
      [] OTHER -> d

\* crossed is the SourceStreak model's 9 -> 10 transition on this very finish.
\* For an arbitrary preceding history both choices must be safe.
Resolve(o, crossed) ==
    LET d == Disposition(o)
        s == After(d)
        reason == IF s \in {"blocked", "dead"}
                  THEN IF d = "retry" THEN "exhausted" ELSE d
                  ELSE ""
        count == CASE o = "plain403" -> task.forbidden + 1
                   [] o = "expired" -> task.forbidden
                   [] OTHER -> 0
    IN /\ Write(Released(task.scope, s, task.attempts, s = "ready" /\ o # "expired",
                         count, reason), FALSE)
       /\ source' = CASE task.scope = "source" /\ d \in Stops -> d
                      [] task.scope = "item" /\ s = "dead" /\ crossed ->
                             IF reason = "exhausted" THEN "broken" ELSE reason
                      [] OTHER -> source
       \* These checks observe the committed values independently of the assignments.
       /\ audit' = [
            sourceEffect |->
                IF task.scope = "source"
                THEN source' = (IF d \in Stops THEN d ELSE source)
                ELSE IF crossed /\ (d \in Stops \/ (d = "retry" /\ task.attempts = MaxAttempts))
                     THEN source' = (IF d = "retry" THEN "broken" ELSE d)
                     ELSE source' = source,
            siblings |-> audit.siblings,
            localFailure |->
                ((task.scope = "item" /\ ~crossed /\ (d \in Stops \/ (d = "retry" /\ task.attempts = MaxAttempts)))
                 => (source' = source /\ task'.status = "dead" /\ task'.reason # "")),
            forbidden |->
                IF o = "plain403"
                THEN /\ task'.forbidden = task.forbidden + 1
                     /\ CASE task.forbidden = 2 ->
                                task'.reason = "blocked" /\ task'.status = (IF task.scope = "item" THEN "dead" ELSE "blocked")
                          [] task.attempts = MaxAttempts -> task'.status = "dead" /\ task'.reason = "exhausted"
                          [] OTHER -> task'.status = "ready" /\ task'.delayed
                ELSE task'.forbidden = (IF o = "expired" THEN task.forbidden ELSE 0)]

Finish(w, o, crossed) ==
    IF Owns(w)
    THEN /\ Resolve(o, crossed)
         /\ finishes' = [finishes EXCEPT ![w] = @ + 1]
    ELSE UNCHANGED vars

Postpone(w) ==
    /\ Owns(w)
    /\ Write(Released(task.scope, "ready", task.attempts - 1, TRUE, task.forbidden, ""), FALSE)
    /\ UNCHANGED <<source, finishes, audit>>

Tick ==
    /\ task.delayed \/ (task.status = "running" /\ (task.lease >= 0 \/ task.cap > 0))
    /\ Write([task EXCEPT !.delayed = FALSE,
              !.lease = IF task.status = "running" /\ @ >= 0 THEN @ - 1 ELSE @,
              !.cap = IF @ > 0 THEN @ - 1 ELSE @], FALSE)
    /\ UNCHANGED <<source, finishes, audit>>

Reap ==
    /\ task.status = "running" /\ task.lease < 0
    /\ \E crossed \in BOOLEAN : Resolve("expired", crossed)
    /\ UNCHANGED finishes

Reopen ==
    /\ task.status \in {"done", "dead", "blocked"} /\ source \in {"active", "done"}
    /\ Write(Released(task.scope, "ready", 0, FALSE, 0, ""), TRUE)
    /\ source' = "active" /\ UNCHANGED <<finishes, audit>>

\* Another task's source-scope stop or threshold crossing, serialized with this row.
SiblingStops(s) ==
    /\ source \in {"active", "paused"} /\ source' = s
    /\ IF task.status \in Open
       THEN Write(Released(task.scope, "dead", task.attempts, FALSE, task.forbidden, "source_stopped"), FALSE)
       ELSE UNCHANGED <<task, declaredScope, badExit, badClaim>>
    /\ UNCHANGED finishes
    /\ audit' = [audit EXCEPT !.siblings = IF task.status \in Open
                      THEN task'.status = "dead" /\ task'.reason = "source_stopped" /\ task'.owner = "-"
                      ELSE task' = task]

ChangeSource(s) ==
    /\ s # source /\ source' = s
    /\ CASE s = "active" -> TRUE
         [] s = "paused" -> source = "active"
         [] OTHER -> source = "active" /\ task.status \notin Open
    /\ UNCHANGED <<task, declaredScope, finishes, badExit, badClaim, audit>>

ClaimAny == \E w \in Workers : Claim(w)
FinishAny == \E w \in Workers, o \in Outcomes, c \in BOOLEAN : Finish(w, o, c)
ChargedAttempt == FinishAny \/ Reap
Next == \/ Create \/ ClaimAny
        \/ \E w \in Workers : Heartbeat(w)
        \/ FinishAny
        \/ \E w \in Workers : Postpone(w)
        \/ Tick \/ Reap \/ Reopen
        \/ \E s \in Stops : SiblingStops(s)
        \/ \E s \in {"active", "paused", "done"} : ChangeSource(s)

\* A paused source is eventually released; a stopped source need never be repaired.
\* Workers serve repeatedly eligible work. Host deferrals cannot refund every claim forever.
Resume == source = "paused" /\ ChangeSource("active")
Spec == Init /\ [][Next]_vars /\ WF_vars(Tick) /\ WF_vars(Reap)
             /\ WF_vars(Resume) /\ SF_vars(ClaimAny) /\ SF_vars(ChargedAttempt)

TerminalOnlyByReopen == ~badExit
AttemptsBound == task.attempts \in 0..MaxAttempts
OneFinishPerClaim == \A w \in Workers : finishes[w] <= 1
ActiveSourceAtClaim == ~badClaim
ScopeIsFixed == task.scope = declaredScope
ItemFailureIsLocal == audit.localFailure
ForbiddenPolicy == audit.forbidden /\ task.forbidden \in 0..3
StoppedSourceHasNoOpenTask == source \in Stops => task.status \notin Open
StopPolicy == audit.sourceEffect /\ audit.siblings
DeadTaskHasReason == task.status = "dead" => task.reason # ""
FinishTotal == \A w \in Workers, o \in Outcomes, c \in BOOLEAN :
    IF Owns(w)
    THEN ENABLED (Finish(w, o, c) /\ task'.status # "running" /\ finishes'[w] = finishes[w] + 1)
    ELSE ENABLED (Finish(w, o, c) /\ UNCHANGED vars)
RecoveryScope == [][(task.status \in Final /\ task'.status = "ready") =>
    (task.status # "split" /\ source \in {"active", "done"})]_vars
OwnedFinish == [][\A w \in Workers :
    (finishes[w] >= 0 /\ finishes'[w] > finishes[w]) => Owns(w)]_vars
RunningEventuallyEnds == (task.status = "running") ~> (task.status # "running")
EveryTaskEnds == (task.status \in Open) ~> (task.status \in Final)
====
