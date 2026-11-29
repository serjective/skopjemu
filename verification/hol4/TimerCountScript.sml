open HolKernel Parse boolLib bossLib arithmeticTheory;
val _ = new_theory "TimerCount";

Definition count_advance_def:
  count_advance (r:num) (c:num, g:bool) (t:num) =
    if t < c then (F, c - t, g)
    else (T, r - (t - c) MOD r, (g <> EVEN ((t - c) DIV r)))
End

Theorem count_advance_before:
  !r c g t. t < c ==> count_advance r (c,g) t = (F, c - t, g)
Proof
  simp [count_advance_def]
QED

Theorem period_quotient:
  !r q m. m < r ==> (m + q * r) DIV r = q /\ (m + q * r) MOD r = m
Proof
  rpt strip_tac
  \\ `m + q * r = q * r + m` by decide_tac
  \\ pop_assum (fn th => PURE_ONCE_REWRITE_TAC [th])
  \\ metis_tac [DIV_MULT, MOD_MULT]
QED

Theorem count_advance_crossed:
  !r c g q m. m < r ==>
    count_advance r (c,g) (c + q * r + m) = (T, r - m, (g <> EVEN q))
Proof
  rpt strip_tac
  \\ `c + q * r + m - c = m + q * r` by decide_tac
  \\ simp [count_advance_def, period_quotient]
QED

Theorem split_by_period:
  !r x. 0 < r ==> ?q m. x = q * r + m /\ m < r
Proof
  rpt strip_tac
  \\ qexistsl_tac [`x DIV r`, `x MOD r`]
  \\ metis_tac [DIVISION]
QED

(* The four ways two intervals can straddle zero crossings. *)
Theorem additive_no_crossing:
  !r c g a b. a + b < c ==>
    count_advance r (c,g) (a + b) =
      (FST (count_advance r (c,g) a) \/
         FST (count_advance r (SND (count_advance r (c,g) a)) b),
       SND (count_advance r (SND (count_advance r (c,g) a)) b))
Proof
  rpt strip_tac
  \\ `a < c /\ b < c - a` by decide_tac
  \\ simp [count_advance_before]
QED

Theorem additive_second_crosses:
  !r c g a q m. a < c /\ m < r ==>
    count_advance r (c,g) (a + (c - a + q * r + m)) =
      (FST (count_advance r (c,g) a) \/
         FST (count_advance r (SND (count_advance r (c,g) a)) (c - a + q * r + m)),
       SND (count_advance r (SND (count_advance r (c,g) a)) (c - a + q * r + m)))
Proof
  rpt strip_tac
  \\ `a + (c - a + q * r + m) = c + q * r + m` by decide_tac
  \\ pop_assum (fn th => PURE_REWRITE_TAC [th])
  \\ `count_advance r (c,g) a = (F, c - a, g)` by simp [count_advance_before]
  \\ `count_advance r (c - a,g) (c - a + q * r + m) = (T, r - m, (g <> EVEN q))`
       by metis_tac [count_advance_crossed]
  \\ `count_advance r (c,g) (c + q * r + m) = (T, r - m, (g <> EVEN q))`
       by metis_tac [count_advance_crossed]
  \\ ASM_REWRITE_TAC [pairTheory.FST, pairTheory.SND]
  \\ simp []
QED

Theorem additive_first_crosses:
  !r c g q m b. m < r /\ b < r - m ==>
    count_advance r (c,g) ((c + q * r + m) + b) =
      (FST (count_advance r (c,g) (c + q * r + m)) \/
         FST (count_advance r (SND (count_advance r (c,g) (c + q * r + m))) b),
       SND (count_advance r (SND (count_advance r (c,g) (c + q * r + m))) b))
Proof
  rpt strip_tac
  \\ `c + q * r + m + b = c + q * r + (m + b)` by decide_tac
  \\ pop_assum (fn th => PURE_REWRITE_TAC [th])
  \\ `m + b < r` by decide_tac
  \\ `count_advance r (c,g) (c + q * r + m) = (T, r - m, (g <> EVEN q))`
       by metis_tac [count_advance_crossed]
  \\ `count_advance r (r - m,(g <> EVEN q)) b = (F, r - m - b, (g <> EVEN q))`
       by simp [count_advance_before]
  \\ `count_advance r (c,g) (c + q * r + (m + b)) = (T, r - (m + b), (g <> EVEN q))`
       by metis_tac [count_advance_crossed]
  \\ ASM_REWRITE_TAC [pairTheory.FST, pairTheory.SND]
  \\ simp []
QED

Theorem additive_both_cross:
  !r c g q1 m1 q2 m2. m1 < r /\ m2 < r ==>
    count_advance r (c,g) ((c + q1 * r + m1) + (r - m1 + q2 * r + m2)) =
      (FST (count_advance r (c,g) (c + q1 * r + m1)) \/
         FST (count_advance r (SND (count_advance r (c,g) (c + q1 * r + m1))) (r - m1 + q2 * r + m2)),
       SND (count_advance r (SND (count_advance r (c,g) (c + q1 * r + m1))) (r - m1 + q2 * r + m2)))
Proof
  rpt strip_tac
  \\ `c + q1 * r + m1 + (r - m1 + q2 * r + m2) = c + (q1 + 1 + q2) * r + m2`
       by simp [RIGHT_ADD_DISTRIB]
  \\ pop_assum (fn th => PURE_REWRITE_TAC [th])
  \\ `count_advance r (c,g) (c + q1 * r + m1) = (T, r - m1, (g <> EVEN q1))`
       by metis_tac [count_advance_crossed]
  \\ `count_advance r (r - m1,(g <> EVEN q1)) (r - m1 + q2 * r + m2) =
        (T, r - m2, ((g <> EVEN q1) <> EVEN q2))`
       by metis_tac [count_advance_crossed]
  \\ `count_advance r (c,g) (c + (q1 + 1 + q2) * r + m2) =
        (T, r - m2, (g <> EVEN (q1 + 1 + q2)))`
       by metis_tac [count_advance_crossed]
  \\ `(g <> EVEN (q1 + 1 + q2)) = ((g <> EVEN q1) <> EVEN q2)`
       by (simp [EVEN_ADD] \\ metis_tac [])
  \\ ASM_REWRITE_TAC [pairTheory.FST, pairTheory.SND]
  \\ simp []
QED

(* Advancing by a and then by b is advancing by a + b: the state agrees and
   an expiry is reported exactly when either interval reported one. *)
Theorem count_advance_additive:
  !r c g a b. 0 < r /\ 0 < c ==>
    count_advance r (c,g) (a + b) =
      (FST (count_advance r (c,g) a) \/
         FST (count_advance r (SND (count_advance r (c,g) a)) b),
       SND (count_advance r (SND (count_advance r (c,g) a)) b))
Proof
  rpt strip_tac
  \\ Cases_on `a + b < c`
  >- metis_tac [additive_no_crossing]
  \\ Cases_on `a < c`
  >- (`?q m. b - (c - a) = q * r + m /\ m < r` by metis_tac [split_by_period]
      \\ `b = c - a + q * r + m` by decide_tac
      \\ pop_assum SUBST_ALL_TAC
      \\ metis_tac [additive_second_crosses])
  \\ `?q1 m1. a - c = q1 * r + m1 /\ m1 < r` by metis_tac [split_by_period]
  \\ `a = c + q1 * r + m1` by decide_tac
  \\ pop_assum SUBST_ALL_TAC
  \\ Cases_on `b < r - m1`
  >- metis_tac [additive_first_crosses]
  \\ `?q2 m2. b - (r - m1) = q2 * r + m2 /\ m2 < r` by metis_tac [split_by_period]
  \\ `b = r - m1 + q2 * r + m2` by decide_tac
  \\ pop_assum SUBST_ALL_TAC
  \\ metis_tac [additive_both_cross]
QED

val _ = export_theory();
