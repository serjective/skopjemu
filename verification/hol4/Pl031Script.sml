open HolKernel Parse boolLib bossLib arithmeticTheory wordsTheory integerTheory integer_wordTheory;
open YugoExecTheory YugoExecLibTheory YugoTypesTheory YugoExportTheory Pl031CountTheory;
val _ = new_theory "Pl031";

Overload rtc_mk = ``y_devices_2eRtc_mk``;
Overload tick_runs = ``y_devices_2eRtc_2etick_exec_runs``;
Overload deadline_runs = ``y_devices_2eRtc_2edeadline_exec_runs``;
Overload match_distance_runs = ``y_devices_2eRtc_2ematch_5fdistance_exec_runs``;
Overload no_deadline = ``y_Optional_3cu64_3e_c0``;
Overload deadline_at = ``y_Optional_3cu64_3e_c1``;
Overload rtc_last = ``y_devices_2eRtc_field_last_5fticks``;
Overload rtc_raw = ``y_devices_2eRtc_field_raw_5finterrupt``;

val fields = [y_devices_2eRtc_field_seconds_def, y_devices_2eRtc_field_match_5fvalue_def,
  y_devices_2eRtc_field_load_5fvalue_def, y_devices_2eRtc_field_enabled_def,
  y_devices_2eRtc_field_interrupt_5fenabled_def, y_devices_2eRtc_field_raw_5finterrupt_def,
  y_devices_2eRtc_field_last_5fticks_def, y_devices_2eRtc_field_fraction_5fticks_def,
  y_devices_2eRtc_field_frequency_5fhz_def, y_devices_2eRtc_f0_def, y_devices_2eRtc_f1_def,
  y_devices_2eRtc_f2_def, y_devices_2eRtc_f3_def, y_devices_2eRtc_f4_def, y_devices_2eRtc_f5_def,
  y_devices_2eRtc_f6_def, y_devices_2eRtc_f7_def, y_devices_2eRtc_f8_def];

(* rtc_valid of rtc.yugo: a counter frequency in 1..2^32-1 and a sub-second
   phase below it. *)
Definition rtc_valid_def:
  rtc_valid (t:y_devices_2eRtc) <=>
    0 < w2n (y_devices_2eRtc_field_frequency_5fhz t) /\
    w2n (y_devices_2eRtc_field_frequency_5fhz t) < rtc_period /\
    w2n (y_devices_2eRtc_field_fraction_5fticks t) < w2n (y_devices_2eRtc_field_frequency_5fhz t)
End

Theorem record_last:
  !s m ld en ie raw last frac freq. rtc_last (rtc_mk s m ld en ie raw last frac freq) = last
Proof
  simp fields
QED

Theorem record_valid:
  !s m ld en ie raw last frac freq.
    rtc_valid (rtc_mk s m ld en ie raw last frac freq) <=>
    0 < w2n freq /\ w2n freq < rtc_period /\ w2n frac < w2n freq
Proof
  simp (rtc_valid_def :: fields)
QED

(* Machine-word facts used below. *)
Theorem sub_wrapping:
  !(a:'a word) b. ygx_sub F F a b = YgxOk (a - b)
Proof
  rw [ygx_sub_def, ygx_checked_def, ygx_value_def, word_sub_i2w_w2n]
QED

Theorem w2n_sub32:
  !(a:word32) b. w2n (a - b) = (w2n a + rtc_period - w2n b) MOD rtc_period
Proof
  Cases \\ Cases
  \\ fs [rtc_period_def, word_sub_def, word_2comp_n2w, word_add_n2w, dimword_32]
  \\ intLib.ARITH_TAC
QED

Theorem w2n_add32:
  !(s:word32) q. w2n (s + n2w q) = (w2n s + q) MOD rtc_period
Proof
  Cases \\ simp [word_add_n2w, rtc_period_def, dimword_32] \\ intLib.ARITH_TAC
QED

Theorem word64_as_num:
  !w:word64. ?n. w = n2w n /\ n < 18446744073709551616
Proof
  gen_tac \\ qspec_then `w` strip_assume_tac ranged_word_nchotomy
  \\ qexists_tac `n` \\ fs [dimword_64]
QED

(* Elapsed intervals compose along the forward arc of the modular counter. *)
Theorem sub_split:
  !(a:word64) b c. c - a = (b - a) + (c - b)
Proof
  ONCE_REWRITE_TAC [WORD_ADD_COMM] \\ REWRITE_TAC [WORD_SUB_TRIANGLE]
QED

Theorem sum_w2n:
  !(a:word64) b. w2n a + w2n b < 18446744073709551616 ==> w2n (a + b) = w2n a + w2n b
Proof
  rpt strip_tac \\ simp [word_add_def, dimword_64]
QED

(* Whole seconds for any u64 elapsed interval fit u64, because the carried
   phase is below the frequency. *)
Theorem completed_seconds_fit:
  !f c e. 0 < f /\ c < f /\ f < rtc_period /\ e < 18446744073709551616 ==>
    (c + e) DIV f < 18446744073709551616
Proof
  rpt strip_tac
  \\ Cases_on `f = 1` >- (fs [] \\ decide_tac)
  \\ simp [DIV_LT_X] \\ fs [rtc_period_def]
QED

(* carried_quotient in the order tick() adds: phase first, then the remainder. *)
Theorem carried_phase:
  !f c e. 0 < f ==>
    e DIV f + (c + e MOD f) DIV f = (c + e) DIV f /\ (c + e MOD f) MOD f = (c + e) MOD f
Proof
  rpt strip_tac \\ qspecl_then [`f`, `e`, `c`] mp_tac carried_quotient \\ simp []
QED

Theorem match_distance_exec:
  !s m ld en ie raw last frac freq d.
    match_distance_runs (rtc_mk s m ld en ie raw last frac freq) d ==>
    w2n d = seconds_to_match (w2n s) (w2n m)
Proof
  rpt gen_tac
  \\ `w2n (m - s) < 4294967296` by metis_tac [w2n_lt, dimword_32]
  \\ `w2n (m - s) < 18446744073709551616` by decide_tac
  \\ `w2n (m - s) < dimword (:64)` by (REWRITE_TAC [dimword_64] \\ decide_tac)
  \\ simp ([y_devices_2eRtc_2ematch_5fdistance_exec_runs_eq, sub_wrapping, ygx_value_unsigned,
            ygx_cast_unsigned_ok] @ fields)
  \\ strip_tac \\ simp [seconds_to_match_def, GSYM w2n_sub32]
  \\ Cases_on `m - s = 0w` \\ gvs [rtc_period_def, dimword_64]
QED

Theorem tick_exec_disabled:
  !s m ld ie raw last frac freq now r.
    tick_runs (rtc_mk s m ld F ie raw last frac freq) now r ==>
    r = rtc_mk s m ld F ie raw now frac freq
Proof
  simp ([y_devices_2eRtc_2etick_exec_runs_eq, sub_wrapping, ygx_bool_not_def] @ fields)
QED

Theorem tick_exec_enabled:
  !s m ld ie raw last frac freq now r.
    0 < w2n freq /\ w2n freq < rtc_period /\ w2n frac < w2n freq /\
    tick_runs (rtc_mk s m ld T ie raw last frac freq) now r ==>
    r = rtc_mk (s + n2w ((w2n frac + w2n (now - last)) DIV w2n freq)) m ld T ie
          (raw \/ seconds_to_match (w2n s) (w2n m) <= (w2n frac + w2n (now - last)) DIV w2n freq)
          now (n2w ((w2n frac + w2n (now - last)) MOD w2n freq)) freq
Proof
  rpt gen_tac
  \\ `?f. freq = n2w f /\ f < 18446744073709551616` by metis_tac [word64_as_num]
  \\ `?c. frac = n2w c /\ c < 18446744073709551616` by metis_tac [word64_as_num]
  \\ `?d. now - last = n2w d /\ d < 18446744073709551616` by metis_tac [word64_as_num]
  \\ ASM_REWRITE_TAC [] \\ simp [dimword_64, rtc_period_def] \\ strip_tac
  \\ `d MOD f < f /\ (c + d) MOD f < f /\ (c + d MOD f) MOD f < f` by simp [MOD_LESS]
  \\ `d DIV f <= d /\ (c + d MOD f) DIV f <= c + d MOD f` by simp [DIV_LESS_EQ]
  \\ `(c + d) DIV f < 18446744073709551616` by (irule completed_seconds_fit \\ simp [rtc_period_def])
  \\ qspecl_then [`f`, `c`, `d`] mp_tac carried_phase \\ simp [] \\ strip_tac
  \\ qpat_x_assum `tick_runs _ _ _` mp_tac
  \\ simp ([y_devices_2eRtc_2etick_exec_runs_eq, sub_wrapping, ygx_bool_not_def, ygx_divrem_unsigned_ok,
            ygx_add_unsigned_ok, ygx_cast_unsigned_ok, ygx_value_unsigned, dimword_64, word_add_n2w] @ fields)
  \\ strip_tac \\ imp_res_tac match_distance_exec \\ fs [int_ge, INT_LE]
  \\ Cases_on `seconds_to_match (w2n s) (w2n m) <= (c + d) DIV f` \\ fs []
QED

(* tick_exec_enabled agrees with the arithmetic model of Pl031Count. *)
Theorem tick_exec_model:
  !s m ld ie raw last frac freq now r.
    rtc_valid (rtc_mk s m ld T ie raw last frac freq) /\
    tick_runs (rtc_mk s m ld T ie raw last frac freq) now r ==>
    ?sec phase alarm.
      rtc_count (w2n freq) (w2n m) (w2n s, w2n frac, raw) (w2n (now - last)) = (sec, phase, alarm) /\
      r = rtc_mk (n2w sec) m ld T ie alarm now (n2w phase) freq
Proof
  rpt gen_tac \\ simp (rtc_valid_def :: fields) \\ strip_tac
  \\ drule_all tick_exec_enabled \\ strip_tac
  \\ simp [rtc_count_def]
  \\ `n2w ((w2n s + (w2n frac + w2n (now - last)) DIV w2n freq) MOD rtc_period) : word32 =
      s + n2w ((w2n frac + w2n (now - last)) DIV w2n freq)` by
       (simp [GSYM w2n_add32] \\ simp [rtc_period_def, GSYM dimword_32, n2w_w2n])
  \\ ASM_REWRITE_TAC []
QED

Theorem tick_exec_additive_fields:
  !s m ld en ie raw last frac freq t1 t2 u v w.
    0 < w2n freq /\ w2n freq < rtc_period /\ w2n frac < w2n freq /\
    w2n (t1 - last) + w2n (t2 - t1) < 18446744073709551616 /\
    tick_runs (rtc_mk s m ld en ie raw last frac freq) t1 u /\ tick_runs u t2 v /\
    tick_runs (rtc_mk s m ld en ie raw last frac freq) t2 w ==> w = v
Proof
  rpt gen_tac \\ strip_tac \\ Cases_on `en`
  >- (`w2n (t2 - last) = w2n (t1 - last) + w2n (t2 - t1)` by metis_tac [sub_split, sum_w2n]
      \\ qpat_x_assum `tick_runs (rtc_mk _ _ _ _ _ _ _ _ _) t1 u` (fn th =>
           mp_tac (MATCH_MP tick_exec_enabled (LIST_CONJ [ASSUME ``0 < w2n (freq:word64)``,
             ASSUME ``w2n (freq:word64) < rtc_period``, ASSUME ``w2n (frac:word64) < w2n (freq:word64)``, th])))
      \\ qpat_x_assum `tick_runs (rtc_mk _ _ _ _ _ _ _ _ _) t2 w` (fn th =>
           mp_tac (MATCH_MP tick_exec_enabled (LIST_CONJ [ASSUME ``0 < w2n (freq:word64)``,
             ASSUME ``w2n (freq:word64) < rtc_period``, ASSUME ``w2n (frac:word64) < w2n (freq:word64)``, th])))
      \\ rpt strip_tac \\ qpat_x_assum `u = _` SUBST_ALL_TAC \\ qpat_x_assum `w = _` SUBST_ALL_TAC
      (* The first tick leaves a valid RTC, whose phase is the first remainder. *)
      \\ `(w2n frac + w2n (t1 - last)) MOD w2n freq < w2n freq` by simp [MOD_LESS]
      \\ `w2n freq < 18446744073709551616` by fs [rtc_period_def]
      \\ `w2n (n2w ((w2n frac + w2n (t1 - last)) MOD w2n freq) : word64) =
          (w2n frac + w2n (t1 - last)) MOD w2n freq` by simp [dimword_64]
      \\ `w2n (n2w ((w2n frac + w2n (t1 - last)) MOD w2n freq) : word64) < w2n freq` by simp []
      \\ drule_all tick_exec_enabled \\ disch_then SUBST_ALL_TAC
      \\ qspecl_then [`w2n freq`, `w2n m`, `w2n s`, `w2n frac`, `raw`, `w2n (t1 - last)`, `w2n (t2 - t1)`]
           mp_tac rtc_count_additive
      \\ `w2n s < rtc_period /\ w2n m < rtc_period` by (fs [rtc_period_def] \\ metis_tac [w2n_lt, dimword_32])
      \\ qspecl_then [`w2n freq`, `w2n frac + w2n (t1 - last)`, `w2n (t2 - t1)`] mp_tac carried_quotient
      \\ ASM_REWRITE_TAC [] \\ strip_tac
      \\ ASM_REWRITE_TAC [rtc_count_def, pairTheory.PAIR_EQ, w2n_add32] \\ strip_tac
      \\ qpat_x_assum `(_ \/ _) \/ _ <=> _` (fn th => REWRITE_TAC [th])
      \\ REWRITE_TAC [GSYM WORD_ADD_ASSOC, word_add_n2w]
      \\ qpat_x_assum `_ DIV _ + _ DIV _ = _` (fn th => REWRITE_TAC [th])
      \\ REWRITE_TAC [ADD_ASSOC])
  \\ imp_res_tac tick_exec_disabled \\ gvs [] \\ imp_res_tac tick_exec_disabled \\ gvs []
QED

(* Splitting an elapsed interval does not change the RTC. *)
Theorem tick_exec_additive:
  !t t1 t2 u v w.
    rtc_valid t /\ w2n (t1 - rtc_last t) + w2n (t2 - t1) < 18446744073709551616 /\
    tick_runs t t1 u /\ tick_runs u t2 v /\ tick_runs t t2 w ==> w = v
Proof
  Cases \\ rename [`rtc_mk s m ld en ie raw last frac freq`]
  \\ REWRITE_TAC [record_last, record_valid] \\ metis_tac [tick_exec_additive_fields]
QED

Theorem deadline_exec_model:
  !s m ld en ie raw last frac freq res.
    0 < w2n freq /\ w2n freq < rtc_period /\ w2n frac < w2n freq /\
    deadline_runs (rtc_mk s m ld en ie raw last frac freq) res ==>
    res = if en /\ ie /\ ~raw /\
             w2n last + seconds_to_match (w2n s) (w2n m) * w2n freq - w2n frac < 18446744073709551616
          then deadline_at (n2w (w2n last + seconds_to_match (w2n s) (w2n m) * w2n freq - w2n frac))
          else no_deadline
Proof
  rpt gen_tac
  \\ `?f. freq = n2w f /\ f < 18446744073709551616` by metis_tac [word64_as_num]
  \\ `?c. frac = n2w c /\ c < 18446744073709551616` by metis_tac [word64_as_num]
  \\ `?l. last = n2w l /\ l < 18446744073709551616` by metis_tac [word64_as_num]
  \\ ASM_REWRITE_TAC [] \\ simp [dimword_64, rtc_period_def] \\ strip_tac
  \\ qabbrev_tac `D = seconds_to_match (w2n s) (w2n m)`
  \\ `1 <= D /\ D <= 4294967296` by metis_tac [seconds_to_match_range, rtc_period_def]
  (* At most 2^32 seconds of below-2^32 ticks: the product fits u64. *)
  \\ `D * f <= 4294967296 * f` by simp []
  \\ `D * f < 18446744073709551616` by decide_tac
  \\ `f <= D * f` by metis_tac [LESS_MONO_MULT, MULT_LEFT_1]
  \\ `c < D * f` by decide_tac
  \\ qpat_x_assum `deadline_runs _ _` mp_tac
  \\ Cases_on `en` \\ Cases_on `ie` \\ Cases_on `raw`
  \\ simp ([y_devices_2eRtc_2edeadline_exec_runs_eq, ygx_bool_not_def] @ fields)
  \\ strip_tac \\ imp_res_tac match_distance_exec
  \\ `v1 = n2w D` by metis_tac [n2w_w2n]
  \\ `0xFFFFFFFFFFFFFFFFw - n2w l : word64 = n2w (18446744073709551615 - l)` by simp [n2w_sub]
  \\ `n2w (D * f) - n2w c : word64 = n2w (D * f - c)` by simp [n2w_sub]
  \\ gvs [ygx_mul_unsigned_ok, ygx_sub_unsigned_ok, ygx_value_unsigned, dimword_64, word_mul_n2w]
  \\ fs [int_gt, INT_LT]
  \\ Cases_on `18446744073709551615 - l < D * f - c`
  >- (`~(l + D * f < c + 18446744073709551616)` by decide_tac \\ fs [])
  \\ `l + (D * f - c) < 18446744073709551616 /\ l + (D * f - c) = l + D * f - c /\
      l + D * f < c + 18446744073709551616` by decide_tac
  \\ gvs [ygx_add_unsigned_ok, dimword_64, word_add_n2w]
QED

Theorem deadline_exec_exact_fields:
  !s m ld en ie raw last frac freq d now r.
    0 < w2n freq /\ w2n freq < rtc_period /\ w2n frac < w2n freq /\
    deadline_runs (rtc_mk s m ld en ie raw last frac freq) (deadline_at d) /\
    w2n last <= w2n now /\ tick_runs (rtc_mk s m ld en ie raw last frac freq) now r ==>
    (rtc_raw r <=> w2n d <= w2n now)
Proof
  rpt strip_tac \\ drule_all deadline_exec_model \\ strip_tac
  \\ Cases_on `en` \\ Cases_on `ie` \\ Cases_on `raw` \\ fs []
  \\ `0 < w2n freq` by decide_tac \\ drule_all tick_exec_enabled \\ strip_tac
  \\ `w2n (now - last) = w2n now - w2n last` by simp [word_sub_w2n, WORD_LS]
  \\ qspecl_then [`w2n freq`, `w2n m`, `w2n s`, `w2n frac`, `w2n now - w2n last`] mp_tac rtc_count_latches_at
  \\ ASM_REWRITE_TAC [] \\ strip_tac
  \\ `1 <= seconds_to_match (w2n s) (w2n m)` by REWRITE_TAC [seconds_to_match_range]
  \\ `w2n freq <= seconds_to_match (w2n s) (w2n m) * w2n freq` by metis_tac [LESS_MONO_MULT, MULT_LEFT_1]
  \\ qabbrev_tac `P = seconds_to_match (w2n s) (w2n m) * w2n freq`
  \\ qpat_x_assum `deadline_at d = _` mp_tac \\ ASM_REWRITE_TAC [] \\ rw []
  \\ gvs fields \\ simp [dimword_64] \\ decide_tac
QED

Theorem deadline_exec_exact:
  !t d now r.
    rtc_valid t /\ deadline_runs t (deadline_at d) /\ w2n (rtc_last t) <= w2n now /\
    tick_runs t now r ==> (rtc_raw r <=> w2n d <= w2n now)
Proof
  Cases \\ rename [`rtc_mk s m ld en ie raw last frac freq`]
  \\ REWRITE_TAC [record_last, record_valid] \\ metis_tac [deadline_exec_exact_fields]
QED

val _ = export_theory();
