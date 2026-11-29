open HolKernel Parse boolLib bossLib arithmeticTheory;
val _ = new_theory "Pl031Count";

Definition rtc_period_def:
  rtc_period = 4294967296n
End

(* Seconds until a counter at s next equals m, in 1..2^32. Equality now has
   already been observed, so the next match is a complete wrap away. This is
   rtc_seconds_to_match of rtc.yugo. *)
Definition seconds_to_match_def:
  seconds_to_match (s:num) (m:num) =
    if (m + rtc_period - s) MOD rtc_period = 0 then rtc_period
    else (m + rtc_period - s) MOD rtc_period
End

Definition rtc_count_def:
  rtc_count (f:num) (m:num) (s:num, frac:num, raw:bool) (e:num) =
    ((s + (frac + e) DIV f) MOD rtc_period, (frac + e) MOD f,
     (raw \/ seconds_to_match s m <= (frac + e) DIV f))
End

(* Dividing a carried remainder separately from new ticks loses nothing. *)
Theorem carried_quotient:
  !f x b. 0 < f ==>
    x DIV f + (x MOD f + b) DIV f = (x + b) DIV f /\ (x MOD f + b) MOD f = (x + b) MOD f
Proof
  rpt gen_tac \\ strip_tac
  \\ `x = x DIV f * f + x MOD f` by metis_tac [DIVISION]
  \\ `x + b = x DIV f * f + (x MOD f + b)` by decide_tac
  \\ pop_assum (fn th => REWRITE_TAC [th])
  \\ simp [ADD_DIV_ADD_DIV, MOD_TIMES]
QED

Theorem seconds_to_match_range:
  !s m. 1 <= seconds_to_match s m /\ seconds_to_match s m <= rtc_period
Proof
  rw [seconds_to_match_def, rtc_period_def] \\ intLib.ARITH_TAC
QED

(* Advancing by fewer seconds than the distance to the match shortens that
   distance by exactly those seconds, including across a counter wrap. *)
Theorem seconds_to_match_advance:
  !s m q. s < rtc_period /\ m < rtc_period /\ q < seconds_to_match s m ==>
    seconds_to_match ((s + q) MOD rtc_period) m = seconds_to_match s m - q
Proof
  rw [seconds_to_match_def, rtc_period_def] \\ intLib.ARITH_TAC
QED

Theorem seconds_wrap_add:
  !x y. (x MOD rtc_period + y) MOD rtc_period = (x + y) MOD rtc_period
Proof
  simp [rtc_period_def] \\ intLib.ARITH_TAC
QED

Theorem rtc_count_fraction:
  !f m s frac raw e. 0 < f ==> FST (SND (rtc_count f m (s,frac,raw) e)) < f
Proof
  rw [rtc_count_def]
QED

Theorem rtc_count_seconds:
  !f m s frac raw e. FST (rtc_count f m (s,frac,raw) e) < rtc_period
Proof
  rw [rtc_count_def, rtc_period_def]
QED

(* Splitting an elapsed interval does not change the RTC: advancing by a and
   then by b reaches the state of advancing once by a + b, and the alarm
   latches exactly when it latches for the whole interval. *)
Theorem rtc_count_additive:
  !f m s frac raw a b. 0 < f /\ frac < f /\ s < rtc_period /\ m < rtc_period ==>
    rtc_count f m (rtc_count f m (s,frac,raw) a) b = rtc_count f m (s,frac,raw) (a + b)
Proof
  rpt strip_tac
  \\ `frac + (a + b) = frac + a + b` by decide_tac
  \\ ASM_REWRITE_TAC [rtc_count_def]
  (* The whole interval's quotient and remainder, as the two parts give them. *)
  \\ qspecl_then [`f`, `frac + a`, `b`] mp_tac carried_quotient
  \\ ASM_REWRITE_TAC []
  \\ disch_then (fn th => REWRITE_TAC (map GSYM (CONJUNCTS th)))
  \\ REWRITE_TAC [pairTheory.PAIR_EQ, seconds_wrap_add, ADD_ASSOC]
  \\ qabbrev_tac `q1 = (frac + a) DIV f`
  \\ qabbrev_tac `q2 = ((frac + a) MOD f + b) DIV f`
  \\ Cases_on `q1 < seconds_to_match s m`
  >- (qspecl_then [`s`, `m`, `q1`] mp_tac seconds_to_match_advance
      \\ ASM_REWRITE_TAC [] \\ disch_then (fn th => REWRITE_TAC [th])
      \\ Cases_on `raw` \\ REWRITE_TAC [] \\ decide_tac)
  \\ `seconds_to_match s m <= q1 /\ seconds_to_match s m <= q1 + q2` by decide_tac
  \\ ASM_REWRITE_TAC []
QED

(* The alarm latches exactly when the elapsed ticks reach the remaining part
   of the current second plus the whole seconds to the match. *)
Theorem rtc_count_latches_at:
  !f m s frac e. 0 < f /\ frac < f ==>
    (seconds_to_match s m <= (frac + e) DIV f <=> seconds_to_match s m * f - frac <= e)
Proof
  rpt strip_tac
  \\ `1 <= seconds_to_match s m` by simp [seconds_to_match_range]
  \\ `f <= seconds_to_match s m * f` by simp []
  \\ simp [X_LE_DIV]
QED

val _ = export_theory();
