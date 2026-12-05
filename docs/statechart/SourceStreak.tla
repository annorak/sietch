---- MODULE SourceStreak ----
EXTENDS Naturals

Threshold == 10
Open == {"active", "paused"}
Stops == {"gone", "blocked", "broken"}
Failures == Stops \cup {"exhausted"}
Successes == {"done", "split"}
StopStatus(o) == IF o = "exhausted" THEN "broken" ELSE o

\* One source row receives serialized, committed completions of distinct item
\* claims. TaskLifecycle checks which claim can commit. Repeated finishes and
\* source-stop cancellations never contribute an item result.
VARIABLES source, last, count, fires, hasIssuer, route, delivery, batches, event, effect
vars == <<source, last, count, fires, hasIssuer, route, delivery, batches, event, effect>>

Init ==
    /\ source = "active" /\ last = "none" /\ count = 0 /\ fires = 0
    /\ hasIssuer \in BOOLEAN /\ route \in BOOLEAN
    /\ delivery = "unseen" /\ batches = 0
    /\ event = <<"system", "init">> /\ effect = "none"

\* Watch one arbitrary loss episode, even while further losses occur. A queued
\* batch stands for all finder tasks for that episode in the same transaction.
Stop(s, watch) ==
    /\ source' = s
    /\ effect' = CASE s = "blocked" -> "block cells and draft requests"
                   [] s = "broken" -> "notify broken"
                   [] ~hasIssuer -> "no publisher"
                   [] route -> "queue finder batch"
                   [] OTHER -> "record pending loss"
    /\ watch => (s = "gone" /\ hasIssuer /\ delivery = "unseen")
    /\ IF watch
          THEN /\ delivery' = IF route THEN "queued" ELSE "pending"
               /\ batches' = IF route THEN batches + 1 ELSE batches
          ELSE UNCHANGED <<delivery, batches>>

NoStop == /\ UNCHANGED <<source, delivery, batches>> /\ effect' = "none"

ItemFailure(o, watch) ==
    /\ source \in Open
    /\ event' = <<"item", o, watch>> /\ last' = o
    /\ count' = IF last # o THEN 1 ELSE IF count < Threshold THEN count + 1 ELSE count
    /\ IF count' = Threshold /\ count < Threshold
          THEN /\ Stop(StopStatus(o), watch) /\ fires' = fires + 1
          ELSE /\ ~watch /\ NoStop /\ fires' = IF last = o THEN fires ELSE 0
    /\ UNCHANGED <<hasIssuer, route>>

ItemSuccess(o) ==
    /\ source \in Open /\ event' = <<"item", o, FALSE>>
    /\ last' = "none" /\ count' = 0 /\ fires' = 0
    /\ NoStop /\ UNCHANGED <<hasIssuer, route>>

SourceFailure(o, watch) ==
    /\ source \in Open /\ event' = <<"source", o, watch>>
    /\ Stop(o, watch) /\ UNCHANGED <<last, count, fires, hasIssuer, route>>

\* Intermediate retries, stale finishes, cancellations, and source-scope
\* successes and retry exhaustion all leave this source row's streak alone.
NoItemEvidence ==
    /\ event' = <<"system", "no item evidence">> /\ NoStop
    /\ UNCHANGED <<last, count, fires, hasIssuer, route>>

Reactivate ==
    /\ source \in Stops \cup {"paused"} /\ source' = "active"
    /\ event' = <<"system", "reactivate">> /\ effect' = "none"
    /\ UNCHANGED <<last, count, fires, hasIssuer, route, delivery, batches>>

Pause ==
    /\ source = "active" /\ source' = "paused"
    /\ event' = <<"system", "pause">> /\ effect' = "none"
    /\ UNCHANGED <<last, count, fires, hasIssuer, route, delivery, batches>>

ChangeRoute ==
    /\ route' = ~route /\ event' = <<"system", "change route">> /\ NoStop
    /\ UNCHANGED <<last, count, fires, hasIssuer>>

DispatchPending ==
    /\ route /\ delivery = "pending"
    /\ delivery' = "queued" /\ batches' = batches + 1
    /\ event' = <<"system", "discovery">> /\ effect' = "dispatch pending loss"
    /\ UNCHANGED <<source, last, count, fires, hasIssuer, route>>

Next == \/ \E o \in Failures, watch \in BOOLEAN : ItemFailure(o, watch)
        \/ \E o \in Successes : ItemSuccess(o)
        \/ \E o \in Stops, watch \in BOOLEAN : SourceFailure(o, watch)
        \/ NoItemEvidence \/ Pause \/ Reactivate \/ ChangeRoute \/ DispatchPending

Spec == Init /\ [][Next]_vars /\ WF_vars(DispatchPending)

StreakShape ==
    /\ source \in Stops \cup Open /\ last \in Failures \cup {"none"}
    /\ count \in 0..Threshold /\ (last = "none" <=> count = 0)
    /\ (fires = 1 <=> count = Threshold)

EscalatesOncePerStreak == fires \in 0..1

\* Routing availability must never disable an owned finish or the transaction
\* that records a particular loss. Pending work survives while routes change.
CompletionsEnabled ==
    source \in Open =>
       /\ \A o \in Stops : ENABLED SourceFailure(o, FALSE)
       /\ \A o \in Failures : ENABLED ItemFailure(o, FALSE)
       /\ \A o \in Successes : ENABLED ItemSuccess(o)
       /\ (hasIssuer /\ delivery = "unseen" =>
               /\ ENABLED SourceFailure("gone", TRUE)
               /\ ((last = "gone" /\ count = Threshold - 1) =>
                     ENABLED ItemFailure("gone", TRUE)))

\* Check the crossing against the PREVIOUS item and count. In particular, a
\* different tenth outcome starts at one, and an eleventh match after repair
\* cannot stop the source again.
ItemFailureIsolation ==
    [][(event'[1] = "item" /\ event'[2] \in Failures) =>
       source' = IF last = event'[2] /\ count = Threshold - 1
                 THEN StopStatus(event'[2]) ELSE source]_vars

StreakFollowsCompletions ==
    [][CASE event'[1] # "item" -> UNCHANGED <<last, count>>
         [] event'[2] \in Successes -> last' = "none" /\ count' = 0 /\ source' = source
         [] OTHER -> /\ last' = event'[2]
                     /\ IF last # event'[2] THEN count' = 1
                        ELSE IF count = Threshold THEN count' = Threshold
                        ELSE count' = count + 1]_vars

StopEffectsOnce ==
    [][/\ (event'[1] = "source" => source' = event'[2])
       /\ CASE source' \in Stops /\ source' # source ->
                 (CASE source' = "blocked" -> effect' = "block cells and draft requests"
                    [] source' = "broken" -> effect' = "notify broken"
                    [] ~hasIssuer -> effect' = "no publisher"
                    [] route -> effect' = "queue finder batch"
                    [] OTHER -> effect' = "record pending loss")
            [] event' = <<"system", "discovery">> -> effect' = "dispatch pending loss"
            [] OTHER -> effect' = "none"]_vars

DeliveryCount ==
    /\ delivery \in {"unseen", "pending", "queued"}
    /\ batches = IF delivery = "queued" THEN 1 ELSE 0

DurableRediscovery ==
    [][/\ (event'[1] # "system" /\ event'[3] =>
              delivery' = IF route THEN "queued" ELSE "pending")
       /\ (delivery = "queued" => delivery' = "queued")
       /\ (delivery = "pending" =>
              delivery' = IF event' = <<"system", "discovery">> /\ route
                          THEN "queued" ELSE "pending")
       /\ (delivery = "unseen" /\ delivery' # "unseen" =>
              hasIssuer /\ source' = "gone" /\ source # "gone" /\
              delivery' = IF route THEN "queued" ELSE "pending")]_vars

PendingEventuallyQueued ==
    (<>[]route) => ((delivery = "pending") ~> (delivery = "queued"))
====
